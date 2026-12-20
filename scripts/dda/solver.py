"""SLO 预算约束求解器（见 references/formulas.md）：自顶向下约束传播、下限校验与最小可行 SLO 反推。"""
from __future__ import annotations

import math
from copy import deepcopy
from dataclasses import dataclass, field

from .graph import ScanContext
from .calculator import compute_chain, compute_node_resources
from .analysis import chain_analysis_gaps
from .interval import Interval
from .model import Chain, ChainMetrics, RetryPolicy, SourceKind, TimeoutPolicy, TimeValue


@dataclass
class EdgeBudgetAdvice:
    edge_id: str
    caller: str
    callee: str
    current_cap_ms: str
    current_attempts: str
    current_backoff_ms: str
    suggested_cap_ms: int
    suggested_attempts: int
    suggested_backoff_ms: int
    inequality: str
    lower_bound_check: str
    feasible: bool
    yaml_hint: str

    def to_json(self) -> dict:
        return {
            "edge_id": self.edge_id,
            "caller": self.caller,
            "callee": self.callee,
            "current_cap_ms": self.current_cap_ms,
            "current_attempts": self.current_attempts,
            "current_backoff_ms": self.current_backoff_ms,
            "suggested_cap_ms": self.suggested_cap_ms,
            "suggested_attempts": self.suggested_attempts,
            "suggested_backoff_ms": self.suggested_backoff_ms,
            "inequality": self.inequality,
            "lower_bound_check": self.lower_bound_check,
            "feasible": self.feasible,
            "yaml_hint": self.yaml_hint,
        }


@dataclass
class ChainSolveResult:
    chain_id: str
    method_class: str
    slo_ms: int
    feasible: bool
    min_feasible_slo_ms: int | None
    edges: list[EdgeBudgetAdvice] = field(default_factory=list)
    resource_notes: list[str] = field(default_factory=list)
    runtime_verified: bool = False
    replay_user_worst_ms: dict | None = None
    analysis_gaps: list[str] = field(default_factory=list)

    @property
    def status(self) -> str:
        if self.analysis_gaps:
            return "INSUFFICIENT_EVIDENCE"
        return "CANDIDATE" if self.feasible else "INFEASIBLE"

    def to_json(self) -> dict:
        return {
            "chain_id": self.chain_id,
            "method_class": self.method_class,
            "slo_ms": self.slo_ms,
            "feasible": self.feasible,
            "min_feasible_slo_ms": self.min_feasible_slo_ms,
            "edges": [e.to_json() for e in self.edges],
            "resource_notes": self.resource_notes,
            "runtime_verified": self.runtime_verified,
            "status": self.status,
            "replay_user_worst_ms": self.replay_user_worst_ms,
            "analysis_gaps": list(self.analysis_gaps),
        }


def _round50(v: float) -> int:
    if v <= 50:
        return max(10, int(v))
    return int(math.floor(v / 50.0) * 50)


def _lookup_p99(p99_cfg: dict, edge_id: str, caller_name: str, callee_name: str) -> float | None:
    for k in (edge_id, f"{caller_name}->{callee_name}", f"svc:{caller_name}->svc:{callee_name}"):
        if k in p99_cfg:
            return float(p99_cfg[k])
    return None


