"""端到端黄金测试：覆盖设计方案第 15.3 节全部 13 类场景 + CLI/explain/all-profiles/diff 回归。"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from dda.cli import main as cli_main
from dda.pipeline import run_scan

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def _write(base: Path, rel: str, content: str) -> None:
    p = base / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


# 1. fx-basic（第 3.5 / 15.3 节黄金基准）
def test_e2e_fx_basic(work_tmp):
    out_dir = work_tmp / "out"
    code = cli_main(["scan", str(FIXTURES / "fx-basic"), "--deterministic", "--slo", "3000", "--out", str(out_dir)])
    assert code == 2
    data = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    assert data["versions"]["spring_boot"] == "3.2.5"
    assert data["versions"]["spring_cloud"] == "2023.0.1"

    by_mc = {c["method_class"]: c["id"] for c in data["chains"]}
    metrics = {m["chain_id"]: m for m in data["metrics"]}

    m_idem = metrics[by_mc["IDEMPOTENT"]]
    assert m_idem["user_worst"] == {"lo": 6000, "hi": 10000}
    assert m_idem["user_worst_wall"] == {"lo": 8000, "hi": 10000}
    assert m_idem["amplification"] == {"lo": 3, "hi": 6}
    gw_edge = next(e for e in m_idem["edges"] if "gw:gateway->svc:order-service" in e["edge_id"])
    prod_edge = next(e for e in m_idem["edges"] if "svc:order-service->svc:product-service" in e["edge_id"])
    assert gw_edge["zombie"] == {"lo": 2500, "hi": 2500}
    # 未配置 SQL 超时由驱动决定，不能把未核实默认值当成确定的无限耗时。
    assert prod_edge["zombie"]["hi"] == "inf"

    m_non = metrics[by_mc["NON_IDEMPOTENT"]]
    # axios-retry 默认网络错误可覆盖 POST；Retry-After 未知，整体仍受前端共享预算约束。
    assert m_non["user_worst"] == {"lo": 6000, "hi": 10000}
    assert m_non["user_worst_wall"] == {"lo": 8000, "hi": 10000}
    assert m_non["amplification"] == {"lo": 3, "hi": 6}

    f_rules = {f["rule"] for f in data["findings"]}
    for expected_rule in (
        "BUDGET_OVERFLOW",
        "NON_IDEMPOTENT_RETRY",
        "MULTI_LAYER_RETRY",
        "RETRY_AMPLIFICATION",
        "NO_BACKOFF_JITTER",
    ):
        assert expected_rule in f_rules
    db_node = next(n for n in data["nodes"] if n["id"] == "res:product-service/db")
    assert db_node["work"]["source"] == "UNKNOWN"

    redis_node = next(n for n in data["nodes"] if n["id"] == "res:product-service/redis")
    assert redis_node["work"]["source"] == "PLACEHOLDER_DEFAULT"
    assert data["solver"] is not None

    # explain 子命令
    assert cli_main(["explain", str(FIXTURES / "fx-basic"), "--chain", by_mc["IDEMPOTENT"]]) == 0
    assert cli_main(["explain", str(FIXTURES / "fx-basic"), "--edge", "ProductClient"]) == 0


# 2. fx-healthy（全绿反例基准）
def test_e2e_fx_healthy(work_tmp):
    out_dir = work_tmp / "out"
    code = cli_main(["scan", str(FIXTURES / "fx-healthy"), "--deterministic", "--out", str(out_dir)])
    assert code == 0
    data = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    assert not [f for f in data["findings"] if f["severity"] in ("HIGH", "MED")]


# 3. fx-three-layer-retry（网关 3 × R4j 3 × Feign Retryer.Default 3 = 27x）
def test_e2e_three_layer_retry(work_tmp):
    _write(work_tmp, "gw/src/main/resources/application.yml", """
