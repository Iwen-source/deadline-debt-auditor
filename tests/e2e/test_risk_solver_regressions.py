"""写请求幂等证据与预算建议的行为回归。"""
import re
import pytest

from dda.pipeline import run_scan


def _write(base, rel, text):
    p = base / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _services(base, header="", retry=True):
    _write(base, "order/src/main/resources/application.yml", """spring:
  application: {name: order}
  cloud:
    openfeign:
      client:
        config:
          default: {connect-timeout: 100, read-timeout: 500}
""")
    retry_body = "@Bean public Retryer retryer() { return new Retryer.Default(100, 500, 3); }" if retry else ""
    _write(base, "order/src/main/java/demo/P.java", '''package demo;
import feign.Retryer;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.cloud.openfeign.EnableFeignClients;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestHeader;
@Configuration
class FeignCfg { RETRY }
@FeignClient(name="prod", configuration=FeignCfg.class)
interface ProdClient {
    @GetMapping("/query") String query(@RequestHeader("Idempotency-Key") String key);
    @PostMapping("/deduct") void deduct(HEADER);
}
@EnableFeignClients(clients=ProdClient.class)
class Consumer {
    private final ProdClient remote;
    Consumer(ProdClient injected) { this.remote = injected; }
    String read() { return remote.query("test-key"); }
    void write() { remote.deduct(ARGUMENT); }
}
'''.replace("RETRY", retry_body).replace("HEADER", header).replace("ARGUMENT", '"test-key"' if header else ''))
    _write(base, "prod/src/main/resources/application.yml", "spring:\n  application: {name: prod}\n")


@pytest.mark.parametrize("header", ["", '@RequestHeader("X-Request-Id") String requestId', '@RequestHeader("Idempotency-Key") String key'])
def test_client_headers_do_not_prove_server_deduplication(work_tmp, header):
    _services(work_tmp, header)
    r = run_scan(work_tmp, deterministic=True)
    assert any(f.rule == "NON_IDEMPOTENT_RETRY" for f in r.findings)
    edge = next(e for e in r.ctx.graph.edges.values() if e.kind == "FEIGN")
    get_ep = next(ep for ep in edge.endpoints if ep.method == "GET")
    post_ep = next(ep for ep in edge.endpoints if ep.method == "POST")
    assert get_ep.idempotency_evidence
    serialized = {e["id"]: e for e in r.json_data["evidence"]}
    for endpoint in edge.endpoints:
        for evidence in endpoint.idempotency_evidence:
            assert serialized[evidence.id]["raw"] == evidence.raw
    if not header:
        assert not post_ep.idempotency_evidence


def test_solver_keeps_disabled_retry_and_marks_runtime_unverified(work_tmp):
    _services(work_tmp, retry=False)
    r = run_scan(work_tmp, slo_ms=3000, deterministic=True)
    assert r.solver_results
    for solution in r.solver_results:
        assert solution.runtime_verified is False
        assert all(e.suggested_attempts == 1 for e in solution.edges)


@pytest.mark.parametrize("slo", [0, -1])
def test_solver_rejects_non_positive_slo(work_tmp, slo):
    _services(work_tmp, retry=False)
    with pytest.raises(ValueError, match="(?i)slo"):
        run_scan(work_tmp, slo_ms=slo, deterministic=True)


def test_solver_does_not_claim_current_resources_fit(work_tmp):
    _services(work_tmp, retry=False)
    _write(work_tmp, "prod/src/main/resources/application.yml", """spring:
  application: {name: prod}
  data:
    redis: {timeout: 20s}
""")
    r = run_scan(work_tmp, slo_ms=1000, deterministic=True)
    assert all(not s.feasible for s in r.solver_results)
    assert all(s.replay_user_worst_ms is not None for s in r.solver_results)


def test_small_budget_hints_never_exceed_cap(work_tmp):
    _services(work_tmp, retry=False)
    r = run_scan(work_tmp, slo_ms=60, deterministic=True)
    for s in r.solver_results:
        for advice in s.edges:
            parts = re.search(r"connectTimeout=(\d+), readTimeout=(\d+)", advice.yaml_hint)
            if parts:
                assert sum(map(int, parts.groups())) <= advice.suggested_cap_ms


def test_dynamic_retryer_never_claims_five_attempt_upper_bound(work_tmp):
    _services(work_tmp)
    source = work_tmp / "order/src/main/java/demo/P.java"
    source.write_text(source.read_text(encoding="utf-8").replace(
        "new Retryer.Default(100, 500, 3)", "new Retryer.Default(100, 500, configuredAttempts)"), encoding="utf-8")
    r = run_scan(work_tmp, slo_ms=1000, deterministic=True)
    edge = next(e for e in r.ctx.graph.edges.values() if e.kind == "FEIGN")
    assert edge.retries[0].attempts.has_inf
    assert edge.retries[0].attempts.lo == 1
    assert all(s.status == "INSUFFICIENT_EVIDENCE" for s in r.solver_results)
    assert all(not s.edges and s.replay_user_worst_ms is None for s in r.solver_results)


def test_shared_frontend_budget_advice_and_replay_agree(work_tmp):
    _write(work_tmp, "package.json", '{"name":"web","dependencies":{"axios":"1","axios-retry":"4"}}')
    _write(work_tmp, "src/api.ts", """import axios from 'axios';
import axiosRetry from 'axios-retry';
const api = axios.create({baseURL: 'http://127.0.0.1:9000', timeout: 1000});
axiosRetry(api, {retries: 2, retryDelay: () => 0});
api.get('/query');
""")
    _write(work_tmp, "backend/src/main/resources/application.yml",
           "server: {port: 9000}\nspring:\n  application: {name: backend}\n")
    r = run_scan(work_tmp, slo_ms=500, deterministic=True)
    assert r.solver_results
    for solution in r.solver_results:
        assert all(a.suggested_attempts == 1 for a in solution.edges)
        assert solution.runtime_verified is False
        assert solution.replay_user_worst_ms["hi"] <= 500


def test_solver_rechecks_other_caps_against_latency_lower_bound(work_tmp):
    _services(work_tmp, retry=False)
    config = work_tmp / "order/src/main/resources/application.yml"
    config.write_text(config.read_text(encoding="utf-8").replace(
        "    openfeign:\n", "    openfeign:\n      circuitbreaker: {enabled: true}\n") + """resilience4j:
  timelimiter:
    configs:
      default: {timeout-duration: 100ms}
""", encoding="utf-8")
    _write(work_tmp, ".dda.yml", 'p99_ms:\n  "order->prod": 200\n')
    r = run_scan(work_tmp, slo_ms=3000, deterministic=True)
    assert all(not s.feasible for s in r.solver_results)
