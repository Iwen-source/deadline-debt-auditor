"""拓扑与路由类规则：CALL_CYCLE、FRONTEND_BYPASS_GATEWAY。"""
from __future__ import annotations

from ..graph import ScanContext
from ..model import Chain, ChainMetrics, Finding
from .registry import register_rule


# ---------------- 11. CALL_CYCLE ----------------
@register_rule("CALL_CYCLE", "MED")
def check_call_cycle(ctx: ScanContext, chains: list[Chain], metrics_map: dict[str, ChainMetrics]) -> list[Finding]:
    out: list[Finding] = []
    for ch in chains:
        if not ch.truncated_cycle:
            continue
        # 提取真实环路后缀（从重复出现的环首节点起），避免多个前端入口命中同一服务环时重复刷屏
        cycle_nodes = list(ch.nodes)
        cycle_edges = list(ch.edges)
        if len(ch.nodes) >= 2 and ch.nodes[-1] in ch.nodes[:-1]:
            start_idx = ch.nodes.index(ch.nodes[-1])
            cycle_nodes = ch.nodes[start_idx:]
            cycle_edges = ch.edges[start_idx:]
        path_str = " -> ".join(ctx.graph.nodes[n].name for n in cycle_nodes)
        evs = [e for eid in cycle_edges for e in ctx.graph.edges[eid].evidence]
        out.append(
            Finding(
                rule="CALL_CYCLE",
                severity="MED",
                certainty="DEFINITE",
                edge_ids=list(cycle_edges),
                chain_ids=[ch.id],
                message=f"检测到服务级循环依赖路径（已截断）: {path_str}",
                evidence=list(dict.fromkeys(evs)),
                suggestion="核查是否存在同步回调环路；若是不同接口间的双向依赖，确认不会在同一请求链中形成递归调用。",
            )
        )
    return out


# ---------------- 12. FRONTEND_BYPASS_GATEWAY ----------------
@register_rule("FRONTEND_BYPASS_GATEWAY", "INFO")
def check_frontend_bypass_gateway(ctx: ScanContext, chains: list[Chain], metrics_map: dict[str, ChainMetrics]) -> list[Finding]:
    if not ctx.gateways():
        return []
    out: list[Finding] = []
    for edge in ctx.graph.edges.values():
        if edge.kind == "FE_SVC" and ctx.graph.nodes[edge.callee].kind == "SVC":
            caller = ctx.graph.nodes[edge.caller]
            callee = ctx.graph.nodes[edge.callee]
            out.append(
                Finding(
                    rule="FRONTEND_BYPASS_GATEWAY",
                    severity="INFO",
                    certainty="DEFINITE",
                    edge_ids=[edge.id],
                    message=f"前端 {caller.name} ({edge.client_name}) 直连微服务 {callee.name}，绕过了网关",
                    evidence=list(edge.evidence),
                    suggestion="确认该直连是否为有意设计；通常前端应统一经网关路由以纳入网关超时与鉴权控制。",
                )
            )
    return out