spring:
  application: {name: gw}
  cloud:
    gateway:
      httpclient: {connect-timeout: 500, response-timeout: 30s}
      routes:
        - id: r1
          uri: lb://order
          predicates: [Path=/api/**]
          filters: [Retry=2]
""")
    _write(work_tmp, "order/src/main/resources/application.yml", """
spring:
  application: {name: order}
  cloud:
    openfeign:
      client:
        config:
          default: {connect-timeout: 200, read-timeout: 500}
resilience4j:
  retry:
    instances:
      prod: {max-attempts: 3, wait-duration: 100ms}
""")
    _write(work_tmp, "order/src/main/java/demo/Clients.java", """
package demo;
import feign.Retryer;
import io.github.resilience4j.retry.annotation.Retry;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.cloud.openfeign.EnableFeignClients;
import org.springframework.stereotype.Service;
import org.springframework.web.bind.annotation.GetMapping;

@Configuration
@EnableFeignClients(clients = ProdClient.class)
class FeignCfg {
    @Bean
    public Retryer retryer() { return new Retryer.Default(100, 500, 3); }
}

@FeignClient(name = "prod", configuration = FeignCfg.class)
interface ProdClient { @GetMapping("/p") String p(); }

@Service
class Svc {
    private final ProdClient c;
    Svc(ProdClient c) { this.c = c; }
    @Retry(name = "prod")
    public String get() { return c.p(); }
}
""")
    _write(work_tmp, "prod/src/main/resources/application.yml", "spring:\n  application:\n    name: prod\n")
    res = run_scan(work_tmp, deterministic=True)
    m_get = next(res.metrics_map[c.id] for c in res.chains if c.method_class == "IDEMPOTENT")
    assert m_get.amplification.lo == 27 and m_get.amplification.hi == 27
    assert any(f.rule == "RETRY_AMPLIFICATION" and f.severity == "HIGH" for f in res.findings)


# 4. fx-gateway-retry-post（网关对 POST 开启重试）
def test_e2e_gateway_retry_post(work_tmp):
    _write(work_tmp, "gw/src/main/resources/application.yml", """
spring:
  application: {name: gw}
  cloud:
    gateway:
      httpclient: {connect-timeout: 500, response-timeout: 3s}
      routes:
        - id: r_post
          uri: lb://order
          predicates: [Path=/orders/**]
          filters:
            - name: Retry
              args:
                retries: 2
                methods: GET,POST
""")
    _write(work_tmp, "order/src/main/resources/application.yml", "spring:\n  application:\n    name: order\n")
    res = run_scan(work_tmp, deterministic=True)
    assert any(f.rule == "NON_IDEMPOTENT_RETRY" and f.severity == "HIGH" for f in res.findings)


# 5 & 6. fx-timelimiter-sync + fx-feign-cb-default
def test_e2e_timelimiter_sync_and_feign_cb_default(work_tmp):
    _write(work_tmp, "order/src/main/resources/application.yml", """
spring:
  application: {name: order}
  cloud:
    openfeign:
      circuitbreaker: {enabled: true}
      client:
        config:
          default: {connect-timeout: 300, read-timeout: 5000}
resilience4j:
  timelimiter:
    instances:
      syncTl: {timeout-duration: 200ms}
""")
    _write(work_tmp, "order/src/main/java/demo/App.java", """
package demo;
import io.github.resilience4j.timelimiter.annotation.TimeLimiter;
import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.stereotype.Service;
import org.springframework.web.bind.annotation.GetMapping;

@FeignClient(name = "prod")
interface ProdClient { @GetMapping("/p") String p(); }

@Service
class OrderSvc {
    private final ProdClient c;
    OrderSvc(ProdClient c) { this.c = c; }
    @TimeLimiter(name = "syncTl")
    public String loadSync() { return c.p(); }
}
""")
    _write(work_tmp, "prod/src/main/resources/application.yml", "spring:\n  application:\n    name: prod\n")
    res = run_scan(work_tmp, deterministic=True)
    rules = {f.rule for f in res.findings}
    assert "INEFFECTIVE_TIMELIMITER" in rules
    assert "HIDDEN_DEFAULT_TIMELIMITER" in rules
    # 同步 @TimeLimiter(200ms) 不生效；CB 的默认值未核实，不能假定一定在 1s 截断。
    cm = next(iter(res.metrics_map.values()))
    assert cm.edges[0].cap.lo == 0 and cm.edges[0].cap.hi == 5300
    assert any(u.kind == "UNVERIFIED_DEFAULT" for u in res.ctx.unresolved)


# 7. fx-legacy-ribbon（Boot 2.x + feign.client.config + ribbon + hystrix）
def test_e2e_legacy_ribbon(work_tmp):
    _write(work_tmp, "pom.xml", """
<project>
  <parent>
    <groupId>org.springframework.boot</groupId>
    <artifactId>spring-boot-starter-parent</artifactId>
    <version>2.7.18</version>
  </parent>
</project>
""")
    _write(work_tmp, "order/src/main/resources/application.yml", """
spring:
  application: {name: order}
feign:
  hystrix: {enabled: true}
ribbon:
  ConnectTimeout: 400
  ReadTimeout: 1600
  MaxAutoRetries: 1
  MaxAutoRetriesNextServer: 1
hystrix:
  command:
    default:
      execution:
        isolation:
          thread:
            timeoutInMilliseconds: 3000
""")
    _write(work_tmp, "order/src/main/java/demo/C.java", """
package demo;
import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.web.bind.annotation.GetMapping;
@FeignClient(name = "prod")
interface ProdClient { @GetMapping("/p") String p(); }
""")
    _write(work_tmp, "prod/src/main/resources/application.yml", "spring:\n  application:\n    name: prod\n")
    res = run_scan(work_tmp, deterministic=True)
    assert res.ctx.versions.spring_boot == "2.7.18"
    m_get = next(res.metrics_map[c.id] for c in res.chains if c.method_class == "IDEMPOTENT")
    # Ribbon: connect 400 + read 1600 = 2000 (< hystrix 3000), attempts = (1+1)*(1+1) = 4
    assert m_get.edges[0].cap.lo == 2000
    assert m_get.amplification.lo == 4


# 8, 9, 10. fx-placeholder + fx-unit-trap + fx-cycle
def test_e2e_placeholder_unit_trap_and_cycle(work_tmp):
    _write(work_tmp, "svc-a/src/main/resources/application.yml", """
spring:
  application: {name: svc-a}
  cloud:
    openfeign:
      client:
        config:
          default:
            connect-timeout: 300
            read-timeout: ${FEIGN_READ}
mybatis:
  configuration:
    default-statement-timeout: 3000
""")
    _write(work_tmp, "svc-a/src/main/java/demo/B.java", """
package demo;
import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.web.bind.annotation.GetMapping;
@FeignClient(name = "svc-b")
interface BClient { @GetMapping("/b") String b(); }
""")
    _write(work_tmp, "svc-b/src/main/resources/application.yml", """
spring:
  application: {name: svc-b}
  cloud:
    openfeign:
      client:
        config:
          default: {connect-timeout: 300, read-timeout: 800}
""")
    _write(work_tmp, "svc-b/src/main/java/demo/A.java", """
package demo;
import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.web.bind.annotation.GetMapping;
@FeignClient(name = "svc-a")
interface AClient { @GetMapping("/a") String a(); }
""")
    res = run_scan(work_tmp, deterministic=True)
    assert any(u.kind == "PLACEHOLDER" for u in res.ctx.unresolved)
    assert any(f.rule == "UNIT_SUSPICIOUS" for f in res.findings)
    assert any(f.rule == "CALL_CYCLE" for f in res.findings)
    assert any(c.truncated_cycle for c in res.chains)
    assert any(f.certainty == "POSSIBLE" for f in res.findings if f.rule == "BUDGET_OVERFLOW")


# 11, 12, 13. fx-frontend-only / fx-empty / fx-broken-yaml / fx-blindspots / non-existent -> exit 3
def test_e2e_frontend_empty_broken_and_blindspots(work_tmp):
    # 不存在目录 -> exit 3
    assert cli_main(["scan", str(work_tmp / "does-not-exist")]) == 3

    # 空仓库没有有效审查范围，给警告而不是安全通过。
    empty_dir = work_tmp / "empty"
    empty_dir.mkdir()
    assert run_scan(empty_dir, deterministic=True).exit_code == 1

    # 损坏 YAML -> PARSE_ERROR 不崩溃
    broken = work_tmp / "broken"
    _write(broken, "svc/src/main/resources/application.yml", "spring:\n  application: [unclosed\n")
    r_broken = run_scan(broken, deterministic=True)
    assert any(u.kind == "PARSE_ERROR" for u in r_broken.ctx.unresolved)

    # 仅前端（含 .env 与单次覆盖）
    fe_only = work_tmp / "fe-only"
    _write(fe_only, "package.json", '{"name": "solo-fe", "dependencies": {"vue": "3", "axios": "1"}}')
    _write(fe_only, ".env.production", "VITE_TIMEOUT=4500\n")
    _write(fe_only, "src/api.ts", """
import axios from 'axios'
const api = axios.create({ timeout: import.meta.env.VITE_TIMEOUT })
export const upload = () => api.post('/upload', {}, { timeout: 60000 })
""")
    r_fe = run_scan(fe_only, deterministic=True)
    assert len(r_fe.chains) == 1
    assert r_fe.chains[0].method_class == "NON_IDEMPOTENT"
    assert r_fe.metrics_map[r_fe.chains[0].id].edges[0].cap.lo == 60000
    assert any(e.endpoints[0].path == '/upload' for e in r_fe.ctx.graph.edges.values())

    # 盲区探测
    bs = work_tmp / "blindspots"
    _write(bs, "svc/pom.xml", "<project><dependencies><dependency><artifactId>spring-cloud-starter-alibaba-sentinel</artifactId></dependency></dependencies></project>")
    _write(bs, "svc/src/main/resources/application.yml", """
spring:
  application: {name: svc}
  config:
    import: optional:nacos:svc.yaml
""")
    _write(bs, "svc/src/main/java/demo/X.java", """
package demo;
import org.springframework.web.client.RestTemplate;
import org.springframework.cloud.gateway.route.builder.RouteLocatorBuilder;
class X {
    RestTemplate rt;
    RouteLocatorBuilder rlb;
}
""")
    r_bs = run_scan(bs, deterministic=True)
    msgs = " | ".join(u.message for u in r_bs.ctx.unresolved)
    assert "RestTemplate" in msgs and "RouteLocatorBuilder" in msgs and "nacos:" in msgs and "Sentinel" in msgs


# 14. Git diff 模式端到端验证（基线健康 -> 工作区引入非幂等重试与预算溢出 -> exit 2）
def test_e2e_git_diff_and_all_profiles(work_tmp):
    repo = work_tmp / "git-repo"
    _write(repo, "gw/src/main/resources/application.yml", """
spring:
  application: {name: gw}
  cloud:
    gateway:
      httpclient: {connect-timeout: 500, response-timeout: 4s}
      routes:
        - id: r1
          uri: lb://order
          predicates: [Path=/orders/**]
---
spring:
  config:
    activate:
      on-profile: prod
  cloud:
    gateway:
      httpclient: {connect-timeout: 500, response-timeout: 3s}
""")
    _write(repo, "order/src/main/resources/application.yml", """
spring:
  application: {name: order}
  cloud:
    openfeign:
      client:
        config:
          default: {connect-timeout: 200, read-timeout: 1000}
""")
    _write(repo, "order/src/main/java/demo/P.java", """
package demo;
import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.cloud.openfeign.EnableFeignClients;
import org.springframework.context.annotation.Configuration;
import org.springframework.web.bind.annotation.PostMapping;
@Configuration
@EnableFeignClients(clients = ProdClient.class)
class FeignRegistration {}
@FeignClient(name = "prod")
interface ProdClient { @PostMapping("/deduct") void deduct(); }
class Consumer {
    private final ProdClient client;
    Consumer(ProdClient client) { this.client = client; }
    void deduct() { client.deduct(); }
}
""")
    _write(repo, "prod/src/main/resources/application.yml", "spring:\n  application:\n    name: prod\n")

    # --all-profiles 验证
    out_all = work_tmp / "out-all"
    assert cli_main(["scan", str(repo), "--all-profiles", "--deterministic", "--out", str(out_all)]) == 1
    all_json = json.loads((out_all / "report.json").read_text(encoding="utf-8"))
    assert len(all_json["profile_comparison"]) == 2

    # 初始化 Git 基线
    subprocess.run(["git", "init"], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "tester"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "baseline"], cwd=repo, check=True, stdout=subprocess.PIPE)

    # 工作区调大 Feign read-timeout 到 6000ms（制造 BUDGET_OVERFLOW）
    _write(repo, "order/src/main/resources/application.yml", """
spring:
  application: {name: order}
  cloud:
    openfeign:
      client:
        config:
          default: {connect-timeout: 200, read-timeout: 6000}
""")
    out_diff = work_tmp / "out-diff"
    d_code = cli_main(["diff", str(repo), "--base", "HEAD", "--deterministic", "--out", str(out_diff)])
    assert d_code == 2
    d_json = json.loads((out_diff / "diff.json").read_text(encoding="utf-8"))
    assert any(f["rule"] == "BUDGET_OVERFLOW" for f in d_json["new_findings"])
    assert len(d_json["chain_deltas"]) >= 1
