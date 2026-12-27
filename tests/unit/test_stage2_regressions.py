"""第二阶段修复回归测试：逐项对应问题与修复报告编号（P0/P1/P2 与第 6 节核实项）。

只用假密钥；YAML 膨胀用例限资源（只验证预算触发，不构造大内存）。
"""
from __future__ import annotations

import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

from dda.cli import main as cli_main
from dda.interval import Interval
from dda.loaders import LoadError, load_yaml
from dda.pipeline import run_scan
from dda.redact import is_secret_key, redact_text, redact_value
from dda.units import UnitError, parse_duration


def _write(base: Path, rel: str, content: str) -> None:
    p = base / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


FAKE = "FAKE-SECRET-VALUE-12345"


# ---------------- P0-1 密钥脱敏 ----------------
def test_p0_1_redact_units():
    assert is_secret_key("spring.datasource.password")
    assert is_secret_key("VITE_API_KEY")
    assert is_secret_key("clientSecret")
    assert not is_secret_key("spring.cloud.openfeign.client.config.default.read-timeout")
    assert not is_secret_key("author")
    assert redact_value("db.password", FAKE) != FAKE
    assert FAKE not in redact_text(f"password={FAKE} timeout=3000")
    assert "timeout=3000" in redact_text(f"password={FAKE} timeout=3000")
    assert FAKE not in redact_text(f"jdbc:mysql://user:{FAKE}@host/db")
    assert FAKE not in redact_text(f"Authorization: Bearer {FAKE}xxxx")


def test_p0_1_env_secret_not_in_report_or_stdout(work_tmp):
    repo = work_tmp / "r"
    _write(repo, "web/package.json", json.dumps({"name": "web", "dependencies": {"axios": "1"}}))
    _write(repo, "web/.env", f"VITE_API_KEY={FAKE}\nVITE_BASE=/api\n")
    _write(repo, "web/src/a.js", "import axios from 'axios'; axios.get('/x', {timeout: 1000});")
    _write(repo, "svc/src/main/resources/application.yml",
           "spring:\n  application: {name: svc}\n"
           f"  datasource: {{url: 'jdbc:mysql://u:{FAKE}@h/db', username: u, password: {FAKE}}}\n")
    res = run_scan(repo, deterministic=True)
    assert FAKE not in json.dumps(res.json_data)
    assert FAKE not in res.markdown
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        cli_main(["scan", str(repo), "--dump-stage", "resolved"])
    assert FAKE not in out.getvalue()
    with redirect_stdout(out), redirect_stderr(err):
        cli_main(["explain", str(repo), "--edge", "svc"])
    assert FAKE not in out.getvalue()


# ---------------- P0-2 YAML 展开预算 ----------------
def test_p0_2_yaml_anchor_expansion_budget():
    # 分支因子 4、7 层：展开 facts 约 4^7=16384 量级再加一层必超预算；
    # 用小输入验证预算触发（不构造大内存）。
    lines = ["a0: &a0 [x, x, x, x]"]
    for i in range(1, 9):
        lines.append(f"a{i}: &a{i} [" + ", ".join([f"*a{i-1}"] * 4) + "]")
    with pytest.raises(LoadError, match="预算"):
        load_yaml("\n".join(lines), "bomb.yml")
    # 正常锚点复用不受影响
    facts, degraded = load_yaml(
        "base: &b\n  connect-timeout: 100\n  read-timeout: 200\n"
        "svc:\n  <<: *b\n  read-timeout: 300\n", "ok.yml")
    assert not degraded
    assert any(f.key == "svc.read-timeout" and f.value == "300" for f in facts)


def test_p0_2_yaml_bomb_scan_degrades_not_crashes(work_tmp):
    repo = work_tmp / "r"
    lines = ["spring: {application: {name: svc}}", "a0: &a0 [x, x, x, x]"]
    for i in range(1, 9):
        lines.append(f"a{i}: &a{i} [" + ", ".join([f"*a{i-1}"] * 4) + "]")
    _write(repo, "svc/src/main/resources/application.yml", "\n".join(lines) + "\n")
    res = run_scan(repo, deterministic=True)
    assert any(u.kind == "PARSE_ERROR" and "预算" in u.message for u in res.ctx.unresolved)
    assert res.json_data["scan_status"] in ("partial", "unsupported")


# ---------------- 核心层校验（P1-1 附带） ----------------
def test_core_interval_and_unit_validation():
    with pytest.raises(ValueError):
        Interval(5.0, 1.0)
    with pytest.raises(ValueError):
        Interval(float("nan"), 1.0)
    with pytest.raises(ValueError):
        Interval(-1.0, 1.0)
    with pytest.raises(UnitError):
        parse_duration("9" * 400 + "s")
    assert Interval(0.0, float("inf")).has_inf


