"""OpenFeign 客户端提取：@FeignClient 接口与方法、YAML/properties 配置、配置类字面量 Bean、断路器默认 TimeLimiter、幂等标记。"""
from __future__ import annotations

import re

from .. import defaults
from ..graph import ScanContext, Service
from ..interval import Interval
from ..javasrc import JavaFile, Member, ann, literal, match, split_top
from ..model import Edge, Endpoint, Evidence, RetryPolicy, SourceKind, TimeoutPolicy, TimeValue, Unresolved
from . import ensure_target_node, register_extractor, resolve_bool, resolve_time

FEIGN_CONFIG_ROOTS = (
    "spring.cloud.openfeign.client.config",
    "feign.client.config",
)
MAPPING_METHODS = {
    "GetMapping": "GET",
    "PostMapping": "POST",
    "PutMapping": "PUT",
    "DeleteMapping": "DELETE",
    "PatchMapping": "PATCH",
}
TIMEUNIT_MS = {
    "DAYS": 86400000.0,
    "HOURS": 3600000.0,
    "MINUTES": 60000.0,
    "SECONDS": 1000.0,
    "MILLISECONDS": 1.0,
    "MICROSECONDS": 1e-3,
    "NANOSECONDS": 1e-6,
}


_NEVER_RETRY = object()


