"""Extractor 注册表与公共取值辅助函数。"""
from __future__ import annotations

import re
from typing import Callable
from urllib.parse import urlparse

from .. import defaults
from ..graph import ScanContext
from ..interval import Interval
from ..model import Evidence, Node, SourceKind, TimeValue, Unresolved
from ..props import Resolved
from ..units import UnitError, parse_bool, parse_value

EXTRACTORS: list[tuple[str, Callable[[ScanContext], None]]] = []


def register_extractor(name: str):
    def deco(fn: Callable[[ScanContext], None]):
        EXTRACTORS.append((name, fn))
        return fn
    return deco


def run_all_extractors(ctx: ScanContext) -> None:
    if not EXTRACTORS:
        from . import blindspots, feign, frontend_axios, gateway, loadbalancer, resilience4j, resources  # noqa: F401
    order = ("gateway", "feign", "resilience4j", "loadbalancer", "resources", "frontend_axios", "blindspots")
    by_name = dict(EXTRACTORS)
    for name in order:
        if name in by_name:
            by_name[name](ctx)
    for name, fn in EXTRACTORS:
        if name not in order:
            fn(ctx)


def resolve_time(
    ctx: ScanContext,
    res: Resolved | None,
    kind: str,
    default_id: str | None = None,
    neg_is_unbounded: bool = False,
    owner_id: str | None = None,
    zero: str = "unknown",
) -> TimeValue:
    """将 Resolved 解析为 TimeValue，登记证据与单位可疑检查；缺失时回退默认值表或 UNKNOWN。

    zero 决定显式 0 的语义（逐组件核对，禁止静默按 0ms）：
    - "unbounded"：该组件 0 表示不设超时（axios/Feign/网关/Redis/MyBatis 语句等）；
    - "zero"：0 是合法零时长（如重试退避 wait-duration）；
    - "unknown"（默认）：语义未确认，按 UNKNOWN + 诊断处理，绝不按 0ms 假安全。
    """
    if res is None:
        if default_id is not None:
            tv = defaults.time_value(default_id)
            for e in tv.evidence:
                ctx.ev(e)
            return tv
        return TimeValue(Interval.unknown(), SourceKind.UNKNOWN, [])

    ev = ctx.ev(res.evidence)
    if res.source == SourceKind.UNKNOWN:
        return TimeValue(Interval.unknown((ev.id,)), SourceKind.UNKNOWN, [ev], res.note)

    try:
        val, u_note = parse_value(res.value, kind)
    except UnitError as err:
        ctx.unresolved.append(
            Unresolved("PARSE_ERROR", f"无法解析数值 {res.evidence.key}={res.value}: {err}", [ev])
        )
        return TimeValue(Interval.unknown((ev.id,)), SourceKind.UNKNOWN, [ev], str(err))

    if val < 0:
        if neg_is_unbounded:
            return TimeValue(Interval.unbounded((ev.id,)), SourceKind.UNBOUNDED, [ev], "负值表示关闭超时")
        ctx.unresolved.append(
            Unresolved("PARSE_ERROR", f"非法负超时 {ev.key}={res.value}", [ev])
        )
        return TimeValue(Interval.unknown((ev.id,)), SourceKind.UNKNOWN, [ev], "负值配置非法")

    # 登记原始输入用于 UNIT_SUSPICIOUS 检查（携带可选 owner_id 以便绑定链与按边抑制）
    raw_s = res.value.strip().strip('"').strip("'")
    if kind == "int_seconds":
        ctx.unit_checks.append(("int_seconds", val / 1000.0, ev, owner_id))
    elif kind == "duration" and re.fullmatch(r"\d+", raw_s):
        ctx.unit_checks.append(("duration_bare", val, ev, owner_id))
    elif kind == "int_ms":
        ctx.unit_checks.append(("int_ms", val, ev, owner_id))

    if val == 0 and zero != "zero":
        if zero == "unbounded" or default_id == "axios.timeout":
            return TimeValue(Interval.unbounded((ev.id,)), SourceKind.UNBOUNDED, [ev], "0 表示不设超时")
        ctx.unresolved.append(
            Unresolved("PARSE_ERROR", f"超时为 0 且该组件 0 语义未确认 {ev.key}={res.value}，按 UNKNOWN 处理（不按 0ms）", [ev])
        )
        return TimeValue(Interval.unknown((ev.id,)), SourceKind.UNKNOWN, [ev], "0 语义未确认")

    note = "; ".join(x for x in (res.note, u_note) if x)
    return TimeValue(Interval.exact(val, (ev.id,)), res.source, [ev], note)


