"""Spring Cloud Gateway 路由、超时、Retry 过滤器提取（兼容经典前缀与 4.3+ server.webflux 前缀）。"""
from __future__ import annotations

import re

from .. import defaults
from ..graph import ScanContext, Service
from ..interval import Interval
from ..model import Edge, Endpoint, Evidence, RetryPolicy, SourceKind, TimeoutPolicy, Unresolved
from ..units import UnitError, parse_duration
from . import ensure_target_node, register_extractor, resolve_bool, resolve_count, resolve_time

GW_ROOTS = (
    "spring.cloud.gateway.server.webflux",
    "spring.cloud.gateway",
)
GW_MVC_ROOT = "spring.cloud.gateway.server.webmvc"


def _pick_root(svc: Service, ctx: ScanContext) -> str:
    present = [r for r in GW_ROOTS if svc.props.has_prefix(r)]
    if len(present) > 1:
        ctx.infos.append(("ALIAS_CONFLICT", f"{svc.name}: 同时存在 {present[0]} 与 {present[1]}，优先取 {present[0]}", []))
    return present[0] if present else GW_ROOTS[1]


@register_extractor("gateway")
def extract_gateway(ctx: ScanContext) -> None:
    for svc in ctx.gateways():
        ps = svc.props
        if ps.has_prefix(GW_MVC_ROOT):
            _extract_gateway_mvc(ctx, svc)
            # 经典/webflux 前缀与 webmvc 共存时继续提取前者；仅 webmvc 时
            # spring.cloud.gateway 前缀命中只是 webmvc 的父前缀，不重复提取。
            if not (ps.has_prefix(GW_ROOTS[0]) or ps.has_prefix("spring.cloud.gateway.routes")
                    or ps.has_prefix("spring.cloud.gateway.httpclient")
                    or ps.has_prefix("spring.cloud.gateway.default-filters")):
                continue
        root = _pick_root(svc, ctx)

        g_conn = resolve_time(ctx, ps.get(f"{root}.httpclient.connect-timeout"), "int_ms",
                              default_id="gateway.httpclient.connect-timeout", neg_is_unbounded=True, zero="unbounded")
        g_resp = resolve_time(ctx, ps.get(f"{root}.httpclient.response-timeout"), "duration",
                              default_id="gateway.httpclient.response-timeout", neg_is_unbounded=True, zero="unbounded")

        default_retries = _extract_filters_retries(ctx, svc, f"{root}.default-filters")

        idx = 0
        while ps.has_prefix(f"{root}.routes[{idx}]"):
            rp = f"{root}.routes[{idx}]"
            idx += 1
            rid_res = ps.get(f"{rp}.id")
            uri_res = ps.get(f"{rp}.uri")
            if uri_res is None:
                continue
            rid = rid_res.value if rid_res else f"route-{idx - 1}"
            ev = ctx.ev(uri_res.evidence)

            uri = uri_res.value.strip()
            target_svc = uri[5:].split("/")[0] if uri.startswith("lb://") else None
            callee = ensure_target_node(ctx, target_svc, None if target_svc else uri, ev)

            edge_id = f"{svc.node_id}->{callee}:{rid}"
            m_conn_res = ps.get(f"{rp}.metadata.connect-timeout")
            m_resp_res = ps.get(f"{rp}.metadata.response-timeout")
            conn = resolve_time(ctx, m_conn_res, "int_ms", neg_is_unbounded=True, owner_id=edge_id, zero="unbounded") if m_conn_res else g_conn
            resp = resolve_time(ctx, m_resp_res, "int_ms", neg_is_unbounded=True, owner_id=edge_id, zero="unbounded") if m_resp_res else g_resp

            endpoints = _extract_predicates(ctx, svc, f"{rp}.predicates")
            route_retries = list(default_retries) + _extract_filters_retries(ctx, svc, f"{rp}.filters")

            evs = [ev]
            if rid_res:
                evs.append(ctx.ev(rid_res.evidence))
            edge = Edge(
                id=edge_id,
                caller=svc.node_id,
                callee=callee,
                kind="GW_SVC",
                client_name=rid,
                endpoints=endpoints,
                timeout=TimeoutPolicy(connect=conn, read=resp, label="connect+response"),
                retries=route_retries,
                evidence=evs,
                binding_evidence=evs,
                analysis_gaps=_predicate_gaps(svc, f"{rp}.predicates"),
            )
            ctx.graph.add_edge(edge)
            if edge.analysis_gaps:
                ctx.unresolved.append(Unresolved("GATEWAY_PREDICATE", "; ".join(edge.analysis_gaps), evs, edge.id))
        _route_index_gap(ctx, svc, root, idx)


