"""匿名项目真实源码执行结果与 CLI 报告交叉核对，不共享提取器求值逻辑。"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]


def put(root, path, source):
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(source, encoding='utf-8')


def main():
    default_root = Path(os.environ.get('DDA_ORACLE_TMPDIR') or tempfile.gettempdir()) / 'deadline-debt-auditor'
    parser = argparse.ArgumentParser()
    parser.add_argument('axios_dir', type=Path, help='真实 axios 包目录')
    parser.add_argument('--out', type=Path, default=default_root / 'request-oracle.json')
    args = parser.parse_args()
    parent = default_root / 'oracle-projects'
    parent.mkdir(parents=True, exist_ok=True)
    results = []
    for folder, alias, default_ms, override_ms in [
        ('transport', 'channel', 1700, 4200),
        ('network/deep', 'connection', 2600, 7300),
        ('access', 'wire', 3900, 8100),
    ]:
        with tempfile.TemporaryDirectory(dir=parent) as directory:
            root = Path(directory)
            put(root, 'web/package.json', '{"type":"module","name":"oracle-web","dependencies":{"axios":"1"}}')
            put(root, 'service/src/main/resources/application.yml',
                'spring:\n  application: {name: inventory}\nserver: {port: 8234}\n')
            put(root, f'web/src/{folder}/client.mjs',
                f"import library from 'axios'; export const {alias}=library.create({{baseURL:'http://127.0.0.1:8234/api',timeout:{default_ms}}});")
            put(root, 'web/src/barrel.mjs', f"export {{ {alias} as shared }} from './{folder}/client.mjs';")
            put(root, 'web/src/actions.mjs', """import {shared as http} from './barrel.mjs';
export function detail(config={}) { return http.get('/detail',config); }
export function write(data) { return http.post('/write',data); }
export async function limited(url,options={}) {
 for(let attempt=0;attempt<=options.retries;attempt++) {
  try { return await http.get(url,options); }
  catch(error) { if(error.response?.status!==429 || attempt>=options.retries) throw error; }
 }
}
""")
            put(root, 'web/src/entry.mjs', f"""import {{detail,write,limited}} from './actions.mjs';
await detail({{timeout:{override_ms}}});
await write({{value:'synthetic'}});
await limited('/limited',{{timeout:{override_ms+100},retries:2}});
""")
            runtime = subprocess.run(['node', '--experimental-vm-modules', str(Path(__file__).with_suffix('.mjs')),
                                      str(root), str(args.axios_dir.resolve())],
                                     check=True, capture_output=True, text=True, encoding='utf-8')
            actual = json.loads(runtime.stdout)
            out = root / 'report'
            cli = subprocess.run([sys.executable, str(ROOT / 'scripts/dda.py'), 'scan', str(root),
                                  '--deterministic', '--out', str(out)],
                                 capture_output=True, text=True, encoding='utf-8',
                                 env=dict(os.environ, PYTHONUTF8='1', PYTHONDONTWRITEBYTECODE='1'))
            assert cli.returncode in (0, 1, 2), cli.stderr
            report = json.loads((out / 'report.json').read_text(encoding='utf-8'))
            edges = {endpoint['path']: edge for edge in report['edges'] for endpoint in edge['endpoints']}
            facts = []
            for pathname in ('/api/detail', '/api/write', '/api/limited'):
                events = [event for event in actual['events'] if event['path'] == pathname]
                assert events, pathname
                edge = edges[pathname]
                assert edge['callee'] == 'svc:inventory', edge
                timeout = edge['timeout']['total_per_attempt']['interval']
                assert timeout['lo'] == timeout['hi'] == events[0]['timeout'], (pathname, timeout, events)
                assert all(event['timeout'] == events[0]['timeout'] for event in events)
                expected_attempts = 3 if pathname.endswith('/limited') else 1
                assert len(events) == expected_attempts, events
                maximum = 1
                for retry in edge['retries']:
                    maximum *= retry['attempts']['hi']
                assert maximum == expected_attempts, (pathname, edge['retries'])
                if expected_attempts > 1:
                    assert any('429' in condition for policy in edge['retries'] for condition in policy['conditions'])
                facts.append(dict(path=pathname, timeout_ms=events[0]['timeout'],
                                  runtime_attempts=len(events), static_max_attempts=maximum,
                                  binding_status=edge['binding_status']))
            results.append(dict(folder=folder, alias=alias, axios=actual['axios'], facts=facts, passed=True))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(dict(projects=results, passed=len(results),
                                        method='CLI扫描与真实axios受控adapter执行逐请求对照'),
                                   ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'{len(results)} 个改名匿名项目、9 项请求事实与真实 axios 执行一致')


if __name__ == '__main__':
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    main()
