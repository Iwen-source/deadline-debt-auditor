"""核心纯逻辑单元测试：units / interval / loaders / props(binding+placeholder+profile) / calculator / solver。"""
from __future__ import annotations

import pytest

from dda.calculator import compute_chain
from dda.graph import Graph, ScanContext
from dda.interval import INF, Interval, compare_exceeds
from dda.loaders import RawFact, load_properties, load_yaml
from dda.model import (
    IDEMPOTENT,
    NON_IDEMPOTENT,
    Chain,
    Edge,
    Endpoint,
    Node,
    RetryPolicy,
    SourceKind,
    TimeoutPolicy,
    TimeValue,
)
from dda.props import PropertySet, build_property_set, norm_key
from dda.solver import solve_for_chains
from dda.units import UnitError, parse_bool, parse_duration, parse_value
from dda.discover import VersionInfo
from dda.config import DEFAULTS


# ---------------- units ----------------
def test_units_durations_and_values():
    assert parse_duration("500ms") == (500.0, True)
    assert parse_duration("2s") == (2000.0, True)
    assert parse_duration("1m") == (60000.0, True)
    assert parse_duration("PT2S") == (2000.0, True)
    assert parse_duration("PT0.5S") == (500.0, True)
    assert parse_duration("1500") == (1500.0, False)
    assert parse_value("3", "int_seconds")[0] == 3000.0
    assert parse_value("2000", "int_ms")[0] == 2000.0
    assert parse_value("4", "int_count")[0] == 4.0
    assert parse_bool("true") is True
    assert parse_bool("OFF") is False
    with pytest.raises(UnitError):
        parse_duration("abc")
    with pytest.raises(UnitError):
        parse_value("3.5", "int_count")


# ---------------- interval ----------------
def test_interval_arithmetic_and_compare():
    a = Interval(100, 200, ("e1",))
    b = Interval(50, 80, ("e2",))
    assert (a + b) == Interval(150, 280, ("e1", "e2"))
    assert Interval.exact(2).mul(a) == Interval(200, 400, ("e1",))
    assert Interval.ZERO.mul(Interval.unbounded()) == Interval.ZERO
    assert (a + Interval.unbounded()).has_inf

    assert compare_exceeds(Interval.exact(5500), Interval.exact(4000)) == "DEFINITE"
    assert compare_exceeds(Interval(0, INF), Interval.exact(4000)) == "POSSIBLE"
    assert compare_exceeds(Interval.exact(3000), Interval.exact(4000)) is None
    assert compare_exceeds(Interval.unbounded(), Interval.unbounded()) is None

    z = Interval.exact(5500).zombie_over(Interval.exact(4000))
    assert z.lo == 1500 and z.hi == 1500


# ---------------- binding & placeholders ----------------
def test_relaxed_binding_and_placeholders():
    assert norm_key("spring.cloud.openfeign.client.config.ProductSvc.connect-timeout") == \
           norm_key("spring.cloud.openfeign.client.config.ProductSvc.connectTimeout") == \
           norm_key("spring.cloud.openfeign.client.config.ProductSvc.connect_timeout")
    # map key 大小写区分
    assert norm_key("instances.[ProductA].maxAttempts") != norm_key("instances.[producta].maxAttempts")

    ps = PropertySet("svc", env={"ENV_TO": "2500"})
    ps.put(RawFact("base.to", "1200", "a.yml", 1))
    ps.put(RawFact("ref.ok", "${base.to}", "a.yml", 2))
    ps.put(RawFact("ref.env", "${ENV_TO}", "a.yml", 3))
    ps.put(RawFact("ref.def", "${MISSING:2s}", "a.yml", 4))
    ps.put(RawFact("ref.nest", "${MISSING:${base.to}}", "a.yml", 5))
    ps.put(RawFact("ref.unk", "${NO_DEFAULT}", "a.yml", 6))
    ps.put(RawFact("cyc.a", "${cyc.b}", "a.yml", 7))
    ps.put(RawFact("cyc.b", "${cyc.a}", "a.yml", 8))

    assert ps.get("ref.ok").value == "1200" and ps.get("ref.ok").source == SourceKind.EXPLICIT
    assert ps.get("ref.env").value == "2500"
    assert ps.get("ref.def").value == "2s" and ps.get("ref.def").source == SourceKind.PLACEHOLDER_DEFAULT
    assert ps.get("ref.nest").value == "1200"
    assert ps.get("ref.unk").source == SourceKind.UNKNOWN
    assert ps.get("cyc.a").source == SourceKind.UNKNOWN


