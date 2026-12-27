"""规则集测试：覆盖全部 12 条 MVP 规则的正例、反例、POSSIBLE 区间不确定例与 suppress 校验。

约定（P0-3）：规则测试禁止只用手工构造绕过真实提取路径；涉及框架默认值/UNKNOWN 的规则
（如 CONNECT_READ_IMBALANCE、UNBOUNDED_WAIT）必须同时提供走 run_scan 真实提取路径的 e2e 用例。
"""
from __future__ import annotations

from pathlib import Path

from dda.calculator import compute_chain
from dda.config import DEFAULTS
from dda.discover import VersionInfo
from dda.graph import Graph, ScanContext, Service
from dda.discover import Module
from dda.props import PropertySet
from dda.interval import Interval
from dda.model import (
    IDEMPOTENT,
    NON_IDEMPOTENT,
    Chain,
    Edge,
    Endpoint,
    Evidence,
    Node,
    RetryPolicy,
    SourceKind,
    TimeoutPolicy,
    TimeValue,
)
from dda.pipeline import run_scan
from dda.rules import evaluate_rules


def _mk_ctx(graph: Graph, cfg_override: dict | None = None) -> ScanContext:
    cfg = {k: (dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v) for k, v in DEFAULTS.items()}
    if cfg_override:
        cfg.update(cfg_override)
    return ScanContext(root=Path("."), cfg=cfg, versions=VersionInfo(), graph=graph)


def _eval(ctx: ScanContext, chains: list[Chain]):
    mm = {c.id: compute_chain(c, ctx.graph) for c in chains}
    return evaluate_rules(ctx, chains, mm)


def test_multi_layer_retry_prefers_proven_endpoint_over_larger_uncertain_group():
    graph = Graph()
    graph.add_node(Node("a", "SVC", "a"))
    graph.add_node(Node("b", "SVC", "b"))
    policies = [RetryPolicy(
        f"possible-{index}", Interval(1, 3), [], False, False, {"GET"}, "HIGH",
        SourceKind.EXPLICIT, endpoints=["GET /possible"],
    ) for index in range(3)]
    policies.extend(RetryPolicy(
        f"proven-{index}", Interval.exact(2), [], False, False, {"GET"}, "HIGH",
        SourceKind.EXPLICIT, endpoints=["GET /proven"],
    ) for index in range(2))
    graph.add_edge(Edge("ab", "a", "b", "FEIGN", "client",
                        [Endpoint("GET", "/possible"), Endpoint("GET", "/proven")], retries=policies))
    findings = _eval(_mk_ctx(graph), [])
    finding = next(f for f in findings if f.rule == "MULTI_LAYER_RETRY")
    assert finding.certainty == "DEFINITE" and finding.gate_eligible


def test_budget_overflow_definite_possible_and_negative():
    g = Graph()
    g.add_node(Node("gw:g", "GW", "g"))
    g.add_node(Node("svc:s", "SVC", "s", local_ms=Interval(0, 5000)))  # 区间不确定 -> POSSIBLE
    g.add_edge(Edge("e1", "gw:g", "svc:s", "GW_SVC", "r1",
                    timeout=TimeoutPolicy(connect=TimeValue(Interval.exact(500), SourceKind.EXPLICIT),
                                          read=TimeValue(Interval.exact(2000), SourceKind.EXPLICIT))))
    ch = Chain("c1", "gw:g", ["gw:g", "svc:s"], ["e1"], IDEMPOTENT)
    fs = _eval(_mk_ctx(g), [ch])
    bo = [f for f in fs if f.rule == "BUDGET_OVERFLOW"]
    assert len(bo) == 1 and bo[0].certainty == "POSSIBLE" and bo[0].severity == "MED"

    # 反例：内层 <= 外层 cap
    g.nodes["svc:s"].local_ms = Interval.exact(2000)
    fs2 = _eval(_mk_ctx(g), [ch])
    assert not [f for f in fs2 if f.rule == "BUDGET_OVERFLOW"]


