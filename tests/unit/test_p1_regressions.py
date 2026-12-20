"""P1 优化项回归测试（P1-3 起）。"""
from __future__ import annotations

from pathlib import Path

from dda import defaults
from dda.pipeline import run_scan


def _write(base: Path, rel: str, content: str) -> None:
    p = base / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def test_p1_3_gateway_shorthand_retry_respects_verification_and_backoff_parse_error(work_tmp, monkeypatch):
    # 1. backoff 无法解析 -> 记 UNIT_ERROR gap 且退避为 UNKNOWN，不误报“无退避”
    repo_bad_bo = work_tmp / "gw-bad-bo"
    _write(repo_bad_bo, "gw/src/main/resources/application.yml", """
spring:
  application: {name: gw}
  cloud:
    gateway:
      httpclient: {connect-timeout: 500, response-timeout: 3s}
      routes:
        - id: r1
          uri: lb://order
          predicates: [Path=/api/**]
          filters:
            - name: Retry
              args:
                retries: 2
                backoff:
                  firstBackoff: not-a-duration
                  factor: 2
""")
    _write(repo_bad_bo, "order/src/main/resources/application.yml", "spring:\n  application: {name: order}\n")
    res_bo = run_scan(repo_bad_bo, deterministic=True)
    assert any(u.kind == "UNIT_ERROR" and "backoff" in u.message for u in res_bo.ctx.unresolved)
    gw_edge = next(e for e in res_bo.ctx.graph.edges.values() if e.kind == "GW_SVC")
    assert gw_edge.retries and gw_edge.retries[0].backoff_ms[0].has_inf
    assert not any(f.rule == "NO_BACKOFF_JITTER" and "无退避延迟" in f.message for f in res_bo.findings)

    # 2. 简写 Retry 在默认值未核实时降为 UNKNOWN（不走 defaults.raw 直取）
    repo_short = work_tmp / "gw-short"
    _write(repo_short, "gw/src/main/resources/application.yml", """
spring:
  application: {name: gw}
  cloud:
    gateway:
      httpclient: {connect-timeout: 500, response-timeout: 3s}
      routes:
        - id: r1
          uri: lb://order
          predicates: [Path=/api/**]
          filters: [Retry]
""")
    _write(repo_short, "order/src/main/resources/application.yml", "spring:\n  application: {name: order}\n")
    orig_tbl = defaults.table()
    patched = {k: (dict(v, status="unverified") if k == "gateway.retry.retries" else v) for k, v in orig_tbl.items()}
    monkeypatch.setattr(defaults, "table", lambda: patched)
    res_short = run_scan(repo_short, deterministic=True)
    gw_edge2 = next(e for e in res_short.ctx.graph.edges.values() if e.kind == "GW_SVC")
    assert gw_edge2.retries[0].attempts.has_inf
    assert any(u.kind == "UNVERIFIED_DEFAULT" for u in res_short.ctx.unresolved)