# ---------------- P1-1 超时 0 语义 ----------------
_FEIGN = """package demo;
import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.web.bind.annotation.GetMapping;
@FeignClient(name = "down", url = "http://down:8080")
interface DownClient { @GetMapping("/a") String a(); }
"""


def _svc_repo(work_tmp, name, yml, java=_FEIGN, pom=""):
    repo = work_tmp / name
    _write(repo, "svc/src/main/resources/application.yml", yml)
    _write(repo, "svc/src/main/java/demo/DownClient.java", java)
    if pom:
        _write(repo, "svc/pom.xml", pom)
    return repo


def test_p1_1_zero_timeouts_not_zero_ms(work_tmp):
    repo = _svc_repo(work_tmp, "zero",
                     "spring:\n  application: {name: svc}\n  cloud:\n    openfeign:\n"
                     "      client:\n        config:\n          default: {connect-timeout: 0, read-timeout: 0}\n")
    res = run_scan(repo, deterministic=True)
    edge = next(e for e in res.ctx.graph.edges.values() if e.kind == "FEIGN")
    assert edge.timeout.connect.interval.lo == float("inf")
    assert edge.timeout.read.interval.lo == float("inf")
    # 不再假安全：必须报 UNBOUNDED_WAIT
    assert any(f.rule == "UNBOUNDED_WAIT" for f in res.findings)


def test_p1_1_gateway_and_redis_zero_unbounded_hikari_zero_unknown(work_tmp):
    repo = work_tmp / "gw0"
    _write(repo, "gw/src/main/resources/application.yml",
           "spring:\n  application: {name: gw}\n  cloud:\n    gateway:\n"
           "      httpclient: {connect-timeout: 0, response-timeout: 0s}\n"
           "      routes:\n        - id: r1\n          uri: lb://svc\n          predicates: [Path=/api/**]\n")
    _write(repo, "gw/pom.xml",
           "<project><dependencies><dependency><artifactId>spring-cloud-starter-gateway</artifactId>"
           "</dependency></dependencies></project>")
    _write(repo, "svc/src/main/resources/application.yml",
           "spring:\n  application: {name: svc}\n  data:\n    redis: {timeout: 0s}\n"
           "  datasource:\n    url: jdbc:mysql://h/db\n    hikari: {connection-timeout: 0}\n")
    res = run_scan(repo, deterministic=True)
    gw_edge = next(e for e in res.ctx.graph.edges.values() if e.kind == "GW_SVC")
    assert gw_edge.timeout.connect.interval.lo == float("inf")
    assert gw_edge.timeout.read.interval.lo == float("inf")
    redis = res.ctx.resource_parts[[k for k in res.ctx.resource_parts if "redis" in k][0]]["redis"]
    assert redis.interval.lo == float("inf")
    hikari = res.ctx.resource_parts[[k for k in res.ctx.resource_parts if "db" in k][0]]["hikari"]
    assert hikari.source.value == "UNKNOWN" and hikari.interval.has_inf
    assert any("0 语义未确认" in u.message for u in res.ctx.unresolved)


# ---------------- P1-4 MICROSECONDS ----------------
def test_p1_4_timeunit_exact_match(work_tmp):
    from dda.extractors.feign import _unit_mul
    assert _unit_mul("TimeUnit.MICROSECONDS") == 1e-3
    assert _unit_mul("TimeUnit.NANOSECONDS") == 1e-6
    assert _unit_mul("TimeUnit.SECONDS") == 1000.0
    assert _unit_mul("TimeUnit.MILLISECONDS") == 1.0


# ---------------- P1-11 全局 axios({...}) + P2-4 defaults 继承 ----------------
def test_p1_11_global_axios_call_and_defaults_inheritance(work_tmp):
    repo = work_tmp / "web"
    _write(repo, "web/package.json", json.dumps({"name": "web", "dependencies": {"axios": "1"}}))
    _write(repo, "web/src/main.js",
           "import axios from 'axios';\n"
           "axios.defaults.timeout = 7000;\n"
           "const api = axios.create({baseURL: '/api'});\n"
           "api.get('/a');\n"
           "axios({method: 'POST', url: '/b'});\n"
           "axios('/c', {timeout: 1234});\n")
    res = run_scan(repo, deterministic=True)
    by_path = {ep.path: e for e in res.ctx.graph.edges.values() for ep in e.endpoints}
    assert by_path["/api/a"].timeout.total_per_attempt.interval.lo == 7000  # create 继承全局 defaults
    assert by_path["/b"].endpoints[0].method == "POST"                    # 全局 axios({...}) 不漏
    assert by_path["/b"].timeout.total_per_attempt.interval.lo == 7000
    assert by_path["/c"].timeout.total_per_attempt.interval.lo == 1234


