"""嵌套最坏耗时计算器（双口径与区间算术见 references/formulas.md）。纯函数、无 I/O。"""
from __future__ import annotations

from .graph import Graph
from .interval import INF, Interval
from .model import (
    Chain,
    ChainMetrics,
    Edge,
    EdgeMetrics,
    Node,
    RetryPolicy,
    SourceKind,
    method_class,
)


def _backoff_sum(rp: RetryPolicy, attempts: Interval) -> Interval:
    """给定重试策略和尝试次数区间，计算总退避时长区间。"""
    def sum_for(n: float) -> Interval:
        if n <= 1:
            return Interval.ZERO
        if n == INF:
            lo = INF if any(b.lo > 0 for b in rp.backoff_ms) else 0.0
            hi = INF if any(b.hi > 0 for b in rp.backoff_ms) else 0.0
            return Interval(lo, hi)
        cnt = int(round(n)) - 1
        if not rp.backoff_ms:
            return Interval.ZERO
        acc = Interval.ZERO
        for b in rp.backoff_ms[:cnt]:
            acc = acc + b
        if cnt > len(rp.backoff_ms):
            acc = acc + rp.backoff_ms[-1].mul(Interval.exact(cnt - len(rp.backoff_ms)))
        return acc

    lo_b = sum_for(attempts.lo)
    hi_b = sum_for(attempts.hi)
    prov = tuple(e.id for e in rp.evidence)
    return Interval(lo_b.lo, hi_b.hi, prov)


def edge_caps(edge: Edge) -> tuple[Interval, Interval, Interval | None, list[str], list[SourceKind]]:
    """合成双口径上限，返回 (wall_cap, response_cap, connect_cap, trace说明, 叶子SourceKind列表)。

    - wall_cap: 单次尝试墙钟上界（connect 耗满后建连成功再耗满 read/response，取所有生效上限之 min）。
    - response_cap: 慢服务端对齐上限（与 W(callee) 同一起点，不含 connect，用于僵尸与 BUDGET_OVERFLOW 判定）。
    - connect_cap: 连不上场景单次建连等待上限（僵尸为 0）。
    """
    tp = edge.timeout
    wall_caps: list[tuple[str, Interval]] = []
    resp_caps: list[tuple[str, Interval]] = []
    conn_cap: Interval | None = tp.connect.interval if tp.connect else None
    sources: list[SourceKind] = []
    notes: list[str] = []

    if tp.connect is not None or tp.read is not None:
        c = tp.connect.interval if tp.connect else Interval.ZERO
        r = tp.read.interval if tp.read else Interval.unbounded()
        if tp.connect:
            sources.append(tp.connect.source)
        if tp.read:
            sources.append(tp.read.source)
        cr = c + r
        lbl = tp.label or "connect+read"
        wall_caps.append((lbl, cr))
        resp_caps.append(("read/response", r))

    if tp.total_per_attempt is not None:
        if tp.effective:
            wall_caps.append(("total_per_attempt", tp.total_per_attempt.interval))
            resp_caps.append(("total_per_attempt", tp.total_per_attempt.interval))
            sources.append(tp.total_per_attempt.source)
        else:
            notes.append(f"忽略不生效的 TimeLimiter({tp.total_per_attempt.interval.fmt()}): {tp.ineffective_reason}")

    # 共享预算也约束任意一次尝试，但不能在下一次尝试时重新获得。
    if tp.total_deadline is not None:
        wall_caps.append(("共享总预算", tp.total_deadline.interval))
        resp_caps.append(("共享总预算", tp.total_deadline.interval))
        sources.append(tp.total_deadline.source)

    for lbl, tv in edge.extra_caps:
        wall_caps.append((lbl, tv.interval))
        resp_caps.append((lbl, tv.interval))
        sources.append(tv.source)

    if not wall_caps:
        return Interval.unbounded(), Interval.unbounded(), conn_cap, notes + ["无超时上限 -> ∞"], [SourceKind.UNBOUNDED]

    cur_wall = wall_caps[0][1]
    parts = [f"{wall_caps[0][0]}={wall_caps[0][1].fmt()}"]
    for lbl, iv in wall_caps[1:]:
        cur_wall = cur_wall.min(iv)
        parts.append(f"{lbl}={iv.fmt()}")
    if len(parts) > 1:
        notes.append(f"wall=min({', '.join(parts)}) = {cur_wall.fmt()}")
    else:
        notes.append(parts[0])

    cur_resp = resp_caps[0][1]
    for _, iv in resp_caps[1:]:
        cur_resp = cur_resp.min(iv)
    if cur_resp != cur_wall:
        notes.append(f"response_cap={cur_resp.fmt()}")
    return cur_wall, cur_resp, conn_cap, notes, sources