def test_unbounded_wait_and_connect_read_imbalance():
    g = Graph()
    g.add_node(Node("svc:a", "SVC", "a"))
    g.add_node(Node("svc:b", "SVC", "b"))
    # connect 落到 10000 默认 (<30000 不触发 UNBOUNDED_WAIT，但触发 CONNECT_READ_IMBALANCE)，read 落到 60000 默认 (触发 UNBOUNDED_WAIT)
    g.add_edge(Edge("e1", "svc:a", "svc:b", "FEIGN", "BClient",
                    timeout=TimeoutPolicy(
                        connect=TimeValue(Interval.exact(10000), SourceKind.FRAMEWORK_DEFAULT),
                        read=TimeValue(Interval.exact(60000), SourceKind.FRAMEWORK_DEFAULT),
                    )))
    ch = Chain("c1", "svc:a", ["svc:a", "svc:b"], ["e1"], IDEMPOTENT)
    fs = _eval(_mk_ctx(g), [ch])
    assert any(f.rule == "UNBOUNDED_WAIT" and f.severity == "HIGH" for f in fs)

    # connect >= read 正例
    g.edges["e1"].timeout = TimeoutPolicy(
        connect=TimeValue(Interval.exact(2000), SourceKind.EXPLICIT),
        read=TimeValue(Interval.exact(1500), SourceKind.EXPLICIT),
    )
    fs2 = _eval(_mk_ctx(g), [ch])
    assert any(f.rule == "CONNECT_READ_IMBALANCE" and f.severity == "LOW" for f in fs2)
    assert not any(f.rule == "UNBOUNDED_WAIT" for f in fs2)


def test_retry_amplification_multi_layer_non_idempotent_and_backoff():
    g = Graph()
    g.add_node(Node("gw:g", "GW", "g"))
    g.add_node(Node("svc:a", "SVC", "a"))
    g.add_node(Node("svc:b", "SVC", "b"))
    g.add_edge(Edge(
        "e1", "gw:g", "svc:a", "GW_SVC", "r1",
        timeout=TimeoutPolicy(connect=TimeValue(Interval.exact(500), SourceKind.EXPLICIT),
                              read=TimeValue(Interval.exact(9000), SourceKind.EXPLICIT)),
        retries=[RetryPolicy("gateway-retry", Interval(1, 5), [], False, False, {"GET"}, "LOW", SourceKind.UNKNOWN, order=20)],
    ))
    ev_ep = Evidence("BClient.java", 10, "post", "@PostMapping")
    g.add_edge(Edge(
        "e2", "svc:a", "svc:b", "FEIGN", "BClient",
        endpoints=[Endpoint("POST", "/pay", ev_ep), Endpoint("GET", "/q", ev_ep)],
        timeout=TimeoutPolicy(connect=TimeValue(Interval.exact(200), SourceKind.EXPLICIT),
                              read=TimeValue(Interval.exact(1000), SourceKind.EXPLICIT)),
        retries=[RetryPolicy("resilience4j", Interval.exact(2), [Interval.exact(200)], False, True, None, "HIGH", SourceKind.EXPLICIT, order=40)],
    ))
    ch_get = Chain("cg", "gw:g", ["gw:g", "svc:a", "svc:b"], ["e1", "e2"], IDEMPOTENT)
    ch_post = Chain("cp", "gw:g", ["gw:g", "svc:a", "svc:b"], ["e1", "e2"], NON_IDEMPOTENT)
    fs = _eval(_mk_ctx(g), [ch_get, ch_post])
    by_rule = {f.rule: f for f in fs}

    # 放大倍数 [2, 10] > 4 -> POSSIBLE
    assert by_rule["RETRY_AMPLIFICATION"].certainty == "POSSIBLE"
    assert by_rule["MULTI_LAYER_RETRY"].certainty == "POSSIBLE"
    assert by_rule["NON_IDEMPOTENT_RETRY"].severity == "HIGH"
    assert any(f.rule == "NO_BACKOFF_JITTER" and f.severity == "MED" for f in fs)
    assert any(f.rule == "NO_BACKOFF_JITTER" and f.severity == "LOW" for f in fs)

    # 客户端标记不能证明服务端去重，不自动放行写操作重试。
    g.edges["e2"].idempotency_evidence = [Evidence("BClient.java", 11, "Idempotency-Key", "header")]
    fs_idem = _eval(_mk_ctx(g), [ch_post])
    assert any(f.rule == "NON_IDEMPOTENT_RETRY" for f in fs_idem)


