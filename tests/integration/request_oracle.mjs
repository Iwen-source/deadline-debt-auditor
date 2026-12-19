// 使用真实 axios 执行匿名业务源码；adapter 只替代网络传输，不替代配置合并和控制流。
import fs from 'node:fs/promises';
import path from 'node:path';
import vm from 'node:vm';
import { pathToFileURL } from 'node:url';

const root = path.resolve(process.argv[2]);
const { default: axios } = await import(pathToFileURL(path.join(path.resolve(process.argv[3]), 'index.js')));
const events = [];
const counts = new Map();
const context = vm.createContext({ console, setTimeout, clearTimeout });
const realAxios = Object.create(axios);
realAxios.create = config => axios.create({ ...config, adapter: async cfg => {
  const url = new URL(axios.getUri(cfg));
  const count = (counts.get(url.pathname) || 0) + 1;
  counts.set(url.pathname, count);
  events.push({ path: url.pathname, method: cfg.method.toUpperCase(), timeout: cfg.timeout });
  const response = { config: cfg, status: 200, statusText: 'OK', headers: {}, data: {} };
  if (url.pathname.endsWith('/limited') && count < 3) {
    response.status = 429;
    throw new axios.AxiosError('synthetic 429', 'ERR_BAD_RESPONSE', cfg, null, response);
  }
  return response;
}});
const modules = new Map();
modules.set('axios', new vm.SyntheticModule(['default'], function () {
  this.setExport('default', realAxios);
}, { context }));
async function load(file) {
  if (modules.has(file)) return modules.get(file);
  const source = await fs.readFile(file, 'utf8');
  const module = new vm.SourceTextModule(source, { context, identifier: file });
  modules.set(file, module);
  await module.link(async (specifier, ref) => {
    if (modules.has(specifier)) return modules.get(specifier);
    const target = path.resolve(path.dirname(ref.identifier), specifier);
    if (!target.startsWith(root + path.sep)) throw new Error('测试模块路径越界');
    return load(target);
  });
  return module;
}
const entry = await load(path.join(root, 'web/src/entry.mjs'));
await entry.evaluate();
console.log(JSON.stringify({ axios: axios.VERSION, events }));