def edge_cap(edge: Edge) -> tuple[Interval, list[str], list[SourceKind]]:
    """兼容接口：返回单次尝试墙钟上限 cap(e)。"""
    wall_cap, _, _, notes, sources = edge_caps(edge)
    return wall_cap, notes, sources


def _variant_policies(edge: Edge, mc: str, entry_constrained: bool) -> list[RetryPolicy]:
    """按 Endpoint 变体选择同时生效的重试策略。

    同一 client 上不同接口的重试不会在同一请求里嵌套相乘：以每个 Endpoint
    为变体（无 Endpoint 时为单一变体），只保留对该 Endpoint 生效的策略，
    取潜在放大最大者。entry_constrained=True 时只考虑方法类与 mc 一致的
    Endpoint（规则按方法类逐边判定时用）；False 时下游边按自身方法计入
    （POST 入口调 GET 下游、GET 入口触发 POST 下游）。
    """
    labels: list[tuple[str | None, str | None]] = (
        [(ep.label, ep.method) for ep in edge.endpoints] or [(None, None)]
    )
    best: list[RetryPolicy] = []
    best_key: tuple[float, int] | None = None
    for label, method in labels:
        ep_mc = method_class(method) if method else None
        if entry_constrained and ep_mc is not None and ep_mc != mc:
            continue
        variant_mc = ep_mc or mc
        active = []
        for r in edge.retries:
            if r.endpoints and label is not None and label not in r.endpoints:
                continue
            if r.applies_to_methods is not None and method:
                if method.upper() not in {m.upper() for m in r.applies_to_methods}:
                    continue
            elif not r.applies(variant_mc, edge.methods()):
                continue
            active.append(r)
        product = 1.0
        for r in active:
            product *= r.attempts.hi
        key = (product, 1 if variant_mc == mc else 0)
        if best_key is None or key > best_key:
            best_key = key
            best = active
    return best


def active_retries(edge: Edge, mc: str, *, entry_constrained: bool = False) -> list[RetryPolicy]:
    active = _variant_policies(edge, mc, entry_constrained)
    if edge.retry_status != "KNOWN":
        # 与已识别策略并存：无法证明未知包装层不存在，不能丢掉已知层或当作 N=1。
        active.append(RetryPolicy(
            "unresolved-control-flow", Interval(1.0, INF), [Interval.unknown()],
            False, False, None, "LOW", SourceKind.UNKNOWN, list(edge.evidence), order=0,
            conditions=["未解析的重试控制流，次数与触发条件待核实"],
        ))
    # order 小在外层；计算嵌套耗时时从内到外展开
    return sorted(active, key=lambda r: r.order, reverse=True)


def compute_node_resources(node: Node, graph: Graph) -> tuple[Interval, list[str], list[SourceKind]]:
    """计算服务节点本地耗时 + 资源串行耗时。"""
    w = node.local_ms
    traces: list[str] = []
    sources: list[SourceKind] = []
    if node.local_ms.hi > 0:
        traces.append(f"local({node.name})={node.local_ms.fmt()}")
    for rid in node.resources:
        res = graph.nodes.get(rid)
        if not res or not res.work:
            continue
        ops = Interval.exact(res.ops)
        rw = ops.mul(res.work.interval)
        w = w + rw
        sources.append(res.work.source)
        op_s = f"{res.ops}×" if res.ops != 1 else ""
        traces.append(f"{res.name}={op_s}{res.work.interval.fmt()}")
    return w, traces, sources


