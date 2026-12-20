"""独立匿名项目：请求级语义和错误关联的正反例。"""

import pytest
import subprocess
from dda.pipeline import run_scan
from dda.diff import run_diff


def put(root, name, value):
    p = root / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(value, encoding="utf-8")


def project(root, files):
    put(
        root,
        "web/package.json",
        '{"name":"portal","dependencies":{"axios":"1","vue":"3"}}',
    )
    put(
        root,
        "api/src/main/resources/application.yml",
        "spring:\n  application: {name: records}\nserver: {port: 8123}\n",
    )
    for name, value in files.items():
        put(root, "web/" + name, value)


def identity_fixture(root, timeout=4100, retries=2, prefix=""):
    source = prefix + f"""import axios from 'axios';
import retry from 'axios-retry';
const transport=axios.create({{baseURL:'http://localhost:8123',timeout:1000}});
retry(transport,{{retries:{retries},retryDelay:()=>0}});
export function load(config={{}}) {{ return transport.get('/probe',config); }}
load({{timeout:{timeout}}});
load({{timeout:7100}});
"""
    project(root, {"src/http.js": source})


def test_request_identity_survives_budget_edits_and_whitespace(work_tmp):
    identity_fixture(work_tmp)
    before = run_scan(work_tmp)
    first = sorted(before.ctx.graph.edges)
    assert len(first) == 2
    identity_fixture(work_tmp, timeout=6200, retries=4, prefix="\n// 无关注释\n\n")
    after = run_scan(work_tmp)
    assert sorted(after.ctx.graph.edges) == first
    assert sorted(c.id for c in after.chains) == sorted(c.id for c in before.chains)
    assert sorted(
        e.timeout.total_per_attempt.interval.hi for e in after.ctx.graph.edges.values()
    ) == [6200, 7100]
    assert all(e.retries[0].attempts.hi == 5 for e in after.ctx.graph.edges.values())


def test_same_wrapper_distinct_calls_keep_budgets_and_paths(work_tmp):
    project(
        work_tmp,
        {"src/http.js": """import axios from 'axios';
const api=axios.create({baseURL:'http://localhost:8123',timeout:1000});
function read(url,config={}) { return api.get(url,config); }
read('/probe',{timeout:2100}); read('/probe',{timeout:9300}); read('/other',{timeout:3200});
"""},
    )
    result = run_scan(work_tmp)
    edges = list(result.ctx.graph.edges.values())
    assert len(edges) == 3
    assert len({e.request_scope for e in edges}) == 3
    assert sorted(
        (e.endpoints[0].path, e.timeout.total_per_attempt.interval.hi) for e in edges
    ) == [("/other", 3200), ("/probe", 2100), ("/probe", 9300)]


def test_git_diff_aligns_existing_requests_after_timeout_change(work_tmp):
    identity_fixture(work_tmp)
    for args in [
        ("init",),
        ("config", "user.name", "test"),
        ("config", "user.email", "test@example.com"),
        ("add", "."),
        ("commit", "-m", "baseline"),
    ]:
        subprocess.run(["git", *args], cwd=work_tmp, check=True, capture_output=True)
    identity_fixture(work_tmp, timeout=6200)
    data, _, _ = run_diff(work_tmp, "HEAD", deterministic=True)
    assert data["chain_deltas"]
    assert all(delta["status"] == "CHANGED" for delta in data["chain_deltas"])


def test_ui_unknown_expressions_do_not_pollute_http_analysis(work_tmp):
    project(
        work_tmp,
        {
            "src/state.js": "import {defineStore} from 'pinia';export const useState=defineStore('ui',{});",
            "src/http.js": "import {useState} from './state';const label=runtimeLabel||'default';import axios from 'axios';const api=axios.create({baseURL:'http://localhost:8123',timeout:1000});api.get('/probe');",
        },
    )
    result = run_scan(work_tmp)
    assert not any(u.kind == "UNRESOLVED_IMPORT" for u in result.ctx.unresolved)
    assert not any("短路" in u.message for u in result.ctx.unresolved)
    assert all(not chain["analysis_gaps"] for chain in result.json_data["chains"])


def test_vue_jsx_class_attribute_does_not_create_false_parse_error(work_tmp):
    project(
        work_tmp,
        {
            "src/item.vue": "<script>\nexport default {render(h){return <i class={['icon']}/>}}\n</script>"
        },
    )
    result = run_scan(work_tmp)
    assert not any(u.kind == "PARSE_ERROR" for u in result.ctx.unresolved)


