"""Resilience4j 提取：retry / timelimiter 配置（含 base-config）与 @Retry / @TimeLimiter 注解挂载。"""
from __future__ import annotations

import math
import re
from copy import deepcopy

from .. import defaults
from ..graph import ScanContext, Service
from ..interval import Interval
from ..javasrc import JavaFile, Member, ann, literal
from ..model import Edge, Evidence, RetryPolicy, SourceKind, TimeValue, Unresolved, stable_id
from ..units import UnitError, parse_duration
from . import register_extractor, resolve_bool, resolve_count, resolve_time

ASYNC_RETURNS = frozenset({"CompletableFuture", "CompletionStage", "Mono", "Flux", "Single", "Maybe", "Flowable"})


def _is_async_return(return_type: str) -> bool:
    rt = (return_type or "").strip()
    if not rt:
        return False
    base = re.sub(r"<.*>", "", rt).strip()
    if base.endswith("[]"):
        return False
    simple = base.rsplit(".", 1)[-1].strip()
    return simple in ASYNC_RETURNS


@register_extractor("resilience4j")
def extract_resilience4j(ctx: ScanContext) -> None:
    java_index = ctx.java_index
    if java_index is None:
        return
    for svc in ctx.services.values():
        retry_map = _build_retry_policies(ctx, svc)
        tl_map = _build_timelimiters(ctx, svc)
        clients = [e for e in ctx.graph.out_edges(svc.node_id) if e.kind == "FEIGN"]
        feign_edges = {e.request_scope or e.client_name: e for e in clients}

        covered: dict[str, set[str]] = {}
        cb_seen = False
        visible = java_index.visible_types(svc.module)
        for jf in svc.java(ctx.root):
            consts = _file_string_consts(jf)
            for t in jf.types():
                if t.type_kind not in ("class", "interface", "record"):
                    continue
                is_feign_iface = t.type_kind == "interface" and ann(t, "FeignClient") is not None
                fields = java_index.receiver_fields(jf, t, visible) if not is_feign_iface else {}
                methods_by_name: dict[str, list[Member]] = {}
                for m_item in t.members:
                    if m_item.kind == "method":
                        methods_by_name.setdefault(m_item.name, []).append(m_item)
                cls_retry = ann(t, "Retry")
                cls_tl = ann(t, "TimeLimiter")
                cls_cb = ann(t, "CircuitBreaker")

                for m in t.members:
                    if m.kind != "method":
                        continue
                    ra = ann(m, "Retry") or cls_retry
                    ta = ann(m, "TimeLimiter") or cls_tl
                    cba = ann(m, "CircuitBreaker") or cls_cb
                    if not ra and not ta and not cba:
                        continue

                    # 本类自调用不会再次经过 Spring 代理，跨类嵌套目前无法证明。
                    body = jf.body_text(m, "ns")
                    if body:
                        for h_name, h_list in methods_by_name.items():
                            if h_name != m.name and any(ann(h, "Retry") or ann(h, "TimeLimiter") or ann(h, "CircuitBreaker") for h in h_list) and re.search(
                                rf"(?<![\w.])(?:this\s*\.\s*)?{re.escape(h_name)}\s*\(", body
                            ):
                                ev = ctx.ev(Evidence(jf.rel, m.line, f"{t.name}.{m.name}", h_name))
                                ctx.unresolved.append(Unresolved("BLINDSPOT", f"{t.name}#{m.name} 自调用带切面注解的方法 {h_name}，代理与嵌套作用域需运行时核对", [ev]))

                    if is_feign_iface:
                        direct_edge = feign_edges.get(jf.qualified_name(t)) or feign_edges.get(t.name)
                        if direct_edge is not None:
                            ep_labels = [
                                ep.label for ep in direct_edge.endpoints
                                if ep.evidence and ep.evidence.key.endswith(f".{m.name}")
                            ]
                            called_clients = {direct_edge.id: (direct_edge, ep_labels)}
                        else:
                            called_clients = {}
                    else:
                        called_clients = _find_called_feign_clients(jf, m, fields, feign_edges, methods_by_name, ctx.java_index, t)
                    # 每个入口方法是独立候选作用域；只有同一作用域上的策略才可能嵌套。
                    scoped = {}
                    for base_edge, labels in called_clients.values():
                        edge = deepcopy(base_edge)
                        signature = stable_id(re.sub(r"\s+", "", m.params))
                        edge.id = f"{base_edge.id}@{jf.rel}:{t.name}.{m.name}:{signature}"
                        if labels:
                            edge.endpoints = [ep for ep in edge.endpoints if ep.label in labels]
                            covered.setdefault(base_edge.id, set()).update(labels)
                        else:
                            ctx.unresolved.append(Unresolved("UNMATCHED", f"{t.name}#{m.name} 的 Feign Endpoint 无法精确关联", base_edge.evidence))
                        ctx.graph.add_edge(edge)
                        scoped[edge.id] = (edge, labels)
                    called_clients = scoped

                    if ra:
                        ev = ctx.ev(Evidence(jf.rel, ra.line, f"@Retry({t.name}.{m.name})", ra.raw))
                        rname = _resolve_ann_name(ra.args, consts, ctx.java_index, jf, t, visible)
                        if not rname:
                            ctx.unresolved.append(Unresolved("DYNAMIC_CODE", f"@Retry name 非常量: {ev.loc}", [ev]))
                        elif not called_clients:
                            ctx.unresolved.append(
                                Unresolved("UNMATCHED", f"@Retry(name={rname!r}) 位于 {t.name}#{m.name}，未识别出 Feign 调用", [ev])
                            )
                        else:
                            pol = _get_or_default_retry(ctx, retry_map, rname, ev)
                            for edge, ep_labels in called_clients.values():
                                edge.retries.append(
                                    RetryPolicy(
                                        mechanism=pol.mechanism,
                                        attempts=pol.attempts,
                                        backoff_ms=pol.backoff_ms,
                                        jitter=pol.jitter,
                                        exponential=pol.exponential,
                                        applies_to_methods=pol.applies_to_methods,
                                        confidence=pol.confidence,
                                        source=pol.source,
                                        evidence=[ev] + pol.evidence,
                                        endpoints=ep_labels or None,
                                        order=40,
                                    )
                                )

                    if ta:
                        ev = ctx.ev(Evidence(jf.rel, ta.line, f"@TimeLimiter({t.name}.{m.name})", ta.raw))
                        tname = _resolve_ann_name(ta.args, consts, ctx.java_index, jf, t, visible)
                        is_async = _is_async_return(m.return_type)
                        reason = "" if is_async else f"方法 {t.name}#{m.name} 返回同步类型 {m.return_type or 'void'}"
                        tv = _get_or_default_tl(ctx, tl_map, tname, ev) if tname else TimeValue(
                            Interval.unknown((ev.id,)), SourceKind.UNKNOWN, [ev]
                        )
                        if not tname:
                            ctx.unresolved.append(Unresolved("DYNAMIC_CODE", f"@TimeLimiter name 非常量: {ev.loc}", [ev]))
                        if not is_async and not called_clients:
                            ctx.ineffective_tl.append(("", ev, reason))
                        for edge, _ in called_clients.values():
                            if not is_async:
                                ctx.ineffective_tl.append((edge.id, ev, reason))
                                if edge.timeout.total_per_attempt is None:
                                    edge.timeout.total_per_attempt = tv
                                    edge.timeout.effective = False
                                    edge.timeout.ineffective_reason = reason
                            else:
                                if ctx.cfg.get("resilience4j_order") == "timelimiter-outer":
                                    # TimeLimiter 在外层：限制含全部重试与退避的总时长。
                                    edge.timeout.total_deadline = tv
                                else:
                                    edge.timeout.total_per_attempt = tv
                                edge.timeout.effective = True

                    if cba:
                        cb_seen = True
                        ev = ctx.ev(Evidence(jf.rel, cba.line, f"@CircuitBreaker({t.name}.{m.name})", cba.raw))
                        cb_name = _resolve_ann_name(cba.args, consts, ctx.java_index, jf, t, visible)
                        fallback = cba.args.get("fallbackMethod")
                        msg = (
                            f"@CircuitBreaker(name={cb_name or '?'}) 位于 {t.name}#{m.name}：熔断开路快速失败"
                            "不增加等待上界，但 fallback 与 Retry/TimeLimiter 嵌套顺序未纳入预算模型"
                            + (f"（fallbackMethod={fallback} 可能再次调用下游）" if fallback else "")
                        )
                        ctx.unresolved.append(Unresolved("BLINDSPOT", msg, [ev], svc.node_id))
                        for edge, _ in called_clients.values():
                            edge.analysis_gaps.append("熔断器 fallback/嵌套顺序未建模，预算为不含 fallback 的上界")

        if not cb_seen and svc.props.has_prefix("resilience4j.circuitbreaker"):
            ctx.unresolved.append(Unresolved(
                "BLINDSPOT",
                f"{svc.name}: 存在 resilience4j.circuitbreaker 配置但未发现 @CircuitBreaker 注解，"
                "编程式熔断器作用域未纳入预算模型",
                [], svc.node_id,
            ))
        # 已单独展开的 Endpoint 从无作用域边移除，未加注解的方法仍保留原始策略。
        for edge in feign_edges.values():
            covered_labels = covered.get(edge.id, set())
            if not covered_labels:
                continue
            edge.endpoints = [ep for ep in edge.endpoints if ep.label not in covered_labels]
            if not edge.endpoints:
                ctx.graph.edges.pop(edge.id, None)
        # 实例配置仅定义策略，不能单凭名字相同推断已在调用中启用。