def resolve_count(
    ctx: ScanContext,
    res: Resolved | None,
    add_initial: bool = False,
    default_id: str | None = None,
) -> tuple[Interval, SourceKind, list[Evidence], str]:
    """解析重试次数并统一归一化为总尝试次数 N。"""
    if res is None:
        if default_id is not None:
            ev = ctx.ev(defaults.evidence(default_id))
            if defaults.table()[default_id]["status"] != "corroborated":
                return Interval(1.0, float("inf"), (ev.id,)), SourceKind.UNKNOWN, [ev], "默认次数未核实，无可证明的有限上界"
            v = int(defaults.raw(default_id))
            n = v + 1 if add_initial else v
            note = f"默认={v} -> N={n}" if add_initial else f"默认 N={n}"
            return Interval.exact(n, (ev.id,)), SourceKind.FRAMEWORK_DEFAULT, [ev], note
        return Interval(1.0, float("inf")), SourceKind.UNKNOWN, [], "次数未知，无可证明的有限上界"

    ev = ctx.ev(res.evidence)
    if res.source == SourceKind.UNKNOWN:
        return Interval(1.0, float("inf"), (ev.id,)), SourceKind.UNKNOWN, [ev], res.note

    try:
        v = int(parse_value(res.value, "int_count")[0])
    except UnitError as err:
        ctx.unresolved.append(Unresolved("PARSE_ERROR", f"次数非法 {ev.key}={res.value}: {err}", [ev]))
        return Interval(1.0, float("inf"), (ev.id,)), SourceKind.UNKNOWN, [ev], str(err)

    if v < 0 or (not add_initial and v == 0):
        ctx.unresolved.append(Unresolved("PARSE_ERROR", f"次数非法 {ev.key}: 重试次数须非负，总尝试次数须为正", [ev]))
        return Interval(1.0, float("inf"), (ev.id,)), SourceKind.UNKNOWN, [ev], "次数配置非法"

    n = max(1, v + 1 if add_initial else v)
    note = f"retries={v} -> N={n}" if add_initial else f"maxAttempts={v} -> N={n}"
    if res.note:
        note = f"{note}; {res.note}"
    return Interval.exact(n, (ev.id,)), res.source, [ev], note


def ensure_target_node(ctx: ScanContext, target_name: str | None, url: str | None, ev: Evidence) -> str:
    """按服务名或 URL 匹配仓内服务节点；匹配不到创建 ext:<name> 外部节点。"""
    if target_name:
        matches = [s for s in ctx.services.values() if s.name.lower() == target_name.lower()]
        if len(matches) == 1:
            return matches[0].node_id
        if len(matches) > 1:
            return _ambiguous_service(ctx, target_name, ev)
    if url:
        u = url if "://" in url else f"http://{url}"
        parsed = urlparse(u)
        if parsed.scheme == "lb" and parsed.hostname:
            matches = [s for s in ctx.services.values() if s.name.lower() == parsed.hostname.lower()]
            if len(matches) == 1:
                return matches[0].node_id
            if len(matches) > 1:
                return _ambiguous_service(ctx, parsed.hostname, ev)
            ext_name = parsed.hostname
        else:
            hostname = (parsed.hostname or "").lower()
            named = [s for s in ctx.services.values() if s.name.lower() == hostname
                     and (parsed.port is None or s.port == parsed.port)]
            if len(named) == 1:
                return named[0].node_id
            if len(named) > 1:
                return _ambiguous_service(ctx, hostname, ev)
            # 相同端口不能证明外部域名就是仓内服务；本地端口也必须唯一。
            if hostname in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
                svc = ctx.service_by_port(parsed.port)
                if svc:
                    return svc.node_id
            ext_name = parsed.netloc or url
    else:
        ext_name = target_name or "unknown"

    nid = f"ext:{ext_name}"
    if nid not in ctx.graph.nodes:
        tv = TimeValue(Interval.unknown((ev.id,)), SourceKind.UNKNOWN, [ev], "仓外或未匹配目标")
        ctx.graph.add_node(Node(id=nid, kind="EXT", name=ext_name, work=tv))
        ctx.unresolved.append(
            Unresolved("UNMATCHED", f"未在仓库内找到目标服务 {ext_name!r}，按外部节点 [0, ∞] 估算", [ev], nid)
        )
    return nid


def _ambiguous_service(ctx: ScanContext, name: str, ev: Evidence) -> str:
    nid = 'ext:ambiguous-service:' + name.lower()
    if nid not in ctx.graph.nodes:
        ctx.graph.add_node(Node(id=nid, kind='EXT', name=name,
            work=TimeValue(Interval.unknown((ev.id,)), SourceKind.UNKNOWN, [ev], '服务名歧义')))
    ctx.unresolved.append(Unresolved('AMBIGUOUS_SERVICE',
        f'目标服务名 {name!r} 对应多个模块，未按枚举顺序选择', [ev], nid))
    return nid


def resolve_bool(res: Resolved | None, default: bool = False) -> bool:
    if res is None or res.source == SourceKind.UNKNOWN:
        return default
    b = parse_bool(res.value)
    return default if b is None else b