@pytest.mark.parametrize(
    "folder,variable,limit",
    [
        ("api", "http", 4100),
        ("net/deep", "transport", 7300),
        ("access", "client", 9200),
    ],
)
def test_reexport_wrapper_preserves_request_override(work_tmp, folder, variable, limit):
    project(
        work_tmp,
        {
            f"src/{folder}/client.ts": f"import fetcher from 'axios'; export const {variable}=fetcher.create({{baseURL:'http://localhost:8123',timeout:1000}});",
            "src/barrel.ts": f"export {{ {variable} as connection }} from './{folder}/client';",
            "src/wrap.ts": "import {connection as c} from './barrel'; export function load(config={}) { return c.get('/details',config); }",
            "src/page.ts": f"import {{load}} from './wrap'; load({{timeout:{limit}}});",
        },
    )
    result = run_scan(work_tmp)
    edges = [
        e
        for e in result.ctx.graph.edges.values()
        if any(ep.path == "/details" for ep in e.endpoints)
    ]
    assert any(e.timeout.total_per_attempt.interval.hi == limit for e in edges)
    assert any(e.callee == "svc:records" for e in edges)
    edge = next(e for e in edges if e.timeout.total_per_attempt.interval.hi == limit)
    for evidence in (edge.evidence, edge.timeout.total_per_attempt.evidence):
        assert any(
            ev.file == "web/src/page.ts" and ev.line == 1 and str(limit) in ev.raw
            for ev in evidence
        )
    registered = {ev["id"]: ev for ev in result.json_data["evidence"]}
    assert all(ev.id in registered for ev in edge.timeout.total_per_attempt.evidence)


def test_python_and_remote_same_port_are_not_internal_gateway(work_tmp):
    project(
        work_tmp,
        {
            "src/http.js": "import axios from 'axios'; const a=axios.create({baseURL:'http://elsewhere.example:8123',timeout:700}); a.get('/x'); const b=axios.create({baseURL:'http://127.0.0.1:8018',timeout:800}); b.get('/y');"
        },
    )
    result = run_scan(work_tmp)
    edges = list(result.ctx.graph.edges.values())
    assert all(e.callee != "svc:records" for e in edges)
    assert len({e.callee for e in edges}) == 2


def test_same_instance_analysis_and_chat_have_separate_timeout(work_tmp):
    project(
        work_tmp,
        {
            "src/http.js": "import axios from 'axios'; export const api=axios.create({baseURL:'http://localhost:8123',timeout:2000}); api.post('/analysis',{}, {timeout:12000}); api.post('/chat',{});"
        },
    )
    result = run_scan(work_tmp)
    values = {
        ep.path: e.timeout.total_per_attempt.interval.hi
        for e in result.ctx.graph.edges.values()
        for ep in e.endpoints
    }
    assert values["/analysis"] == 12000
    assert values["/chat"] == 2000


def test_bounded_429_retry_follows_actual_call_options(work_tmp):
    project(
        work_tmp,
        {"src/http.js": """import axios from 'axios';
const api=axios.create({baseURL:'http://localhost:8123',timeout:3000});
function sleep(ms){return new Promise(resolve=>setTimeout(resolve,ms));}
async function image(url, options={}) {
 const retries=options.retries ?? 3;
 for(let n=0;n<=retries;n++) {
  try { return await api.get(url,{timeout:options.timeout || 3000}); }
  catch(e) { if(e.response?.status !== 429 || n>=retries) throw e; await sleep(200); }
 }
}
image('/scan',{timeout:9000,retries:2});
"""},
    )
    result = run_scan(work_tmp)
    edge = next(
        e
        for e in result.ctx.graph.edges.values()
        if any(ep.path == "/scan" for ep in e.endpoints)
    )
    assert edge.timeout.total_per_attempt.interval.hi == 9000
    assert edge.retries[0].attempts.hi == 3
    assert edge.retries[0].attempts.lo == 1
    assert any("429" in c for c in edge.retries[0].conditions)
    assert edge.retries[0].backoff_ms[0].hi == 200


def test_numeric_default_guard_and_plus_equal_loop(work_tmp):
    project(
        work_tmp,
        {"src/http.js": """import axios from 'axios';
const api=axios.create({timeout:3000});
async function download(url,options={}) {
 const count=Number.isFinite(Number(options.retries)) ? Number(options.retries) : 3;
 for(let index=0;index<=count;index+=1) {
  try {return await api.get(url,{timeout:options.timeout || 3000});}
  catch(e){if(e.response?.status!==429 || index>=count) throw e;}
 }
}
download('/a'); download('/b',{retries:1,timeout:9000});
"""},
    )
    result = run_scan(work_tmp)
    edges = {ep.path: e for e in result.ctx.graph.edges.values() for ep in e.endpoints}
    assert edges["/a"].retries[0].attempts.hi == 4
    assert edges["/b"].retries[0].attempts.hi == 2