@register_extractor("feign")
def extract_feign(ctx: ScanContext) -> None:
    java_index = ctx.java_index
    if java_index is None:
        return
    markers = [m.lower() for m in ctx.cfg.get("idempotency_markers", [])]
    for svc in ctx.services.values():
        bean_configs, global_beans = _scan_config_beans(ctx, svc)
        cb_enabled, cb_ev = _circuitbreaker_enabled(ctx, svc)

        for jf, t, binding, binding_evidence, gaps in java_index.candidates(ctx, svc):
            fa = ann(t, "FeignClient")
            if not fa:
                continue
            ev = ctx.ev(Evidence(jf.rel, fa.line, f"@FeignClient({t.name})", fa.raw))
            name_expr = fa.args.get("name") or fa.args.get("value")
            visible = java_index.visible_types(svc.module)
            def argument(expression, _svc=svc, _jf=jf, _t=t, _visible=visible):
                return _arg_str(_svc, expression, java_index, _jf, _t, _visible)
            raw_name = argument(name_expr)
            ctx_id = argument(fa.args.get("contextId")) or raw_name or t.name
            url_expr = fa.args.get("url")
            raw_url = argument(url_expr)
            base_path = argument(fa.args.get("path")) or ""
            cls_rm = ann(t, "RequestMapping")
            if cls_rm is not None:
                cls_rm_expr = cls_rm.args.get("value") or cls_rm.args.get("path")
                cls_rm_path = argument(cls_rm_expr) or ""
                if cls_rm_path:
                    base_path = "/" + "/".join(p.strip("/") for p in (base_path, cls_rm_path) if p.strip("/"))

            if name_expr and raw_name is None:
                binding = "UNKNOWN"
                gaps = [*gaps, "Feign目标表达式无法静态求值"]
                ctx.unresolved.append(Unresolved("FEIGN_TARGET_UNKNOWN", f"{svc.name}: 无法求值Feign目标 {name_expr}", [ev]))
            dynamic_url = url_expr is not None and raw_url is None
            for key in ("url", "path", "contextId"):
                if key in fa.args and argument(fa.args[key]) is None:
                    binding = "UNKNOWN"
                    gaps = [*gaps, f"Feign {key} 表达式无法静态求值"]
            callee = ensure_target_node(ctx, None if raw_url or dynamic_url else raw_name, raw_url, ev)
            endpoints, idem_evs = _extract_endpoints(ctx, jf, t, base_path, markers, java_index, visible)

            # YAML 配置：contextId -> name -> default
            conn_res = _first_client_prop(ctx, svc, [ctx_id, raw_name, "default"], "connect-timeout")
            read_res = _first_client_prop(ctx, svc, [ctx_id, raw_name, "default"], "read-timeout")
            retryer_res = _first_client_prop(ctx, svc, [ctx_id, raw_name, "default"], "retryer")

            # 配置类 Bean（configuration=X.class 或全局 @Configuration）
            cfg_classes = _parse_class_refs(fa.args.get("configuration", ""))
            bean_opt = None
            bean_ret = None
            has_client_ret = False
            for cn in cfg_classes:
                resolved = java_index.resolve(jf, cn, visible)
                if resolved in bean_configs:
                    bean_opt = bean_opt or bean_configs[resolved].get("options")
                    if not has_client_ret and "retryer" in bean_configs[resolved]:
                        bean_ret = bean_configs[resolved]["retryer"]
                        has_client_ret = True
                elif resolved is None:
                    binding = "UNKNOWN"
                    gaps = [*gaps, f"无法唯一解析Feign配置类 {cn}"]
            if global_beans:
                bean_opt = bean_opt or global_beans.get("options")
                if not has_client_ret and "retryer" in global_beans:
                    bean_ret = global_beans["retryer"]
            if bean_ret is _NEVER_RETRY:
                bean_ret = None
            priority_hit = svc.props.first(
                "spring.cloud.openfeign.client.default-to-properties",
                "feign.client.default-to-properties",
            )
            priority = priority_hit[1] if priority_hit else None
            if priority is not None and priority.value.lower() == "false":
                binding = "UNKNOWN"
                gaps = [*gaps, "Feign default-to-properties=false 的Bean优先级尚未建模"]

            edge_id = f"{svc.node_id}->{callee}:{jf.qualified_name(t)}"
            if conn_res is not None:
                conn_tv = resolve_time(ctx, conn_res, "int_ms", owner_id=edge_id, zero="unbounded")
            elif bean_opt is not None:
                conn_tv = bean_opt[0]
            else:
                conn_tv = resolve_time(ctx, None, "int_ms", default_id="feign.options.connect", owner_id=edge_id)

            if read_res is not None:
                read_tv = resolve_time(ctx, read_res, "int_ms", owner_id=edge_id, zero="unbounded")
            elif bean_opt is not None:
                read_tv = bean_opt[1]
            else:
                read_tv = resolve_time(ctx, None, "int_ms", default_id="feign.options.read", owner_id=edge_id)

            retries: list[RetryPolicy] = []
            if retryer_res is not None and "NEVER_RETRY" not in retryer_res.value:
                rev = ctx.ev(retryer_res.evidence)
                if "Default" in retryer_res.value:
                    retries.append(_default_feign_retryer(ctx, [rev], SourceKind.EXPLICIT))
                else:
                    ctx.unresolved.append(
                        Unresolved("DYNAMIC_CODE", f"自定义 Feign Retryer {retryer_res.value}", [rev])
                    )
                    retries.append(
                        RetryPolicy("feign-retryer", Interval(1.0, float("inf"), (rev.id,)), [], False, False,
                                    None, "LOW", SourceKind.UNKNOWN, [rev], order=80)
                    )
            elif retryer_res is None and bean_ret is not None:
                retries.append(bean_ret)

            extra_caps: list[tuple[str, TimeValue]] = []
            if cb_enabled:
                tl_tv = _resolve_cb_timelimiter(ctx, svc, ctx_id, raw_name, t.name, cb_ev)
                extra_caps.append(("openfeign-circuitbreaker-timelimiter", tl_tv))

            edge = Edge(
                id=edge_id,
                caller=svc.node_id,
                callee=callee,
                kind="FEIGN",
                client_name=t.name,
                endpoints=endpoints,
                timeout=TimeoutPolicy(connect=conn_tv, read=read_tv, label="connect+read"),
                retries=retries,
                idempotency_evidence=idem_evs,
                evidence=[ev],
                extra_caps=extra_caps,
                binding_status=binding,
                binding_evidence=[ctx.ev(e) for e in binding_evidence],
                request_scope=jf.qualified_name(t),
                analysis_gaps=gaps,
            )
            # 把接口简单名与 contextId/serviceName 记到 metadata 供 resilience4j 匹配
            ctx.graph.add_edge(edge)
            if gaps:
                ctx.unresolved.append(Unresolved("FEIGN_BINDING_GAP", f"{svc.name}: {jf.qualified_name(t)}: {'; '.join(gaps)}", [ev]))


def _arg_str(svc: Service, raw: str | None, index=None, jf=None, owner=None, visible=None) -> str | None:
    if not raw:
        return None
    lit = literal(raw)
    s = lit if lit is not None else (index.string_constant(jf, raw, visible, jf.qualified_name(owner)) if index else None)
    if s is None:
        return None
    val, kind, _ = svc.props.resolve_placeholders(s)
    return None if kind == SourceKind.UNKNOWN else val


