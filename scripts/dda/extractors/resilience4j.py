"""Resilience4j 提取：retry / timelimiter 配置（含 base-config）与 @Retry / @TimeLimiter 注解挂载。"""
from __future__ import annotations

import re
from copy import deepcopy

from .. import defaults
from ..graph import ScanContext, Service
from ..interval import Interval
from ..javasrc import JavaFile, Member, ann, literal
from ..model import Edge, Evidence, RetryPolicy, SourceKind, TimeValue, Unresolved, stable_id
from ..units import UnitError, parse_duration
from . import register_extractor, resolve_bool, resolve_count, resolve_time

ASYNC_RETURNS = ("CompletableFuture", "CompletionStage", "Mono", "Flux", "Future")


@register_extractor("resilience4j")
def extract_resilience4j(ctx: ScanContext) -> None:
    for svc in ctx.services.values():
        retry_map = _build_retry_policies(ctx, svc)
        tl_map = _build_timelimiters(ctx, svc)
        clients = [e for e in ctx.graph.out_edges(svc.node_id) if e.kind == "FEIGN"]
        feign_edges = {e.request_scope or e.client_name: e for e in clients}

        covered: dict[str, set[str]] = {}
        for jf in svc.java(ctx.root):
            consts = _file_string_consts(jf)
            for t in jf.types():
                if t.type_kind != "class":
                    continue
                fields = ctx.java_index.receiver_fields(jf, t, ctx.java_index.visible_types(svc.module))
                methods_by_name = {m.name: m for m in t.members if m.kind == "method"}
                cls_retry = ann(t, "Retry")
                cls_tl = ann(t, "TimeLimiter")

                for m in t.members:
                    if m.kind != "method":
                        continue
                    ra = ann(m, "Retry") or cls_retry
                    ta = ann(m, "TimeLimiter") or cls_tl
                    if not ra and not ta:
                        continue

                    # 本类自调用不会再次经过 Spring 代理，跨类嵌套目前无法证明。
                    body = jf.body_text(m, "ns")
                    for helper in methods_by_name.values():
                        if helper.name != m.name and (ann(helper, "Retry") or ann(helper, "TimeLimiter")) and re.search(
                            rf"(?<![\w.])(?:this\s*\.\s*)?{re.escape(helper.name)}\s*\(", body
                        ):
                            ev = ctx.ev(Evidence(jf.rel, m.line, f"{t.name}.{m.name}", helper.name))
                            ctx.unresolved.append(Unresolved("BLINDSPOT", f"{t.name}#{m.name} 自调用带切面注解的方法 {helper.name}，代理与嵌套作用域需运行时核对", [ev]))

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
                        rname = _resolve_ann_name(ra.args, consts)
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
                        tname = _resolve_ann_name(ta.args, consts)
                        is_async = any(ar in m.return_type for ar in ASYNC_RETURNS)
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
                                edge.timeout.total_per_attempt = tv
                                edge.timeout.effective = True

        # 已单独展开的 Endpoint 从无作用域边移除，未加注解的方法仍保留原始策略。
        for edge in feign_edges.values():
            labels = covered.get(edge.id, set())
            if not labels:
                continue
            edge.endpoints = [ep for ep in edge.endpoints if ep.label not in labels]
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
        wd_tv = resolve_time(ctx, wd_res, "duration", default_id="resilience4j.retry.wait-duration")
        evs = evs + [e for e in wd_tv.evidence if e not in evs]

        exp = resolve_bool(exp_res, False)
        jit = resolve_bool(jit_res, False)
        mult = float(mult_res.value) if (mult_res and _is_float(mult_res.value)) else float(
            defaults.raw("resilience4j.retry.exponential-backoff-multiplier")
        )
        jfac = float(jfac_res.value) if (jfac_res and _is_float(jfac_res.value)) else float(
            defaults.raw("resilience4j.retry.randomized-wait-factor")
        )
        unknown_factor = False
        for enabled, explicit, default_id in (
            (exp, mult_res, "resilience4j.retry.exponential-backoff-multiplier"),
            (jit, jfac_res, "resilience4j.retry.randomized-wait-factor"),
        ):
            if enabled and explicit is None:
                evs.append(ctx.ev(defaults.evidence(default_id)))
                if defaults.table()[default_id]["status"] != "corroborated":
                    unknown_factor = True
                    ctx.unresolved.append(Unresolved("DYNAMIC_CODE", f"Resilience4j 默认倍率未核实: {default_id}", [evs[-1]]))
            elif enabled and not _is_float(explicit.value):
                unknown_factor = True
                ctx.unresolved.append(Unresolved("DYNAMIC_CODE", f"Resilience4j 退避倍率无法求值: {explicit.value}", [explicit.evidence]))
        maxw = float("inf")
        if maxw_res:
            try:
                maxw, _ = parse_duration(maxw_res.value)
            except UnitError as err:
                mw_ev = ctx.ev(maxw_res.evidence)
                ctx.unresolved.append(
                    Unresolved(
                        "UNIT_ERROR",
                        f"Resilience4j exponential-max-wait-duration 解析失败 ({err})",
                        [mw_ev],
                    )
                )

        cnt = max(0, int(attempts.hi if not attempts.has_inf else 5) - 1)
        backoffs: list[Interval] = []
        for k in range(cnt):
            base = wd_tv.interval
            factor = (mult ** k if exp else 1.0) * (1.0 + jfac if jit else 1.0)
            b = Interval.unknown() if unknown_factor else base.mul(Interval.exact(factor))
            if maxw < float("inf"):
                b = b.min(Interval.exact(maxw * (1.0 + jfac if jit else 1.0)))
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


def _resolve_ann_name(args: dict[str, str], consts: dict[str, str]) -> str | None:
    raw = args.get("name") or args.get("value")
    if not raw:
        return None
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
    methods_by_name: dict[str, Member],
    index,
    owner: Member,
) -> dict[str, tuple[Edge, list[str]]]:
    """用同一类型索引绑定调用，保留一层本类辅助方法的已有覆盖。"""
    methods = [m]
    for call in re.finditer(r"(?<![.\w])([A-Za-z_]\w*)\s*\(", jf.body_text(m, "ns")):
        helper = methods_by_name.get(call.group(1))
        if helper and helper is not m and helper not in methods:
            methods.append(helper)
    hit = {}
    for method in methods:
        for fqcn, name, field_ev, call_ev in index.method_calls(jf, owner, method, fields):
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


def _is_float(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False
