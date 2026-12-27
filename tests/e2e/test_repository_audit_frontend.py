"""仓库审计回归：axios 可调用入口和全局默认配置。"""

import pytest

from dda.pipeline import run_scan


def scan_frontend(root, source):
    files = {
        "web/package.json": '{"name":"portal","dependencies":{"axios":"1"}}',
        "api/src/main/resources/application.yml":
            "spring.application.name: records\nserver.port: 8123\n",
        "web/src/http.js": "import axios from 'axios';\n" + source,
    }
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return list(run_scan(root).ctx.graph.edges.values())


@pytest.mark.parametrize("client", ["axios", "api"])
@pytest.mark.parametrize("arguments", [
    "{url:'http://localhost:8123/probe',method:'post',timeout:2345}",
    "'http://localhost:8123/probe',{method:'post',timeout:2345}",
])
def test_callable_axios_preserves_url_method_and_request_timeout(work_tmp, client, arguments):
    setup = "const api=axios.create({timeout:1234});" if client == "api" else ""
    edges = scan_frontend(work_tmp, f"""
{setup}
{client}({arguments});
""")
    assert len(edges) == 1
    edge = edges[0]
    assert edge.callee == "svc:records"
    assert (edge.endpoints[0].method, edge.endpoints[0].path) == ("POST", "/probe")
    assert edge.timeout.total_per_attempt.interval.lo == 2345
    assert edge.timeout.total_per_attempt.interval.hi == 2345


def test_created_instances_snapshot_global_defaults_without_a_phantom_request(work_tmp):
    edges = scan_frontend(work_tmp, """
axios.defaults.timeout=1234;
axios.defaults.baseURL='http://localhost:8123';
const inherited=axios.create();
const overridden=axios.create({timeout:3456});
axios.defaults.timeout=5678;
inherited('/inherited');
overridden.get('/created-override');
inherited('/request-override',{timeout:7890});
axios.get('/global');
""")
    assert len(edges) == 4
    assert all(edge.callee == "svc:records" for edge in edges)
    assert {edge.endpoints[0].path: edge.timeout.total_per_attempt.interval.hi
            for edge in edges} == {
        "/inherited": 1234,
        "/created-override": 3456,
        "/request-override": 7890,
        "/global": 5678,
    }


def test_configuring_global_defaults_does_not_create_a_request(work_tmp):
    edges = scan_frontend(work_tmp, "axios.defaults.timeout=1234;")
    assert not edges