def test_single_retry_callback_does_not_pollute_other_post(work_tmp):
    project(
        work_tmp,
        {"src/http.js": """import axios from 'axios';
const api=axios.create({baseURL:'http://localhost:8123',timeout:3000});
function pause(ms){return new Promise(resolve=>setTimeout(resolve,ms));}
async function once(action) { try { return await action(); } catch(e) { if(e.response?.status!==503) throw e; await pause(600); return action(); } }
once(()=>api.post('/login',{})); api.post('/unrelated',{});
"""},
    )
    result = run_scan(work_tmp)
    edges = {ep.path: e for e in result.ctx.graph.edges.values() for ep in e.endpoints}
    assert edges["/login"].retries[0].attempts.hi == 2
    assert edges["/login"].retries[0].backoff_ms[0].hi == 600
    assert not edges["/unrelated"].retries


def test_dynamic_override_is_unknown_not_default(work_tmp):
    project(
        work_tmp,
        {
            "src/http.js": "import axios from 'axios';const api=axios.create({timeout:3000});api.get('/x',{timeout:runtimeValue});"
        },
    )
    result = run_scan(work_tmp)
    edge = next(e for e in result.ctx.graph.edges.values() if e.endpoints)
    assert edge.timeout.total_per_attempt.interval.hi == float("inf")
    assert result.json_data["scan_status"] == "partial"


@pytest.mark.parametrize("config", ["{timeout:3000,...runtime}", "runtime"])
def test_unknown_spread_cannot_reuse_earlier_literal(work_tmp, config):
    project(
        work_tmp,
        {
            "src/http.js": f"import axios from 'axios';const api=axios.create({{timeout:1000}});api.get('/x',{config});"
        },
    )
    result = run_scan(work_tmp)
    assert next(
        e for e in result.ctx.graph.edges.values() if e.endpoints
    ).timeout.total_per_attempt.interval.hi == float("inf")


def test_conditional_assignment_cannot_reuse_initial_timeout(work_tmp):
    project(
        work_tmp,
        {
            "src/http.js": "import axios from 'axios';const api=axios.create({timeout:1000});let wait=1000;if(flag){wait=9000;}api.get('/x',{timeout:wait});"
        },
    )
    result = run_scan(work_tmp)
    assert (
        next(
            e for e in result.ctx.graph.edges.values() if e.endpoints
        ).timeout.total_per_attempt.interval.hi
        != 1000
    )


def test_template_url_and_trailing_slash_normalization(work_tmp):
    project(
        work_tmp,
        {
            "src/http.js": r"import axios from 'axios';const root='http://localhost:8123/';const api=axios.create({baseURL:`${root.replace(/\/$/,'')}/api`,timeout:1000});api.get('/details');"
        },
    )
    result = run_scan(work_tmp)
    edge = next(e for e in result.ctx.graph.edges.values() if e.endpoints)
    assert edge.callee == "svc:records"
    assert edge.endpoints[0].path == "/api/details"


def test_duplicate_local_ports_are_ambiguous(work_tmp):
    project(
        work_tmp,
        {
            "src/http.js": "import axios from 'axios';const api=axios.create({baseURL:'http://localhost:8123',timeout:1000});api.get('/x');"
        },
    )
    put(
        work_tmp,
        "other/src/main/resources/application.yml",
        "spring:\n  application: {name: other}\nserver: {port: 8123}\n",
    )
    result = run_scan(work_tmp)
    edge = next(e for e in result.ctx.graph.edges.values() if e.endpoints)
    assert edge.binding_status == "AMBIGUOUS"
    assert edge.callee.startswith("ext:")


@pytest.mark.parametrize(
    "mode,expected", [("production", False), ("development", True)]
)
def test_development_proxy_is_never_production_evidence(work_tmp, mode, expected):
    project(
        work_tmp,
        {
            "src/http.js": "import axios from 'axios';const api=axios.create({baseURL:'/api',timeout:1000});api.get('/x');",
            "vite.config.ts": "import {defineConfig} from 'vite';export default defineConfig({server:{proxy:{'/api':{target:'http://localhost:8123'}}}});",
        },
    )
    result = run_scan(work_tmp, frontend_mode=mode)
    assert (
        any(e.callee == "svc:records" for e in result.ctx.graph.edges.values())
        is expected
    )