# ---------------- P1-3 src 内业务目录 ----------------
def test_p1_3_frontend_src_business_dirs_not_skipped(work_tmp):
    repo = work_tmp / "web2"
    _write(repo, "web/package.json", json.dumps({"name": "web", "dependencies": {"axios": "1"}}))
    for d in ("build", "out", "target", "dist", "coverage", "views"):
        _write(repo, f"web/src/{d}/x.js",
               f"import axios from 'axios'; axios.get('/in-{d}', {{timeout: 1000}});")
    res = run_scan(repo, deterministic=True)
    paths = {ep.path for e in res.ctx.graph.edges.values() for ep in e.endpoints}
    assert paths == {f"/in-{d}" for d in ("build", "out", "target", "dist", "coverage", "views")}


# ---------------- P1-9 Gateway MVC ----------------
def test_p1_9_gateway_mvc_routes_extracted_with_blindspot(work_tmp):
    repo = work_tmp / "mvc"
    _write(repo, "gw/src/main/resources/application.yml",
           "spring:\n  application: {name: gw}\n  cloud:\n    gateway:\n      server:\n        webmvc:\n"
           "          routes:\n            - id: r1\n              uri: lb://svc\n"
           "              predicates: [Path=/api/**]\n")
    _write(repo, "gw/pom.xml",
           "<project><dependencies><dependency><artifactId>spring-cloud-starter-gateway-server-webmvc</artifactId>"
           "</dependency></dependencies></project>")
    _write(repo, "svc/src/main/resources/application.yml", "spring:\n  application: {name: svc}\n")
    res = run_scan(repo, deterministic=True)
    gw_edges = [e for e in res.ctx.graph.edges.values() if e.kind == "GW_SVC"]
    assert len(gw_edges) == 1 and gw_edges[0].client_name == "r1"
    assert any(u.kind == "BLINDSPOT" and "Gateway MVC" in u.message for u in res.ctx.unresolved)
    assert res.json_data["scan_status"] == "partial"  # 不得静默 complete


# ---------------- P1-8 LoadBalancer 默认重试 ----------------
def test_p1_8_loadbalancer_default_retry_with_spring_retry(work_tmp):
    pom = ("<project><dependencies>"
           "<dependency><artifactId>spring-retry</artifactId></dependency>"
           "<dependency><artifactId>spring-cloud-starter-openfeign</artifactId></dependency>"
           "</dependencies></project>")
    repo = _svc_repo(work_tmp, "lb-default",
                     "spring:\n  application: {name: svc}\n  cloud:\n    openfeign:\n"
                     "      client:\n        config:\n          default: {connect-timeout: 200, read-timeout: 1000}\n",
                     pom=pom)
    res = run_scan(repo, deterministic=True)
    edge = next(e for e in res.ctx.graph.edges.values() if e.kind == "FEIGN")
    lb = [r for r in edge.retries if r.mechanism == "lb-retry"]
    assert lb and lb[0].attempts.lo == 2  # same(0)+1 × next(1)+1
    assert lb[0].confidence == "MEDIUM"
    # 显式关闭则不建模
    repo2 = _svc_repo(work_tmp, "lb-off",
                      "spring:\n  application: {name: svc}\n  cloud:\n    loadbalancer:\n"
                      "      retry: {enabled: false}\n    openfeign:\n"
                      "      client:\n        config:\n          default: {connect-timeout: 200, read-timeout: 1000}\n",
                      pom=pom)
    res2 = run_scan(repo2, deterministic=True)
    edge2 = next(e for e in res2.ctx.graph.edges.values() if e.kind == "FEIGN")
    assert not [r for r in edge2.retries if r.mechanism == "lb-retry"]


