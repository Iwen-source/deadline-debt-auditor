"""超时与预算类规则：BUDGET_OVERFLOW、UNBOUNDED_WAIT、TimeLimiter、单位误配与建连/响应失衡。"""
from __future__ import annotations

from ..calculator import edge_caps
from ..graph import ScanContext
from ..interval import compare_exceeds
from ..model import Chain, ChainMetrics, Evidence, Finding, SourceKind
from .registry import (
    _edge_timeout_evidence,
    _prov_evidence,
    _unverified_default_candidate,
    register_rule,
)


# ---------------- 1. BUDGET_OVERFLOW ----------------
@register_rule("BUDGET_OVERFLOW", "HIGH")
def check_budget_overflow(ctx: ScanContext, chains: list[Chain], metrics_map: dict[str, ChainMetrics]) -> list[Finding]:
    out: list[Finding] = []
    for ch in chains:
        cm = metrics_map[ch.id]
        for em in cm.edges:
            edge = ctx.graph.edges[em.edge_id]
            callee = ctx.graph.nodes[edge.callee]
            if callee.kind == "EXT":
                continue
            rcap = em.response_cap if em.response_cap is not None else em.cap
            cert = compare_exceeds(em.callee_work, rcap)
            if not cert:
                continue
            sev = "HIGH" if cert == "DEFINITE" else "MED"
            caller = ctx.graph.nodes[edge.caller]
            evs = list(dict.fromkeys(_edge_timeout_evidence(edge) + _prov_evidence(ctx, em.callee_work.prov)))
            out.append(
                Finding(
                    rule="BUDGET_OVERFLOW",
                    severity=sev,
                    certainty=cert,
                    edge_ids=[edge.id],
                    method_class=ch.method_class,
                    chain_ids=[ch.id],
                    message=(
                        f"{caller.name} -> {callee.name}: 外层响应上限 {rcap.fmt()} < "
                        f"内层最坏工作时长 {em.callee_work.fmt()}（僵尸工作 {em.zombie.fmt()}）"
                    ),
                    evidence=evs,
                    suggestion="优先减少内层重试次数（只保留一层重试），再收紧内层单次超时，使内层总最坏耗时 < 外层单次上限 × 0.9。",
                    gate_eligible=(cert == "DEFINITE"),
                )
            )
    return out


