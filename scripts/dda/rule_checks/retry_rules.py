"""重试类规则：RETRY_AMPLIFICATION、MULTI_LAYER_RETRY、NON_IDEMPOTENT_RETRY、NO_BACKOFF_JITTER。"""
from __future__ import annotations

from ..calculator import active_retries, retry_variants
from ..chains import chain_edge_method_class
from ..graph import ScanContext
from ..model import NON_IDEMPOTENT, Chain, ChainMetrics, Evidence, Finding, method_class
from .registry import _downgrade, register_rule


# ---------------- 3. RETRY_AMPLIFICATION ----------------
@register_rule("RETRY_AMPLIFICATION", "MED")
def check_retry_amplification(ctx: ScanContext, chains: list[Chain], metrics_map: dict[str, ChainMetrics]) -> list[Finding]:
    th = float(ctx.cfg["thresholds"].get("amplification", 4))
    out: list[Finding] = []
    for ch in chains:
        cm = metrics_map[ch.id]
        if cm.amplification.hi <= th:
            continue
        cert = "DEFINITE" if cm.amplification.lo > th else "POSSIBLE"
        ref = cm.amplification.lo if cert == "DEFINITE" else cm.amplification.hi
        sev = "HIGH" if ref >= th * 2 else "MED"
        if cert == "POSSIBLE":
            sev = _downgrade(sev)
        retry_edges = [em.edge_id for em in cm.edges if em.attempts.hi > 1]
        evs: list[Evidence] = []
        for eid in retry_edges:
            edge_mc = chain_edge_method_class(ch, ctx.graph, ch.edges.index(eid))
            for rp in (rp for variant in retry_variants(ctx.graph.edges[eid], edge_mc) for rp in variant):
                evs.extend(rp.evidence)
        path_str = " -> ".join(ctx.graph.nodes[n].name for n in ch.nodes)
        out.append(
            Finding(
                rule="RETRY_AMPLIFICATION",
                severity=sev,
                certainty=cert,
                edge_ids=retry_edges or list(ch.edges),
                method_class=ch.method_class,
                chain_ids=[ch.id],
                message=f"链路 [{path_str}] ({ch.method_class}) 重试放大倍数 = {cm.amplification.fmt('x')} > 阈值 {int(th)}x",
                evidence=list(dict.fromkeys(evs)),
                suggestion="全链路只保留离故障最近的一层重试，其余层重试次数设为 0（总尝试 N=1）。",
                gate_eligible=(cert == "DEFINITE"),
            )
        )
    return out


# ---------------- 4. MULTI_LAYER_RETRY ----------------
@register_rule("MULTI_LAYER_RETRY", "MED")
def check_multi_layer_retry(ctx: ScanContext, chains: list[Chain], metrics_map: dict[str, ChainMetrics]) -> list[Finding]:
    out: list[Finding] = []
    # A) 同一边叠加 ≥2 种重试机制
    for edge in ctx.graph.edges.values():
        for mc in ("IDEMPOTENT", "NON_IDEMPOTENT"):
            variants = [[r for r in variant if r.attempts.hi > 1] for variant in retry_variants(edge, mc)]
            # 仅相同 Endpoint 上实际叠加的策略才构成多层重试。
            rps = max(variants, key=lambda policies: (sum(policy.attempts.lo > 1 for policy in policies) >= 2,
                                                       len(policies)))
            if len(rps) >= 2:
                cert = "DEFINITE" if sum(1 for r in rps if r.attempts.lo > 1) >= 2 else "POSSIBLE"
                sev = "MED" if cert == "DEFINITE" else "LOW"
                evs = [e for r in rps for e in r.evidence]
                mechs = " × ".join(f"{r.mechanism}(N={r.attempts.fmt('')})" for r in rps)
                caller = ctx.graph.nodes[edge.caller]
                callee = ctx.graph.nodes[edge.callee]
                out.append(
                    Finding(
                        rule="MULTI_LAYER_RETRY",
                        severity=sev,
                        certainty=cert,
                        edge_ids=[edge.id],
                        method_class=mc,
                        message=f"同一调用边 {caller.name}->{callee.name} 叠加多层重试机制: {mechs}",
                        evidence=list(dict.fromkeys(evs)),
                        suggestion="同一客户端边只保留一种重试机制（如保留 Resilience4j，关闭 LoadBalancer/Feign Retryer 重试）。",
                        gate_eligible=(cert == "DEFINITE"),
                    )
                )

    # B) 同一路径 ≥2 条边在重试
    for ch in chains:
        cm = metrics_map[ch.id]
        r_ems = [em for em in cm.edges if em.attempts.hi > 1]
        if len(r_ems) >= 2:
            cert = "DEFINITE" if sum(1 for em in r_ems if em.attempts.lo > 1) >= 2 else "POSSIBLE"
            sev = "MED" if cert == "DEFINITE" else "LOW"
            eids = [em.edge_id for em in r_ems]
            chain_evs: list[Evidence] = []
            parts: list[str] = []
            for em in r_ems:
                ed = ctx.graph.edges[em.edge_id]
                parts.append(f"{ctx.graph.nodes[ed.caller].name}->{ctx.graph.nodes[ed.callee].name}(N={em.attempts.fmt('')})")
                edge_mc = chain_edge_method_class(ch, ctx.graph, ch.edges.index(em.edge_id))
                for r in (r for variant in retry_variants(ed, edge_mc) for r in variant):
                    chain_evs.extend(r.evidence)
            out.append(
                Finding(
                    rule="MULTI_LAYER_RETRY",
                    severity=sev,
                    certainty=cert,
                    edge_ids=eids,
                    method_class=ch.method_class,
                    chain_ids=[ch.id],
                    message=f"跨层重复重试 ({ch.method_class}): {' 与 '.join(parts)}",
                    evidence=list(dict.fromkeys(chain_evs)),
                    suggestion="建议只保留最靠近下游故障点的客户端层重试，取消前端/网关层自动重试。",
                    gate_eligible=(cert == "DEFINITE"),
                )
            )
    return out