def test_p1_4_lb_ribbon_no_backoff_is_info_while_r4j_zero_delay_stays_med(work_tmp):
    # 1. LB 重试无退避配置项 -> NO_BACKOFF_JITTER 降为 INFO 并注明机制无退避配置项
    repo_lb = work_tmp / "lb-retry"
    _write(repo_lb, "order/pom.xml", "<project><dependencies><dependency><artifactId>spring-retry</artifactId></dependency></dependencies></project>")
    _write(repo_lb, "order/src/main/resources/application.yml", """
spring:
  application: {name: order}
  cloud:
    openfeign:
      client:
        config:
          default: {connect-timeout: 200, read-timeout: 1000}
    loadbalancer:
      retry:
        enabled: true
        max-retries-on-same-service-instance: 0
        max-retries-on-next-service-instance: 1
""")
    _write(repo_lb, "order/src/main/java/demo/P.java", """
package demo;
import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.web.bind.annotation.GetMapping;
@FeignClient(name = "prod")
interface ProdClient { @GetMapping("/p") String p(); }
""")
    _write(repo_lb, "prod/src/main/resources/application.yml", "spring:\n  application: {name: prod}\n")
    res_lb = run_scan(repo_lb, deterministic=True)
    nbj_lb = [f for f in res_lb.findings if f.rule == "NO_BACKOFF_JITTER"]
    assert len(nbj_lb) == 1
    assert nbj_lb[0].severity == "INFO"
    assert "无退避配置项" in nbj_lb[0].message

    # 2. 反例：Resilience4j 显式 0ms 退避 -> 仍报 MED
    repo_r4j = work_tmp / "r4j-zero"
    _write(repo_r4j, "order/src/main/resources/application.yml", """
spring:
  application: {name: order}
  cloud:
    openfeign:
      client:
        config:
          default: {connect-timeout: 200, read-timeout: 1000}
resilience4j:
  retry:
    instances:
      prod: {max-attempts: 3, wait-duration: 0ms}
""")
    _write(repo_r4j, "order/src/main/java/demo/App.java", """
package demo;
import io.github.resilience4j.retry.annotation.Retry;
import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.stereotype.Service;
import org.springframework.web.bind.annotation.GetMapping;
@FeignClient(name = "prod")
interface ProdClient { @GetMapping("/p") String p(); }
@Service
class Svc {
    private final ProdClient c;
    Svc(ProdClient c) { this.c = c; }
    @Retry(name = "prod")
    public String get() { return c.p(); }
}
""")
    _write(repo_r4j, "prod/src/main/resources/application.yml", "spring:\n  application: {name: prod}\n")
    res_r4j = run_scan(repo_r4j, deterministic=True)
    nbj_r4j = [f for f in res_r4j.findings if f.rule == "NO_BACKOFF_JITTER"]
    assert any(f.severity == "MED" and "无退避延迟" in f.message for f in nbj_r4j)


def test_p1_5_solver_preserves_shared_deadline_and_declares_approximations(work_tmp):
    # 共享 deadline（axios-retry shouldResetTimeout=false）+ 完整证据 -> 回代保留结构且明示三处近似
    repo = work_tmp / "solver-shared"
    _write(repo, "web/package.json", '{"name":"web","dependencies":{"axios":"1.7.0","axios-retry":"4.5.0"}}')
    _write(repo, "web/src/api.ts", """
import axios from 'axios'
import axiosRetry from 'axios-retry'
const api = axios.create({ baseURL: 'http://localhost:8080/api', timeout: 5000 })
axiosRetry(api, { retries: 1, retryDelay: () => 0, shouldResetTimeout: false })
api.get('/orders/1')
""")
    _write(repo, "gw/src/main/resources/application.yml", """
server: {port: 8080}
spring:
  application: {name: gw}
  cloud:
    gateway:
      httpclient: {connect-timeout: 500, response-timeout: 3s}
      routes:
        - id: r1
          uri: lb://order
          predicates: [Path=/api/orders/**]
""")
    _write(repo, "order/src/main/resources/application.yml", "spring:\n  application: {name: order}\n")
    res = run_scan(repo, slo_ms=2500, deterministic=True)
    assert res.solver_results and res.solver_results[0].runtime_verified is False
    notes_joined = " ".join(res.solver_results[0].resource_notes)
    assert "min(500ms, cap/5)" in notes_joined and "30%/70%" in notes_joined and "共享总预算" in notes_joined

    # 证据不足仍输出 INSUFFICIENT_EVIDENCE
    repo_gap = work_tmp / "solver-gap"
    _write(repo_gap, "web/package.json", '{"name":"web","dependencies":{"axios":"1.7.0"}}')
    _write(repo_gap, "web/src/api.ts", "import axios from 'axios'\nconst api = axios.create({ baseURL: '/api', timeout: 5000 })\napi.get('/orders/1')\n")
    res_gap = run_scan(repo_gap, slo_ms=2500, deterministic=True)
    assert res_gap.solver_results and res_gap.solver_results[0].status == "INSUFFICIENT_EVIDENCE"