# ---------------- loaders & profiles ----------------
def test_yaml_and_properties_loaders_and_profiles(work_tmp):
    res_dir = work_tmp / "src" / "main" / "resources"
    res_dir.mkdir(parents=True)
    yml_text = (
        "spring:\n"
        "  application:\n"
        "    name: demo\n"
        "  profiles:\n"
        "    active: prod\n"
        "demo:\n"
        "  timeout: 1000\n"
        "---\n"
        "spring:\n"
        "  config:\n"
        "    activate:\n"
        "      on-profile: prod\n"
        "demo:\n"
        "  timeout: 2500\n"
    )
    (res_dir / "application.yml").write_text(yml_text, encoding="utf-8")
    (res_dir / "application-prod.properties").write_text(
        "# comment\ndemo.extra = \\\n  3500\n", encoding="utf-8"
    )

    # PyYAML 模式与 fallback 行级模式一致
    f1, deg1 = load_yaml(yml_text, "application.yml", force_fallback=False)
    f2, deg2 = load_yaml(yml_text, "application.yml", force_fallback=True)
    assert not deg1 and deg2
    assert {x.key: (x.value, x.line, x.doc_profile) for x in f1} == \
           {x.key: (x.value, x.line, x.doc_profile) for x in f2}

    pf = load_properties("# c\na.b = 1\\\n2\n", "a.properties")
    assert pf[0].key == "a.b" and pf[0].value == "12" and pf[0].line == 2

    ps, active, _, unres, _ = build_property_set("demo", res_dir, work_tmp, None, [], {})
    assert active == ["prod"]
    assert not unres
    assert ps.get("demo.timeout").value == "2500"
    assert ps.get("demo.extra").value == "3500"

    ps_dev, active_dev, _, _, _ = build_property_set("demo", res_dir, work_tmp, "dev", [], {})
    assert active_dev == ["dev"]
    assert ps_dev.get("demo.timeout").value == "1000"


# ---------------- calculator（手算基准链路 + 多机制嵌套 + 无效 TimeLimiter） ----------------
def test_calculator_section_3_5_and_edge_cases():
    g = Graph()
    g.add_node(Node("fe:web", "FE", "web"))
    g.add_node(Node("gw:gw", "GW", "gw"))
    g.add_node(Node("svc:order", "SVC", "order"))
    g.add_node(Node("svc:prod", "SVC", "prod", resources=["res:prod/db", "res:prod/redis"]))
    g.add_node(Node("res:prod/db", "RES", "prod/db", work=TimeValue(Interval.unbounded(), SourceKind.UNBOUNDED)))
    g.add_node(Node("res:prod/redis", "RES", "prod/redis", work=TimeValue(Interval.exact(2000), SourceKind.PLACEHOLDER_DEFAULT)))

    g.add_edge(Edge(
        id="e_fe_gw", caller="fe:web", callee="gw:gw", kind="FE_GW", client_name="service",
        endpoints=[Endpoint("GET", "/"), Endpoint("POST", "/")],
        timeout=TimeoutPolicy(total_per_attempt=TimeValue(Interval.exact(10000), SourceKind.EXPLICIT)),
        retries=[RetryPolicy("axios-retry", Interval.exact(2), [], False, False, {"GET"}, "HIGH", SourceKind.EXPLICIT, order=10)],
    ))
    g.add_edge(Edge(
        id="e_gw_order", caller="gw:gw", callee="svc:order", kind="GW_SVC", client_name="r1",
        timeout=TimeoutPolicy(
            connect=TimeValue(Interval.exact(1000), SourceKind.EXPLICIT),
            read=TimeValue(Interval.exact(3000), SourceKind.EXPLICIT),
        ),
    ))
    # 同时放一个 effective=False 的 TimeLimiter(200ms) 验证被忽略
    g.add_edge(Edge(
        id="e_order_prod", caller="svc:order", callee="svc:prod", kind="FEIGN", client_name="ProductClient",
        timeout=TimeoutPolicy(
            connect=TimeValue(Interval.exact(500), SourceKind.EXPLICIT),
            read=TimeValue(Interval.exact(1000), SourceKind.EXPLICIT),
            total_per_attempt=TimeValue(Interval.exact(200), SourceKind.EXPLICIT),
            effective=False,
            ineffective_reason="sync return",
        ),
        retries=[RetryPolicy(
            "resilience4j", Interval.exact(3), [Interval.exact(500), Interval.exact(500)],
            False, False, None, "HIGH", SourceKind.EXPLICIT, order=40,
        )],
    ))

    ch_get = Chain("c_get", "fe:web", ["fe:web", "gw:gw", "svc:order", "svc:prod"],
                   ["e_fe_gw", "e_gw_order", "e_order_prod"], IDEMPOTENT)
    m_get = compute_chain(ch_get, g)
    assert m_get.user_worst == Interval.exact(6000)
    assert m_get.user_worst_wall == Interval.exact(8000)
    assert m_get.amplification == Interval.exact(6)
    by_eid = {e.edge_id: e for e in m_get.edges}
    assert by_eid["e_order_prod"].observed_wall == Interval.exact(5500)
    assert by_eid["e_order_prod"].observed == Interval.exact(4000)
    assert by_eid["e_order_prod"].zombie == Interval.unbounded()
    assert by_eid["e_gw_order"].observed == Interval.exact(3000)
    assert by_eid["e_gw_order"].observed_wall == Interval.exact(4000)
    assert by_eid["e_gw_order"].zombie == Interval.exact(2500)
    assert m_get.completeness == 1.0

    ch_post = Chain("c_post", "fe:web", ["fe:web", "gw:gw", "svc:order", "svc:prod"],
                    ["e_fe_gw", "e_gw_order", "e_order_prod"], NON_IDEMPOTENT)
    m_post = compute_chain(ch_post, g)
    assert m_post.user_worst == Interval.exact(3000)
    assert m_post.user_worst_wall == Interval.exact(4000)
    assert m_post.amplification == Interval.exact(3)