def _route_index_gap(ctx: ScanContext, svc: Service, root: str, extracted: int) -> None:
    """routes 下标断号（如只有 routes[5]）时后续路由会被静默漏掉，必须留痕。"""
    children = svc.props.children(f"{root}.routes")
    indexes = sorted(int(c[1:-1]) for c in children if c.startswith("[") and c[1:-1].isdigit())
    missing = [i for i in indexes if i >= extracted]
    if missing:
        ctx.unresolved.append(Unresolved(
            "PARSE_ERROR",
            f"{svc.name}: 网关路由下标不连续（已提取 0..{extracted - 1}，另有 routes{missing} 未提取）",
            [], svc.node_id,
        ))


def _extract_gateway_mvc(ctx: ScanContext, svc: Service) -> None:
    """Spring Cloud Gateway MVC（server.webmvc）路由提取。

    路由结构与 WebFlux 近似（id/uri/predicates/filters），但 HTTP 客户端与
    过滤器语义不同：超时只取 webmvc 显式配置，缺失按 UNKNOWN（不套用
    WebFlux 默认值），并以 BLINDSPOT 留痕、降级完整度，绝不静默为零。
    """
    ps = svc.props
    root = GW_MVC_ROOT
    conn_res = ps.get(f"{root}.http-client.connect-timeout") or ps.get(f"{root}.httpclient.connect-timeout")
    read_res = ps.get(f"{root}.http-client.read-timeout") or ps.get(f"{root}.httpclient.response-timeout")
    g_conn = resolve_time(ctx, conn_res, "duration", neg_is_unbounded=True, zero="unbounded")
    g_resp = resolve_time(ctx, read_res, "duration", neg_is_unbounded=True, zero="unbounded")
    default_retries = _extract_filters_retries(ctx, svc, f"{root}.default-filters")
    idx = 0
    found = 0
    while ps.has_prefix(f"{root}.routes[{idx}]"):
        rp = f"{root}.routes[{idx}]"
        idx += 1
        uri_res = ps.get(f"{rp}.uri")
        if uri_res is None:
            continue
        found += 1
        rid_res = ps.get(f"{rp}.id")
        rid = rid_res.value if rid_res else f"route-{idx - 1}"
        ev = ctx.ev(uri_res.evidence)
        uri = uri_res.value.strip()
        target_svc = uri[5:].split("/")[0] if uri.startswith("lb://") else None
        callee = ensure_target_node(ctx, target_svc, None if target_svc else uri, ev)
        endpoints = _extract_predicates(ctx, svc, f"{rp}.predicates")
        route_retries = list(default_retries) + _extract_filters_retries(ctx, svc, f"{rp}.filters")
        gaps = _predicate_gaps(svc, f"{rp}.predicates")
        gaps.append("Gateway MVC 路由按近似结构提取，HTTP 客户端超时与过滤器语义待运行时核对")
        edge = Edge(
            id=f"{svc.node_id}->{callee}:{rid}",
            caller=svc.node_id,
            callee=callee,
            kind="GW_SVC",
            client_name=rid,
            endpoints=endpoints,
            timeout=TimeoutPolicy(connect=g_conn, read=g_resp, label="connect+response"),
            retries=route_retries,
            evidence=[ev],
            binding_evidence=[ev],
            analysis_gaps=gaps,
        )
        ctx.graph.add_edge(edge)
    _route_index_gap(ctx, svc, root, idx)
    ctx.unresolved.append(Unresolved(
        "BLINDSPOT",
        f"{svc.name}: 检测到 Gateway MVC（{root}）配置，已提取 {found} 条路由；"
        "MVC 的 HTTP 客户端超时/过滤器语义与 WebFlux 不同，未配置项按 UNKNOWN 处理",
        [], svc.node_id,
    ))


