// 真实 axios-retry 与本地 HTTP 服务的语义对照；依赖安装在单独目录。
import assert from 'node:assert/strict';
import http from 'node:http';
import { createRequire } from 'node:module';
import { resolve } from 'node:path';

const dependencyRoot = process.argv[2];
if (!dependencyRoot) throw new Error('用法：node tests/integration/axios_retry.mjs <依赖目录>');
const require = createRequire(resolve(dependencyRoot, 'package.json'));
const axios = require('axios');
const axiosRetry = require('axios-retry').default;
const { DEFAULT_OPTIONS } = require('axios-retry');
const requests = new Map();
const server = http.createServer((req, res) => {
  requests.set(req.url, (requests.get(req.url) || 0) + 1);
  if (req.url.startsWith('/network')) {
    req.socket.destroy();
    return;
  }
  setTimeout(() => { res.writeHead(503); res.end('retryable'); }, 30);
});
await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
const baseURL = `http://127.0.0.1:${server.address().port}`;

async function probe(path, method, reset) {
  const timeouts = [];
  const client = axios.create({ baseURL, timeout: 1000, proxy: false });
  client.interceptors.request.use(config => { timeouts.push(config.timeout); return config; });
  axiosRetry(client, { retries: 2, ...(reset === undefined ? {} : { shouldResetTimeout: reset }) });
  await client.request({ url: path, method }).catch(() => {});
  return { path, method, reset: reset ?? 'default', attempts: requests.get(path), timeouts };
}

try {
  const defaults = await probe('/default', 'GET');
  const shared = await probe('/shared', 'GET', false);
  const reset = await probe('/reset', 'GET', true);
  const postStatus = await probe('/post-status', 'POST');
  const postNetwork = await probe('/network-post', 'POST');
  for (const result of [defaults, shared]) {
    assert.equal(result.attempts, 3);
    assert.ok(result.timeouts[1] < result.timeouts[0]);
    assert.ok(result.timeouts[2] < result.timeouts[1]);
  }
  assert.equal(reset.attempts, 3);
  assert.deepEqual(reset.timeouts, [1000, 1000, 1000]);
  assert.equal(postStatus.attempts, 1);
  assert.equal(postNetwork.attempts, 3);
  const headerError = { response: { headers: { 'retry-after': '1' } } };
  assert.equal(DEFAULT_OPTIONS.retryDelay(1, headerError), 1000);
  assert.ok(axiosRetry.exponentialDelay(1, headerError) >= 1000);
  console.log(JSON.stringify({ versions: { node: process.version, axios: require('axios/package.json').version,
    axiosRetry: require('axios-retry/package.json').version },
    results: [defaults, shared, reset, postStatus, postNetwork],
    retryAfter: { defaultDelayMs: DEFAULT_OPTIONS.retryDelay(1, headerError), respectedByExponentialDelay: true } }, null, 2));
} finally {
  server.closeAllConnections();
  await new Promise(resolve => server.close(resolve));
}