# ---------------- 2. UNBOUNDED_WAIT ----------------
@register_rule("UNBOUNDED_WAIT", "HIGH")
def check_unbounded_wait(ctx: ScanContext, chains: list[Chain], metrics_map: dict[str, ChainMetrics]) -> list[Finding]:
    max_def = float(ctx.cfg["thresholds"].get("max_default_ms", 30000))
    out: list[Finding] = []

    for edge in ctx.graph.edges.values():
        caller = ctx.graph.nodes[edge.caller]
        callee = ctx.graph.nodes[edge.callee]
        tp = edge.timeout
        bad_parts: list[str] = []
        unverified_parts: list[str] = []
        evs: list[Evidence] = []
        unverified_evs: list[Evidence] = []
        parts_list = (("connect", tp.connect), ("read/response", tp.read), ("timeout", tp.total_per_attempt if tp.effective else None))
        for label, tv in parts_list:
            if tv is None:
                continue
            if tv.source == SourceKind.UNBOUNDED or (tv.source == SourceKind.FRAMEWORK_DEFAULT and tv.interval.hi >= max_def):
                bad_parts.append(f"{label}={tv.interval.fmt()}({tv.source.value})")
                evs.extend(tv.evidence)
            else:
                cand_info = _unverified_default_candidate(tv)
                if cand_info is not None:
                    did, cand = cand_info
                    if cand is None or (isinstance(cand, (int, float)) and cand >= max_def):
                        cand_desc = "无上限" if cand is None else f"{int(cand)}ms"
                        unverified_parts.append(f"{label}=UNKNOWN(候选默认 {cand_desc}, {did})")
                        unverified_evs.extend(tv.evidence)
        if not bad_parts and not unverified_parts and tp.connect is not None and tp.read is not None:
            c_info = _unverified_default_candidate(tp.connect)
            r_info = _unverified_default_candidate(tp.read)
            if c_info is not None and r_info is not None:
                for label, tv, (did, cand) in (("connect", tp.connect, c_info), ("read/response", tp.read, r_info)):
                    cand_desc = f"{int(cand)}ms" if isinstance(cand, (int, float)) else "无上限"
                    unverified_parts.append(f"{label}=UNKNOWN(候选默认 {cand_desc}, {did})")
                    unverified_evs.extend(tv.evidence)
        # 与 calculator 同口径：更小的有效上限（TimeLimiter/共享预算/extra_caps）
        # 已盖住无上限或大默认时，实际等待有界，不报假阳性。
        wall_cap = edge_caps(edge)[0]
        if wall_cap.hi < max_def:
            bad_parts = []
            unverified_parts = []
        if bad_parts:
            out.append(
                Finding(
                    rule="UNBOUNDED_WAIT",
                    severity="HIGH",
                    certainty="DEFINITE",
                    edge_ids=[edge.id],
                    message=f"{caller.name} -> {callee.name} ({edge.client_name}): 出站调用缺少显式合理超时 [{', '.join(bad_parts)}]",
                    evidence=list(dict.fromkeys(evs + edge.evidence)),
                    suggestion=f"显式配置 connect 与 read/response 超时，避免依赖无上限或 ≥ {int(max_def)}ms 的框架默认值。",
                )
            )
        elif unverified_parts:
            out.append(
                Finding(
                    rule="UNBOUNDED_WAIT",
                    severity="MED",
                    certainty="POSSIBLE",
                    edge_ids=[edge.id],
                    message=f"{caller.name} -> {callee.name} ({edge.client_name}): 出站调用未显式配置超时，框架默认值未经核实 [{', '.join(unverified_parts)}]",
                    evidence=list(dict.fromkeys(unverified_evs + edge.evidence)),
                    suggestion=f"显式配置 connect 与 read/response 超时，避免依赖未经核实或 ≥ {int(max_def)}ms 的框架默认值。",
                    gate_eligible=False,
                )
            )

    for rid, parts in ctx.resource_parts.items():
        res_node = ctx.graph.nodes[rid]
        bad_parts = []
        unverified_parts = []
        evs = []
        unverified_evs = []
        for pname, tv in parts.items():
            if tv.source == SourceKind.UNBOUNDED or (tv.source == SourceKind.FRAMEWORK_DEFAULT and tv.interval.hi >= max_def):
                bad_parts.append(f"{pname}={tv.interval.fmt()}({tv.source.value})")
                evs.extend(tv.evidence)
            else:
                cand_info = _unverified_default_candidate(tv)
                if cand_info is not None:
                    did, cand = cand_info
                    if cand is None or (isinstance(cand, (int, float)) and cand >= max_def):
                        cand_desc = "无上限" if cand is None else f"{int(cand)}ms"
                        unverified_parts.append(f"{pname}=UNKNOWN(候选默认 {cand_desc}, {did})")
                        unverified_evs.extend(tv.evidence)
                elif pname == "statement" and tv.source == SourceKind.UNKNOWN and tv.interval.has_inf:
                    unverified_parts.append(f"{pname}=UNKNOWN(SQL 语句超时未显式配置，由驱动 queryTimeout/socketTimeout 决定)")
                    unverified_evs.extend(tv.evidence)
        if bad_parts:
            redis_default_note = ""
            if any(e.key == "redis.lettuce.timeout" for e in evs):
                redis_default_note = "（按 Lettuce 默认 60s 假设，Redis 客户端未确认）"
            out.append(
                Finding(
                    rule="UNBOUNDED_WAIT",
                    severity="MED",
                    certainty="DEFINITE",
                    edge_ids=[rid],
                    message=f"资源 {res_node.name}: 存在无上限或过大默认等待 [{', '.join(bad_parts)}]{redis_default_note}",
                    evidence=list(dict.fromkeys(evs)),
                    suggestion="为 MyBatis 配置 default-statement-timeout（注意单位为秒），并收紧 Hikari connection-timeout / Redis timeout。",
                )
            )
        elif unverified_parts:
            out.append(
                Finding(
                    rule="UNBOUNDED_WAIT",
                    severity="MED",
                    certainty="POSSIBLE",
                    edge_ids=[rid],
                    message=f"资源 {res_node.name}: 语句/资源等待超时未显式配置，默认行为未经核实 [{', '.join(unverified_parts)}]",
                    evidence=list(dict.fromkeys(unverified_evs)),
                    suggestion="核对数据库驱动 queryTimeout/socketTimeout，并为 MyBatis 配置 default-statement-timeout（注意单位为秒）。",
                    gate_eligible=False,
                )
            )
    return out


