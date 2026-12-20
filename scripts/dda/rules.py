"""判定规则集（见 references/rules.md）：12 条 MVP 规则、按边去重与 .dda.yml 抑制。"""
from __future__ import annotations

from dataclasses import replace
from typing import Callable

from . import defaults
from .calculator import active_retries
from .analysis import ALL_DIMENSIONS, chain_analysis_gaps, edge_analysis_gaps
from .graph import ScanContext
from .interval import INF, compare_exceeds
from .model import (
    NON_IDEMPOTENT,
    SEVERITY_ORDER,
    Chain,
    ChainMetrics,
    Edge,
    Evidence,
    Finding,
    SourceKind,
    method_class,
)

RULES: list[tuple[str, str, Callable]] = []


def register_rule(rule_id: str, default_severity: str):
    def deco(fn: Callable):
        RULES.append((rule_id, default_severity, fn))
        return fn
    return deco


def _downgrade(sev: str) -> str:
    return {"HIGH": "MED", "MED": "LOW", "LOW": "INFO", "INFO": "INFO"}[sev]


def _prov_evidence(ctx: ScanContext, prov: tuple) -> list[Evidence]:
    return [ctx.evidence[eid] for eid in prov if eid in ctx.evidence]


def _edge_timeout_evidence(edge: Edge) -> list[Evidence]:
    evs: list[Evidence] = []
    for tv in (edge.timeout.connect, edge.timeout.read, edge.timeout.total_per_attempt, edge.timeout.total_deadline):
        if tv:
            evs.extend(tv.evidence)
    for _, tv in edge.extra_caps:
        evs.extend(tv.evidence)
    return list(dict.fromkeys(evs or edge.evidence))


