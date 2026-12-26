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

    # 2. 先 MED/POSSIBLE 后 MED/DEFINITE 合并：无“待核实的候选风险：”污染且 assumptions == []
    c1_gap = Chain("c_gap", "gw:g", ["gw:g", "svc:ord", "svc:prod"], ["e_gw", "e_p"], IDEMPOTENT, analysis_gaps=["路由歧义"])
    # 降级为 POSSIBLE MED 的 c1_gap 在前，DEFINITE 的 c2 在后（把 c2 也改为 MED/DEFINITE 通过 MULTI_LAYER_RETRY 验证）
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