def _predicate_gaps(svc: Service, prefix: str) -> list[str]:
    """Path/Method 之外的条件不能被省略后当成无条件路由。"""
    gaps = []
    seen: set[str] = set()
    index = 0
    while True:
        short = svc.props.get(f"{prefix}[{index}]")
        name = svc.props.get(f"{prefix}[{index}].name")
        if short is None and name is None:
            break
        value = short if short is not None else name
        assert value is not None
        kind = value.value.split('=', 1)[0].strip().lower()
        if kind in seen:
            gaps.append(f"同一路由重复 {kind} 谓词，其 AND 交集尚未完整求值")
        seen.add(kind)
        if kind not in ('path', 'method') or value.source == SourceKind.UNKNOWN:
            gaps.append(f"网关路由谓词 {kind or 'UNKNOWN'} 尚未纳入请求匹配")
        elif kind == 'path':
            if short:
                patterns = [short.value]
            else:
                patterns = [entry.value for key in svc.props.children(f'{prefix}[{index}].args')
                            for entry in svc.props.list_values(f'{prefix}[{index}].args.{key}')]
            if any(re.search(r'\{[^}]*:', pattern) for pattern in patterns):
                gaps.append("带正则约束的 Path 变量尚未完整求值")
        index += 1
    return gaps


def _extract_predicates(ctx: ScanContext, svc: Service, prefix: str) -> list[Endpoint]:
    ps = svc.props
    paths: list[tuple[str, Evidence]] = []
    methods: list[str] = []
    i = 0
    while True:
        shorthand = ps.get(f"{prefix}[{i}]")
        name_res = ps.get(f"{prefix}[{i}].name")
        if shorthand is None and name_res is None:
            break
        if shorthand is not None and shorthand.value:
            ev = ctx.ev(shorthand.evidence)
            m = re.match(r"^\s*([A-Za-z]+)\s*=\s*(.+)$", shorthand.value)
            if m:
                kind, arg = m.group(1), m.group(2)
                if kind.lower() == "path":
                    for p in arg.split(","):
                        if p.strip():
                            paths.append((p.strip(), ev))
                elif kind.lower() == "method":
                    methods.extend(x.strip().upper() for x in arg.split(",") if x.strip())
        elif name_res is not None:
            kind = name_res.value.strip().lower()
            ev = ctx.ev(name_res.evidence)
            args_p = f"{prefix}[{i}].args"
            vals: list[str] = []
            for ch in ps.children(args_p):
                for rv in ps.list_values(f"{args_p}.{ch}"):
                    vals.append(rv.value)
            if kind == "path":
                for v in vals:
                    paths.append((v, ev))
            elif kind == "method":
                methods.extend(v.upper() for v in vals)
        i += 1

    if not paths:
        paths = [("/**", Evidence("", 0, "", ""))]
    if not methods:
        return [Endpoint(None, p, ev if ev.file else None) for p, ev in paths]
    return [Endpoint(m, p, ev if ev.file else None) for m in methods for p, ev in paths]