def test_hoisted_function_call_uses_actual_config(work_tmp):
    project(
        work_tmp,
        {
            "src/http.js": "import axios from 'axios';const api=axios.create({timeout:1000});load({timeout:7300});function load(config){return api.get('/x',config);}"
        },
    )
    result = run_scan(work_tmp)
    assert any(
        e.timeout.total_per_attempt.interval.hi == 7300
        for e in result.ctx.graph.edges.values()
    )


def test_vue_script_setup_keeps_request_line_and_types(work_tmp):
    project(
        work_tmp,
        {
            "src/view.vue": "<template><p>演示</p></template>\n<script setup lang=\"ts\">\nimport axios from 'axios'\nconst api=axios.create({timeout:1000})\napi.post('/x',{}, {timeout:7300})\n</script>"
        },
    )
    result = run_scan(work_tmp)
    edge = next(e for e in result.ctx.graph.edges.values() if e.endpoints)
    assert edge.timeout.total_per_attempt.interval.hi == 7300
    assert edge.endpoints[0].evidence.line == 5


def test_explicit_production_target_mapping_is_scoped_to_prefix(work_tmp):
    project(
        work_tmp,
        {
            "src/http.js": "import axios from 'axios';const api=axios.create({timeout:7100});api.get('/a/item');api.get('/b/item');api.get('/c/item');api.get('/apple');"
        },
    )
    put(
        work_tmp,
        "other/src/main/resources/application.yml",
        "spring:\n  application: {name: ledger}\nserver: {port: 8124}\n",
    )
    put(
        work_tmp,
        ".dda.yml",
        "frontend_targets:\n  portal:\n    /a: records\n    /b: ledger\n",
    )
    result = run_scan(work_tmp, frontend_mode="production")
    edges = {ep.path: e for e in result.ctx.graph.edges.values() for ep in e.endpoints}
    assert edges["/a/item"].callee == "svc:records"
    assert edges["/b/item"].callee == "svc:ledger"
    assert edges["/c/item"].binding_status == "UNKNOWN"
    assert edges["/apple"].binding_status == "UNKNOWN"
    assert edges["/a/item"].timeout.total_per_attempt.interval.hi == 7100
    assert any(ev.key == "frontend_targets" for ev in edges["/a/item"].binding_evidence)


def test_gateway_route_table_infers_relative_frontend_target_without_forging_unmatched(work_tmp):
    """仓内唯一 Gateway 的具体 Path 谓词将匹配的前端相对路径标为 INFERRED，未匹配路径保持 UNKNOWN 并给 .dda.yml 引导。"""
    put(
        work_tmp,
        "gateway/src/main/resources/application.yml",
        "server:\n  port: 8080\nspring:\n  application:\n    name: api-gw\n  cloud:\n    gateway:\n      httpclient:\n        connect-timeout: 1000\n        response-timeout: 5s\n      routes:\n        - id: order-route\n          uri: lb://order-svc\n          predicates:\n            - Path=/api/v1/orders/**\n",
    )
    put(
        work_tmp,
        "order-svc/src/main/resources/application.yml",
        "server:\n  port: 8081\nspring:\n  application:\n    name: order-svc\n",
    )
    put(work_tmp, "portal/package.json", '{"name":"portal","dependencies":{"axios":"1"}}')
    put(
        work_tmp,
        "portal/src/http.js",
        "import axios from 'axios';\n"
        "const api = axios.create({ baseURL: '/api/v1', timeout: 2000 });\n"
        "api.get('/orders/list');\n"
        "api.get('/unknown-domain/ping');\n",
    )
    result = run_scan(work_tmp, frontend_mode="production", deterministic=True)
    edges = {ep.path: e for e in result.ctx.graph.edges.values() for ep in e.endpoints if e.kind in ("FE_GW", "FE_SVC")}
    assert edges["/api/v1/orders/list"].callee == "gw:api-gw"
    assert edges["/api/v1/orders/list"].binding_status == "INFERRED"
    assert any(ev.key == "gateway_route_match" for ev in edges["/api/v1/orders/list"].binding_evidence)
    assert edges["/api/v1/unknown-domain/ping"].binding_status == "UNKNOWN"
    assert "frontend_targets:" in result.markdown
    assert "/api:" in result.markdown
    assert result.json_data["coverage"]["inferred_bindings"] >= 1