# ---------------- 7. INEFFECTIVE_TIMELIMITER ----------------
@register_rule("INEFFECTIVE_TIMELIMITER", "HIGH")
def check_ineffective_timelimiter(ctx: ScanContext, chains: list[Chain], metrics_map: dict[str, ChainMetrics]) -> list[Finding]:
    out: list[Finding] = []
    for eid, ev, reason in ctx.ineffective_tl:
        out.append(
            Finding(
                rule="INEFFECTIVE_TIMELIMITER",
                severity="HIGH",
                certainty="DEFINITE",
                edge_ids=[eid] if eid else [],
                message=f"@TimeLimiter 不生效：{reason}（Resilience4j @TimeLimiter 仅支持 CompletableFuture/Mono/Flux 等异步返回类型）",
                evidence=[ev],
                suggestion="将方法返回类型改为 CompletableFuture，或移除 @TimeLimiter 并改用 Feign connect/read-timeout 控制同步调用超时。",
            )
        )
    return out


# ---------------- 8. HIDDEN_DEFAULT_TIMELIMITER ----------------
@register_rule("HIDDEN_DEFAULT_TIMELIMITER", "MED")
def check_hidden_default_timelimiter(ctx: ScanContext, chains: list[Chain], metrics_map: dict[str, ChainMetrics]) -> list[Finding]:
    out: list[Finding] = []
    for edge in ctx.graph.edges.values():
        for lbl, tv in edge.extra_caps:
            if lbl != "openfeign-circuitbreaker-timelimiter" or not (
                tv.source == SourceKind.FRAMEWORK_DEFAULT or
                any(e.key == "openfeign.circuitbreaker.timelimiter" for e in tv.evidence)
            ):
                continue
            read_tv = edge.timeout.read
            if read_tv and (tv.source == SourceKind.UNKNOWN or read_tv.interval.lo > tv.interval.hi):
                caller = ctx.graph.nodes[edge.caller]
                callee = ctx.graph.nodes[edge.callee]
                out.append(
                    Finding(
                        rule="HIDDEN_DEFAULT_TIMELIMITER",
                        severity="MED",
                        certainty="POSSIBLE" if tv.source == SourceKind.UNKNOWN else "DEFINITE",
                        edge_ids=[edge.id],
                        message=(
                            f"{caller.name} -> {callee.name}: 开启了 openfeign.circuitbreaker 但未配置 TimeLimiter，"
                            f"默认值/实际集成行为需核实，可能提前截断 Feign read-timeout ({read_tv.interval.fmt()})"
                        ),
                        evidence=list(dict.fromkeys(tv.evidence + read_tv.evidence)),
                        suggestion="显式配置 resilience4j.timelimiter.configs.default.timeout-duration，使其与 Feign connect+read 超时对齐。",
                        gate_eligible=(tv.source != SourceKind.UNKNOWN),
                    )
                )
    return out


# ---------------- 9. UNIT_SUSPICIOUS ----------------
@register_rule("UNIT_SUSPICIOUS", "MED")
def check_unit_suspicious(ctx: ScanContext, chains: list[Chain], metrics_map: dict[str, ChainMetrics]) -> list[Finding]:
    out: list[Finding] = []
    seen: set[tuple[str, str | None]] = set()
    for item in ctx.unit_checks:
        if len(item) == 4:
            kind, val, ev, owner_id = item
        else:
            kind, val, ev = item
            owner_id = None
        seen_key = (ev.id, owner_id)
        if seen_key in seen:
            continue
        eids: list[str] = [owner_id] if owner_id else []
        if kind == "int_seconds" and val >= 300:
            seen.add(seen_key)
            out.append(
                Finding(
                    rule="UNIT_SUSPICIOUS",
                    severity="MED",
                    certainty="DEFINITE",
                    edge_ids=eids,
                    message=f"{ev.key}={int(val)}：该属性单位是【秒】（当前等于 {int(val)} 秒），疑似误按毫秒填写",
                    evidence=[ev],
                    suggestion="核对单位；MyBatis default-statement-timeout / @Transactional(timeout) 单位均为秒（如 3 秒应填 3）。",
                )
            )
        elif kind == "duration_bare" and 0 < val <= 10:
            seen.add(seen_key)
            out.append(
                Finding(
                    rule="UNIT_SUSPICIOUS",
                    severity="MED",
                    certainty="DEFINITE",
                    edge_ids=eids,
                    message=f"{ev.key} 填写了裸数字 {int(val)}（Spring Duration 裸数字默认按毫秒 = {int(val)}ms），疑似想写 {int(val)}s",
                    evidence=[ev],
                    suggestion="为 Spring Duration 属性显式加上单位后缀（如 3s 或 500ms）。",
                )
            )
        elif kind == "int_ms" and 0 < val <= 10:
            seen.add(seen_key)
            out.append(
                Finding(
                    rule="UNIT_SUSPICIOUS",
                    severity="MED",
                    certainty="DEFINITE",
                    edge_ids=eids,
                    message=f"{ev.key}={int(val)}：该属性单位是【毫秒】（仅 {int(val)}ms），疑似误按秒填写",
                    evidence=[ev],
                    suggestion="将值改为毫秒数（如 3 秒填 3000）。",
                )
            )
    return out