def test_timelimiter_unit_cycle_bypass_and_suppress():
    g = Graph()
    g.add_node(Node("fe:web", "FE", "web"))
    g.add_node(Node("gw:g", "GW", "g"))
    g.add_node(Node("svc:a", "SVC", "a"))
    g.add_node(Node("svc:b", "SVC", "b"))
    g.add_edge(Edge("e_fe_svc", "fe:web", "svc:a", "FE_SVC", "directHttp",
                    timeout=TimeoutPolicy(total_per_attempt=TimeValue(Interval.exact(3000), SourceKind.EXPLICIT))))
    g.add_edge(Edge(
        "e_ab", "svc:a", "svc:b", "FEIGN", "BClient",
        timeout=TimeoutPolicy(connect=TimeValue(Interval.exact(200), SourceKind.EXPLICIT),
                              read=TimeValue(Interval.exact(5000), SourceKind.EXPLICIT)),
        extra_caps=[("openfeign-circuitbreaker-timelimiter", TimeValue(Interval.exact(1000), SourceKind.FRAMEWORK_DEFAULT))],
    ))
    g.add_edge(Edge(
        "e_ba", "svc:b", "svc:a", "FEIGN", "AClient",
        timeout=TimeoutPolicy(connect=TimeValue(Interval.exact(200), SourceKind.EXPLICIT),
                              read=TimeValue(Interval.exact(1000), SourceKind.EXPLICIT)),
    ))
    cyc_chain = Chain("cc", "fe:web", ["fe:web", "svc:a", "svc:b", "svc:a"], ["e_fe_svc", "e_ab", "e_ba"], IDEMPOTENT, truncated_cycle=True)

    ctx = _mk_ctx(g, {
        "suppress": [
            {"rule": "HIDDEN_DEFAULT_TIMELIMITER", "edge": "e_ab", "reason": "已知默认 1s"},
            {"rule": "CALL_CYCLE", "reason": ""},  # 无 reason -> 抑制无效并报 INVALID_SUPPRESS
        ]
    })
    # 注册一个网关服务以便触发 FRONTEND_BYPASS_GATEWAY
    ctx.services["g"] = Service("g", Module(Path("."), "", "", Path(".")), PropertySet("g"), True, 8080, ["default"], [])
    ctx.ineffective_tl.append(("e_ab", Evidence("A.java", 12, "@TimeLimiter", "@TimeLimiter"), "同步返回 String"))
    ctx.unit_checks.append(("int_seconds", 3000.0, Evidence("application.yml", 5, "default-statement-timeout", "3000")))
    ctx.unit_checks.append(("duration_bare", 3.0, Evidence("application.yml", 6, "response-timeout", "3")))

    fs = _eval(ctx, [cyc_chain])
    rules_hit = {f.rule: f for f in fs}
    assert "INEFFECTIVE_TIMELIMITER" in rules_hit and rules_hit["INEFFECTIVE_TIMELIMITER"].severity == "HIGH"
    assert "HIDDEN_DEFAULT_TIMELIMITER" in rules_hit and rules_hit["HIDDEN_DEFAULT_TIMELIMITER"].suppressed is True
    assert "CALL_CYCLE" in rules_hit and rules_hit["CALL_CYCLE"].suppressed is False
    assert "INVALID_SUPPRESS" in rules_hit
    assert "FRONTEND_BYPASS_GATEWAY" in rules_hit
    assert sum(1 for f in fs if f.rule == "UNIT_SUSPICIOUS") == 2