def test_p1_6_resource_serial_sum_note_and_redis_lettuce_assumption(work_tmp):
    repo = work_tmp / "res-assumptions"
    _write(repo, "svc/src/main/resources/application.yml", """
spring:
  application: {name: svc}
  datasource:
    hikari: {connection-timeout: 500}
  data:
    redis:
      host: localhost
mybatis:
  configuration:
    default-statement-timeout: 1
""")
    res = run_scan(repo, deterministic=True)
    assert "资源串行求和为上界假设(A4)" in res.markdown
    redis_uw = [f for f in res.findings if f.rule == "UNBOUNDED_WAIT" and "redis" in f.message.lower()]
    assert len(redis_uw) == 1
    assert "Lettuce 默认 60s 假设" in redis_uw[0].message


def test_p1_7_completeness_no_leaf_sources_is_none_not_100_percent(work_tmp):
    from dda.calculator import compute_chain
    from dda.graph import Graph
    from dda.model import IDEMPOTENT, Chain, Node

    g = Graph()
    g.add_node(Node("svc:bare", "SVC", "bare"))
    ch = Chain("c_bare", "svc:bare", ["svc:bare"], [], IDEMPOTENT)
    cm = compute_chain(ch, g)
    assert cm.completeness is None
    assert cm.to_json()["completeness"] is None

    # 真实扫描：仅有裸服务无出边无资源时，报告显示“无数据”而非 100%
    repo = work_tmp / "bare-svc"
    _write(repo, "bare/src/main/resources/application.yml", "spring:\n  application: {name: bare}\n")
    res = run_scan(repo, deterministic=True)
    if res.chains:
        assert "无数据" in res.markdown
        assert "| 100% |" not in res.markdown


def test_p1_8_diff_relevant_changes_distinguishes_unrelated_vs_evidence_edits(work_tmp):
    import subprocess
    from dda.diff import run_diff

    repo = work_tmp / "diff-rel"
    _write(repo, "svc/src/main/resources/application.yml", "spring:\n  application: {name: svc}\n  datasource:\n    hikari: {connection-timeout: 500}\nmybatis:\n  configuration:\n    default-statement-timeout: 1\n")
    _write(repo, "README.md", "# demo\n")
    subprocess.run(["git", "init"], cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, stdout=subprocess.PIPE)

    # 仅改无关 README.md -> relevant_changes 应为 False
    _write(repo, "README.md", "# demo updated\n")
    d1, _, _ = run_diff(repo, "HEAD", deterministic=True)
    assert d1["relevant_changes"] is False

    # 修改参与证据的 application.yml -> relevant_changes 应为 True
    _write(repo, "svc/src/main/resources/application.yml", "spring:\n  application: {name: svc}\n  datasource:\n    hikari: {connection-timeout: 800}\nmybatis:\n  configuration:\n    default-statement-timeout: 1\n")
    d2, _, _ = run_diff(repo, "HEAD", deterministic=True)
    assert d2["relevant_changes"] is True


def test_p2_4_graph_read_error_discover_comment_and_sentinel_line(work_tmp, monkeypatch):
    from dda.discover import has_dep

    # 1. discover.has_dep 不应命中被 XML 注释掉的 artifactId
    commented_pom = "<project><!-- <artifactId>spring-retry</artifactId> --></project>"
    assert has_dep(commented_pom, "spring-retry") is False
    active_pom = "<project>\n<dependencies>\n<dependency>\n<artifactId>spring-cloud-starter-alibaba-sentinel</artifactId>\n</dependency>\n</dependencies>\n</project>"
    assert has_dep(active_pom, "spring-cloud-starter-alibaba-sentinel") is True

    # 2. blindspots Sentinel 证据使用真实行号（第 4 行），不再恒为 1
    repo_s = work_tmp / "sentinel-line"
    _write(repo_s, "svc/pom.xml", active_pom)
    _write(repo_s, "svc/src/main/resources/application.yml", "spring:\n  application: {name: svc}\n")
    res_s = run_scan(repo_s, deterministic=True)
    s_u = next(u for u in res_s.ctx.unresolved if u.kind == "BLINDSPOT" and "Sentinel" in u.message)
    assert s_u.evidence[0].line == 4

    # 3. graph.py 读取 Java 文件抛 OSError 时记 PARSE_ERROR gap，不再静默跳过
    repo_j = work_tmp / "unreadable-java"
    _write(repo_j, "svc/src/main/resources/application.yml", "spring:\n  application: {name: svc}\n")
    bad_java = repo_j / "svc/src/main/java/demo/Bad.java"
    _write(repo_j, "svc/src/main/java/demo/Bad.java", "package demo; class Bad {}")
    orig_read_text = Path.read_text

    def fake_read_text(self, *args, **kwargs):
        if self.name == "Bad.java":
            raise OSError("simulated unreadable java")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fake_read_text)
    res_j = run_scan(repo_j, deterministic=True)
    assert any(u.kind == "PARSE_ERROR" and "Bad.java" in u.message for u in res_j.ctx.unresolved)