# ---------------- P1-2 建链方法类只约束入口 ----------------
def test_p1_2_post_entry_get_downstream_and_reverse(work_tmp):
    # FE POST -> order -> Feign 只有 GET：下游 GET 边必须进 NON_IDEMPOTENT 链预算
    repo = work_tmp / "chain1"
    _write(repo, "web/package.json", json.dumps({"name": "web", "dependencies": {"axios": "1"}}))
    _write(repo, "web/src/a.js",
           "import axios from 'axios'; axios.post('http://localhost:8081/orders', {}, {timeout: 5000});")
    _write(repo, "order/src/main/resources/application.yml",
           "server: {port: 8081}\nspring:\n  application: {name: order}\n  cloud:\n    openfeign:\n"
           "      client:\n        config:\n          default: {connect-timeout: 200, read-timeout: 1000}\n")
    _write(repo, "order/src/main/java/demo/StockClient.java",
           "package demo;\nimport org.springframework.cloud.openfeign.FeignClient;\n"
           "import org.springframework.web.bind.annotation.GetMapping;\n"
           "@FeignClient(name = \"stock\", url = \"http://stock:8082\")\n"
           "interface StockClient { @GetMapping(\"/s\") String s(); }\n")
    res = run_scan(repo, deterministic=True)
    post_chains = [c for c in res.chains if c.method_class == "NON_IDEMPOTENT"]
    assert post_chains and any(len(c.edges) == 2 for c in post_chains)
    # 反向：GET 入口 -> POST 下游写重试必须出现
    repo2 = work_tmp / "chain2"
    _write(repo2, "web/package.json", json.dumps({"name": "web", "dependencies": {"axios": "1"}}))
    _write(repo2, "web/src/a.js",
           "import axios from 'axios'; axios.get('http://localhost:8081/orders', {timeout: 5000});")
    _write(repo2, "order/src/main/resources/application.yml",
           "server: {port: 8081}\nspring:\n  application: {name: order}\n  cloud:\n    openfeign:\n"
           "      client:\n        config:\n          default: {connect-timeout: 200, read-timeout: 1000, retryer: default}\n")
    _write(repo2, "order/src/main/java/demo/PayClient.java",
           "package demo;\nimport org.springframework.cloud.openfeign.FeignClient;\n"
           "import org.springframework.web.bind.annotation.PostMapping;\n"
           "@FeignClient(name = \"pay\", url = \"http://pay:8082\")\n"
           "interface PayClient { @PostMapping(\"/p\") String p(); }\n")
    res2 = run_scan(repo2, deterministic=True)
    get_chains = [c for c in res2.chains if c.method_class == "IDEMPOTENT"]
    assert get_chains and any(len(c.edges) == 2 for c in get_chains)
    assert any(f.rule == "NON_IDEMPOTENT_RETRY" for f in res2.findings)


# ---------------- P1-5 不同 Endpoint 重试不嵌套 ----------------
def test_p1_5_endpoint_scoped_retries_not_multiplied(work_tmp):
    from dda.calculator import active_retries
    from dda.interval import Interval
    from dda.model import Edge, Endpoint, RetryPolicy, SourceKind
    edge = Edge(id="e1", caller="svc:a", callee="svc:b", kind="FEIGN", client_name="C",
                endpoints=[Endpoint("GET", "/a"), Endpoint("GET", "/b")],
                retries=[
                    RetryPolicy("resilience4j", Interval.exact(3), [], False, False, None,
                                "HIGH", SourceKind.EXPLICIT, endpoints=["GET /a"]),
                    RetryPolicy("feign-retryer", Interval.exact(5), [], False, False, None,
                                "HIGH", SourceKind.EXPLICIT, endpoints=["GET /b"]),
                ])
    active = active_retries(edge, "IDEMPOTENT")
    # 不同接口（同为 GET）的重试不在同一请求嵌套相乘，取单接口最坏变体
    assert len(active) == 1
    assert active[0].attempts.hi == 5


# ---------------- P1-7 UNBOUNDED_WAIT 有效上限 ----------------
def test_p1_7_unbounded_wait_respects_timelimiter_cap(work_tmp):
    repo = work_tmp / "tl-cap"
    _write(repo, "svc/src/main/resources/application.yml",
           "spring:\n  application: {name: svc}\n  cloud:\n    openfeign:\n"
           "      client:\n        config:\n          default: {connect-timeout: 200}\n"
           "resilience4j:\n  timelimiter:\n    instances:\n      down: {timeout-duration: 1s}\n")
    _write(repo, "svc/src/main/java/demo/DownClient.java", _FEIGN)
    _write(repo, "svc/src/main/java/demo/S.java",
           "package demo;\nimport org.springframework.stereotype.Service;\n"
           "import io.github.resilience4j.timelimiter.annotation.TimeLimiter;\n"
           "import java.util.concurrent.CompletableFuture;\n"
           "@Service public class S {\n  private final DownClient client;\n"
           "  public S(DownClient c) { this.client = c; }\n"
           "  @TimeLimiter(name = \"down\") public CompletableFuture<String> go() {\n"
           "    return CompletableFuture.supplyAsync(() -> client.a());\n  }\n}\n")
    res = run_scan(repo, deterministic=True)
    assert not any(f.rule == "UNBOUNDED_WAIT" and f.severity == "HIGH" for f in res.findings)