def _make_feign_module_repo(base: Path, order_yml: str) -> None:
    (base / "order-service/src/main/resources").mkdir(parents=True)
    (base / "order-service/src/main/resources/application.yml").write_text(order_yml, encoding="utf-8")
    (base / "order-service/src/main/java/com/ex").mkdir(parents=True)
    (base / "order-service/src/main/java/com/ex/PayClient.java").write_text(
        'package com.ex;\n'
        'import org.springframework.cloud.openfeign.FeignClient;\n'
        'import org.springframework.web.bind.annotation.GetMapping;\n'
        '@FeignClient(name = "payment-service")\n'
        'public interface PayClient { @GetMapping("/pay") String pay(); }\n',
        encoding="utf-8",
    )
    (base / "order-service/pom.xml").write_text("<project><artifactId>order-service</artifactId></project>", encoding="utf-8")
    (base / "payment-service/src/main/resources").mkdir(parents=True)
    (base / "payment-service/src/main/resources/application.yml").write_text(
        "spring:\n  application:\n    name: payment-service\n", encoding="utf-8"
    )
    (base / "payment-service/pom.xml").write_text("<project><artifactId>payment-service</artifactId></project>", encoding="utf-8")


def test_feign_real_extraction_connect_read_imbalance_and_unbounded_wait(work_tmp, monkeypatch):
    from dda import defaults

    # 1. 只配 readTimeout=800、不配 connectTimeout（feign.options.connect 已核实为 10000ms）-> DEFINITE CONNECT_READ_IMBALANCE
    r_read_only = work_tmp / "feign_read_only"
    _make_feign_module_repo(
        r_read_only,
        "spring:\n  application:\n    name: order-service\n  cloud:\n    openfeign:\n      client:\n        config:\n          default:\n            readTimeout: 800\n",
    )
    res1 = run_scan(r_read_only)
    cri = [f for f in res1.findings if f.rule == "CONNECT_READ_IMBALANCE"]
    assert len(cri) == 1
    assert cri[0].certainty == "DEFINITE"
    assert "10000 ms" in cri[0].message
    assert not [f for f in res1.findings if f.rule == "UNBOUNDED_WAIT"]

    # 2. Feign 完全不配超时（feign.options.read 已核实为 60000ms）-> DEFINITE HIGH UNBOUNDED_WAIT
    r_no_to = work_tmp / "feign_no_timeout"
    _make_feign_module_repo(r_no_to, "spring:\n  application:\n    name: order-service\n")
    res2 = run_scan(r_no_to)
    uw = [f for f in res2.findings if f.rule == "UNBOUNDED_WAIT"]
    assert len(uw) == 1
    assert uw[0].certainty == "DEFINITE" and uw[0].severity == "HIGH"
    assert "60000 ms" in uw[0].message

    # 3. 反例：显式配齐 connect=300 / read=1000 -> 两条规则均不误报
    r_healthy = work_tmp / "feign_healthy"
    _make_feign_module_repo(
        r_healthy,
        "spring:\n  application:\n    name: order-service\n  cloud:\n    openfeign:\n      client:\n        config:\n          default:\n            connectTimeout: 300\n            readTimeout: 1000\n",
    )
    res3 = run_scan(r_healthy)
    assert not [f for f in res3.findings if f.rule in ("CONNECT_READ_IMBALANCE", "UNBOUNDED_WAIT")]

    # 4. 未核实默认分支（UNKNOWN + defaults.json 候选值）-> POSSIBLE 且 gate_eligible=False，不触发阻断退出码 2
    orig_tbl = defaults.table()
    patched = {
        k: (dict(v, status="unverified") if k in ("feign.options.connect", "feign.options.read") else v)
        for k, v in orig_tbl.items()
    }
    monkeypatch.setattr(defaults, "table", lambda: patched)
    res_u1 = run_scan(r_read_only)
    cri_u = [f for f in res_u1.findings if f.rule == "CONNECT_READ_IMBALANCE"]
    assert len(cri_u) == 1 and cri_u[0].certainty == "POSSIBLE" and cri_u[0].gate_eligible is False
    res_u2 = run_scan(r_no_to)
    uw_u = [f for f in res_u2.findings if f.rule == "UNBOUNDED_WAIT"]
    assert len(uw_u) == 1 and uw_u[0].certainty == "POSSIBLE" and uw_u[0].gate_eligible is False
    assert res_u2.exit_code == 1