def _first_client_prop(ctx: ScanContext, svc: Service, names: list[str | None], prop: str):
    roots_hit: list[str] = []
    for root in FEIGN_CONFIG_ROOTS:
        if svc.props.has_prefix(root):
            roots_hit.append(root)
    if len(roots_hit) > 1:
        # 只记一次
        msg = f"{svc.name}: 同时存在 {roots_hit[0]} 与 {roots_hit[1]}"
        if not any(m == msg for _, m, _ in ctx.infos):
            ctx.infos.append(("ALIAS_CONFLICT", msg, []))
    for n in names:
        if not n:
            continue
        for root in FEIGN_CONFIG_ROOTS:
            r = svc.props.get(f"{root}.{n}.{prop}")
            if r is not None:
                return r
    return None


def _extract_endpoints(ctx: ScanContext, jf: JavaFile, t: Member, base_path: str, markers: list[str],
                       java_index=None, visible: dict | None = None, _seen: frozenset = frozenset()):
    eps: list[Endpoint] = []
    idem_evs: list[Evidence] = []
    own_methods = {m.name for m in t.members if m.kind == "method"}
    # 检查项目内或接口头幂等标记
    for m in t.members:
        if m.kind != "method":
            continue
        method_idem_evs: list[Evidence] = []
        http_methods: list[str | None] = []
        sub_path = ""
        ev = None
        for a in m.annotations:
            if a.name in MAPPING_METHODS:
                http_methods = [MAPPING_METHODS[a.name]]
                sub_path = literal(a.args.get("value") or a.args.get("path") or '""') or ""
                ev = ctx.ev(Evidence(jf.rel, a.line, f"{t.name}.{m.name}", a.raw))
            elif a.name == "RequestMapping":
                sub_path = literal(a.args.get("value") or a.args.get("path") or '""') or ""
                rm = a.args.get("method", "")
                found_ms = list(dict.fromkeys(re.findall(r"\b(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\b", rm)))
                http_methods = found_ms if found_ms else [None]
                ev = ctx.ev(Evidence(jf.rel, a.line, f"{t.name}.{m.name}", a.raw))
            if any(mk in a.name.lower() for mk in markers):
                method_idem_evs.append(ctx.ev(Evidence(jf.rel, a.line, f"@{a.name}", a.raw, "候选幂等注解；服务端去重待核实")))

        sig_low = (m.params or "").lower()
        for mk in markers:
            if mk in sig_low:
                method_idem_evs.append(ctx.ev(Evidence(jf.rel, m.line, f"{t.name}.{m.name}", m.params.strip(), f"参数含候选幂等标记 {mk}；服务端去重待核实")))
                break

        if ev is not None or http_methods:
            full_path = ("/" + "/".join(p.strip("/") for p in (base_path, sub_path) if p.strip("/")))
            for hm in (http_methods or [None]):
                eps.append(Endpoint(hm, full_path, ev, idempotency_evidence=method_idem_evs))
            idem_evs.extend(method_idem_evs)
    # 父接口方法同样是 Feign Endpoint（子接口同名方法覆盖父接口）
    if java_index is not None and visible is not None:
        ext = re.search(r"\bextends\s+([^{]+?)(?:\bimplements\b|$)", t.header or "")
        if ext:
            for raw_name in split_top(ext.group(1)):
                parent_name = re.sub(r"<.*>", "", raw_name).strip()
                if not parent_name:
                    continue
                fqcn = java_index.resolve(jf, parent_name, visible)
                if fqcn is None or fqcn in _seen or fqcn not in visible:
                    if fqcn is None:
                        ctx.unresolved.append(Unresolved(
                            "BLINDSPOT",
                            f"{t.name} 的父接口 {parent_name} 无法唯一解析，其方法未纳入 Endpoint",
                            [ctx.ev(Evidence(jf.rel, t.line, f"extends {parent_name}", t.header))],
                        ))
                    continue
                _mod, parent_jf, parent_t = visible[fqcn][0]
                parent_eps, parent_idem = _extract_endpoints(
                    ctx, parent_jf, parent_t, base_path, markers,
                    java_index, visible, _seen | {fqcn},
                )
                for ep in parent_eps:
                    method_name = ep.evidence.key.rsplit(".", 1)[-1] if ep.evidence else ""
                    if method_name not in own_methods:
                        eps.append(ep)
                idem_evs.extend(parent_idem)
    return eps, idem_evs


