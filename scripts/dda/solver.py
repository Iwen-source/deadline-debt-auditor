"""SLO 预算约束求解器（见设计方案 v2 第 10 节）：自顶向下约束传播、下限校验与最小可行 SLO 反推。"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from .graph import ScanContext
from .model import Chain, ChainMetrics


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

    def to_json(self) -> dict:
        return {
            "chain_id": self.chain_id,
            "method_class": self.method_class,
            "slo_ms": self.slo_ms,
            "feasible": self.feasible,
            "min_feasible_slo_ms": self.min_feasible_slo_ms,
            "edges": [e.to_json() for e in self.edges],
            "resource_notes": self.resource_notes,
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
    if edge_kind in ("FE_GW", "FE_SVC"):
        return f"axios({client_name}): timeout: {cap_ms}（取消前端自动重试）"
    if edge_kind == "GW_SVC":
        conn = min(500, max(100, cap_ms // 5))
        resp = max(100, cap_ms - conn)
        return f"gateway route({client_name}): connect-timeout={conn}, response-timeout={resp}ms"
    conn = min(500, max(100, cap_ms // 5))
    read = max(100, cap_ms - conn)
    r_part = f", resilience4j max-attempts={attempts} (exponential+jitter)" if attempts > 1 else ", retries=0 (N=1)"
    return f"openfeign({client_name}): connectTimeout={conn}, readTimeout={read}{r_part}"


def solve_for_chains(
    ctx: ScanContext,
    chains: list[Chain],
    metrics_map: dict[str, ChainMetrics],
    slo_ms: int,
    retry_layer: str = "closest",
    p99_factor: float = 1.5,
) -> list[ChainSolveResult]:
    margin = float(ctx.cfg["thresholds"].get("margin_ratio", 0.1))
    p99_cfg = ctx.cfg.get("p99_ms") or {}
    results: list[ChainSolveResult] = []

    for ch in chains:
        if not ch.edges:
            continue
        cm = metrics_map[ch.id]
        n_edges = len(ch.edges)
        if retry_layer == "closest":
            chosen_idx = n_edges - 1
        elif retry_layer == "outermost":
            chosen_idx = 0
        else:
            chosen_idx = -1

        budget = float(slo_ms)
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

            cur_n = int(em.attempts.hi) if not em.attempts.has_inf else 3
            if i == chosen_idx and ch.method_class == "IDEMPOTENT":
                sug_n = min(max(cur_n, 2), 3) if cur_n > 1 else 2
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
                    callee_overhead = local_v
                else:
                    # 中间服务既有资源又有下游调用：分 30% 给本地资源，70% 给下游
                    res_b = int(next_pool * 0.3)
                    res_notes.append(f"{callee.name} 本地资源总最坏耗时须 ≤ {res_b}ms")
                    callee_overhead = local_v + res_b
                    next_pool = next_pool - res_b
            else:
                callee_overhead = local_v

            plan_nb.append((sug_n, sug_b, lb, callee_overhead))
            budget = next_pool

        # 若存在 p99 或不可行，自内向外反推满足所有下限的最小 SLO
        min_slo: int | None = None
        if not chain_feasible or p99_cfg:
            req_inner = 0.0
            for sug_n, sug_b, lb, overhead in reversed(plan_nb):
                need_cap = max(lb, (req_inner + overhead) / (1.0 - margin) if req_inner > 0 else lb)
                req_inner = sug_n * need_cap + sug_b
            min_slo = int(math.ceil(req_inner / 50.0) * 50)

        results.append(
            ChainSolveResult(
                chain_id=ch.id,
                method_class=ch.method_class,
                slo_ms=slo_ms,
                feasible=chain_feasible,
                min_feasible_slo_ms=min_slo,
                edges=advices,
                resource_notes=res_notes,
            )
        )
    return results