def test_p1_2_exponential_backoff_not_truncated_for_large_attempts(work_tmp):
    """锁定 P1-2 结论：有限大次数指数退避完整展开，不截断、不低估。"""
    repo = work_tmp / "exp-backoff-10"
    _write(repo, "order/src/main/resources/application.yml", """
spring:
  application: {name: order}
  cloud:
    openfeign:
      client:
        config:
          default: {connect-timeout: 100, read-timeout: 500}
resilience4j:
  retry:
    instances:
      prod:
        max-attempts: 10
        wait-duration: 100ms
        enable-exponential-backoff: true
        exponential-backoff-multiplier: 2
""")
    _write(repo, "order/src/main/java/demo/App.java", """
package demo;
import io.github.resilience4j.retry.annotation.Retry;
import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.stereotype.Service;
import org.springframework.web.bind.annotation.GetMapping;
@FeignClient(name = "prod")
interface ProdClient { @GetMapping("/p") String p(); }
@Service
class Svc {
    private final ProdClient c;
    Svc(ProdClient c) { this.c = c; }
    @Retry(name = "prod")
    public String get() { return c.p(); }
}
""")
    _write(repo, "prod/src/main/resources/application.yml", "spring:\n  application: {name: prod}\n")
    res = run_scan(repo, deterministic=True)
    cm = next(iter(res.metrics_map.values()))
    em = cm.edges[0]
    rp = res.ctx.graph.edges[em.edge_id].retries[0]
    assert len(rp.backoff_ms) == 9
    assert em.backoff_total.lo == 51100 and em.backoff_total.hi == 51100


def test_pure_jdbc_service_does_not_label_mybatis_default(work_tmp):
    """仅含 spring-boot-starter-jdbc 且无 MyBatis 依赖/配置的服务，保留 SQL 超时 UNKNOWN 但不误标 mybatis.default-statement-timeout。"""
    repo = work_tmp / "jdbc-only"
    _write(
        repo,
        "svc/pom.xml",
        "<project><artifactId>svc</artifactId><dependencies>"
        "<dependency><groupId>org.springframework.boot</groupId><artifactId>spring-boot-starter-jdbc</artifactId></dependency>"
        "</dependencies></project>",
    )
    _write(
        repo,
        "svc/src/main/resources/application.yml",
        "spring:\n  application: {name: jdbc-svc}\n  datasource:\n    hikari: {connection-timeout: 1500}\n",
    )
    res = run_scan(repo, deterministic=True)
    db_node = res.ctx.graph.nodes["res:jdbc-svc/db"]
    assert db_node.work.interval.has_inf
    assert "无 MyBatis 依赖" in db_node.work.note
    assert not any(ev.key == "mybatis.default-statement-timeout" for ev in db_node.work.evidence)


def test_defaults_json_all_entries_have_self_contained_sources():
    """defaults.json 每条记录的 source 均须自包含可查（不含 '同上' 或空值）。"""
    import json
    from pathlib import Path

    data = json.loads(
        (Path(__file__).resolve().parents[2] / "scripts/dda/data/defaults.json").read_text(encoding="utf-8")
    )
    for item in data:
        src = (item.get("source") or "").strip()
        assert src and src != "同上" and ("http" in src or "feign." in src), f"bad source: {item}"