# ---------------- P1-6 熔断器诊断 ----------------
def test_p1_6_circuit_breaker_blindspot(work_tmp):
    repo = _svc_repo(work_tmp, "cb",
                     "spring:\n  application: {name: svc}\nresilience4j:\n  circuitbreaker:\n"
                     "    instances:\n      down: {failure-rate-threshold: 50}\n")
    _write(repo, "svc/src/main/java/demo/S.java",
           "package demo;\nimport org.springframework.stereotype.Service;\n"
           "import io.github.resilience4j.circuitbreaker.annotation.CircuitBreaker;\n"
           "@Service public class S {\n  private final DownClient client;\n"
           "  public S(DownClient c) { this.client = c; }\n"
           "  @CircuitBreaker(name = \"down\", fallbackMethod = \"fb\") public String go() { return client.a(); }\n"
           "  public String fb(Throwable t) { return \"x\"; }\n}\n")
    res = run_scan(repo, deterministic=True)
    assert any(u.kind == "BLINDSPOT" and "CircuitBreaker" in u.message for u in res.ctx.unresolved)
    assert res.json_data["scan_status"] == "partial"


# ---------------- P2-3 CALL_CYCLE gate ----------------
def test_p2_3_call_cycle_gate_eligible(work_tmp):
    repo = work_tmp / "cycle"
    for name, other in (("a", "b"), ("b", "a")):
        _write(repo, f"{name}/src/main/resources/application.yml",
               f"spring:\n  application: {{name: {name}}}\n  cloud:\n    openfeign:\n"
               "      client:\n        config:\n          default: {connect-timeout: 200, read-timeout: 1000}\n")
        _write(repo, f"{name}/src/main/java/demo/{other.upper()}Client.java",
               "package demo;\nimport org.springframework.cloud.openfeign.FeignClient;\n"
               "import org.springframework.web.bind.annotation.GetMapping;\n"
               f"@FeignClient(name = \"{other}\")\n"
               f"interface {other.upper()}Client {{ @GetMapping(\"/x\") String x(); }}\n")
        _write(repo, f"{name}/src/main/java/demo/Svc{name}.java",
               "package demo;\nimport org.springframework.stereotype.Service;\n"
               f"@Service public class Svc{name} {{\n  private final {other.upper()}Client client;\n"
               f"  public Svc{name}({other.upper()}Client c) {{ this.client = c; }}\n"
               "  public String go() { return client.x(); }\n}\n")
        _write(repo, f"{name}/src/main/java/demo/App{name}.java",
               "package demo;\nimport org.springframework.boot.autoconfigure.SpringBootApplication;\n"
               "import org.springframework.cloud.openfeign.EnableFeignClients;\n"
               "@SpringBootApplication @EnableFeignClients\n"
               f"public class App{name} {{}}\n")
    res = run_scan(repo, deterministic=True)
    cycles = [f for f in res.findings if f.rule == "CALL_CYCLE"]
    assert cycles
    assert any(f.certainty == "DEFINITE" and f.gate_eligible for f in cycles)


# ---------------- P1-10 env 优先 + A-07 列表整表替换 + A-08 on-profile 列表 ----------------
def test_p1_10_placeholder_env_wins_over_file(work_tmp):
    repo = _svc_repo(work_tmp, "env-prio",
                     "spring:\n  application: {name: svc}\n  cloud:\n    openfeign:\n"
                     "      client:\n        config:\n          default: {connect-timeout: 111, read-timeout: '${READ_TO:333}'}\n"
                     "read-to: 444\n")
    _write(repo, ".dda.yml", "env:\n  READ_TO: 555\n")
    res = run_scan(repo, deterministic=True)
    edge = next(e for e in res.ctx.graph.edges.values() if e.kind == "FEIGN")
    assert edge.timeout.read.interval.lo == 555


def test_a07_profile_list_replaces_not_merges(work_tmp):
    repo = work_tmp / "list-replace"
    _write(repo, "gw/src/main/resources/application.yml",
           "spring:\n  application: {name: gw}\n  cloud:\n    gateway:\n      routes:\n"
           "        - {id: r1, uri: 'lb://a', predicates: ['Path=/a/**']}\n"
           "        - {id: r2, uri: 'lb://b', predicates: ['Path=/b/**']}\n"
           "---\nspring:\n  config:\n    activate:\n      on-profile: prod\n"
           "  cloud:\n    gateway:\n      routes:\n"
           "        - {id: only-prod, uri: 'lb://c', predicates: ['Path=/c/**']}\n")
    _write(repo, "gw/pom.xml",
           "<project><dependencies><dependency><artifactId>spring-cloud-starter-gateway</artifactId>"
           "</dependency></dependencies></project>")
    res = run_scan(repo, profile="prod", deterministic=True)
    assert [e.client_name for e in res.ctx.graph.edges.values() if e.kind == "GW_SVC"] == ["only-prod"]