def test_calculator_nested_same_edge_retries_and_solver():
    g = Graph()
    g.add_node(Node("gw:gw", "GW", "gw"))
    g.add_node(Node("svc:a", "SVC", "a"))
    g.add_node(Node("svc:b", "SVC", "b"))
    g.add_edge(Edge(
        id="e1", caller="gw:gw", callee="svc:a", kind="GW_SVC", client_name="r",
        timeout=TimeoutPolicy(connect=TimeValue(Interval.exact(500), SourceKind.EXPLICIT),
                              read=TimeValue(Interval.exact(5000), SourceKind.EXPLICIT)),
    ))
    # 同一边叠加：外层 R4j(N=2, wait=300) 包裹 内层 FeignRetryer(N=2, wait=100)
    # 单次 cap=1000, W(b)=2000 -> 内层 obs = 2*1000 + 100 = 2100 -> 外层 obs = 2*2100 + 300 = 4500, 总退避 = 2*100 + 300 = 500
    g.add_edge(Edge(
        id="e2", caller="svc:a", callee="svc:b", kind="FEIGN", client_name="BClient",
        timeout=TimeoutPolicy(connect=TimeValue(Interval.exact(200), SourceKind.EXPLICIT),
                              read=TimeValue(Interval.exact(800), SourceKind.EXPLICIT)),
        retries=[
            RetryPolicy("resilience4j", Interval.exact(2), [Interval.exact(300)], False, False, None, "HIGH", SourceKind.EXPLICIT, order=40),
            RetryPolicy("feign-retryer", Interval.exact(2), [Interval.exact(100)], False, False, None, "HIGH", SourceKind.EXPLICIT, order=80),
        ],
    ))
    g.nodes["svc:b"].local_ms = Interval.exact(2000)

    ch = Chain("c1", "gw:gw", ["gw:gw", "svc:a", "svc:b"], ["e1", "e2"], IDEMPOTENT)
    cm = compute_chain(ch, g)
    assert cm.edges[1].attempts == Interval.exact(4)
    assert cm.edges[1].backoff_total == Interval.exact(500)
    assert cm.edges[1].observed == Interval.exact(3700)
    assert cm.edges[1].observed_wall == Interval.exact(4500)

    # solver: 可行与不可行
    cfg = {**DEFAULTS, "p99_ms": {"e2": 600}}
    ctx = ScanContext(root=None, cfg=cfg, versions=VersionInfo(), graph=g)  # type: ignore
    # 实际本地工作 2000ms 也必须容纳，旧建议忽略它会产生僵尸工作。
    conflict = solve_for_chains(ctx, [ch], {"c1": cm}, slo_ms=4000)
    assert conflict[0].feasible is False
    ok_res = solve_for_chains(ctx, [ch], {"c1": cm}, slo_ms=9000)
    assert ok_res[0].feasible is True

    bad_res = solve_for_chains(ctx, [ch], {"c1": cm}, slo_ms=1000)
    assert bad_res[0].feasible is False
    assert bad_res[0].min_feasible_slo_ms is not None and bad_res[0].min_feasible_slo_ms > 1000