def _parse_class_refs(raw: str) -> list[str]:
    return [m.group(1) for m in re.finditer(r"([A-Za-z_][\w.]*)\s*\.\s*class", raw)]


def _default_feign_retryer(ctx: ScanContext, evs: list[Evidence], src: SourceKind) -> RetryPolicy:
    p = float(defaults.raw("feign.retryer-default.period"))
    mp = float(defaults.raw("feign.retryer-default.maxPeriod"))
    ma = int(defaults.raw("feign.retryer-default.maxAttempts"))
    ev_d = ctx.ev(defaults.evidence("feign.retryer-default.maxAttempts"))
    all_evs = evs + [ev_d]
    if defaults.table()["feign.retryer-default.maxAttempts"]["status"] != "corroborated":
        ctx.unresolved.append(Unresolved("UNKNOWN_DEFAULT", "Feign Retryer.Default 默认次数未核实，实际次数上界未知", all_evs))
        return RetryPolicy("feign-retryer", Interval(1, float("inf")), [], False, True,
                           None, "LOW", SourceKind.UNKNOWN, all_evs, order=80)
    backoffs = [Interval.exact(min(p * (1.5 ** k), mp), (ev_d.id,)) for k in range(ma - 1)]
    return RetryPolicy("feign-retryer", Interval.exact(ma, tuple(e.id for e in all_evs)), backoffs,
                       False, True, None, "MEDIUM", src, all_evs, order=80)


def _scan_config_beans(ctx: ScanContext, svc: Service) -> tuple[dict[str, dict], dict]:
    by_class: dict[str, dict] = {}
    global_beans: dict = {}
    java_index = ctx.java_index
    if java_index is None:
        return by_class, global_beans
    visible = java_index.maven.visible(svc.module.rel)
    local = {jf.rel for jf in svc.java(ctx.root)}
    for jf in [jf for rel in sorted(visible) for jf in java_index.files.get(rel, [])]:
        for t in jf.types():
            is_global = ann(t, "Configuration") is not None
            info: dict = {}
            for member in t.members:
                if member.kind != "method" or ann(member, "Bean") is None:
                    continue
                body_nc = jf.body_text(member, "nc")
                body_ns = jf.body_text(member, "ns")
                base_off = member.body[0] if member.body else 0

                # Request.Options
                for m in re.finditer(r"\bnew\s+Request\.Options\s*\(", body_ns):
                    p_open = m.end() - 1
                    p_close = match(body_ns, p_open)
                    if p_close < 0:
                        continue
                    args = split_top(body_nc[p_open + 1: p_close])
                    line = jf.line(base_off + m.start())
                    ev = ctx.ev(Evidence(jf.rel, line, f"{t.name}:Request.Options", body_nc[m.start(): p_close + 1]))
                    opt = _parse_options_args(ctx, args, ev)
                    if opt:
                        info["options"] = opt

                # Retryer.Default
                for m in re.finditer(r"\bnew\s+Retryer\.Default\s*\(", body_ns):
                    p_open = m.end() - 1
                    p_close = match(body_ns, p_open)
                    if p_close < 0:
                        continue
                    args = split_top(body_nc[p_open + 1: p_close])
                    line = jf.line(base_off + m.start())
                    ev = ctx.ev(Evidence(jf.rel, line, f"{t.name}:Retryer.Default", body_nc[m.start(): p_close + 1]))
                    info["retryer"] = _parse_retryer_args(ctx, args, ev)

                # Retryer.NEVER_RETRY（显式禁用重试，可覆盖全局 Retryer.Default）
                if "retryer" not in info and re.search(r"\bRetryer\.NEVER_RETRY\b", body_ns):
                    info["retryer"] = _NEVER_RETRY

            if info:
                by_class[jf.qualified_name(t)] = info
                if is_global and jf.rel in local:
                    global_beans.update(info)
    return by_class, global_beans


def _eval_num(expr: str) -> float | None:
    s = re.sub(r"[LlFfDd]\b", "", expr.strip().replace("_", ""))
    if re.fullmatch(r"\d+(?:\.\d+)?(?:\s*\*\s*\d+(?:\.\d+)?)*", s):
        val = 1.0
        for part in s.split("*"):
            val *= float(part.strip())
        return val
    return None