def test_a08_on_profile_list_form(work_tmp):
    yml = ("spring:\n  application: {name: svc}\n  cloud:\n    openfeign:\n"
           "      client:\n        config:\n          default: {connect-timeout: 111, read-timeout: 222}\n"
           "---\nspring:\n  config:\n    activate:\n      on-profile: [prod, staging]\n"
           "  cloud:\n    openfeign:\n      client:\n        config:\n"
           "          default: {connect-timeout: 999, read-timeout: 888}\n")
    repo = _svc_repo(work_tmp, "onprofile-list", yml)
    dev = run_scan(repo, profile="dev", deterministic=True)
    edge = next(e for e in dev.ctx.graph.edges.values() if e.kind == "FEIGN")
    assert edge.timeout.read.interval.lo == 222
    prod = run_scan(repo, profile="prod", deterministic=True)
    edge = next(e for e in prod.ctx.graph.edges.values() if e.kind == "FEIGN")
    assert edge.timeout.read.interval.lo == 888


# ---------------- P2-8 profile 来源 ----------------
def test_p2_8_profile_include_group_default_env(work_tmp):
    yml = ("spring:\n  application: {name: svc}\n  profiles:\n"
           "    include: extra\n    group:\n      prod: [db, cache]\n"
           "  cloud:\n    openfeign:\n      client:\n        config:\n"
           "          default: {connect-timeout: 111, read-timeout: 222}\n")
    repo = _svc_repo(work_tmp, "profiles", yml)
    _write(repo, "svc/src/main/resources/application-extra.yml",
           "spring:\n  cloud:\n    openfeign:\n      client:\n        config:\n"
           "          default: {read-timeout: 777}\n")
    res = run_scan(repo, deterministic=True)
    assert "extra" in res.ctx.services["svc"].profiles
    edge = next(e for e in res.ctx.graph.edges.values() if e.kind == "FEIGN")
    assert edge.timeout.read.interval.lo == 777
    # group 展开
    _write(repo, "svc/src/main/resources/application-db.yml",
           "spring:\n  cloud:\n    openfeign:\n      client:\n        config:\n"
           "          default: {read-timeout: 666}\n")
    res2 = run_scan(repo, profile="prod", deterministic=True)
    assert {"prod", "db", "cache", "extra"} <= set(res2.ctx.services["svc"].profiles)


def test_p2_8_local_config_import_diagnosed(work_tmp):
    repo = _svc_repo(work_tmp, "local-import",
                     "spring:\n  application: {name: svc}\n  config:\n    import: 'file:./extra.yml'\n")
    res = run_scan(repo, deterministic=True)
    assert any(u.kind == "BLINDSPOT" and "spring.config.import" in u.message
               for u in res.ctx.unresolved)


# ---------------- P2-1 diff 签名稳定 ----------------
def test_p2_1_diff_signature_ignores_sibling_index():
    from dda.diff import _stable_scope
    a = _stable_scope("web/src/main.js:call_expression:3.0>web/src/main.js:call_expression:2.0.2.0.0:GET:/orders")
    b = _stable_scope("web/src/main.js:call_expression:9.4>web/src/main.js:call_expression:5.1.2.0.0:GET:/orders")
    assert a == b


# ---------------- P2-2 求解器 ----------------
def test_p2_2_solver_cap_never_exceeds_budget_and_min_slo_verified(work_tmp):
    from dda.solver import _round50
    assert _round50(8) == 8
    assert _round50(0.5) == 0
    assert _round50(149) == 100
    repo = _svc_repo(work_tmp, "solver",
                     "spring:\n  application: {name: svc}\n  cloud:\n    openfeign:\n"
                     "      client:\n        config:\n          default: {connect-timeout: 100, read-timeout: 200}\n")
    res = run_scan(repo, slo_ms=10, deterministic=True)
    for sr in res.solver_results or []:
        for ad in sr.edges:
            assert ad.suggested_cap_ms <= 10 or not ad.feasible
        if sr.min_feasible_slo_ms is not None:
            check = run_scan(repo, slo_ms=sr.min_feasible_slo_ms, deterministic=True)
            assert any(s.feasible for s in check.solver_results or [])