def _extract_filters_retries(ctx: ScanContext, svc: Service, prefix: str) -> list[RetryPolicy]:
    ps = svc.props
    out: list[RetryPolicy] = []
    i = 0
    while True:
        shorthand = ps.get(f"{prefix}[{i}]")
        name_res = ps.get(f"{prefix}[{i}].name")
        if shorthand is None and name_res is None:
            break
        if shorthand is not None and shorthand.value:
            m = re.match(r"^\s*Retry\s*(?:=\s*(.+))?$", shorthand.value)
            if m:
                ev = ctx.ev(shorthand.evidence)
                arg_str = (m.group(1) or "").strip()
                parts = [x.strip() for x in arg_str.split(",")] if arg_str else []
                if shorthand.source == SourceKind.UNKNOWN:
                    attempts = Interval(1.0, float("inf"), (ev.id,))
                    src = SourceKind.UNKNOWN
                    evs_short = [ev]
                elif not parts:
                    attempts, src, d_evs, _ = resolve_count(ctx, None, add_initial=True, default_id="gateway.retry.retries")
                    evs_short = [ev] + [e for e in d_evs if e != ev]
                elif re.fullmatch(r"\d+", parts[0]):
                    n = int(parts[0]) + 1
                    attempts = Interval.exact(n, (ev.id,))
                    src = shorthand.source
                    evs_short = [ev]
                else:
                    attempts = Interval(1.0, float("inf"), (ev.id,))
                    src = SourceKind.UNKNOWN
                    evs_short = [ev]
                    ctx.unresolved.append(
                        Unresolved("PARSE_ERROR", f"Gateway 简写 Retry 次数无法解析: {shorthand.value}", [ev])
                    )
                # Retry=retries,statuses,methods,series
                methods = {parts[2].upper()} if len(parts) >= 3 and parts[2] else set(defaults.raw("gateway.retry.methods"))
                out.append(
                    RetryPolicy(
                        mechanism="gateway-retry",
                        attempts=attempts,
                        backoff_ms=[],
                        jitter=False,
                        exponential=False,
                        applies_to_methods=methods,
                        confidence="HIGH",
                        source=src,
                        evidence=evs_short,
                        order=20,
                    )
                )
        elif name_res is not None and name_res.value.strip() == "Retry":
            ap = f"{prefix}[{i}].args"
            ev_name = ctx.ev(name_res.evidence)
            r_res = ps.get(f"{ap}.retries")
            attempts, src, evs, _ = resolve_count(ctx, r_res, add_initial=True, default_id="gateway.retry.retries")
            if ev_name not in evs:
                evs.insert(0, ev_name)

            m_vals = [rv.value.upper() for rv in ps.list_values(f"{ap}.methods")]
            if m_vals:
                methods = set(m_vals)
            else:
                methods = set(defaults.raw("gateway.retry.methods"))
                evs.append(ctx.ev(defaults.evidence("gateway.retry.methods")))

            # backoff
            bo_disabled = resolve_bool(ps.get(f"{ap}.backoff.disabled"), default=False)
            fb_res = ps.get(f"{ap}.backoff.firstBackoff") or ps.get(f"{ap}.backoff.first-backoff")
            mb_res = ps.get(f"{ap}.backoff.maxBackoff") or ps.get(f"{ap}.backoff.max-backoff")
            fac_res = ps.get(f"{ap}.backoff.factor")
            backoffs: list[Interval] = []
            exp = False
            if fb_res and not bo_disabled:
                try:
                    fb_ms, _ = parse_duration(fb_res.value)
                    mb_ms = parse_duration(mb_res.value)[0] if mb_res else float("inf")
                    fac = float(fac_res.value) if fac_res else 2.0
                    exp = fac > 1.0
                    cnt = max(0, int(attempts.hi if not attempts.has_inf else 5) - 1)
                    for k in range(cnt):
                        v = min(fb_ms * (fac ** k), mb_ms)
                        backoffs.append(Interval.exact(v, (ctx.ev(fb_res.evidence).id,)))
                except (UnitError, ValueError) as err:
                    fb_ev = ctx.ev(fb_res.evidence)
                    ctx.unresolved.append(
                        Unresolved(
                            "UNIT_ERROR",
                            f"Gateway Retry backoff 解析失败 ({err})，退避时长按 UNKNOWN 处理",
                            [fb_ev],
                        )
                    )
                    backoffs = [Interval.unknown((fb_ev.id,))]

            out.append(
                RetryPolicy(
                    mechanism="gateway-retry",
                    attempts=attempts,
                    backoff_ms=backoffs,
                    jitter=False,
                    exponential=exp,
                    applies_to_methods=methods,
                    confidence="HIGH",
                    source=src,
                    evidence=evs,
                    order=20,
                )
            )
        i += 1
    return out
