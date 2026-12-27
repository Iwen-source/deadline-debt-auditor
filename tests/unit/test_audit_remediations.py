"""系统性代码审计缺陷修复回归测试（P0 / P1 / P2）。"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from dda.calculator import compute_chain
from dda.cli import main as cli_main
from dda.config import DEFAULTS
from dda.diff import DiffError, run_diff
from dda.discover import Module, VersionInfo, has_dep
from dda.extractors import resolve_time
from dda.graph import Graph, ScanContext
from dda.interval import Interval
from dda.maven import MavenIndex
from dda.model import (
    IDEMPOTENT,
    Chain,
    Edge,
    Evidence,
    Finding,
    Node,
    RetryPolicy,
    SourceKind,
    TimeoutPolicy,
    TimeValue,
)
from dda.pipeline import run_scan
from dda.props import Resolved
from dda.rules import evaluate_rules
from dda.solver import solve_for_chains


def _write(base: Path, rel: str, text: str) -> None:
    p = base / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _mk_ctx(graph: Graph, cfg_override: dict | None = None) -> ScanContext:
    cfg = {
        k: (dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v)
        for k, v in DEFAULTS.items()
    }
    if cfg_override:
        cfg.update(cfg_override)
    return ScanContext(root=Path("."), cfg=cfg, versions=VersionInfo(), graph=graph)


def _apply_yaml_hint_to_edge(edge: Edge, yaml_hint: str, attempts: int, backoff_ms: int) -> None:
    if edge.kind in ("FE_GW", "FE_SVC"):
        m = re.search(r"timeout:\s*(\d+)", yaml_hint)
        assert m, f"unexpected frontend hint: {yaml_hint}"
        cap = int(m.group(1))
        edge.timeout = TimeoutPolicy(
            total_per_attempt=TimeValue(Interval.exact(cap), SourceKind.EXPLICIT),
            label="timeout",
        )
    elif edge.kind == "GW_SVC":
        m = re.search(r"connect-timeout=(\d+),\s*response-timeout=(\d+)ms", yaml_hint)
        assert m, f"unexpected gateway hint: {yaml_hint}"
        edge.timeout = TimeoutPolicy(
            connect=TimeValue(Interval.exact(int(m.group(1))), SourceKind.EXPLICIT),
            read=TimeValue(Interval.exact(int(m.group(2))), SourceKind.EXPLICIT),
            label="connect+response",
        )
    else:
        m = re.search(r"connectTimeout=(\d+),\s*readTimeout=(\d+)", yaml_hint)
        assert m, f"unexpected feign hint: {yaml_hint}"
        edge.timeout = TimeoutPolicy(
            connect=TimeValue(Interval.exact(int(m.group(1))), SourceKind.EXPLICIT),
            read=TimeValue(Interval.exact(int(m.group(2))), SourceKind.EXPLICIT),
            label="connect+read",
        )
    edge.retries = (
        [
            RetryPolicy(
                "applied",
                Interval.exact(attempts),
                [Interval.exact(backoff_ms / (attempts - 1))] * (attempts - 1),
                True,
                True,
                None,
                "HIGH",
                SourceKind.EXPLICIT,
            )
        ]
        if attempts > 1
        else []
    )


# ==================== P0-1: 求解器建议落地自洽与 min_slo 对称 ====================
@pytest.mark.parametrize("slo_ms", [1500, 2000, 3000, 6000])
@pytest.mark.parametrize("with_fe", [False, True])
def test_p0_1_solver_yaml_hint_roundtrip_zero_budget_overflow(slo_ms: int, with_fe: bool):
    g = Graph()
    if with_fe:
        g.add_node(Node("fe:web", "FE", "web"))
    g.add_node(Node("gw:gw", "GW", "gw"))
    g.add_node(Node("svc:a", "SVC", "a"))
    g.add_node(Node("svc:b", "SVC", "b"))
    if with_fe:
        g.add_edge(
            Edge(
                "e0",
                "fe:web",
                "gw:gw",
                "FE_GW",
                "api",
                timeout=TimeoutPolicy(
                    total_per_attempt=TimeValue(Interval.exact(10000), SourceKind.EXPLICIT)
                ),
            )
        )
    g.add_edge(
        Edge(
            "e1",
            "gw:gw",
            "svc:a",
            "GW_SVC",
            "r1",
            timeout=TimeoutPolicy(
                connect=TimeValue(Interval.exact(500), SourceKind.EXPLICIT),
                read=TimeValue(Interval.exact(4000), SourceKind.EXPLICIT),
            ),
        )
    )
    g.add_edge(
        Edge(
            "e2",
            "svc:a",
            "svc:b",
            "FEIGN",
            "BClient",
            timeout=TimeoutPolicy(
                connect=TimeValue(Interval.exact(500), SourceKind.EXPLICIT),
                read=TimeValue(Interval.exact(3000), SourceKind.EXPLICIT),
            ),
        )
    )
    nodes = (["fe:web"] if with_fe else []) + ["gw:gw", "svc:a", "svc:b"]
    edges = (["e0"] if with_fe else []) + ["e1", "e2"]
    ch = Chain("c1", nodes[0], nodes, edges, IDEMPOTENT)
    ctx = _mk_ctx(g)
    cm = compute_chain(ch, g)

    solved = solve_for_chains(ctx, [ch], {ch.id: cm}, slo_ms=slo_ms)[0]
    assert solved.status == "CANDIDATE"
    assert solved.feasible is True

    # 将 yaml_hint 原样解析并写回真实 TimeoutPolicy 后重算，必须零僵尸、零 BUDGET_OVERFLOW 且不超 SLO
    for adv in solved.edges:
        _apply_yaml_hint_to_edge(g.edges[adv.edge_id], adv.yaml_hint, adv.suggested_attempts, adv.suggested_backoff_ms)
    cm_after = compute_chain(ch, g)
    findings_after = evaluate_rules(ctx, [ch], {ch.id: cm_after})
    assert cm_after.max_zombie.hi == 0
    wall = cm_after.user_worst_wall or cm_after.user_worst
    assert wall.hi <= slo_ms
    assert not [f for f in findings_after if f.rule == "BUDGET_OVERFLOW"]


def test_p0_1_min_feasible_slo_accounts_for_connect_and_intermediate_resources():
    g = Graph()
    g.add_node(Node("gw:gw", "GW", "gw"))
    g.add_node(Node("svc:a", "SVC", "a", resources=["res:a/db"]))
    g.add_node(Node("res:a/db", "RES", "a/db", work=TimeValue(Interval.exact(400), SourceKind.EXPLICIT)))
    g.add_node(Node("svc:b", "SVC", "b", local_ms=Interval.exact(500)))
    g.add_edge(
        Edge(
            "e1",
            "gw:gw",
            "svc:a",
            "GW_SVC",
            "r1",
            timeout=TimeoutPolicy(
                connect=TimeValue(Interval.exact(500), SourceKind.EXPLICIT),
                read=TimeValue(Interval.exact(2000), SourceKind.EXPLICIT),
            ),
        )
    )
    g.add_edge(
        Edge(
            "e2",
            "svc:a",
            "svc:b",
            "FEIGN",
            "BClient",
            timeout=TimeoutPolicy(
                connect=TimeValue(Interval.exact(500), SourceKind.EXPLICIT),
                read=TimeValue(Interval.exact(1000), SourceKind.EXPLICIT),
            ),
        )
    )
    ch = Chain("c1", "gw:gw", ["gw:gw", "svc:a", "svc:b"], ["e1", "e2"], IDEMPOTENT)
    ctx = _mk_ctx(g)
    cm = compute_chain(ch, g)
    infeasible = solve_for_chains(ctx, [ch], {ch.id: cm}, slo_ms=1000)[0]
    assert infeasible.feasible is False
    assert infeasible.min_feasible_slo_ms is not None
    # 将反推的 min_feasible_slo_ms 回填给求解器应直接可行
    feasible = solve_for_chains(ctx, [ch], {ch.id: cm}, slo_ms=infeasible.min_feasible_slo_ms)[0]
    assert feasible.feasible is True


# ==================== P0-2: 规则去重不变量与同边分叉证据保留 ====================
def test_p0_2_possible_finding_never_promotes_to_definite_and_preserves_fork_evidence():
    # 1. Finding.__post_init__ 强制 POSSIBLE => gate_eligible=False
    f_direct = Finding("X", "MED", "POSSIBLE", ["e1"], "msg", [], "sug", gate_eligible=True)
    assert f_direct.gate_eligible is False

    # 2. 同边两条 POSSIBLE HIDDEN_DEFAULT_TIMELIMITER 去重后仍为 POSSIBLE / gate_eligible=False
    g = Graph()
    g.add_node(Node("svc:a", "SVC", "a"))
    g.add_node(Node("svc:b", "SVC", "b"))
    ev1 = Evidence("defaults.json", 0, "openfeign.circuitbreaker.timelimiter", "1000", "未核实")
    ev2 = Evidence("application.yml", 5, "openfeign.circuitbreaker.timelimiter", "enabled=true")
    g.add_edge(
        Edge(
            "e1",
            "svc:a",
            "svc:b",
            "FEIGN",
            "BClient",
            timeout=TimeoutPolicy(
                connect=TimeValue(Interval.exact(200), SourceKind.EXPLICIT),
                read=TimeValue(Interval.exact(3000), SourceKind.EXPLICIT),
            ),
            extra_caps=[
                ("openfeign-circuitbreaker-timelimiter", TimeValue(Interval.unknown(), SourceKind.UNKNOWN, [ev1])),
                ("openfeign-circuitbreaker-timelimiter", TimeValue(Interval.unknown(), SourceKind.UNKNOWN, [ev2])),
            ],
        )
    )
    ch = Chain("c1", "svc:a", ["svc:a", "svc:b"], ["e1"], IDEMPOTENT)
    ctx = _mk_ctx(g)
    cm = compute_chain(ch, g)
    fs = evaluate_rules(ctx, [ch], {ch.id: cm})
    hdt = [f for f in fs if f.rule == "HIDDEN_DEFAULT_TIMELIMITER"]
    assert len(hdt) == 1
    assert hdt[0].certainty == "POSSIBLE"
    assert hdt[0].gate_eligible is False
    assert {e.id for e in hdt[0].evidence} >= {ev1.id, ev2.id}


def test_p0_2_definite_replaces_possible_without_pollution_and_retains_forked_overflow():
    from dda.model import Endpoint

    # 1. 同边分叉 BUDGET_OVERFLOW：gw->ord 同时走 ord->prod(3500ms) 与 ord->inv(4500ms)，两份证据与信息均保留
    g = Graph()
    g.add_node(Node("gw:g", "GW", "g"))
    g.add_node(Node("svc:ord", "SVC", "ord"))
    g.add_node(Node("svc:prod", "SVC", "prod", local_ms=Interval.exact(3500)))
    g.add_node(Node("svc:inv", "SVC", "inv", local_ms=Interval.exact(4500)))
    ev_gw = Evidence("gw.yml", 10, "response-timeout", "2000ms")
    ev_p = Evidence("prod.yml", 3, "read-timeout", "3500")
    ev_i = Evidence("inv.yml", 7, "read-timeout", "4500")
    g.add_edge(
        Edge(
            "e_gw",
            "gw:g",
            "svc:ord",
            "GW_SVC",
            "r1",
            timeout=TimeoutPolicy(
                connect=TimeValue(Interval.exact(200), SourceKind.EXPLICIT),
                read=TimeValue(Interval.exact(2000, (ev_gw.id,)), SourceKind.EXPLICIT, [ev_gw]),
            ),
        )
    )
    g.add_edge(
        Edge(
            "e_p",
            "svc:ord",
            "svc:prod",
            "FEIGN",
            "ProdClient",
            timeout=TimeoutPolicy(
                connect=TimeValue(Interval.exact(200), SourceKind.EXPLICIT),
                read=TimeValue(Interval.exact(3500, (ev_p.id,)), SourceKind.EXPLICIT, [ev_p]),
            ),
        )
    )
    g.add_edge(
        Edge(
            "e_i",
            "svc:ord",
            "svc:inv",
            "FEIGN",
            "InvClient",
            timeout=TimeoutPolicy(
                connect=TimeValue(Interval.exact(200), SourceKind.EXPLICIT),
                read=TimeValue(Interval.exact(4500, (ev_i.id,)), SourceKind.EXPLICIT, [ev_i]),
            ),
        )
    )
    c1 = Chain("c_prod", "gw:g", ["gw:g", "svc:ord", "svc:prod"], ["e_gw", "e_p"], IDEMPOTENT)
    c2 = Chain("c_inv", "gw:g", ["gw:g", "svc:ord", "svc:inv"], ["e_gw", "e_i"], IDEMPOTENT)
    ctx = _mk_ctx(g)
    for ev in (ev_gw, ev_p, ev_i):
        ctx.ev(ev)
    mm = {c.id: compute_chain(c, g) for c in (c1, c2)}
    fs = evaluate_rules(ctx, [c1, c2], mm)
    bo = [f for f in fs if f.rule == "BUDGET_OVERFLOW" and f.edge_ids == ["e_gw"]]
    assert len(bo) == 1
    assert {e.id for e in bo[0].evidence} >= {ev_gw.id, ev_p.id, ev_i.id}
    assert set(bo[0].chain_ids) == {"c_prod", "c_inv"}
    assert "3700" in bo[0].message and "4700" in bo[0].message

    # 2. 明确 GET，先 MED/POSSIBLE 后 MED/DEFINITE 合并：无候选前缀污染。
    g2 = Graph()
    g2.add_node(Node("gw:g", "GW", "g"))
    g2.add_node(Node("svc:ord", "SVC", "ord"))
    g2.add_node(Node("svc:prod", "SVC", "prod"))
    g2.add_edge(
        Edge(
            "e_gw",
            "gw:g",
            "svc:ord",
            "GW_SVC",
            "r1",
            timeout=TimeoutPolicy(
                connect=TimeValue(Interval.exact(200), SourceKind.EXPLICIT),
                read=TimeValue(Interval.exact(5000), SourceKind.EXPLICIT),
            ),
            endpoints=[Endpoint("GET", "/")],
            retries=[RetryPolicy("gateway-retry", Interval.exact(2), [], False, False, {"GET"}, "HIGH", SourceKind.EXPLICIT, order=20)],
        )
    )
    g2.add_edge(
        Edge(
            "e_p",
            "svc:ord",
            "svc:prod",
            "FEIGN",
            "ProdClient",
            timeout=TimeoutPolicy(
                connect=TimeValue(Interval.exact(200), SourceKind.EXPLICIT),
                read=TimeValue(Interval.exact(1000), SourceKind.EXPLICIT),
            ),
            retries=[RetryPolicy("resilience4j", Interval.exact(2), [Interval.exact(100)], True, True, None, "HIGH", SourceKind.EXPLICIT, order=40)],
        )
    )
    ch_poss = Chain("a_poss", "gw:g", ["gw:g", "svc:ord", "svc:prod"], ["e_gw", "e_p"], IDEMPOTENT, analysis_gaps=["上游歧义"])
    ch_def = Chain("b_def", "gw:g", ["gw:g", "svc:ord", "svc:prod"], ["e_gw", "e_p"], IDEMPOTENT)
    ctx2 = _mk_ctx(g2)
    mm2 = {c.id: compute_chain(c, g2) for c in (ch_poss, ch_def)}
    fs2 = evaluate_rules(ctx2, [ch_poss, ch_def], mm2)
    mlr = [f for f in fs2 if f.rule == "MULTI_LAYER_RETRY"]
    assert len(mlr) == 1
    assert mlr[0].certainty == "DEFINITE"
    assert mlr[0].gate_eligible is True
    assert not mlr[0].message.startswith("待核实的候选风险：")
    assert mlr[0].assumptions == []


# ==================== P0-3: MyBatis UNBOUNDED_WAIT 与 has_dep 精度 ====================
def test_p0_3_mybatis_starter_triggers_unbounded_wait_and_pom_scoping(work_tmp):
    # 1. 引入 mybatis-spring-boot-starter 且未配 default-statement-timeout -> UNBOUNDED_WAIT (POSSIBLE, gate_eligible=False)
    repo = work_tmp / "mb-repo"
    _write(
        repo,
        "svc/pom.xml",
        "<project><artifactId>svc</artifactId><dependencies>"
        "<dependency><groupId>org.mybatis.spring.boot</groupId><artifactId>mybatis-spring-boot-starter</artifactId></dependency>"
        "</dependencies></project>",
    )
    _write(
        repo,
        "svc/src/main/resources/application.yml",
        "spring:\n  application: {name: svc}\n  datasource:\n    url: jdbc:mysql://localhost/db\n    hikari: {connection-timeout: 1000}\n",
    )
    res = run_scan(repo, deterministic=True)
    uw = [f for f in res.findings if f.rule == "UNBOUNDED_WAIT"]
    assert len(uw) == 1
    assert uw[0].certainty == "POSSIBLE"
    assert uw[0].severity == "MED"
    assert uw[0].gate_eligible is False
    assert "mybatis.default-statement-timeout" in uw[0].message

    # 2. <dependencyManagement> 声明 gateway 不误判为网关；<exclusions> 排除 mybatis 不误判为 MyBatis
    pom_mgmt = (
        "<project><groupId>demo</groupId><artifactId>app</artifactId><version>1.0</version>"
        "<dependencyManagement><dependencies>"
        "<dependency><groupId>org.springframework.cloud</groupId><artifactId>spring-cloud-starter-gateway</artifactId><version>4.1.0</version></dependency>"
        "</dependencies></dependencyManagement>"
        "<dependencies>"
        "<dependency><groupId>demo</groupId><artifactId>other</artifactId><version>1.0</version>"
        "<exclusions><exclusion><groupId>org.mybatis</groupId><artifactId>mybatis</artifactId></exclusion></exclusions>"
        "</dependency></dependencies></project>"
    )
    assert has_dep(pom_mgmt, "spring-cloud-starter-gateway") is False
    assert has_dep(pom_mgmt, "mybatis") is False
    idx = MavenIndex([Module(work_tmp, "app", pom_mgmt, work_tmp)])
    assert idx.has_dependency("app", {"spring-cloud-starter-gateway"}) is False
    assert idx.has_dependency("app", {"mybatis"}, prefixes=("mybatis-",)) is False


# ==================== P0-4: Git 选项注入防御与负超时拦截 ====================
def test_p0_4_diff_rejects_option_injection_and_negative_timeouts(work_tmp):
    repo = work_tmp / "git-sec"
    _write(repo, "svc/src/main/resources/application.yml", "spring:\n  application: {name: svc}\n")
    for cmd in (["init"], ["config", "user.email", "t@e.com"], ["config", "user.name", "t"], ["add", "."], ["commit", "-m", "init"]):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True, capture_output=True)

    for bad_ref in ("-h", "--all", "--end-of-options", "HEAD\n--all"):
        with pytest.raises(DiffError):
            run_diff(repo, bad_ref)
        assert cli_main(["diff", str(repo), "--base", bad_ref]) == 3

    # 非法负超时返回 UNKNOWN 并记 PARSE_ERROR
    ctx = _mk_ctx(Graph())
    ev = Evidence("application.yml", 5, "read-timeout", "-500")
    tv = resolve_time(ctx, Resolved("-500", SourceKind.EXPLICIT, ev), "int_ms")
    assert tv.source == SourceKind.UNKNOWN
    assert tv.interval.lo == 0 and tv.interval.has_inf
    assert any(u.kind == "PARSE_ERROR" and "负超时" in u.message for u in ctx.unresolved)

    # Gateway 全局 httpclient.response-timeout: -1 -> UNBOUNDED + 触发 UNBOUNDED_WAIT
    gw_repo = work_tmp / "gw-neg"
    _write(
        gw_repo,
        "gw/src/main/resources/application.yml",
        """spring:
  application: {name: gw}
  cloud:
    gateway:
      httpclient:
        connect-timeout: 500
        response-timeout: -1
      routes:
        - id: r1
          uri: lb://order
          predicates: [Path=/api/**]
""",
    )
    _write(gw_repo, "order/src/main/resources/application.yml", "spring:\n  application: {name: order}\n")
    res = run_scan(gw_repo, deterministic=True)
    gw_edge = next(e for e in res.ctx.graph.edges.values() if e.kind == "GW_SVC")
    assert gw_edge.timeout.read.source == SourceKind.UNBOUNDED
    assert any(f.rule == "UNBOUNDED_WAIT" and f.severity == "HIGH" and f.certainty == "DEFINITE" for f in res.findings)


# ==================== P1-1: Resilience4j 抖动、上限、接口/record 与 ASYNC_RETURNS ====================
def test_p1_1_resilience4j_jitter_maxw_async_and_interface_annotations(work_tmp):
    repo = work_tmp / "r4j-p1"
    _write(
        repo,
        "order/src/main/resources/application.yml",
        """spring:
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
        max-attempts: 3
        wait-duration: 500ms
        enable-exponential-backoff: true
        exponential-backoff-multiplier: 2
        exponential-max-wait-duration: 1000ms
        enable-randomized-wait: true
        randomized-wait-factor: 0.5
      badMult:
        max-attempts: 3
        wait-duration: 100ms
        enable-exponential-backoff: true
        exponential-backoff-multiplier: NaN
  timelimiter:
    instances:
      tl1: {timeout-duration: 300ms}
""",
    )
    _write(
        repo,
        "order/src/main/java/demo/App.java",
        """package demo;
import io.github.resilience4j.retry.annotation.Retry;
import io.github.resilience4j.timelimiter.annotation.TimeLimiter;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.Future;
import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.stereotype.Service;
import org.springframework.web.bind.annotation.GetMapping;

class FutureOrderDto {}

@FeignClient(name = "prod")
interface ProdClient {
    @Retry(name = "prod")
    @GetMapping("/iface")
    String ifaceCall();

    @GetMapping("/sync")
    FutureOrderDto syncDto();

    @GetMapping("/bare")
    Future<String> bareFuture();

    @GetMapping("/async")
    CompletableFuture<String> asyncOk();
}

@Service
record OrderRec(ProdClient client) {
    @TimeLimiter(name = "tl1")
    public FutureOrderDto callSyncDto() { return client.syncDto(); }

    @TimeLimiter(name = "tl1")
    public Future<String> callBareFuture() { return client.bareFuture(); }

    @TimeLimiter(name = "tl1")
    public CompletableFuture<String> callAsyncOk() { return client.asyncOk(); }
}
""",
    )
    _write(repo, "prod/src/main/resources/application.yml", "spring:\n  application: {name: prod}\n")
    res = run_scan(repo, deterministic=True)

    # 1. 接口级 @Retry 挂载成功，抖动区间 [250, 750] 与 maxWaitDuration 裁剪 [500, 1000]
    iface_edge = next(e for e in res.ctx.graph.edges.values() if "ProdClient.ifaceCall" in e.id)
    rp = iface_edge.retries[0]
    assert len(rp.backoff_ms) == 2
    assert (rp.backoff_ms[0].lo, rp.backoff_ms[0].hi) == (250.0, 750.0)
    assert (rp.backoff_ms[1].lo, rp.backoff_ms[1].hi) == (500.0, 1000.0)

    # 2. FutureOrderDto 与裸 Future 触发 INEFFECTIVE_TIMELIMITER；CompletableFuture 生效不误报
    ineff = [f for f in res.findings if f.rule == "INEFFECTIVE_TIMELIMITER"]
    ineff_msgs = " | ".join(f.message for f in ineff)
    assert "callSyncDto" in ineff_msgs
    assert "callBareFuture" in ineff_msgs
    assert "callAsyncOk" not in ineff_msgs

    # 3. NaN 倍率被拦截并附带 svc:order impact
    assert any(u.kind == "DYNAMIC_CODE" and "NaN" in u.message and u.impact == "svc:order" for u in res.ctx.unresolved)


# ==================== P1-2: diff 墙钟上界、lo 恶化与 REMOVED_CHAIN ====================
def test_p1_2_diff_tracks_user_worst_wall_lo_worsening_and_removed_chain(work_tmp):
    repo = work_tmp / "diff-wall"
    _write(
        repo,
        "gw/src/main/resources/application.yml",
        """spring:
  application: {name: gw}
  cloud:
    gateway:
      httpclient: {connect-timeout: 500, response-timeout: 2s}
      routes:
        - id: r1
          uri: lb://order
          predicates: [Path=/api/orders/**]
        - id: r2
          uri: lb://other
          predicates: [Path=/api/other/**]
""",
    )
    _write(repo, "order/src/main/resources/application.yml", "spring:\n  application: {name: order}\n")
    _write(repo, "other/src/main/resources/application.yml", "spring:\n  application: {name: other}\n")
    for cmd in (["init"], ["config", "user.email", "t@e.com"], ["config", "user.name", "t"], ["add", "."], ["commit", "-m", "base"]):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True, capture_output=True)

    # 修改 connect-timeout 500 -> 25000 且删除 r2 路由
    _write(
        repo,
        "gw/src/main/resources/application.yml",
        """spring:
  application: {name: gw}
  cloud:
    gateway:
      httpclient: {connect-timeout: 25000, response-timeout: 2s}
      routes:
        - id: r1
          uri: lb://order
          predicates: [Path=/api/orders/**]
""",
    )
    data, md, code = run_diff(repo, "HEAD", slo_ms=3000, deterministic=True)
    assert code == 2
    assert data["slo_breached"] is True
    assert any(d["status"] == "CHANGED" and "2500 ms -> 27000 ms" in d["user_worst_wall"] for d in data["chain_deltas"])
    assert any(d["status"] == "REMOVED_CHAIN" and "other" in d["path"] for d in data["chain_deltas"])
    assert "墙钟上界" in md

    # 单元验证 lo 恶化：[2000, 5000] -> [5000, 5000] (slo=3000) 触发 slo_breached=True
    from dda.diff import _compare_results
    from dda.model import ChainMetrics
    from dda.pipeline import ScanResult

    g = Graph()
    g.add_node(Node("gw:g", "GW", "g"))
    g.add_node(Node("svc:a", "SVC", "a"))
    g.add_edge(Edge("e1", "gw:g", "svc:a", "GW_SVC", "r1",
                    timeout=TimeoutPolicy(connect=TimeValue(Interval.exact(100), SourceKind.EXPLICIT),
                                          read=TimeValue(Interval.exact(5000), SourceKind.EXPLICIT))))
    ch = Chain("c1", "gw:g", ["gw:g", "svc:a"], ["e1"], IDEMPOTENT)
    ctx_b, ctx_h = _mk_ctx(g), _mk_ctx(g)
    cm_b = ChainMetrics("c1", Interval(2000, 5000), Interval.ONE, [], Interval.ZERO, 1.0, [], user_worst_wall=Interval(2000, 5000))
    cm_h = ChainMetrics("c1", Interval(5000, 5000), Interval.ONE, [], Interval.ZERO, 1.0, [], user_worst_wall=Interval(5000, 5000))
    sr_b = ScanResult(ctx_b, "default", [ch], {"c1": cm_b}, [], None, 0, 0, {}, "")
    sr_h = ScanResult(ctx_h, "default", [ch], {"c1": cm_h}, [], None, 0, 0, {}, "")
    d_lo, _, code_lo = _compare_results("HEAD", "0" * 40, [], sr_b, sr_h, slo_ms=3000, fail_on="high")
    assert d_lo["slo_breached"] is True
    assert code_lo == 2


# ==================== P1-3: 混合方法链保留上游缺口与嵌套正则路径 ====================
def test_p1_3_chains_preserve_upstream_gaps_across_mixed_methods_and_nested_regex_path():
    from dda.chains import _path_matches, build_chains
    from dda.model import Endpoint

    assert _path_matches("/orders/{id:[0-9]{1,5}}", "/orders/123") is True
    assert _path_matches("/orders/{id:[0-9]{1,5}}", "/orders/123/extra") is False

    g = Graph()
    g.add_node(Node("fe:web", "FE", "web"))
    g.add_node(Node("gw:gw", "GW", "gw"))
    g.add_node(Node("svc:ord", "SVC", "ord"))
    g.add_node(Node("svc:prod", "SVC", "prod"))
    g.add_edge(Edge("e_fe", "fe:web", "gw:gw", "FE_GW", "api", endpoints=[Endpoint("GET", "/api/orders")]))
    g.add_edge(Edge("e_r1", "gw:gw", "svc:ord", "GW_SVC", "r1", endpoints=[Endpoint(None, "/api/**")]))
    g.add_edge(Edge("e_r2", "gw:gw", "svc:ord", "GW_SVC", "r2", endpoints=[Endpoint(None, "/api/orders/**")]))
    g.add_edge(Edge("e_post", "svc:ord", "svc:prod", "FEIGN", "ProdClient", endpoints=[Endpoint("POST", "/items")]))

    chains, _ = build_chains(g)
    idem_chains = [c for c in chains if c.method_class == IDEMPOTENT]
    assert idem_chains
    # GET 入口可触发下游 POST，完整链仍须保留上游多路由歧义。
    for c in idem_chains:
        assert c.edges[-2] in ("e_r1", "e_r2")
        assert c.edges[-1] == "e_post"
        assert any("多个网关路由" in gap for gap in c.analysis_gaps)


# ==================== P1-4: 前端有限解释器 6 项语义与解析修复 ====================
def test_p1_4_frontend_interpreter_semantics_and_parsing(work_tmp):
    _write(
        work_tmp,
        "api/src/main/resources/application.yml",
        "spring:\n  application: {name: backend}\nserver: {port: 8899}\n",
    )
    _write(
        work_tmp,
        "web/package.json",
        '{"name":"web","dependencies":{"axios":"1","vue":"3"}}',
    )
    # 含注释和尾逗号的 JSONC tsconfig.json
    _write(
        work_tmp,
        "web/tsconfig.json",
        """{
  // JSONC 注释
  "compilerOptions": {
    "baseUrl": ".",
    "paths": {
      "@/*": ["src/*"],
    },
  },
}
""",
    )
    # 跨文件默认 axios.defaults.timeout + 无参 axios.create() + 目录 index.tsx + 命名空间导入
    _write(
        work_tmp,
        "web/src/init.ts",
        "import * as axios from 'axios';\naxios.defaults.timeout = 4200;\n",
    )
    _write(
        work_tmp,
        "web/src/lib/index.tsx",
        "import axios from 'axios';\nexport const bare = axios.create();\nexport const VER = 1;\n",
    )
    _write(
        work_tmp,
        "web/src/view.vue",
        """<script lang="tsx">
import axios from 'axios';
import { bare, VER } from '@/lib';
const ok = Math.min();
const ok2 = Math.max(true, 100);
if (0) {
  bare.get('http://localhost:8899/dead');
}
export async function run() {
  try {
    await axios.get(`http://localhost:8899/api/v${VER}/orders`);
  } finally {
    await bare.post('http://localhost:8899/api/audit', {}, { timeout: 1500 });
  }
  return <div class="box">ok</div>;
}
</script>
""",
    )
    res = run_scan(work_tmp, deterministic=True)
    assert not any(u.kind == "IMPORT_CONFIG" for u in res.ctx.unresolved)
    assert not any(u.kind == "PARSE_ERROR" for u in res.ctx.unresolved)
    edges = {ep.path: e for e in res.ctx.graph.edges.values() for ep in e.endpoints}
    assert "/dead" not in edges
    assert "/api/v1/orders" in edges
    assert edges["/api/v1/orders"].timeout.total_per_attempt.interval.hi == 4200
    assert "/api/audit" in edges
    assert edges["/api/audit"].timeout.total_per_attempt.interval.hi == 1500


# ==================== P1-5: shared_deadline 不截断外层循环、Method 过滤、统计对齐 ====================
def test_p1_5_frontend_outer_loop_not_truncated_method_filter_and_stats(work_tmp):
    _write(
        work_tmp,
        "gw/src/main/resources/application.yml",
        """server: {port: 8080}
spring:
  application: {name: gw}
  cloud:
    gateway:
      httpclient: {connect-timeout: 500, response-timeout: 10s}
      routes:
        - id: get-only
          uri: lb://order
          predicates:
            - Path=/api/orders/**
            - Method=GET
""",
    )
    _write(work_tmp, "order/src/main/resources/application.yml", "spring:\n  application: {name: order}\n")
    _write(work_tmp, "web/package.json", '{"name":"web","dependencies":{"axios":"1","axios-retry":"4"}}')
    _write(
        work_tmp,
        "web/src/api.ts",
        """import axios from 'axios';
import axiosRetry from 'axios-retry';
const api = axios.create({ baseURL: 'http://localhost:8080', timeout: 5000 });
axiosRetry(api, { retries: 2, retryDelay: () => 0, shouldResetTimeout: false });
export async function looped() {
  for (let i = 0; i < 3; i++) {
    try { return await api.get('/api/orders/1'); }
    catch (e) { if (i >= 2) throw e; }
  }
}
const relApi = axios.create({ baseURL: '/api', timeout: 2000 });
relApi.get('/orders/list');
relApi.post('/orders/create', {});
""",
    )
    res = run_scan(work_tmp, deterministic=True)
    # 1. 外层 3 次循环 × 内层 axios-retry 共享 5000ms = 15000ms
    loop_chain = next(
        c for c in res.chains
        if any("/api/orders/1" in ep.path for ep in res.ctx.graph.edges[c.edges[0]].endpoints)
        and c.method_class == IDEMPOTENT
    )
    assert res.metrics_map[loop_chain.id].user_worst.hi == 15000

    # 2. 相对路径 GET 匹配 Method=GET 路由为 INFERRED；POST 不应误绑该 GET 路由
    rel_edges = {
        (ep.method, ep.path): e
        for e in res.ctx.graph.edges.values()
        if e.kind in ("FE_GW", "FE_SVC")
        for ep in e.endpoints
    }
    assert rel_edges[("GET", "/api/orders/list")].binding_status == "INFERRED"
    assert rel_edges[("POST", "/api/orders/create")].binding_status == "UNKNOWN"

    # 3. report.json 统计口径一致
    cov = res.json_data["coverage"]
    assert cov["frontend_requests"]["inferred"] == cov["inferred_bindings"]
    assert cov["frontend_requests"]["unknown_targets"] == cov["unknown_bindings"]


# ==================== P1-6: Profile 表达式、未闭合占位符、YAML Null/合并键、resources/config ====================
def test_p1_6_profile_expr_unclosed_placeholder_yaml_null_merge_and_config_dir(work_tmp):
    from dda.loaders import load_yaml
    from dda.props import PropertySet, _profile_match, build_property_set

    assert _profile_match("prod & cloud", ["prod", "cloud"]) is True
    assert _profile_match("prod & cloud", ["prod"]) is False
    assert _profile_match("(prod | stage) & !local", ["stage"]) is True
    assert _profile_match("(prod | stage) & !local", ["stage", "local"]) is False
    assert _profile_match("!dev,!test", ["dev"]) is False
    assert _profile_match("!dev,!test", ["prod"]) is True

    ps = PropertySet("demo")
    val, kind, note = ps.resolve_placeholders("abc${FOO")
    assert kind == SourceKind.UNKNOWN and "未闭合" in note

    facts, _ = load_yaml(
        "base: &base\n  connect: 300\n  read: 1000\n"
        "child:\n  <<: *base\n  read: 2000\n"
        "n1: Null\nn2: NULL\n",
        "application.yml",
    )
    by_k = {f.key: f.value for f in facts}
    assert by_k["child.connect"] == "300"
    assert by_k["child.read"] == "2000"
    assert by_k["n1"] == "" and by_k["n2"] == ""

    res_dir = work_tmp / "src/main/resources"
    _write(work_tmp, "src/main/resources/application.yml", "demo:\n  timeout: 1000\n")
    _write(work_tmp, "src/main/resources/config/application.yml", "demo:\n  timeout: 2500\n")
    ps2, _, _, _, _ = build_property_set("demo", res_dir, work_tmp, None, [], {})
    assert ps2.get("demo.timeout").value == "2500"


# ==================== P1-7: Gateway 简写占位符与 Feign 注解/Bean 边界 ====================
def test_p1_7_gateway_shorthand_placeholder_and_feign_multimethod_never_retry(work_tmp):
    repo = work_tmp / "gw-feign-p1"
    _write(
        repo,
        "gw/src/main/resources/application.yml",
        """spring:
  application: {name: gw}
  cloud:
    gateway:
      httpclient: {connect-timeout: 500, response-timeout: 3s}
      routes:
        - id: r1
          uri: lb://order
          predicates: [Path=/api/**]
          filters:
            - Retry=${GW_RETRIES}
""",
    )
    _write(
        repo,
        "order/src/main/resources/application.yml",
        """spring:
  application: {name: order}
feign:
  client:
    default-to-properties: false
    config:
      default: {connect-timeout: 200, read-timeout: 1000}
""",
    )
    _write(
        repo,
        "order/src/main/java/demo/App.java",
        """package demo;
import feign.Retryer;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.cloud.openfeign.EnableFeignClients;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestMethod;

@Configuration
class GlobalCfg {
    @Bean
    public Retryer globalRetryer() { return new Retryer.Default(100, 500, 3); }
}

class ClientNoRetryCfg {
    @Bean
    public Retryer noRetry() { return Retryer.NEVER_RETRY; }
    // 非 @Bean 普通方法不应被识别
    public Retryer helperOnly() { return new Retryer.Default(100, 500, 5); }
}

@FeignClient(name = "prod", configuration = ClientNoRetryCfg.class)
@RequestMapping("/v1")
interface ProdClient {
    @RequestMapping(value = "/items", method = {RequestMethod.GET, RequestMethod.POST})
    String mutate();
}

@EnableFeignClients(clients = ProdClient.class)
class Consumer {
    private final ProdClient client;
    Consumer(ProdClient client) { this.client = client; }
    void go() { client.mutate(); }
}
""",
    )
    _write(repo, "prod/src/main/resources/application.yml", "spring:\n  application: {name: prod}\n")
    res = run_scan(repo, deterministic=True)

    # 1. Gateway Retry=${GW_RETRIES} 不回退默认 3 次，而是 UNKNOWN [1, inf]
    gw_edge = next(e for e in res.ctx.graph.edges.values() if e.kind == "GW_SVC")
    assert gw_edge.retries[0].source == SourceKind.UNKNOWN
    assert gw_edge.retries[0].attempts.has_inf

    # 2. Feign 类级 @RequestMapping + 多方法数组同时生成 GET/POST；NEVER_RETRY 覆盖全局 Retryer.Default；旧前缀 default-to-properties 识别
    f_edge = next(e for e in res.ctx.graph.edges.values() if e.kind == "FEIGN")
    ep_labels = {ep.label for ep in f_edge.endpoints}
    assert "GET /v1/items" in ep_labels and "POST /v1/items" in ep_labels
    assert f_edge.retries == []
    assert any("default-to-properties" in gap for gap in f_edge.analysis_gaps)


# ==================== P1-8: Maven 仓内 BOM 与 JavaIndex 接收者/常量修复 ====================
def test_p1_8_maven_inrepo_bom_and_java_index_injection_fixes(work_tmp):
    repo = work_tmp / "bom-java"
    _write(
        repo,
        "bom/pom.xml",
        """<project>
  <groupId>com.demo</groupId><artifactId>demo-bom</artifactId><version>1.0.0</version><packaging>pom</packaging>
  <dependencyManagement><dependencies>
    <dependency><groupId>com.demo</groupId><artifactId>shared-api</artifactId><version>1.0.0</version></dependency>
  </dependencies></dependencyManagement>
</project>""",
    )
    _write(
        repo,
        "shared-api/pom.xml",
        "<project><groupId>com.demo</groupId><artifactId>shared-api</artifactId><version>1.0.0</version></project>",
    )
    _write(
        repo,
        "shared-api/src/main/java/com/demo/api/InvClient.java",
        """package com.demo.api;
import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.web.bind.annotation.GetMapping;
@FeignClient(name = "inv")
public interface InvClient { @GetMapping("/stock") String stock(); }
""",
    )
    _write(
        repo,
        "order/pom.xml",
        """<project>
  <groupId>com.demo</groupId><artifactId>order</artifactId><version>1.0.0</version>
  <dependencyManagement><dependencies>
    <dependency><groupId>com.demo</groupId><artifactId>demo-bom</artifactId><version>1.0.0</version><type>pom</type><scope>import</scope></dependency>
  </dependencies></dependencyManagement>
  <dependencies>
    <dependency><groupId>com.demo</groupId><artifactId>shared-api</artifactId></dependency>
  </dependencies>
</project>""",
    )
    _write(repo, "order/src/main/resources/application.yml", "spring:\n  application: {name: order}\n")
    _write(
        repo,
        "order/src/main/java/com/demo/order/OrderApp.java",
        """package com.demo.order;
import com.demo.api.InvClient;
import lombok.RequiredArgsConstructor;
import org.springframework.cloud.openfeign.EnableFeignClients;

class Constants { public static final String PKG = "com.demo.api"; }

@EnableFeignClients(basePackages = Constants.PKG)
public class OrderApp {}

@RequiredArgsConstructor
class LombokSvc {
    private static final InvClient STATIC_CONST = null;
    private InvClient finalNamedField;
}

class NoThisCtor {
    private InvClient client;
    NoThisCtor(InvClient invClient) { client = invClient; }
    String check() { return client.stock(); }
}
""",
    )
    _write(repo, "inv/src/main/resources/application.yml", "spring:\n  application: {name: inv}\n")
    res = run_scan(repo, deterministic=True)
    # BOM 解析使 shared-api 可见，常量 basePackages + 无 this. 构造注入使绑定 RESOLVED
    f_edge = next(e for e in res.ctx.graph.edges.values() if e.kind == "FEIGN")
    assert f_edge.binding_status == "RESOLVED"
    assert f_edge.callee == "svc:inv"

    # LombokSvc 中的 static final 与字段名含 final 但非 final 修饰符的字段均不应被误判为注入字段
    order_svc = res.ctx.services["order"]
    jf = next(f for f in res.ctx.java_index.files["order"] if f.rel.endswith("OrderApp.java"))
    lombok_t = next(t for t in jf.types() if t.name == "LombokSvc")
    fields = res.ctx.java_index.receiver_fields(jf, lombok_t, res.ctx.java_index.visible_types(order_svc.module))
    assert fields == {}


# ==================== P1-9: _backoff_sum 无穷下界与共享预算截断总退避 ====================
def test_p1_9_backoff_sum_inf_lower_bound_and_deadline_truncates_backoff():
    from dda.calculator import _backoff_sum
    from dda.interval import INF

    rp = RetryPolicy("r", Interval(INF, INF), [Interval(0.0, 100.0)], False, False, None, "LOW", SourceKind.UNKNOWN)
    b = _backoff_sum(rp, Interval(INF, INF))
    assert b.lo == 0.0 and b.hi == INF

    g = Graph()
    g.add_node(Node("fe:w", "FE", "w"))
    g.add_node(Node("svc:a", "SVC", "a"))
    g.add_edge(
        Edge(
            "e1",
            "fe:w",
            "svc:a",
            "FE_SVC",
            "api",
            timeout=TimeoutPolicy(
                total_per_attempt=TimeValue(Interval.exact(1000), SourceKind.EXPLICIT),
                total_deadline=TimeValue(Interval.exact(1000), SourceKind.EXPLICIT),
            ),
            retries=[
                RetryPolicy("axios-retry", Interval.exact(4), [Interval.exact(1000)] * 3, False, False, None, "HIGH", SourceKind.EXPLICIT)
            ],
        )
    )
    cm = compute_chain(Chain("c1", "fe:w", ["fe:w", "svc:a"], ["e1"], IDEMPOTENT), g)
    assert cm.edges[0].observed.hi == 1000
    assert cm.edges[0].backoff_total.hi == 1000


# ==================== P1-10: monorepo 前端、同名隔离、all-profiles 与 extra-config ====================
def test_p1_10_monorepo_frontends_all_profiles_unknown_and_dump_stage_guard(work_tmp, monkeypatch):
    repo = work_tmp / "mono"
    _write(repo, "package.json", '{"name":"root","workspaces":["apps/*"],"dependencies":{"axios":"1"}}')
    _write(repo, "apps/a/package.json", '{"name":"web"}')
    _write(repo, "apps/a/pages/index.ts", "import axios from 'axios';\naxios.create({timeout: 1000}).get('http://localhost:9001/a');\n")
    _write(repo, "apps/b/package.json", '{"name":"web"}')
    _write(repo, "apps/b/src/index.ts", "import axios from 'axios';\naxios.create({timeout: 2000}).get('http://localhost:9001/b');\n")
    # 后端服务仅在 --extra-config 中声明 spring.application.name
    _write(repo, "svc/pom.xml", "<project><artifactId>svc</artifactId></project>")
    _write(repo, "svc/src/main/resources/application.yml", "server: {port: 9001}\n")
    ext_cfg = work_tmp / "ext/svc.yml"
    _write(work_tmp, "ext/svc.yml", "spring:\n  application: {name: svc}\n")

    res = run_scan(repo, extra_configs=[ext_cfg], deterministic=True)
    fe_nodes = [n for n in res.ctx.graph.nodes.values() if n.kind == "FE"]
    assert len(fe_nodes) == 2
    assert len({n.id for n in fe_nodes}) == 2
    assert all("@" in n.id for n in fe_nodes)
    assert "svc" in res.ctx.services

    # --all-profiles 区分 UNKNOWN ([0, inf]) 与 UNBOUNDED ([inf, inf])
    repo_unk = work_tmp / "unk-prof"
    _write(
        repo_unk,
        "gw/src/main/resources/application.yml",
        """spring:
  application: {name: gw}
  cloud:
    gateway:
      httpclient:
        connect-timeout: 500
        response-timeout: "${UNKNOWN_RESP}"
      routes:
        - id: r1
          uri: lb://order
          predicates: [Path=/api/**]
""",
    )
    _write(repo_unk, "order/src/main/resources/application.yml", "spring:\n  application: {name: order}\n")
    out_all = work_tmp / "out-all"
    cli_main(["scan", str(repo_unk), "--all-profiles", "--deterministic", "--out", str(out_all)])
    import json
    comp = json.loads((out_all / "report.json").read_text(encoding="utf-8"))["profile_comparison"]
    assert comp[0]["max_user_worst"] != "无上限"
    assert "未知上界" in comp[0]["max_user_worst"]

    # diff --dump-stage 与 scan --all-profiles --dump-stage 均返回参数错误 3
    assert cli_main(["diff", str(repo_unk), "--base", "HEAD", "--dump-stage", "graph"]) == 3
    assert cli_main(["scan", str(repo_unk), "--all-profiles", "--dump-stage", "graph"]) == 3

    # 语言包版本校验生效
    from importlib.metadata import version as real_version
    monkeypatch.setattr("dda.pipeline.version", lambda name: "0.0.1" if name == "tree-sitter-java" else real_version(name))
    with pytest.raises(ValueError, match="tree-sitter-java"):
        run_scan(repo_unk)


# ==================== P1-11: check_env.py 预发布版本与 ~= / 非法约束 ====================
def test_p1_11_check_env_prerelease_compatible_and_invalid_spec():
    import importlib.util

    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location("check_env_p1_11", root / "scripts/check_env.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert mod._satisfies("0.26.1a1", "==0.26.1") is False
    assert mod._satisfies("0.26.1rc1", ">=0.26.1") is False
    assert mod._satisfies("0.26.1", "==0.26.1") is True
    assert mod._satisfies("0.26.1", "~=0.26") is True
    assert mod._satisfies("0.27.0", "~=0.26") is True
    assert mod._satisfies("99.0.0", "~=0.26") is False
    assert mod._satisfies("0.26.1", "~=0.26.0") is True
    assert mod._satisfies("0.27.0", "~=0.26.0") is False
    assert mod._satisfies("1.0.0", "??1.0") is False


# ==================== P2-1 ~ P2-7 回归测试 ====================
def test_p2_1_frontend_overrides_active_and_defaults_docs_sync(work_tmp):
    # 1. 前端单次覆盖 timeout 写入 ctx.frontend_overrides 并在 report.md 渲染 [FRONTEND_OVERRIDE]
    _write(work_tmp, "web/package.json", '{"name":"web","dependencies":{"axios":"1"}}')
    _write(
        work_tmp,
        "web/src/api.ts",
        "import axios from 'axios';\nconst api = axios.create({ timeout: 2000 });\napi.post('/upload', {}, { timeout: 15000 });\n",
    )
    res = run_scan(work_tmp, deterministic=True)
    assert res.ctx.frontend_overrides
    assert "[FRONTEND_OVERRIDE]" in res.markdown

    # 2. defaults.json 与 references/defaults.md 全部 ID 及 status 100% 一致
    import json

    repo_root = Path(__file__).resolve().parents[2]
    items = json.loads((repo_root / "scripts/dda/data/defaults.json").read_text(encoding="utf-8"))
    md_text = (repo_root / "references/defaults.md").read_text(encoding="utf-8")
    md_rows: dict[str, str] = {}
    for line in md_text.splitlines():
        m = re.match(r"^\|\s*`([^`]+)`\s*\|[^|]+\|[^|]+\|\s*(corroborated|unverified)\s*\|", line)
        if m:
            md_rows[m.group(1)] = m.group(2)
    json_rows = {item["id"]: item["status"] for item in items}
    assert md_rows == json_rows


def test_p2_2_unit_suspicious_binds_edge_and_loadbalancer_hystrix_per_client(work_tmp):
    # 1. UNIT_SUSPICIOUS 携带 edge_ids 并支持按边抑制
    repo = work_tmp / "unit-edge"
    _write(
        repo,
        "order/src/main/resources/application.yml",
        """spring:
  application: {name: order}
  cloud:
    openfeign:
      client:
        config:
          default: {connect-timeout: 5, read-timeout: 1000}
""",
    )
    _write(
        repo,
        "order/src/main/java/demo/C.java",
        """package demo;
import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.web.bind.annotation.GetMapping;
@FeignClient(name = "prod")
interface ProdClient { @GetMapping("/p") String p(); }
""",
    )
    _write(repo, "prod/src/main/resources/application.yml", "spring:\n  application: {name: prod}\n")
    _write(repo, ".dda.yml", "suppress:\n  - rule: UNIT_SUSPICIOUS\n    edge: ProdClient\n    reason: 已核对单位\n")
    res = run_scan(repo, deterministic=True)
    us = [f for f in res.findings if f.rule == "UNIT_SUSPICIOUS"]
    assert len(us) == 1
    assert us[0].edge_ids and "ProdClient" in us[0].edge_ids[0]
    assert us[0].suppressed is True

    # 2. LoadBalancer 识别父 POM 继承的 spring-retry、保留 PLACEHOLDER_DEFAULT，并支持客户端级 Hystrix 命令键
    repo_lb = work_tmp / "lb-hystrix"
    _write(
        repo_lb,
        "pom.xml",
        "<project><groupId>com.demo</groupId><artifactId>parent</artifactId><version>1.0.0</version><packaging>pom</packaging>"
        "<dependencies><dependency><groupId>org.springframework.retry</groupId><artifactId>spring-retry</artifactId><version>2.0.0</version></dependency></dependencies></project>",
    )
    _write(
        repo_lb,
        "order/pom.xml",
        "<project><parent><groupId>com.demo</groupId><artifactId>parent</artifactId><version>1.0.0</version></parent><artifactId>order</artifactId></project>",
    )
    _write(
        repo_lb,
        "order/src/main/resources/application.yml",
        """spring:
  application: {name: order}
  cloud:
    openfeign:
      client:
        config:
          default: {connect-timeout: 200, read-timeout: 2000}
    loadbalancer:
      retry:
        max-retries-on-same-service-instance: "${LB_SAME:1}"
        max-retries-on-next-service-instance: 0
feign:
  hystrix: {enabled: true}
hystrix:
  command:
    default:
      execution: {isolation: {thread: {timeoutInMilliseconds: 5000}}}
    ProdClient:
      execution: {isolation: {thread: {timeoutInMilliseconds: 800}}}
""",
    )
    _write(
        repo_lb,
        "order/src/main/java/demo/C.java",
        """package demo;
import org.springframework.cloud.openfeign.FeignClient;
import org.springframework.web.bind.annotation.GetMapping;
@FeignClient(name = "prod")
interface ProdClient { @GetMapping("/p") String p(); }
""",
    )
    _write(repo_lb, "prod/src/main/resources/application.yml", "spring:\n  application: {name: prod}\n")
    res_lb = run_scan(repo_lb, deterministic=True)
    f_edge = next(e for e in res_lb.ctx.graph.edges.values() if e.kind == "FEIGN")
    lb_rp = next(r for r in f_edge.retries if r.mechanism == "lb-retry")
    assert lb_rp.source == SourceKind.PLACEHOLDER_DEFAULT
    hy_cap = next(tv for lbl, tv in f_edge.extra_caps if lbl == "hystrix-timeout")
    assert (hy_cap.interval.lo, hy_cap.interval.hi) == (800.0, 800.0)


def test_p2_3_config_rejects_malformed_threshold_string(work_tmp):
    from dda.config import load_config

    cfg_file = work_tmp / ".dda.yml"
    cfg_file.write_text('thresholds:\n  amplification: "1.2.3"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="thresholds.amplification"):
        load_config(cfg_file)


def test_p2_4_axios_retry_member_expr_comment_op_and_delay_local_const(work_tmp):
    from dda.extractors.frontend_axios import _parse_axios_retry

    # 1. 成员表达式首参 + 动态配置对象识别，且不被嵌套回调中的 retries 字段干扰
    ctx = _mk_ctx(Graph())
    ev = Evidence("src/api.ts", 10, "axios-retry", "axiosRetry(client.http, opts)")
    rp_dyn = _parse_axios_retry(ctx, "client.http, opts", ev, {})
    assert rp_dyn.source == SourceKind.UNKNOWN and rp_dyn.attempts.has_inf

    rp_nested = _parse_axios_retry(
        ctx,
        "api, { retryCondition: (e) => { const x = { retries: 99 }; return false; } }",
        ev,
        {},
    )
    # 顶层未声明 retries，应取默认 3+1=4 而非嵌套对象里的 99
    assert rp_nested.attempts.hi == 4

    # 2. 循环条件含行内注释 + delay 辅助函数内局部变量声明
    _write(work_tmp, "web/package.json", '{"name":"web","dependencies":{"axios":"1"}}')
    _write(
        work_tmp,
        "web/src/api.ts",
        """import axios from 'axios';
const api = axios.create({ baseURL: 'http://localhost:8080', timeout: 2000 });
function waitBackoff(base) {
  const ms = base * 2;
  return new Promise(resolve => setTimeout(resolve, ms));
}
export async function run() {
  for (let i = 0; i /* inline comment */ < 3; i /* c */ += 1) {
    try { return await api.get('/x'); }
    catch (e) { await waitBackoff(150); }
  }
}
""",
    )
    _write(work_tmp, "svc/src/main/resources/application.yml", "spring:\n  application: {name: svc}\nserver: {port: 8080}\n")
    res = run_scan(work_tmp, deterministic=True)
    fe_edge = next(e for e in res.ctx.graph.edges.values() if e.kind == "FE_SVC")
    assert fe_edge.retries[0].attempts.hi == 3
    assert fe_edge.retries[0].backoff_ms[0] == Interval.exact(300)


def test_p2_5_large_file_guard_and_java_cache_reuse(work_tmp):
    from dda.discover import walk

    repo = work_tmp / "large-guard"
    _write(repo, "web/package.json", '{"name":"web","dependencies":{"axios":"1"}}')
    _write(repo, "web/src/ok.ts", "import axios from 'axios';\naxios.get('http://localhost:9000/ok');\n")
    _write(repo, "web/src/huge.js", "a" * 2048)

    skipped_large: list[str] = []
    _, fronts = walk(repo, [], max_file_bytes=1024, skipped_large_files=skipped_large)
    assert any(p.endswith("huge.js") for p in skipped_large)
    assert all(p.name != "huge.js" for p in fronts[0].src_files)

    # Service.java() 复用 JavaIndex 缓存对象，不重复解析
    repo_j = work_tmp / "java-reuse"
    _write(repo_j, "svc/src/main/resources/application.yml", "spring:\n  application: {name: svc}\n")
    _write(repo_j, "svc/src/main/java/demo/A.java", "package demo;\nclass A {}\n")
    res = run_scan(repo_j, deterministic=True)
    svc = res.ctx.services["svc"]
    assert svc.java(res.ctx.root) == res.ctx.java_index.files[svc.module.rel]
    assert svc.java(res.ctx.root)[0] is res.ctx.java_index.files[svc.module.rel][0]