# ---------------- P2-5 GBK / defaultConfiguration / 父接口 ----------------
def test_p2_5_gbk_java_default_configuration_parent_interface(work_tmp):
    repo = work_tmp / "gbk"
    _write(repo, "svc/src/main/resources/application.yml", "spring:\n  application: {name: svc}\n")
    _write(repo, "svc/src/main/java/demo/BaseApi.java",
           "package demo;\nimport org.springframework.web.bind.annotation.GetMapping;\n"
           "public interface BaseApi { @GetMapping(\"/from-parent\") String p(); }\n")
    java = ("package demo;\n// 中文注释 GBK 编码\n"
            "import org.springframework.cloud.openfeign.FeignClient;\n"
            "import org.springframework.web.bind.annotation.PostMapping;\n"
            "@FeignClient(name = \"down\", url = \"http://down:8080\")\n"
            "public interface DownClient extends BaseApi { @PostMapping(\"/b\") String b(); }\n")
    p = repo / "svc/src/main/java/demo/DownClient.java"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(java.encode("gbk"))
    _write(repo, "svc/src/main/java/demo/App.java",
           "package demo;\nimport org.springframework.boot.autoconfigure.SpringBootApplication;\n"
           "import org.springframework.cloud.openfeign.EnableFeignClients;\n"
           "@SpringBootApplication @EnableFeignClients(defaultConfiguration = Cfg.class)\n"
           "public class App {}\n")
    _write(repo, "svc/src/main/java/demo/Cfg.java", "package demo;\npublic class Cfg {}\n")
    _write(repo, "svc/src/main/java/demo/S.java",
           "package demo;\nimport org.springframework.stereotype.Service;\n"
           "@Service public class S {\n  private final DownClient client;\n"
           "  public S(DownClient c) { this.client = c; }\n"
           "  public String go() { return client.b(); }\n}\n")
    res = run_scan(repo, deterministic=True)
    edge = next(e for e in res.ctx.graph.edges.values() if e.kind == "FEIGN")
    labels = {ep.label for ep in edge.endpoints}
    assert "GET /from-parent" in labels and "POST /b" in labels
    assert edge.binding_status == "RESOLVED"


# ---------------- P2-6 输出目录符号链接 ----------------
def test_p2_6_write_outputs_refuses_symlink(work_tmp):
    from dda.cli import _default_out_dir, _write_outputs
    victim = work_tmp / "victim.txt"
    victim.write_text("ORIGINAL", encoding="utf-8")
    out = work_tmp / "out"
    out.mkdir()
    (out / "report.md").symlink_to(victim)
    with pytest.raises(ValueError, match="符号链接"):
        _write_outputs(out, {"md"}, "PWNED", {})
    assert victim.read_text(encoding="utf-8") == "ORIGINAL"
    linkdir = work_tmp / "linkdir"
    linkdir.symlink_to(work_tmp, target_is_directory=True)
    with pytest.raises(ValueError, match="符号链接"):
        _write_outputs(linkdir, {"md"}, "X", {})
    # 默认目录不可预测（两次不同）
    assert _default_out_dir(work_tmp, "scan") != _default_out_dir(work_tmp, "scan")


# ---------------- B-02 --slo 门禁 ----------------
def test_b02_slo_infeasible_blocks_exit_code(work_tmp):
    # 健康夹具扫描完整、求解证明不可行时不得 exit 0 静默放行
    repo = Path(__file__).resolve().parents[1] / "fixtures" / "fx-healthy"
    res = run_scan(repo, slo_ms=10, deterministic=True)
    assert any(s.status == "INFEASIBLE" for s in res.solver_results or [])
    assert res.exit_code == 2


# ---------------- B-04/C-05/D 抑制校验、Markdown 注入、异常输入 ----------------
def test_b04_suppress_unknown_rule_and_gate_override_visible(work_tmp):
    repo = _svc_repo(work_tmp, "suppress-bad",
                     "spring:\n  application: {name: svc}\n")
    _write(repo, ".dda.yml", "suppress:\n  - rule: NO_SUCH_RULE\n    reason: x\n")
    res = run_scan(repo, deterministic=True)
    assert any(f.rule == "INVALID_SUPPRESS" and "未知规则" in f.message for f in res.findings)
    assert any(f.rule == "CONFIG_WARN" and "门禁" in f.message for f in res.findings)


def test_c05_markdown_injection_escaped(work_tmp):
    repo = work_tmp / "md-inject"
    _write(repo, "gw/src/main/resources/application.yml",
           "spring:\n  application: {name: 'gw|evil'}\n  cloud:\n    gateway:\n"
           "      httpclient: {connect-timeout: 500, response-timeout: -1}\n"
           "      routes:\n        - {id: r1, uri: 'lb://svc', predicates: ['Path=/api/**']}\n")
    _write(repo, "gw/pom.xml",
           "<project><dependencies><dependency><artifactId>spring-cloud-starter-gateway</artifactId>"
           "</dependency></dependencies></project>")
    _write(repo, ".dda.yml",
           "suppress:\n  - rule: UNBOUNDED_WAIT\n"
           "    reason: \"x\\n\\n# INJECTED\\n\\n[click](https://example.invalid)\"\n")
    res = run_scan(repo, deterministic=True)
    assert "\n# INJECTED" not in res.markdown
    assert "gw|evil" not in res.markdown
    assert "gw\\|evil" in res.markdown