def _yaml_hint(edge_kind: str, client_name: str, cap_ms: int, attempts: int) -> str:
    if cap_ms < 2:
        return "预算不足，无法生成有效超时配置"
    if edge_kind in ("FE_GW", "FE_SVC"):
        return f"axios({client_name}): timeout: {cap_ms}（取消前端自动重试）"
    if edge_kind == "GW_SVC":
        conn = min(500, max(1, cap_ms // 5))
        resp = cap_ms - conn
        retry_hint = "移除 Retry 过滤器" if attempts == 1 else f"Retry.retries={attempts - 1}"
        return f"gateway route({client_name}): connect-timeout={conn}, response-timeout={resp}ms, {retry_hint}"
    conn = min(500, max(1, cap_ms // 5))
    read = cap_ms - conn
    r_part = f", resilience4j max-attempts={attempts} (exponential+jitter)" if attempts > 1 else ", Retryer.NEVER_RETRY，并关闭其他重试 (N=1)"
    return f"openfeign({client_name}): connectTimeout={conn}, readTimeout={read}{r_part}"


def solve_for_chains(
    ctx: ScanContext,
    chains: list[Chain],
    metrics_map: dict[str, ChainMetrics],
    slo_ms: int,
    retry_layer: str = "closest",
    p99_factor: float = 1.5,
) -> list[ChainSolveResult]:
    if slo_ms <= 0:
        raise ValueError("SLO 必须为正整数毫秒")
    margin = float(ctx.cfg["thresholds"].get("margin_ratio", 0.1))
    p99_cfg = ctx.cfg.get("p99_ms") or {}
    results: list[ChainSolveResult] = []

    for ch in chains:
        if not ch.edges:
            continue
        gaps = chain_analysis_gaps(ctx, ch)
        if gaps:
            results.append(ChainSolveResult(
                chain_id=ch.id, method_class=ch.method_class, slo_ms=slo_ms,
                feasible=False, min_feasible_slo_ms=None, analysis_gaps=gaps,
                resource_notes=["当前调用关系或预算信息不完整，不能生成可实施的精确配置。"],
            ))
            continue
        cm = metrics_map[ch.id]
        n_edges = len(ch.edges)
        if retry_layer == "closest":
            chosen_idx = n_edges - 1
        elif retry_layer == "outermost":
            chosen_idx = 0
        else:
            chosen_idx = -1

        entry = ctx.graph.nodes[ch.nodes[0]]
        entry_work = compute_node_resources(entry, ctx.graph)[0].hi if entry.kind == "SVC" else 0.0
        budget = max(0.0, slo_ms - entry_work)
        advices: list[EdgeBudgetAdvice] = []
        res_notes: list[str] = []
        chain_feasible = True

        # 记录每边建议 N'、B' 与下限，用于反推最小可行 SLO
        plan_nb: list[tuple[int, int, float, float]] = []  # (N', B', lb_cap, callee_overhead)

        for i, eid in enumerate(ch.edges):
            edge = ctx.graph.edges[eid]
            em = cm.edges[i]
            caller = ctx.graph.nodes[edge.caller]
            callee = ctx.graph.nodes[edge.callee]

            cur_n = int(em.attempts.hi) if not em.attempts.has_inf else 1
            if i == chosen_idx and ch.method_class == "IDEMPOTENT" and edge.kind not in ("FE_GW", "FE_SVC"):
                sug_n = min(cur_n, 3)
            else:
                sug_n = 1

            # 指数退避 + 20% 抖动上限：起步 100ms, 乘数 2 -> k=0: 120ms, k=1: 240ms
            sug_b = sum(int(100 * (2 ** k) * 1.2) for k in range(sug_n - 1))
            cap_max = (budget - sug_b) / sug_n
            sug_cap = _round50(cap_max) if cap_max > 0 else 0

            ineq = f"{sug_n} × cap + {sug_b} ≤ {int(budget)}" if sug_n > 1 else f"cap ≤ {int(budget)}"
            p99 = _lookup_p99(p99_cfg, eid, caller.name, callee.name)
            edge_ok = sug_cap >= 50
            if p99 is not None:
                lb = p99 * p99_factor
                if sug_cap < lb:
                    edge_ok = False
                    lb_msg = f"INFEASIBLE: 建议 {sug_cap}ms < p99×{p99_factor} ({int(lb)}ms)"
                else:
                    lb_msg = f"通过: {sug_cap}ms ≥ p99×{p99_factor} ({int(lb)}ms)"
            else:
                lb = 50.0
                lb_msg = "无法验证下限（未提供 p99_ms）" if edge_ok else "INFEASIBLE: 剩余预算不足 50ms"

            if not edge_ok:
                chain_feasible = False

            advices.append(
                EdgeBudgetAdvice(
                    edge_id=eid,
                    caller=caller.name,
                    callee=callee.name,
                    current_cap_ms=em.cap.fmt(),
                    current_attempts=em.attempts.fmt(""),
                    current_backoff_ms=em.backoff_total.fmt(),
                    suggested_cap_ms=sug_cap,
                    suggested_attempts=sug_n,
                    suggested_backoff_ms=sug_b,
                    inequality=ineq,
                    lower_bound_check=lb_msg,
                    feasible=edge_ok,
                    yaml_hint=_yaml_hint(edge.kind, edge.client_name, sug_cap, sug_n),
                )
            )

            # 计算下一跳预算与资源预算约束
            local_v = callee.local_ms.hi if not callee.local_ms.has_inf else 0.0
            next_pool = max(0.0, sug_cap * (1.0 - margin) - local_v)
            if callee.resources:
                if i == n_edges - 1:
                    res_notes.append(
                        f"{callee.name} 资源总最坏耗时（Hikari 等待 + SQL 语句超时 + Redis）须 ≤ {int(next_pool)}ms"
                    )
                else:
                    # 中间服务既有资源又有下游调用：分 30% 给本地资源，70% 给下游
                    res_b = int(next_pool * 0.3)
                    res_notes.append(f"{callee.name} 本地资源总最坏耗时须 ≤ {res_b}ms")
                    next_pool = next_pool - res_b

            actual_overhead = compute_node_resources(callee, ctx.graph)[0].hi
            plan_nb.append((sug_n, sug_b, lb, actual_overhead))
            budget = next_pool

        # 用相同模型回代建议；保留原边共享 total_deadline 与 extra_caps 结构，资源与本地耗时保持现状。
        replay_graph = deepcopy(ctx.graph)
        had_shared_deadline = False
        for advice in advices:
            edge = replay_graph.edges[advice.edge_id]
            orig_deadline = edge.timeout.total_deadline
            if orig_deadline is not None:
                had_shared_deadline = True
                # 保留原边共享 total_deadline 结构，仅将建议单次上限写入 total_per_attempt，避免混用口径
                edge.timeout = TimeoutPolicy(
                    total_per_attempt=TimeValue(Interval.exact(advice.suggested_cap_ms), SourceKind.EXPLICIT),
                    total_deadline=orig_deadline,
                    label=edge.timeout.label,
                )
            else:
                edge.timeout = TimeoutPolicy(total_per_attempt=TimeValue(
                    Interval.exact(advice.suggested_cap_ms), SourceKind.EXPLICIT))
            n = advice.suggested_attempts
            edge.retries = [RetryPolicy(
                "budget-candidate", Interval.exact(n),
                [Interval.exact(advice.suggested_backoff_ms / (n - 1))] * (n - 1) if n > 1 else [],
                True, True, None, "HIGH", SourceKind.EXPLICIT,
            )]
        replay = compute_chain(ch, replay_graph)
        replay_ok = (replay.user_worst.hi <= slo_ms and replay.max_zombie.hi == 0)
        for em in replay.edges:
            edge = replay_graph.edges[em.edge_id]
            p99 = _lookup_p99(p99_cfg, edge.id, replay_graph.nodes[edge.caller].name,
                              replay_graph.nodes[edge.callee].name)
            if p99 is not None and em.cap.lo < p99 * p99_factor:
                replay_ok = False
        if not replay_ok:
            chain_feasible = False
            res_notes.append("建议回代仍有预算冲突或有效超时低于延迟下限；须核对资源、本地耗时和其他超时约束，再重新求解。")
        # 按当前资源耗时与可用下限反推，未知/无上限资源没有有限的最小 SLO。
        min_slo: int | None = None
        if not chain_feasible or p99_cfg:
            req_inner = 0.0
            for sug_n, sug_b, lb, overhead in reversed(plan_nb):
                need_cap = max(lb, (req_inner + overhead) / (1.0 - margin))
                req_inner = sug_n * need_cap + sug_b
            req_inner += entry_work
            if math.isfinite(req_inner):
                min_slo = int(math.ceil(req_inner / 50.0) * 50)
        res_notes.append(
            "求解近似说明：connect/read 建议按 min(500ms, cap/5) 经验拆分；中间服务本地资源与下游按 30%/70% 经验分配；"
            + ("回代保留了原边共享总预算与 extra_caps 结构并收敛为单层候选重试。" if had_shared_deadline
               else "回代保留了原边 extra_caps 结构并将重试收敛为单层候选重试。")
        )
        res_notes.append("仅为静态模型候选预算；运行时延迟、容量、取消传播及业务可用性尚未验证。")
        results.append(
            ChainSolveResult(
                chain_id=ch.id,
                method_class=ch.method_class,
                slo_ms=slo_ms,
                feasible=chain_feasible,
                min_feasible_slo_ms=min_slo,
                edges=advices,
                resource_notes=res_notes,
                replay_user_worst_ms=replay.user_worst.to_json(),
            )
        )
    return results