def test_p0_1_dual_metric_connect_read_alignment_and_intervals():
    from pathlib import Path
    from dda.rules import evaluate_rules

    def _eval_single(c_iv, r_iv, w_iv, c_src=SourceKind.EXPLICIT, r_src=SourceKind.EXPLICIT, kind="FEIGN"):
        g = Graph()
        g.add_node(Node("a", "GW" if kind == "GW_SVC" else "SVC", "a"))
        g.add_node(Node("b", "SVC", "b", local_ms=w_iv))
        g.add_edge(Edge("e1", "a", "b", kind, "c", timeout=TimeoutPolicy(
            connect=TimeValue(c_iv, c_src),
            read=TimeValue(r_iv, r_src),
        )))
        ch = Chain("c1", "a", ["a", "b"], ["e1"], IDEMPOTENT)
        cm = compute_chain(ch, g)
        cfg = {k: (dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v) for k, v in DEFAULTS.items()}
        ctx = ScanContext(root=Path("."), cfg=cfg, versions=VersionInfo(), graph=g)
        fs = evaluate_rules(ctx, [ch], {ch.id: cm})
        return cm.edges[0], [f for f in fs if f.rule == "BUDGET_OVERFLOW"]

    # 复现 2：connect=500, read=1000, W=1200 -> 报 BUDGET_OVERFLOW，zombie=200ms
    em2, bo2 = _eval_single(Interval.exact(500), Interval.exact(1000), Interval.exact(1200))
    assert len(bo2) == 1 and bo2[0].certainty == "DEFINITE"
    assert em2.response_cap == Interval.exact(1000)
    assert em2.cap == Interval.exact(1500)
    assert em2.zombie == Interval.exact(200)
    assert em2.observed == Interval.exact(1000)
    assert em2.observed_wall == Interval.exact(1500)

    # 复现 3：网关 connect=500, response=3000, W=5500 -> 对齐口径 observed=3000, zombie=2500; 墙钟上界 3500
    em3, bo3 = _eval_single(Interval.exact(500), Interval.exact(3000), Interval.exact(5500), kind="GW_SVC")
    assert len(bo3) == 1 and bo3[0].certainty == "DEFINITE"
    assert em3.observed == Interval.exact(3000)
    assert em3.observed_wall == Interval.exact(3500)
    assert em3.zombie == Interval.exact(2500)

    # 复现 4：网关只配 response=3000，connect 走默认 30s，W=10000 -> 仍报 BUDGET_OVERFLOW，zombie=7000
    em4, bo4 = _eval_single(
        Interval.exact(30000), Interval.exact(3000), Interval.exact(10000),
        c_src=SourceKind.FRAMEWORK_DEFAULT, kind="GW_SVC",
    )
    assert len(bo4) == 1 and bo4[0].certainty == "DEFINITE"
    assert em4.zombie == Interval.exact(7000)

    # 区间语义 1：connect=UNKNOWN [0,∞], read=1000, W=1200 -> 对齐口径算得 zombie=200，因 connect 未知按因果缺口降 POSSIBLE
    em_u1, bo_u1 = _eval_single(Interval.unknown(), Interval.exact(1000), Interval.exact(1200), c_src=SourceKind.UNKNOWN)
    assert len(bo_u1) == 1 and bo_u1[0].certainty == "POSSIBLE"
    assert em_u1.zombie == Interval.exact(200)
    assert em_u1.observed == Interval.exact(1000)
    assert em_u1.observed_wall == Interval(1000.0, float("inf"))

    # 区间语义 2：connect=500, read=UNKNOWN [0,∞], W=1200 -> POSSIBLE 溢出，zombie=[0, 1200]
    em_u2, bo_u2 = _eval_single(Interval.exact(500), Interval.unknown(), Interval.exact(1200), r_src=SourceKind.UNKNOWN)
    assert len(bo_u2) == 1 and bo_u2[0].certainty == "POSSIBLE"
    assert em_u2.zombie == Interval(0.0, 1200.0)
    assert em_u2.observed == Interval(0.0, 1200.0)
    assert em_u2.observed_wall == Interval(500.0, 1700.0)