def _unverified_default_candidate(tv) -> tuple[str, object] | None:
    if tv is None or tv.source != SourceKind.UNKNOWN:
        return None
    tbl = defaults.table()
    for ev in tv.evidence:
        if ev.file == "defaults.json" and ev.key in tbl:
            return ev.key, tbl[ev.key].get("value")
    return None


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
                    cand_desc = "无上限" if cand is None else f"{int(cand)}ms"
                    unverified_parts.append(f"{label}=UNKNOWN(候选默认 {cand_desc}, {did})")
                    unverified_evs.extend(tv.evidence)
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
        evs = []
        for pname, tv in parts.items():
            if tv.source == SourceKind.UNBOUNDED or (tv.source == SourceKind.FRAMEWORK_DEFAULT and tv.interval.hi >= max_def):
                bad_parts.append(f"{pname}={tv.interval.fmt()}({tv.source.value})")
                evs.extend(tv.evidence)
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
    return out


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
            for rp in active_retries(ctx.graph.edges[eid], ch.method_class):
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
            rps = [r for r in active_retries(edge, mc) if r.attempts.hi > 1]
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
            evs: list[Evidence] = []
            parts: list[str] = []
            for em in r_ems:
                ed = ctx.graph.edges[em.edge_id]
                parts.append(f"{ctx.graph.nodes[ed.caller].name}->{ctx.graph.nodes[ed.callee].name}(N={em.attempts.fmt('')})")
                for r in active_retries(ed, ch.method_class):
                    evs.extend(r.evidence)
            out.append(
                Finding(
                    rule="MULTI_LAYER_RETRY",
                    severity=sev,
                    certainty=cert,
                    edge_ids=eids,
                    method_class=ch.method_class,
                    chain_ids=[ch.id],
                    message=f"跨层重复重试 ({ch.method_class}): {' 与 '.join(parts)}",
                    evidence=list(dict.fromkeys(evs)),
                    suggestion="建议只保留最靠近下游故障点的客户端层重试，取消前端/网关层自动重试。",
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
                             and (r.applies_to_methods is None or ep.method is None or ep.method in r.applies_to_methods)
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
                out.append(
                    Finding(
                        rule="NO_BACKOFF_JITTER",
                        severity="INFO",
                        certainty="DEFINITE" if rp.attempts.lo > 1 else "POSSIBLE",
                        edge_ids=[edge.id],
                        message=f"{caller.name} -> {callee.name} ({rp.mechanism}): 该重试机制本身无退避配置项（风险在于重试本身）",
                        evidence=list(dict.fromkeys(rp.evidence)),
                        suggestion="LoadBalancer/Ribbon 重试不支持退避；如需带退避的重试请关闭该层并改由 Resilience4j 控制。",
                    )
                )
                continue
            no_delay = (not rp.backoff_ms) or all(b.hi == 0 for b in rp.backoff_ms)
            if no_delay:
                out.append(
                    Finding(
                        rule="NO_BACKOFF_JITTER",
                        severity="MED",
                        certainty="DEFINITE" if rp.attempts.lo > 1 else "POSSIBLE",
                        edge_ids=[edge.id],
                        message=f"{caller.name} -> {callee.name} ({rp.mechanism}): 重试无退避延迟（失败后立即重试）",
                        evidence=list(dict.fromkeys(rp.evidence)),
                        suggestion="启用指数退避（如起步 100–500ms、乘数 2）并打开随机抖动，避免故障瞬间打爆下游。",
                    )
                )
            elif not rp.jitter:
                out.append(
                    Finding(
                        rule="NO_BACKOFF_JITTER",
                        severity="LOW",
                        certainty="DEFINITE" if rp.attempts.lo > 1 else "POSSIBLE",
                        edge_ids=[edge.id],
                        message=f"{caller.name} -> {callee.name} ({rp.mechanism}): 重试配置了退避但未开启随机抖动（jitter）",
                        evidence=list(dict.fromkeys(rp.evidence)),
                        suggestion="开启随机抖动（如 Resilience4j enable-randomized-wait: true），打散并发重试波峰。",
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
                    )
                )
    return out


# ---------------- 9. UNIT_SUSPICIOUS ----------------
@register_rule("UNIT_SUSPICIOUS", "MED")
def check_unit_suspicious(ctx: ScanContext, chains: list[Chain], metrics_map: dict[str, ChainMetrics]) -> list[Finding]:
    out: list[Finding] = []
    seen: set[str] = set()
    for kind, val, ev in ctx.unit_checks:
        if ev.id in seen:
            continue
        if kind == "int_seconds" and val >= 300:
            seen.add(ev.id)
            out.append(
                Finding(
                    rule="UNIT_SUSPICIOUS",
                    severity="MED",
                    certainty="DEFINITE",
                    edge_ids=[],
                    message=f"{ev.key}={int(val)}：该属性单位是【秒】（当前等于 {int(val)} 秒），疑似误按毫秒填写",
                    evidence=[ev],
                    suggestion="核对单位；MyBatis default-statement-timeout / @Transactional(timeout) 单位均为秒（如 3 秒应填 3）。",
                )
            )
        elif kind == "duration_bare" and 0 < val <= 10:
            seen.add(ev.id)
            out.append(
                Finding(
                    rule="UNIT_SUSPICIOUS",
                    severity="MED",
                    certainty="DEFINITE",
                    edge_ids=[],
                    message=f"{ev.key} 填写了裸数字 {int(val)}（Spring Duration 裸数字默认按毫秒 = {int(val)}ms），疑似想写 {int(val)}s",
                    evidence=[ev],
                    suggestion="为 Spring Duration 属性显式加上单位后缀（如 3s 或 500ms）。",
                )
            )
        elif kind == "int_ms" and 0 < val <= 10:
            seen.add(ev.id)
            out.append(
                Finding(
                    rule="UNIT_SUSPICIOUS",
                    severity="MED",
                    certainty="DEFINITE",
                    edge_ids=[],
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


# ---------------- 执行、去重与抑制 ----------------
def evaluate_rules(ctx: ScanContext, chains: list[Chain], metrics_map: dict[str, ChainMetrics]) -> list[Finding]:
    raw_findings: list[Finding] = []
    for _, _, fn in RULES:
        raw_findings.extend(fn(ctx, chains, metrics_map))
    for rname, msg, evs in ctx.infos:
        raw_findings.append(
            Finding(rule=rname, severity="INFO", certainty="DEFINITE", edge_ids=[], message=msg, evidence=evs, suggestion="")
        )

    # 配置事实可独立成立；链路数值和重试风险必须携带其关联、作用域前提。
    dependent_rules = {"BUDGET_OVERFLOW", "RETRY_AMPLIFICATION", "MULTI_LAYER_RETRY",
                       "NON_IDEMPOTENT_RETRY", "NO_BACKOFF_JITTER", "CALL_CYCLE",
                       "FRONTEND_BYPASS_GATEWAY"}
    chain_index = {chain.id: chain for chain in chains}
    dependencies = {
        "RETRY_AMPLIFICATION": frozenset({"retry"}),
        "MULTI_LAYER_RETRY": frozenset({"retry"}),
        "NON_IDEMPOTENT_RETRY": frozenset({"retry"}),
        "NO_BACKOFF_JITTER": frozenset({"retry", "backoff"}),
        "CALL_CYCLE": frozenset(),
        "FRONTEND_BYPASS_GATEWAY": frozenset(),
    }
    for finding in raw_findings:
        if finding.rule not in dependent_rules:
            continue
        dimensions = dependencies.get(finding.rule, ALL_DIMENSIONS)
        gaps = [gap for edge_id in finding.edge_ids if edge_id in ctx.graph.edges
                for gap in edge_analysis_gaps(ctx.graph.edges[edge_id], dimensions=dimensions)]
        for chain_id in finding.chain_ids:
            if chain_id in chain_index:
                dependency = chain_index[chain_id]
                if finding.rule == "BUDGET_OVERFLOW" and finding.edge_ids[0] in dependency.edges:
                    start = dependency.edges.index(finding.edge_ids[0])
                    # 下游预算事实不依赖更早的上游关联；只沿本次计算用到的后缀传播未知。
                    dependency = replace(dependency, nodes=dependency.nodes[start:],
                                         edges=dependency.edges[start:],
                                         analysis_gaps=dependency.analysis_gaps if start == 0 else [])
                gaps.extend(chain_analysis_gaps(ctx, dependency, dimensions=dimensions))
        if gaps:
            finding.assumptions = list(dict.fromkeys([*finding.assumptions, *gaps]))
            finding.certainty = "POSSIBLE"
            if finding.severity == "HIGH":
                finding.severity = "MED"
            finding.gate_eligible = False
            finding.message = "待核实的候选风险：" + finding.message
        elif finding.certainty != "DEFINITE":
            finding.gate_eligible = False

    # 为只有 edge_ids 没有 chain_ids 的 finding 关联受影响链
    edge_to_chains: dict[str, list[str]] = {}
    res_to_chains: dict[str, list[str]] = {}
    for ch in chains:
        for eid in ch.edges:
            edge_to_chains.setdefault(eid, []).append(ch.id)
        for nid in ch.nodes:
            for rid in ctx.graph.nodes[nid].resources:
                res_to_chains.setdefault(rid, []).append(ch.id)

    dedup: dict[tuple, Finding] = {}
    for f in raw_findings:
        if not f.chain_ids:
            cids: list[str] = []
            for eid in f.edge_ids:
                cids.extend(edge_to_chains.get(eid, []))
                cids.extend(res_to_chains.get(eid, []))
            f.chain_ids = sorted(set(cids))
        dedup_key = (f.rule, tuple(f.edge_ids), f.method_class)
        # 同规则同边若 message 区分（如 NO_BACKOFF vs NO_JITTER 或不同属性 UNIT_SUSPICIOUS），把 severity/首证据纳入键
        if f.rule in ("NO_BACKOFF_JITTER", "UNIT_SUSPICIOUS", "INEFFECTIVE_TIMELIMITER", "ALIAS_CONFLICT"):
            dedup_key = (f.rule, tuple(f.edge_ids), f.severity, f.message)
        if dedup_key in dedup:
            existing = dedup[dedup_key]
            existing.chain_ids = sorted(set(existing.chain_ids) | set(f.chain_ids))
            existing.assumptions = list(dict.fromkeys([*existing.assumptions, *f.assumptions]))
            existing.gate_eligible = existing.gate_eligible or f.gate_eligible
            if SEVERITY_ORDER[f.severity] > SEVERITY_ORDER[existing.severity]:
                existing.severity = f.severity
                existing.certainty = f.certainty
                existing.message = f.message
            if existing.gate_eligible:
                existing.certainty = "DEFINITE"
            else:
                existing.certainty = "POSSIBLE"
                if existing.severity == "HIGH":
                    existing.severity = "MED"
        else:
            dedup[dedup_key] = f

    findings = list(dedup.values())
    for finding in findings:
        if finding.certainty != "DEFINITE":
            finding.gate_eligible = False
    _apply_suppressions(ctx, findings)
    findings.sort(key=lambda f: (-SEVERITY_ORDER[f.severity], f.rule, f.edge_ids, f.message))
    return findings


def _apply_suppressions(ctx: ScanContext, findings: list[Finding]) -> None:
    sup_list = ctx.cfg.get("suppress") or []
    if not isinstance(sup_list, list):
        return
    for item in sup_list:
        if not isinstance(item, dict):
            continue
        rule = item.get("rule")
        edge_pat = item.get("edge")
        reason = (item.get("reason") or "").strip()
        if not reason:
            findings.append(
                Finding(
                    rule="INVALID_SUPPRESS",
                    severity="INFO",
                    certainty="DEFINITE",
                    edge_ids=[edge_pat] if edge_pat else [],
                    message=f".dda.yml 中针对 {rule} 的 suppress 缺少必填 reason，抑制未生效",
                    evidence=[],
                    suggestion="在 .dda.yml suppress 条目中补充非空 reason。",
                )
            )
            continue
        for f in findings:
            if f.rule != rule:
                continue
            if not edge_pat or any(edge_pat in eid for eid in f.edge_ids):
                f.suppressed = True
                f.suppress_reason = reason