def compute_chain(chain: Chain, graph: Graph) -> ChainMetrics:
    """自底向上计算整条链的三项指标与逐步算式。"""
    trace: list[str] = []
    leaf_sources: list[SourceKind] = []

    if not chain.edges:
        n0 = graph.nodes[chain.nodes[0]]
        w0, rt, rs = compute_node_resources(n0, graph)
        leaf_sources.extend(rs)
        if rt:
            trace.append(f"W({n0.name}) = {' + '.join(rt)} = {w0.fmt()}")
        comp = _completeness(leaf_sources)
        return ChainMetrics(chain.id, w0, Interval.ONE, [], Interval.ZERO, comp, trace)

    # 先算末尾节点 W
    tail = graph.nodes[chain.nodes[-1]]
    if tail.kind in ("EXT", "RES") and tail.work is not None:
        callee_w = tail.work.interval
        leaf_sources.append(tail.work.source)
        trace.append(f"W({tail.name}) = {callee_w.fmt()}")
    else:
        callee_w, rt, rs = compute_node_resources(tail, graph)
        leaf_sources.extend(rs)
        trace.append(f"W({tail.name}) = {' + '.join(rt) if rt else '0 ms'} = {callee_w.fmt()}")
    callee_w_aligned = callee_w

    edge_metrics_rev: list[EdgeMetrics] = []
    amp = Interval.ONE
    max_zombie = Interval.ZERO

    # 从最后一条边向前递推
    for idx in range(len(chain.edges) - 1, -1, -1):
        eid = chain.edges[idx]
        edge = graph.edges[eid]
        caller = graph.nodes[edge.caller]
        callee = graph.nodes[edge.callee]

        cap, resp_cap, conn_cap, cap_notes, cap_srcs = edge_caps(edge)
        leaf_sources.extend(cap_srcs)
        unmodeled_leaf = (
            idx == len(chain.edges) - 1
            and callee.kind in ("SVC", "GW")
            and not callee.resources
            and callee.local_ms.hi == 0
        )
        if unmodeled_leaf:
            attempt_aligned = resp_cap
            attempt_wall = cap
            cap_notes.append("叶服务无内部耗时配置，按 A1 慢失败取 cap")
        else:
            attempt_aligned = resp_cap.min(callee_w_aligned)
            c_iv = conn_cap if conn_cap is not None else Interval.ZERO
            attempt_wall = cap.min(c_iv + resp_cap.min(callee_w))

        # 按内→外套用同一边上的所有生效重试机制
        rps = active_retries(edge, chain.method_class)
        obs = attempt_aligned
        obs_wall = attempt_wall
        total_attempts = Interval.ONE
        total_backoff = Interval.ZERO
        min_first_backoff = Interval.ZERO

        if rps:
            for i, rp in enumerate(rps):
                leaf_sources.append(rp.source)
                n_iv = rp.attempts
                b_iv = _backoff_sum(rp, n_iv)
                if i == 0 and rp.backoff_ms:
                    min_first_backoff = rp.backoff_ms[0]
                # 外层等待总退避 = 外层自身退避 + 外层每次尝试触发的内层退避
                total_backoff = n_iv.mul(total_backoff) + b_iv
                obs = n_iv.mul(obs) + b_iv
                obs_wall = n_iv.mul(obs_wall) + b_iv
                total_attempts = total_attempts.mul(n_iv)
                if rp.shared_deadline is not None:
                    leaf_sources.append(rp.shared_deadline.source)
                    dl = rp.shared_deadline.interval
                    if total_backoff.hi > dl.hi or total_backoff.lo > dl.lo:
                        cap_notes.append(f"{rp.mechanism} 配置退避 {total_backoff.fmt()} 受层内共享预算 {dl.fmt()} 截断")
                    obs = obs.min(dl)
                    obs_wall = obs_wall.min(dl)
                    total_backoff = total_backoff.min(dl)
                    if n_iv.hi > 1:
                        lo_att = (total_attempts.lo / n_iv.lo) if (n_iv.lo > 0 and n_iv.lo != INF and total_attempts.lo != INF) else 1.0
                        total_attempts = Interval(max(1.0, lo_att), total_attempts.hi, total_attempts.prov)
                    cap_notes.append(f"{rp.mechanism} 共享层内预算 {dl.fmt()}，N 为潜在次数上界")

        if edge.timeout.total_deadline is not None:
            deadline = edge.timeout.total_deadline.interval
            if total_backoff.hi > deadline.hi or total_backoff.lo > deadline.lo:
                cap_notes.append(f"配置退避 {total_backoff.fmt()} 受共享预算 {deadline.fmt()} 截断")
            obs = obs.min(deadline)
            obs_wall = obs_wall.min(deadline)
            total_backoff = total_backoff.min(deadline)
            if total_attempts.hi > 1:
                # 最大配置次数可能在共享预算耗尽前无法全部执行。
                total_attempts = Interval(1.0, total_attempts.hi, total_attempts.prov)
            cap_notes.append(f"所有重试及退避共享 {deadline.fmt()}，N 为潜在次数上界")

        zombie = callee_w.zombie_over(resp_cap)
        if total_attempts.hi <= 1:
            conc = Interval.ONE
        else:
            denom = resp_cap + min_first_backoff
            conc = callee_w.ceil_div(denom).min(total_attempts).max(Interval.ONE)

        amp = amp.mul(total_attempts)
        max_zombie = max_zombie.max(zombie)

        wall_part = f", Obs(墙钟上界)={obs_wall.fmt()}" if obs_wall != obs else ""
        trace.append(
            f"边 {caller.name}->{callee.name} [{chain.method_class}]: "
            f"resp_cap={resp_cap.fmt()}, cap_wall={cap.fmt()} ({'; '.join(cap_notes)}), "
            f"N={total_attempts.fmt('')}, B={total_backoff.fmt()}, "
            f"Obs(对齐)={obs.fmt()}{wall_part}, Z={zombie.fmt()}"
        )

        edge_metrics_rev.append(
            EdgeMetrics(
                eid, cap, total_attempts, total_backoff, obs, callee_w, zombie, conc,
                response_cap=resp_cap, observed_wall=obs_wall, connect_cap=conn_cap,
            )
        )

        # 若 caller 不是整条链的起点，算 W(caller) 供上一跳使用
        if idx > 0:
            cw, rt, rs = compute_node_resources(caller, graph)
            leaf_sources.extend(rs)
            callee_w = cw + obs_wall
            callee_w_aligned = cw + obs
            parts = (rt + [f"Obs_wall({caller.name}->{callee.name})={obs_wall.fmt()}"])
            trace.append(f"W({caller.name}) = {' + '.join(parts)} = {callee_w.fmt()}")
        else:
            # 入口：若起点是 SVC（无 FE/GW），加上起点本地与资源耗时；若起点是 FE 或 GW，用户感知为 Obs(首边)
            if caller.kind == "SVC":
                cw, rt, rs = compute_node_resources(caller, graph)
                leaf_sources.extend(rs)
                user_worst = cw + obs
                user_worst_wall = cw + obs_wall
            else:
                user_worst = obs
                user_worst_wall = obs_wall

    edge_metrics = list(reversed(edge_metrics_rev))
    wall_summary = f", 墙钟上界 = {user_worst_wall.fmt()}" if user_worst_wall != user_worst else ""
    trace.append(
        f"模型耗时(对齐) = {user_worst.fmt()}{wall_summary}, "
        f"潜在尝试放大 = {amp.fmt('x')}, 取消未传播时剩余工作 = {max_zombie.fmt()}"
    )
    return ChainMetrics(
        chain.id, user_worst, amp, edge_metrics, max_zombie, _completeness(leaf_sources), trace,
        user_worst_wall=user_worst_wall,
    )


def _completeness(sources: list[SourceKind]) -> float | None:
    if not sources:
        return None
    known = sum(1 for s in sources if s != SourceKind.UNKNOWN)
    return known / len(sources)