# ---------------- 10. CONNECT_READ_IMBALANCE ----------------
@register_rule("CONNECT_READ_IMBALANCE", "LOW")
def check_connect_read_imbalance(ctx: ScanContext, chains: list[Chain], metrics_map: dict[str, ChainMetrics]) -> list[Finding]:
    out: list[Finding] = []
    for edge in ctx.graph.edges.values():
        c, r = edge.timeout.connect, edge.timeout.read
        if not c or not r:
            continue
        caller = ctx.graph.nodes[edge.caller]
        callee = ctx.graph.nodes[edge.callee]
        if r.source != SourceKind.FRAMEWORK_DEFAULT and c.source == SourceKind.FRAMEWORK_DEFAULT and c.interval.lo >= 5000:
            out.append(
                Finding(
                    rule="CONNECT_READ_IMBALANCE",
                    severity="LOW",
                    certainty="DEFINITE",
                    edge_ids=[edge.id],
                    message=f"{caller.name} -> {callee.name}: 只配置了 read/response ({r.interval.fmt()})，未配置 connect（落到默认 {c.interval.fmt()}）",
                    evidence=list(dict.fromkeys(r.evidence + c.evidence)),
                    suggestion="显式配置较短的 connect-timeout（内网通常 200–1000ms），以便目标宕机时快速失败。",
                )
            )
        elif r.source not in (SourceKind.FRAMEWORK_DEFAULT, SourceKind.UNKNOWN) and c.source == SourceKind.UNKNOWN:
            cand_info = _unverified_default_candidate(c)
            if cand_info is not None:
                did, cand = cand_info
                if cand is None or (isinstance(cand, (int, float)) and (cand >= 5000 or (not r.interval.has_inf and r.interval.hi > 0 and cand >= r.interval.hi))):
                    cand_desc = "无上限" if cand is None else f"{int(cand)}ms"
                    out.append(
                        Finding(
                            rule="CONNECT_READ_IMBALANCE",
                            severity="LOW",
                            certainty="POSSIBLE",
                            edge_ids=[edge.id],
                            message=(
                                f"{caller.name} -> {callee.name}: 只配置了 read/response ({r.interval.fmt()})，"
                                f"connect 未显式配置且框架默认值未经核实（候选值 {cand_desc}，见 defaults.json 证据 {did}），"
                                f"若默认生效则 connect ≫ read"
                            ),
                            evidence=list(dict.fromkeys(r.evidence + c.evidence)),
                            suggestion="显式配置较短的 connect-timeout（内网通常 200–1000ms），避免依赖未经核实的框架默认值。",
                            gate_eligible=False,
                        )
                    )
        elif not c.interval.has_inf and not r.interval.has_inf and r.interval.hi > 0 and c.interval.lo >= r.interval.hi:
            if c.source == SourceKind.FRAMEWORK_DEFAULT and r.source == SourceKind.FRAMEWORK_DEFAULT:
                continue
            out.append(
                Finding(
                    rule="CONNECT_READ_IMBALANCE",
                    severity="LOW",
                    certainty="DEFINITE",
                    edge_ids=[edge.id],
                    message=f"{caller.name} -> {callee.name}: connect 超时 ({c.interval.fmt()}) ≥ read/response 超时 ({r.interval.fmt()})",
                    evidence=list(dict.fromkeys(c.evidence + r.evidence)),
                    suggestion="TCP 建连超时应明显小于业务响应超时（如 connect 500ms、read 2000ms）。",
                )
            )
    return out