def _lookup_r4j_prop(ps, kind: str, inst_or_cfg: str, is_instance: bool, prop: str):
    if is_instance:
        r = ps.get(f"resilience4j.{kind}.instances.{inst_or_cfg}.{prop}")
        if r is not None:
            return r
        bc = ps.get(f"resilience4j.{kind}.instances.{inst_or_cfg}.base-config")
        cfg_name = bc.value if bc else "default"
    else:
        cfg_name = inst_or_cfg
    r = ps.get(f"resilience4j.{kind}.configs.{cfg_name}.{prop}")
    if r is not None:
        return r
    if cfg_name != "default":
        return ps.get(f"resilience4j.{kind}.configs.default.{prop}")
    return None


def _build_retry_policies(ctx: ScanContext, svc: Service) -> dict[str, RetryPolicy]:
    ps = svc.props
    out: dict[str, RetryPolicy] = {}
    names = [(c, False) for c in ps.children("resilience4j.retry.configs")] + \
            [(i, True) for i in ps.children("resilience4j.retry.instances")]
    for name, is_inst in names:
        ma_res = _lookup_r4j_prop(ps, "retry", name, is_inst, "max-attempts")
        wd_res = _lookup_r4j_prop(ps, "retry", name, is_inst, "wait-duration")
        exp_res = _lookup_r4j_prop(ps, "retry", name, is_inst, "enable-exponential-backoff")
        mult_res = _lookup_r4j_prop(ps, "retry", name, is_inst, "exponential-backoff-multiplier")
        maxw_res = _lookup_r4j_prop(ps, "retry", name, is_inst, "exponential-max-wait-duration")
        jit_res = _lookup_r4j_prop(ps, "retry", name, is_inst, "enable-randomized-wait")
        jfac_res = _lookup_r4j_prop(ps, "retry", name, is_inst, "randomized-wait-factor")

        attempts, src, evs, _ = resolve_count(ctx, ma_res, add_initial=False, default_id="resilience4j.retry.max-attempts")
        wd_tv = resolve_time(ctx, wd_res, "duration", default_id="resilience4j.retry.wait-duration", zero="zero")
        evs = evs + [e for e in wd_tv.evidence if e not in evs]

        exp = resolve_bool(exp_res, False)
        jit = resolve_bool(jit_res, False)
        mult_val = _parse_finite_float(mult_res.value) if mult_res else None
        jfac_val = _parse_finite_float(jfac_res.value) if jfac_res else None
        mult = mult_val if (mult_val is not None and mult_val > 0) else float(
            defaults.raw("resilience4j.retry.exponential-backoff-multiplier")
        )
        jfac = jfac_val if (jfac_val is not None and 0.0 <= jfac_val < 1.0) else float(
            defaults.raw("resilience4j.retry.randomized-wait-factor")
        )
        unknown_factor = False
        if exp:
            if mult_res is None:
                evs.append(ctx.ev(defaults.evidence("resilience4j.retry.exponential-backoff-multiplier")))
                if defaults.table()["resilience4j.retry.exponential-backoff-multiplier"]["status"] != "corroborated":
                    unknown_factor = True
                    ctx.unresolved.append(Unresolved("DYNAMIC_CODE", "Resilience4j 默认倍率未核实: resilience4j.retry.exponential-backoff-multiplier", [evs[-1]], svc.node_id))
            elif mult_val is None or mult_val <= 0:
                unknown_factor = True
                m_ev = ctx.ev(mult_res.evidence)
                ctx.unresolved.append(Unresolved("DYNAMIC_CODE", f"Resilience4j 指数退避倍率非法或无法求值: {mult_res.value}", [m_ev], svc.node_id))
        if jit:
            if jfac_res is None:
                evs.append(ctx.ev(defaults.evidence("resilience4j.retry.randomized-wait-factor")))
                if defaults.table()["resilience4j.retry.randomized-wait-factor"]["status"] != "corroborated":
                    unknown_factor = True
                    ctx.unresolved.append(Unresolved("DYNAMIC_CODE", "Resilience4j 默认抖动因子未核实: resilience4j.retry.randomized-wait-factor", [evs[-1]], svc.node_id))
            elif jfac_val is None or not (0.0 <= jfac_val < 1.0):
                unknown_factor = True
                j_ev = ctx.ev(jfac_res.evidence)
                ctx.unresolved.append(Unresolved("DYNAMIC_CODE", f"Resilience4j 抖动因子非法（需在 [0, 1)）: {jfac_res.value}", [j_ev], svc.node_id))
        maxw = float("inf")
        if maxw_res:
            try:
                parsed_maxw, _ = parse_duration(maxw_res.value)
                if not math.isfinite(parsed_maxw) or parsed_maxw < 0:
                    raise UnitError(f"非法退避上限: {maxw_res.value!r}")
                maxw = parsed_maxw
            except UnitError as err:
                unknown_factor = True
                mw_ev = ctx.ev(maxw_res.evidence)
                ctx.unresolved.append(
                    Unresolved(
                        "UNIT_ERROR",
                        f"Resilience4j exponential-max-wait-duration 解析失败 ({err})",
                        [mw_ev],
                        svc.node_id,
                    )
                )

        cnt = max(0, int(attempts.hi if not attempts.has_inf else 5) - 1)
        backoffs: list[Interval] = []
        for k in range(cnt):
            base = wd_tv.interval
            if unknown_factor:
                b = Interval.unknown()
            else:
                exp_mul = (mult ** k) if exp else 1.0
                if jit:
                    factor_iv = Interval(max(0.0, 1.0 - jfac) * exp_mul, (1.0 + jfac) * exp_mul)
                else:
                    factor_iv = Interval.exact(exp_mul)
                b = base.mul(factor_iv)
                if maxw < float("inf"):
                    b = b.min(Interval.exact(maxw))
            backoffs.append(b)

        out[name] = RetryPolicy(
            mechanism="resilience4j",
            attempts=attempts,
            backoff_ms=backoffs,
            jitter=jit,
            exponential=exp,
            applies_to_methods=None,
            confidence="HIGH",
            source=src,
            evidence=evs,
            order=40,
        )
    return out