def _unit_mul(expr: str) -> float | None:
    # 全词匹配：MICROSECONDS/NANOSECONDS 不得被子串 SECONDS 误命中（曾放大 10^6 倍）。
    for k, mul in TIMEUNIT_MS.items():
        if re.search(rf"\b{k}\b", expr):
            return mul
    return None


def _options_tv(ms: float, ev: Evidence) -> TimeValue:
    # Request.Options 0 与配置 0 同语义：底层连接 0 表示不设超时，不得按 0ms。
    if ms == 0:
        return TimeValue(Interval.unbounded((ev.id,)), SourceKind.UNBOUNDED, [ev], "0 表示不设超时")
    return TimeValue(Interval.exact(ms, (ev.id,)), SourceKind.CODE_LITERAL, [ev])


def _parse_options_args(ctx: ScanContext, args: list[str], ev: Evidence):
    if not args:
        return (resolve_time(ctx, None, "int_ms", "feign.options.connect"),
                resolve_time(ctx, None, "int_ms", "feign.options.read"))
    if len(args) == 2:
        c, r = _eval_num(args[0]), _eval_num(args[1])
        if c is not None and r is not None:
            return _options_tv(c, ev), _options_tv(r, ev)
    if len(args) >= 4:
        c, cu, r, ru = _eval_num(args[0]), _unit_mul(args[1]), _eval_num(args[2]), _unit_mul(args[3])
        if c is not None and cu and r is not None and ru:
            return _options_tv(c * cu, ev), _options_tv(r * ru, ev)
    ctx.unresolved.append(Unresolved("DYNAMIC_CODE", f"Request.Options 参数非常量: {ev.raw}", [ev]))
    unk = TimeValue(Interval.unknown((ev.id,)), SourceKind.UNKNOWN, [ev])
    return unk, unk


def _parse_retryer_args(ctx: ScanContext, args: list[str], ev: Evidence) -> RetryPolicy:
    if not args:
        return _default_feign_retryer(ctx, [ev], SourceKind.CODE_LITERAL)
    if len(args) == 3:
        p, mp, ma = _eval_num(args[0]), _eval_num(args[1]), _eval_num(args[2])
        if p is not None and mp is not None and ma is not None:
            n = max(1, int(ma))
            bo = [Interval.exact(min(p * (1.5 ** k), mp), (ev.id,)) for k in range(n - 1)]
            return RetryPolicy("feign-retryer", Interval.exact(n, (ev.id,)), bo, False, True,
                               None, "HIGH", SourceKind.CODE_LITERAL, [ev], order=80)
    ctx.unresolved.append(Unresolved("DYNAMIC_CODE", f"Retryer.Default 参数非常量: {ev.raw}", [ev]))
    return RetryPolicy("feign-retryer", Interval(1.0, float("inf"), (ev.id,)), [], False, False,
                       None, "LOW", SourceKind.UNKNOWN, [ev], order=80)


def _circuitbreaker_enabled(ctx: ScanContext, svc: Service) -> tuple[bool, Evidence | None]:
    hit = svc.props.first("spring.cloud.openfeign.circuitbreaker.enabled", "feign.circuitbreaker.enabled")
    if hit:
        _, res = hit
        if resolve_bool(res, False):
            return True, ctx.ev(res.evidence)
    return False, None


def _resolve_cb_timelimiter(ctx: ScanContext, svc: Service, ctx_id: str | None,
                            svc_name: str | None, iface_name: str, cb_ev: Evidence | None) -> TimeValue:
    ps = svc.props
    # 依次查找实例配置 -> configs.default -> 默认值表 1000ms
    candidates = [x for x in (ctx_id, svc_name, iface_name) if x]
    for name in candidates:
        r = ps.get(f"resilience4j.timelimiter.instances.{name}.timeout-duration")
        if r is not None:
            return resolve_time(ctx, r, "duration")
        bc = ps.get(f"resilience4j.timelimiter.instances.{name}.base-config")
        if bc is not None:
            rc = ps.get(f"resilience4j.timelimiter.configs.{bc.value}.timeout-duration")
            if rc is not None:
                return resolve_time(ctx, rc, "duration")
    rc = ps.get("resilience4j.timelimiter.configs.default.timeout-duration")
    if rc is not None:
        return resolve_time(ctx, rc, "duration")
    tv = resolve_time(ctx, None, "duration", default_id="openfeign.circuitbreaker.timelimiter")
    if cb_ev:
        tv.evidence = [cb_ev] + tv.evidence
    return tv
