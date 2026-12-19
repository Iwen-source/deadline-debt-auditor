"""Resilience4j 提取：retry / timelimiter 配置（含 base-config）与 @Retry / @TimeLimiter 注解挂载。"""
from __future__ import annotations

import re

from .. import defaults
from ..graph import ScanContext, Service
from ..interval import Interval
from ..javasrc import JavaFile, Member, ann, literal
from ..model import Edge, Evidence, RetryPolicy, SourceKind, TimeValue, Unresolved
from ..units import UnitError, parse_duration
from . import register_extractor, resolve_bool, resolve_count, resolve_time

ASYNC_RETURNS = ("CompletableFuture", "CompletionStage", "Mono", "Flux", "Future")


@register_extractor("resilience4j")
def extract_resilience4j(ctx: ScanContext) -> None:
    for svc in ctx.services.values():
        retry_map = _build_retry_policies(ctx, svc)
        tl_map = _build_timelimiters(ctx, svc)
        feign_edges = {
            e.client_name: e
            for e in ctx.graph.out_edges(svc.node_id)
            if e.kind == "FEIGN"
        }

        for jf in svc.java(ctx.root):
            consts = _file_string_consts(jf)
            for t in jf.types():
                if t.type_kind != "class":
                    continue
                fields = _field_types(t)  # fieldName -> simpleTypeName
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

                    called_clients = _find_called_feign_clients(jf, m, fields, feign_edges, methods_by_name)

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

        # 若未通过注解挂载，但 instances.<clientName / calleeName> 与某条 Feign 边同名，按配置挂载（常见于 Feign 集成）
        for edge in feign_edges.values():
            if any(r.mechanism == "resilience4j" for r in edge.retries):
                continue
            callee_svc = ctx.graph.nodes[edge.callee].name
            for cand in (edge.client_name, callee_svc):
                if cand in retry_map and svc.props.has_prefix(f"resilience4j.retry.instances.{cand}"):
                    edge.retries.append(retry_map[cand])
                    break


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
        maxw = float("inf")
        if maxw_res:
            try:
                maxw, _ = parse_duration(maxw_res.value)
            except UnitError:
                pass

        cnt = max(0, int(attempts.hi if not attempts.has_inf else 5) - 1)
        backoffs: list[Interval] = []
        for k in range(cnt):
            base = wd_tv.interval
            factor = (mult ** k if exp else 1.0) * (1.0 + jfac if jit else 1.0)
            b = base.mul(Interval.exact(factor))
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


def _field_types(t: Member) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in t.members:
        if m.kind == "field" and m.return_type:
            out[m.name] = m.return_type.split(".")[-1]
    return out


def _find_called_feign_clients(
    jf: JavaFile,
    m: Member,
    fields: dict[str, str],
    feign_edges: dict[str, Edge],
    methods_by_name: dict[str, Member],
) -> dict[str, tuple[Edge, list[str]]]:
    """扫描方法体（含一层本类辅助方法调用），找出调用了哪些 Feign 字段及其方法。"""
    bodies = [jf.body_text(m, "ns")]
    for hm in re.finditer(r"(?<![.\w])([A-Za-z_]\w*)\s*\(", bodies[0]):
        hname = hm.group(1)
        if hname in methods_by_name and hname != m.name:
            bodies.append(jf.body_text(methods_by_name[hname], "ns"))
    combined = "\n".join(bodies)

    hit: dict[str, tuple[Edge, list[str]]] = {}
    for fname, ftype in fields.items():
        edge = feign_edges.get(ftype)
        if not edge:
            continue
        calls = [cm.group(1) for cm in re.finditer(rf"\b{re.escape(fname)}\s*\.\s*([A-Za-z_]\w*)\s*\(", combined)]
        if calls:
            # 关联具体被调用接口方法的 Endpoint label
            ep_labels: list[str] = []
            for ep in edge.endpoints:
                if ep.evidence and any(ep.evidence.key.endswith(f".{c}") for c in calls):
                    ep_labels.append(ep.label)
            hit[edge.id] = (edge, ep_labels)
    return hit


def _is_float(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False