def _build_timelimiters(ctx: ScanContext, svc: Service) -> dict[str, TimeValue]:
    ps = svc.props
    out: dict[str, TimeValue] = {}
    names = [(c, False) for c in ps.children("resilience4j.timelimiter.configs")] + \
            [(i, True) for i in ps.children("resilience4j.timelimiter.instances")]
    for name, is_inst in names:
        td_res = _lookup_r4j_prop(ps, "timelimiter", name, is_inst, "timeout-duration")
        out[name] = resolve_time(ctx, td_res, "duration", default_id="resilience4j.timelimiter.timeout-duration")
    return out


def _get_or_default_retry(ctx: ScanContext, retry_map: dict[str, RetryPolicy], name: str, ev: Evidence) -> RetryPolicy:
    if name in retry_map:
        return retry_map[name]
    if "default" in retry_map:
        return retry_map["default"]
    ma_ev = ctx.ev(defaults.evidence("resilience4j.retry.max-attempts"))
    wd_ev = ctx.ev(defaults.evidence("resilience4j.retry.wait-duration"))
    n = int(defaults.raw("resilience4j.retry.max-attempts"))
    w = float(defaults.raw("resilience4j.retry.wait-duration"))
    return RetryPolicy(
        mechanism="resilience4j",
        attempts=Interval.exact(n, (ma_ev.id,)),
        backoff_ms=[Interval.exact(w, (wd_ev.id,)) for _ in range(n - 1)],
        jitter=False,
        exponential=False,
        applies_to_methods=None,
        confidence="MEDIUM",
        source=SourceKind.FRAMEWORK_DEFAULT,
        evidence=[ma_ev, wd_ev],
        order=40,
    )