def test_d_abnormal_inputs_do_not_crash(work_tmp):
    repo = work_tmp / "abnormal"
    _write(repo, "web/package.json", json.dumps({"name": 123, "dependencies": {"axios": 1}}))
    _write(repo, "web/src/a.js", "import axios from 'axios'; axios.get('/x', {timeout: 1000});")
    res = run_scan(repo, deterministic=True)
    assert res.ctx.graph.edges
    repo2 = _svc_repo(work_tmp, "suppress-type", "spring:\n  application: {name: svc}\n")
    _write(repo2, ".dda.yml", "suppress:\n  - rule: UNBOUNDED_WAIT\n    reason: 123\n")
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli_main(["scan", str(repo2), "--out", str(work_tmp / "o2")])
    assert code == 3
    assert "Traceback" not in err.getvalue()


# ---------------- F-02 Vite alias / F-04 模式分支 ----------------
def test_f02_vite_alias_resolved(work_tmp):
    repo = work_tmp / "vite-alias"
    _write(repo, "web/package.json", json.dumps({"name": "web", "dependencies": {"axios": "1", "vue": "3"}}))
    _write(repo, "web/vite.config.js",
           "import path from 'path';\n"
           "export default { resolve: { alias: { '@': path.resolve(__dirname, 'src') } } };\n")
    _write(repo, "web/src/api.js",
           "import axios from 'axios'; export const api = axios.create({timeout: 3000});")
    _write(repo, "web/src/main.js", "import {api} from '@/api'; api.get('/orders');")
    res = run_scan(repo, deterministic=True)
    edges = [e for e in res.ctx.graph.edges.values()
             if any(ep.path == "/orders" for ep in e.endpoints)]
    assert edges and edges[0].timeout.total_per_attempt.interval.lo == 3000


def test_f04_prod_dev_branch_by_mode(work_tmp):
    repo = work_tmp / "mode-branch"
    _write(repo, "web/package.json", json.dumps({"name": "web", "dependencies": {"axios": "1"}}))
    _write(repo, "web/src/main.js",
           "import axios from 'axios';\n"
           "if (import.meta.env.PROD) { axios.get('/prod-only', {timeout: 1111}); }"
           " else { axios.get('/dev-only', {timeout: 2222}); }\n"
           "const t = process.env.NODE_ENV === 'production' ? 3333 : 4444;\n"
           "axios.get('/x', {timeout: t});\n")
    res = run_scan(repo, deterministic=True)
    paths = {ep.path: e.timeout.total_per_attempt.interval.lo
             for e in res.ctx.graph.edges.values() for ep in e.endpoints}
    assert paths.get("/prod-only") == 1111
    assert "/dev-only" not in paths
    assert paths.get("/x") == 3333


# ---------------- 逐行通读新发现 N-01/N-02/N-03 ----------------
def test_n01_oversized_pom_and_package_json_capped(work_tmp):
    from dda.discover import walk
    repo = work_tmp / "huge-manifests"
    _write(repo, "svc/src/main/resources/application.yml", "spring:\n  application: {name: svc}\n")
    _write(repo, "svc/pom.xml", "<project><!--" + "x" * 4096 + "--></project>")
    _write(repo, "web/package.json", json.dumps({"name": "web", "dependencies": {"axios": "1"},
                                                 "pad": "x" * 4096}))
    skipped: list[str] = []
    modules, fronts = walk(repo, [], max_file_bytes=1024, skipped_large_files=skipped)
    assert any(p.endswith("pom.xml") for p in skipped)
    assert any(p.endswith("package.json") for p in skipped)
    assert all(m.pom_text == "" for m in modules)
    assert fronts == []


def test_n02_split_top_escaped_quote():
    from dda.javasrc import parse_args, split_top
    assert split_top('name = "a\\",b", url = "http://x"') == ['name = "a\\",b"', ' url = "http://x"']
    args = parse_args('name = "a\\",b", url = "http://x"')
    assert args["name"] == '"a\\",b"'
    assert args["url"] == '"http://x"'


def test_n03_unknown_threshold_key_warned(work_tmp):
    from dda.config import load_config
    cfg_file = work_tmp / ".dda.yml"
    cfg_file.write_text("thresholds:\n  amplifcation: 100\n", encoding="utf-8")
    cfg, warns = load_config(cfg_file)
    assert cfg["thresholds"]["amplification"] == 4.0
    assert any("未知 thresholds 字段" in w for w in warns)