# ---------------- 5. NON_IDEMPOTENT_RETRY ----------------
@register_rule("NON_IDEMPOTENT_RETRY", "HIGH")
def check_non_idempotent_retry(ctx: ScanContext, chains: list[Chain], metrics_map: dict[str, ChainMetrics]) -> list[Finding]:
    out: list[Finding] = []
    for edge in ctx.graph.edges.values():
        # 若该边声明了明确 Endpoint 且全为幂等方法，则跳过
        if edge.endpoints:
            ep_mcs = [method_class(ep.method) for ep in edge.endpoints]
            if all(k is not None and k != NON_IDEMPOTENT for k in ep_mcs):
                continue
        rps = [r for r in active_retries(edge, NON_IDEMPOTENT) if r.attempts.hi > 1]
        if not rps:
            continue
        cert = "DEFINITE" if any(r.attempts.lo > 1 for r in rps) else "POSSIBLE"
        sev = "HIGH" if cert == "DEFINITE" else "MED"
        write_eps = [ep for ep in edge.endpoints
                     if (ep.method is None or method_class(ep.method) == NON_IDEMPOTENT)
                     and any((not r.endpoints or ep.label in r.endpoints)
                             and (r.applies_to_methods is None or ep.method is None or ep.method.upper() in {m.upper() for m in r.applies_to_methods})
                             for r in rps)]
        if edge.endpoints and not write_eps:
            continue
        ep_desc = ", ".join(ep.label for ep in write_eps[:3]) if write_eps else "包含写请求"
        evs: list[Evidence] = []
        for ep in write_eps:
            if ep.evidence:
                evs.append(ep.evidence)
            evs.extend(ep.idempotency_evidence)
        for r in rps:
            evs.extend(r.evidence)
        caller = ctx.graph.nodes[edge.caller]
        callee = ctx.graph.nodes[edge.callee]
        out.append(
            Finding(
                rule="NON_IDEMPOTENT_RETRY",
                severity=sev,
                certainty=cert,
                edge_ids=[edge.id],
                method_class=NON_IDEMPOTENT,
                message=(
                    f"{caller.name} -> {callee.name} ({ep_desc}): 非幂等写操作存在重试 "
                    f"[{', '.join(r.mechanism for r in rps)}]，服务端幂等去重尚未确认（客户端标记不能证明去重生效）"
                ),
                evidence=list(dict.fromkeys(evs or edge.evidence)),
                suggestion="对 POST/PATCH 写接口关闭自动重试，或先引入 Idempotency-Key + 服务端幂等去重后再开启重试。",
                gate_eligible=(cert == "DEFINITE"),
            )
        )
    return out


# ---------------- 6. NO_BACKOFF_JITTER ----------------
@register_rule("NO_BACKOFF_JITTER", "MED")
def check_no_backoff_jitter(ctx: ScanContext, chains: list[Chain], metrics_map: dict[str, ChainMetrics]) -> list[Finding]:
    out: list[Finding] = []
    for edge in ctx.graph.edges.values():
        caller = ctx.graph.nodes[edge.caller]
        callee = ctx.graph.nodes[edge.callee]
        for rp in edge.retries:
            if rp.attempts.hi <= 1:
                continue
            if not rp.backoff_applicable:
                cert = "DEFINITE" if rp.attempts.lo > 1 else "POSSIBLE"
                out.append(
                    Finding(
                        rule="NO_BACKOFF_JITTER",
                        severity="INFO",
                        certainty=cert,
                        edge_ids=[edge.id],
                        message=f"{caller.name} -> {callee.name} ({rp.mechanism}): 该重试机制本身无退避配置项（风险在于重试本身）",
                        evidence=list(dict.fromkeys(rp.evidence)),
                        suggestion="LoadBalancer/Ribbon 重试不支持退避；如需带退避的重试请关闭该层并改由 Resilience4j 控制。",
                        gate_eligible=(cert == "DEFINITE"),
                    )
                )
                continue
            no_delay = (not rp.backoff_ms) or all(b.hi == 0 for b in rp.backoff_ms)
            if no_delay:
                cert = "DEFINITE" if rp.attempts.lo > 1 else "POSSIBLE"
                out.append(
                    Finding(
                        rule="NO_BACKOFF_JITTER",
                        severity="MED",
                        certainty=cert,
                        edge_ids=[edge.id],
                        message=f"{caller.name} -> {callee.name} ({rp.mechanism}): 重试无退避延迟（失败后立即重试）",
                        evidence=list(dict.fromkeys(rp.evidence)),
                        suggestion="启用指数退避（如起步 100–500ms、乘数 2）并打开随机抖动，避免故障瞬间打爆下游。",
                        gate_eligible=(cert == "DEFINITE"),
                    )
                )
            elif not rp.jitter:
                cert = "DEFINITE" if rp.attempts.lo > 1 else "POSSIBLE"
                out.append(
                    Finding(
                        rule="NO_BACKOFF_JITTER",
                        severity="LOW",
                        certainty=cert,
                        edge_ids=[edge.id],
                        message=f"{caller.name} -> {callee.name} ({rp.mechanism}): 重试配置了退避但未开启随机抖动（jitter）",
                        evidence=list(dict.fromkeys(rp.evidence)),
                        suggestion="开启随机抖动（如 Resilience4j enable-randomized-wait: true），打散并发重试波峰。",
                        gate_eligible=(cert == "DEFINITE"),
                    )
                )
    return out