def _get_or_default_tl(ctx: ScanContext, tl_map: dict[str, TimeValue], name: str, ev: Evidence) -> TimeValue:
    if name in tl_map:
        return tl_map[name]
    if "default" in tl_map:
        return tl_map["default"]
    return resolve_time(ctx, None, "duration", default_id="resilience4j.timelimiter.timeout-duration")


def _file_string_consts(jf: JavaFile) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in re.finditer(r"\bstatic\s+final\s+String\s+([A-Za-z_]\w*)\s*=\s*(\"[^\"]*\")\s*;", jf.nc):
        lit = literal(m.group(2))
        if lit is not None:
            out[m.group(1)] = lit
    return out


def _resolve_ann_name(
    args: dict[str, str],
    consts: dict[str, str],
    index=None,
    jf: JavaFile | None = None,
    owner: Member | None = None,
    visible: dict | None = None,
) -> str | None:
    raw = args.get("name") or args.get("value")
    if not raw:
        return None
    if index is not None and jf is not None and owner is not None and visible is not None:
        resolved = index.string_constant(jf, raw, visible, jf.qualified_name(owner))
        if resolved is not None:
            return resolved
    lit = literal(raw)
    if lit is not None:
        return lit
    key = raw.strip().split(".")[-1]
    return consts.get(key)


