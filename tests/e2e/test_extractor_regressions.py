"""提取作用域与重试生命周期的行为回归。"""
import pytest
from dda.pipeline import run_scan


def write(root, path, text):
    p = root / path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def frontend(root, files):
    write(root, "package.json", '{"name":"web","dependencies":{"axios":"1","vue":"3","axios-retry":"4"}}')
    for path, text in files.items():
        write(root, path, text)


def backend(root, body="", extra=""):
    write(root, "order/src/main/resources/application.yml", "spring:\n  application: {name: order}\n  cloud:\n    openfeign:\n      client:\n        config:\n          default: {connect-timeout: 100, read-timeout: 900}\n" + extra)
    write(root, "prod/src/main/resources/application.yml", "spring:\n  application: {name: prod}\n")
    write(root, "order/src/main/java/demo/P.java", '''package demo;
import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PostMapping;
@FeignClient(name="prod")
interface ProdClient {
 @GetMapping("/p") String p();
 @PostMapping("/write") void write();
}
''')
    if body:
        write(root, "order/src/main/java/demo/S.java", '''package demo;
import org.springframework.stereotype.Service;
import io.github.resilience4j.retry.annotation.Retry;
@Service
class S {
 private final ProdClient c;
 S(ProdClient c) { this.c=c; }
''' + body + "\n}")


def test_same_named_frontend_instances_are_independent(work_tmp):
    frontend(work_tmp, {"src/a.ts": "const api=axios.create({timeout:1000}); axiosRetry(api,{retries:2});", "src/b.ts": "const api=axios.create({timeout:9000});"})
    r = run_scan(work_tmp)
    edges = list(r.ctx.graph.edges.values())
    assert len(edges) == 2
    assert sorted(e.timeout.total_per_attempt.interval.hi for e in edges) == [1000, 9000]
    assert sum(bool(e.retries) for e in edges) == 1


@pytest.mark.parametrize("option,upper", [("", 1000), (",shouldResetTimeout:false",1000), (",shouldResetTimeout:true",3000)])
def test_axios_retry_deadline(work_tmp, option, upper):
    frontend(work_tmp, {"src/a.ts": "const api=axios.create({timeout:1000}); axiosRetry(api,{retries:2,retryDelay:()=>0"+option+"});"})
    r=run_scan(work_tmp)
    m=next(r.metrics_map[c.id] for c in r.chains if c.method_class == "IDEMPOTENT")
    assert m.user_worst.hi == upper


def test_cross_file_retry_not_assigned_by_symbol_name(work_tmp):
    frontend(work_tmp, {"src/a.ts":"const api=axios.create({timeout:1000});", "src/b.ts":"import api from './a'; axiosRetry(api,{retries:2});"})
    r=run_scan(work_tmp)
    assert not next(iter(r.ctx.graph.edges.values())).retries
    assert any("api" in u.message for u in r.ctx.unresolved)


def test_dynamic_reset_timeout_is_unresolved(work_tmp):
    frontend(work_tmp,{"src/a.ts":"const api=axios.create({timeout:1000}); axiosRetry(api,{retries:2,shouldResetTimeout:flag});"})
    r=run_scan(work_tmp)
    assert any("shouldResetTimeout" in u.message for u in r.ctx.unresolved)


def test_dynamic_retry_options_have_no_invented_attempt_bound(work_tmp):
    frontend(work_tmp, {"src/a.ts": "const api=axios.create({timeout:1000}); axiosRetry(api,options);"})
    r = run_scan(work_tmp)
    edge = next(iter(r.ctx.graph.edges.values()))
    assert edge.retries[0].attempts.hi == float("inf")
    assert edge.retries[0].applies_to_methods is None
    assert any(u.kind == "DYNAMIC_CODE" for u in r.ctx.unresolved)


def test_dynamic_delay_is_not_zero(work_tmp):
    frontend(work_tmp, {"src/a.ts": "const api=axios.create({timeout:1000}); axiosRetry(api,{retries:2,shouldResetTimeout:true,retryDelay:computeDelay});"})
    r = run_scan(work_tmp)
    metric = next(r.metrics_map[c.id] for c in r.chains if c.method_class == "IDEMPOTENT")
    assert metric.user_worst.hi == float("inf")
    assert any("retryDelay" in u.message for u in r.ctx.unresolved)


def test_explicit_exponential_delay_base_preserves_nested_commas(work_tmp):
    frontend(work_tmp, {"src/a.ts": "const api=axios.create({timeout:1000}); axiosRetry(api,{retries:2,shouldResetTimeout:true,retryDelay:(count,error)=>axiosRetry.exponentialDelay(count,error,1000)});"})
    r = run_scan(work_tmp)
    metric = next(r.metrics_map[c.id] for c in r.chains if c.method_class == "IDEMPOTENT")
    assert metric.edges[0].backoff_total.lo == 6000
    assert metric.edges[0].backoff_total.hi == float("inf")
    assert metric.user_worst.hi == float("inf")
    assert any("Retry-After" in u.message for u in r.ctx.unresolved)