def _find_called_feign_clients(
    jf: JavaFile,
    m: Member,
    fields: dict,
    feign_edges: dict[str, Edge],
    methods_by_name: dict[str, list[Member]],
    index,
    owner: Member,
) -> dict[str, tuple[Edge, list[str]]]:
    """用同一类型索引绑定调用，保留一层本类辅助方法的已有覆盖（支持重载方法）。"""
    methods = [m]
    for call in re.finditer(r"(?<![.\w])([A-Za-z_]\w*)\s*\(", jf.body_text(m, "ns")):
        for helper in methods_by_name.get(call.group(1), ()):
            if helper is not m and helper not in methods:
                methods.append(helper)
    hit: dict[str, tuple[Edge, list[str]]] = {}
    for method in methods:
        for fqcn, name, _field_ev, _call_ev in index.method_calls(jf, owner, method, fields):
            edge = feign_edges.get(fqcn)
            if edge is None:
                continue
            if edge.id not in hit:
                hit[edge.id] = (edge, [])
            labels = hit[edge.id][1]
            for ep in edge.endpoints:
                if ep.evidence and ep.evidence.key.endswith(f".{name}") and ep.label not in labels:
                    labels.append(ep.label)
    return hit


def _parse_finite_float(s: str) -> float | None:
    try:
        v = float(s)
        return v if math.isfinite(v) else None
    except ValueError:
        return None


def _is_float(s: str) -> bool:
    return _parse_finite_float(s) is not None