@pytest.mark.parametrize("delay", ["", ",retryDelay:axiosRetry.noDelay"])
def test_retry_after_does_not_have_a_finite_static_upper_bound(work_tmp, delay):
    frontend(work_tmp, {"src/a.ts": "const api=axios.create({timeout:1000}); axiosRetry(api,{retries:2,shouldResetTimeout:true" + delay + "});"})
    r = run_scan(work_tmp)
    metric = next(r.metrics_map[c.id] for c in r.chains if c.method_class == "IDEMPOTENT")
    assert metric.user_worst.hi == float("inf")
    assert any("Retry-After" in u.message for u in r.ctx.unresolved)


def test_default_axios_interceptor_not_inherited_by_created_instance(work_tmp):
    frontend(work_tmp, {"src/a.ts": "const api=axios.create({timeout:1000}); axiosRetry(axios,{retries:2});"})
    r = run_scan(work_tmp)
    edge = next(e for e in r.ctx.graph.edges.values() if e.client_name == "api")
    assert not edge.retries


def test_default_axios_retry_reports_post_network_failure_risk(work_tmp):
    frontend(work_tmp, {"src/a.ts": "const api=axios.create({timeout:1000}); axiosRetry(api,{retries:2}); api.post('/charge',{});"})
    r = run_scan(work_tmp)
    metric = next(r.metrics_map[c.id] for c in r.chains if c.method_class == "NON_IDEMPOTENT")
    assert metric.amplification.hi == 3
    assert any(f.rule == "NON_IDEMPOTENT_RETRY" for f in r.findings)
    edge = next(iter(r.ctx.graph.edges.values()))
    assert any("HTTP 5xx" in ev.note and "POST" in ev.note for rp in edge.retries for ev in rp.evidence)


def test_custom_axios_retry_condition_is_unresolved(work_tmp):
    frontend(work_tmp, {"src/a.ts": "const api=axios.create({timeout:1000}); axiosRetry(api,{retries:2,retryCondition:customCondition,shouldResetTimeout:true});"})
    r = run_scan(work_tmp)
    edge = next(iter(r.ctx.graph.edges.values()))
    assert edge.retries[0].attempts.lo == 1
    assert any("retryCondition" in u.message for u in r.ctx.unresolved)


def test_retry_config_alone_not_applied(work_tmp):
    backend(work_tmp, extra="resilience4j:\n  retry:\n    instances:\n      prod: {max-attempts: 3, wait-duration: 100ms}\n")
    r=run_scan(work_tmp)
    assert all(m.amplification.hi == 1 for m in r.metrics_map.values())


def test_same_package_client_is_distinguished_from_other_package(work_tmp):
    backend(work_tmp, body='@Retry(name="r") public String first() { return c.p(); }')
    write(work_tmp, "order/src/main/java/other/P.java", '''package other;
import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.web.bind.annotation.GetMapping;
@FeignClient(name="prod")
interface ProdClient { @GetMapping("/other") String p(); }
''')
    r = run_scan(work_tmp)
    retried = [e for e in r.ctx.graph.edges.values() if e.kind == "FEIGN" and e.retries]
    assert len(retried) == 1
    assert retried[0].request_scope == "demo.ProdClient"
    other = next(e for e in r.ctx.graph.edges.values() if e.request_scope == "other.ProdClient")
    assert not other.retries
    assert [ep.path for ep in other.endpoints] == ["/other"]


def test_independent_retry_methods_do_not_multiply_or_affect_post(work_tmp):
    backend(work_tmp, body='''
 @Retry(name="r") public String first() { return c.p(); }
 @Retry(name="r") public String second() { return c.p(); }
''',extra="resilience4j:\n  retry:\n    instances:\n      r: {max-attempts: 3, wait-duration: 100ms}\n")
    r=run_scan(work_tmp)
    assert max(m.amplification.hi for m in r.metrics_map.values()) == 3
    assert not any(f.rule in ("MULTI_LAYER_RETRY", "NON_IDEMPOTENT_RETRY") for f in r.findings)
    assert all(r.metrics_map[c.id].amplification.hi == 1 for c in r.chains if c.method_class == "NON_IDEMPOTENT")


def test_method_scope_identity_is_stable_after_unrelated_line_insertions(work_tmp):
    backend(work_tmp, body='@Retry(name="r") public String first() { return c.p(); }')
    before = run_scan(work_tmp)
    source = work_tmp / "order/src/main/java/demo/S.java"
    source.write_text("\n\n" + source.read_text(encoding="utf-8"), encoding="utf-8")
    after = run_scan(work_tmp)
    assert sorted(before.ctx.graph.edges) == sorted(after.ctx.graph.edges)
    assert sorted(c.id for c in before.chains) == sorted(c.id for c in after.chains)
