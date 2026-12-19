"""前端 Vue / JS / TS axios 与重试提取（axios.create、defaults.timeout、.env、axios-retry、自定义拦截器重试）。"""
from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlparse

from .. import defaults
from ..discover import FrontendApp
from ..graph import ScanContext
from ..interval import Interval
from ..javasrc import LineIndex, mask, match, split_top
from ..loaders import load_env
from ..model import Edge, Evidence, Node, RetryPolicy, SourceKind, TimeoutPolicy, TimeValue, Unresolved
from . import register_extractor


@register_extractor("frontend_axios")
def extract_frontend_axios(ctx: ScanContext) -> None:
    mode = ctx.cfg.get("frontend_mode", "production")
    for app in ctx.fronts:
        fe_id = f"fe:{app.name}"
        ctx.graph.add_node(Node(id=fe_id, kind="FE", name=app.name, module_path=app.rel))
        env_map = _load_app_env(ctx, app, mode)

        instances: dict[tuple[str, str], dict] = {}  # 文件作用域、变量名 -> 实例
        global_timeouts: dict[str, TimeValue] = {}
        reset_timeouts: dict[tuple[str, str], bool | None] = {}
        retries_by_inst: dict[tuple[str, str], list[RetryPolicy]] = {}

        for fp in app.src_files:
            rel = fp.relative_to(ctx.root).as_posix()
            try:
                raw_text = fp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            text = _vue_script_preserving_lines(raw_text) if fp.suffix == ".vue" else raw_text
            nc, ns = mask(text, js=True)
            lidx = LineIndex(text)
            consts = _js_consts(nc, lidx, rel, env_map)

            # 1) const x = axios.create({...}) 或 export default axios.create({...})
            for m in re.finditer(r"(?:(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*)?\baxios\s*\.\s*create\s*\(", ns):
                vname = m.group(1) or "default"
                p_open = m.end() - 1
                p_close = match(ns, p_open)
                if p_close < 0:
                    continue
                obj_nc = nc[p_open + 1: p_close]
                line = lidx.line(m.start())
                ev = ctx.ev(Evidence(rel, line, f"axios.create({vname})", obj_nc.strip()[:180]))
                to_tv = _extract_js_timeout(ctx, obj_nc, rel, lidx, p_open + 1, consts, env_map)
                burl, burl_src = _extract_js_baseurl(obj_nc, consts, env_map)
                if (rel, vname) in instances:
                    ctx.unresolved.append(Unresolved("DYNAMIC_CODE", f"{rel} 中 axios 变量 {vname} 重复定义，词法作用域或赋值顺序待核对", [ev]))
                instances[(rel, vname)] = {"timeout": to_tv, "base_url": burl, "base_src": burl_src, "ev": ev}

            # 2) X.defaults.timeout = ... / axios.defaults.timeout = ...
            for m in re.finditer(r"\b([A-Za-z_$][\w$]*)\s*\.\s*defaults\s*\.\s*timeout\s*=\s*([^;\n]+)", nc):
                target, expr = m.group(1), m.group(2).strip()
                line = lidx.line(m.start())
                ev = ctx.ev(Evidence(rel, line, f"{target}.defaults.timeout", m.group(0).strip()))
                tv = _eval_js_timeout_expr(ctx, expr, ev, consts, env_map)
                if target == "axios":
                    global_timeouts[rel] = tv
                elif (rel, target) in instances:
                    instances[(rel, target)]["timeout"] = tv
                else:
                    ctx.unresolved.append(Unresolved("DYNAMIC_CODE", f"无法关联 {rel} 中的 axios 实例 {target}.defaults.timeout", [ev]))

            # 3) axiosRetry(inst, {...})
            for m in re.finditer(r"\baxiosRetry\s*\(\s*([A-Za-z_$][\w$]*)\s*(?:,\s*\{)?", ns):
                inst_name = m.group(1)
                p_open = ns.find("(", m.start())
                p_close = match(ns, p_open) if p_open >= 0 else -1
                if p_close < 0:
                    continue
                call_nc = nc[p_open + 1: p_close]
                line = lidx.line(m.start())
                ev = ctx.ev(Evidence(rel, line, f"axiosRetry({inst_name})", f"axiosRetry({call_nc.strip()[:160]})"))
                rp = _parse_axios_retry(ctx, call_nc, ev, consts)
                reset = re.search(r"\bshouldResetTimeout\s*:\s*([^,}\n]+)", call_nc)
                dynamic_options = bool(re.match(r"\s*\w+\s*,\s*[^\s{]", call_nc))
                reset_expr = reset.group(1).strip() if reset else ("UNKNOWN" if dynamic_options else "false")
                if reset_expr in consts:
                    reset_expr = consts[reset_expr][0].strip()
                reset_timeouts[(rel, inst_name)] = {"true": True, "false": False}.get(reset_expr)
                if reset_timeouts[(rel, inst_name)] is None:
                    ctx.unresolved.append(Unresolved("DYNAMIC_CODE", f"axios-retry shouldResetTimeout 无法求值: {reset_expr}", [ev]))
                retries_by_inst.setdefault((rel, inst_name), []).append(rp)

            # 4) 自写拦截器重试：interceptors.response.use(...)
            for m in re.finditer(r"\b([A-Za-z_$][\w$]*)\s*\.\s*interceptors\s*\.\s*response\s*\.\s*use\s*\(", ns):
                inst_name = m.group(1)
                p_open = m.end() - 1
                p_close = match(ns, p_open)
                if p_close < 0:
                    continue
                cb_nc = nc[p_open + 1: p_close]
                if re.search(r"retry|__retryCount|retryCount", cb_nc, re.I) and re.search(
                    rf"\b(?:{re.escape(inst_name)}|axios)\s*(?:\.\s*request\s*)?\(\s*config\b", cb_nc
                ):
                    line = lidx.line(m.start())
                    ev = ctx.ev(Evidence(rel, line, f"{inst_name}.interceptors.response", "custom retry interceptor", "低置信度拦截器重试"))
                    cm = re.search(r"(?:retry\w*|__retryCount)\s*(?:>=|<|<=|>)\s*(\d+)", cb_nc, re.I)
                    if cm:
                        n = int(cm.group(1)) + 1
                        att = Interval.exact(n, (ev.id,))
                        src = SourceKind.CODE_LITERAL
                    else:
                        unk_max = float("inf")
                        att = Interval(1.0, unk_max, (ev.id,))
                        src = SourceKind.UNKNOWN
                        ctx.unresolved.append(Unresolved("DYNAMIC_CODE", f"前端自定义拦截器重试次数非常量: {ev.loc}", [ev]))
                    retries_by_inst.setdefault((rel, inst_name), []).append(
                        RetryPolicy("custom-interceptor", att, [], False, False, None, "LOW", src, [ev], order=10)
                    )

            # 5) 单次请求覆盖：{ timeout: N }（排除 axios.create 内部）
            for m in re.finditer(r"\.\s*(?:get|post|put|delete|patch|request)\s*\(", ns):
                p_open = m.end() - 1
                p_close = match(ns, p_open)
                if p_close < 0:
                    continue
                seg = nc[p_open + 1: p_close]
                tm = re.search(r"\btimeout\s*:\s*([^,}\n]+)", seg)
                if tm:
                    line = lidx.line(m.start())
                    ctx.frontend_overrides.append(
                        ctx.ev(Evidence(rel, line, "per-request timeout", f"timeout: {tm.group(1).strip()}"))
                    )

            # 默认 axios 也保留文件作用域，避免把一个模块的拦截器归给另一个模块。
            if (rel in global_timeouts or (rel, "axios") in retries_by_inst
                    or re.search(r"\baxios\s*\.\s*(?:get|post|put|patch|delete|request)\s*\(", ns)):
                ev = ctx.ev(Evidence(rel, 1, "axios default", "axios default instance"))
                instances.setdefault((rel, "axios"), {"timeout": global_timeouts.get(rel), "base_url": None, "ev": ev})

        for (rel, name), policies in retries_by_inst.items():
            if (rel, name) not in instances:
                ctx.unresolved.append(Unresolved("DYNAMIC_CODE", f"无法关联 {rel} 中的 axios 实例 {name}（可能为跨模块引用）", [e for rp in policies for e in rp.evidence]))
        # 若没有任何 axios.create，但项目依赖了 axios，则建一条默认 axios 边
        if not instances and "axios" in app.deps:
            pkg_ev = ctx.ev(Evidence(f"{app.rel}/package.json".lstrip("/"), 1, "axios", "axios default instance"))
            instances[(app.rel, "axios")] = {
                "timeout": defaults.time_value("axios.timeout"),
                "base_url": None,
                "base_src": SourceKind.UNKNOWN,
                "ev": pkg_ev,
            }
            for e in instances[(app.rel, "axios")]["timeout"].evidence:
                ctx.ev(e)

        for (rel, vname), info in instances.items():
            to_tv = info["timeout"] or global_timeouts.get(rel) or defaults.time_value("axios.timeout")
            for e in to_tv.evidence:
                ctx.ev(e)
            callee, kind = _match_backend(ctx, info["base_url"], info["ev"])
            rps = list(retries_by_inst.get((rel, vname), []))
            reset = reset_timeouts.get((rel, vname), True)
            if any(r.mechanism == "custom-interceptor" for r in rps) and any(r.mechanism == "axios-retry" for r in rps):
                reset = None
                ctx.unresolved.append(Unresolved("DYNAMIC_CODE", f"{rel}:{vname} 同时使用自定义拦截器与 axios-retry，共享预算作用域待核对", [info["ev"]]))
            deadline = None
            if reset is False:
                deadline = to_tv
            elif reset is None:
                deadline = TimeValue(Interval.unknown(), SourceKind.UNKNOWN, to_tv.evidence, "shouldResetTimeout 未知")
            ctx.graph.add_edge(
                Edge(
                    id=f"{fe_id}->{callee}:{rel}:{vname}",
                    caller=fe_id,
                    callee=callee,
                    kind=kind,
                    client_name=vname,
                    timeout=TimeoutPolicy(total_per_attempt=to_tv, total_deadline=deadline, effective=True, label="timeout"),
                    retries=rps,
                    evidence=[info["ev"]],
                )
            )


def _load_app_env(ctx: ScanContext, app: FrontendApp, mode: str) -> dict[str, tuple[str, Evidence]]:
    out: dict[str, tuple[str, Evidence]] = {}
    order = [".env", ".env.local", f".env.{mode}", f".env.{mode}.local"]
    by_name = {p.name: p for p in app.env_files}
    for name in order:
        p = by_name.get(name)
        if not p:
            continue
        rel = p.relative_to(ctx.root).as_posix()
        for f in load_env(p.read_text(encoding="utf-8", errors="replace"), rel):
            out[f.key] = (f.value, ctx.ev(Evidence(rel, f.line, f.key, f"{f.key}={f.value}")))
    return out


def _vue_script_preserving_lines(raw: str) -> str:
    """只保留 <script...>...</script> 内容，其余行置空以保持原文件行号。"""
    lines = raw.splitlines(keepends=True)
    in_script = False
    out: list[str] = []
    for line in lines:
        if re.search(r"<script\b", line, re.I):
            in_script = True
            out.append("\n" if line.endswith("\n") else "")
            continue
        if re.search(r"</script\s*>", line, re.I):
            in_script = False
            out.append("\n" if line.endswith("\n") else "")
            continue
        out.append(line if in_script else ("\n" if line.endswith("\n") else ""))
    return "".join(out)


def _js_consts(nc: str, lidx: LineIndex, rel: str, env_map: dict) -> dict[str, tuple[str, Evidence]]:
    out: dict[str, tuple[str, Evidence]] = {}
    for m in re.finditer(r"\bconst\s+([A-Za-z_$][\w$]*)\s*=\s*([^;\n]+)", nc):
        name, expr = m.group(1), m.group(2).strip()
        if expr.startswith("{") or expr.startswith("[") or "axios" in expr:
            continue
        out[name] = (expr, Evidence(rel, lidx.line(m.start()), name, m.group(0).strip()))
    return out


def _eval_num_js(expr: str) -> float | None:
    s = expr.strip().replace("_", "")
    if re.fullmatch(r"\d+(?:\.\d+)?(?:\s*\*\s*\d+(?:\.\d+)?)*", s):
        v = 1.0
        for p in s.split("*"):
            v *= float(p.strip())
        return v
    return None


def _resolve_js_expr(expr: str, consts: dict, env_map: dict) -> tuple[str | None, list[Evidence]]:
    s = expr.strip().rstrip(",")
    # 支持 import.meta.env.VITE_X || 10000 或 process.env.VUE_APP_X ?? '/api'
    parts = [p.strip() for p in re.split(r"\|\||\?\?", s)]
    evs: list[Evidence] = []
    for p in parts:
        em = re.search(r"(?:import\.meta\.env|process\.env)\.([A-Za-z_]\w*)", p)
        if em:
            k = em.group(1)
            if k in env_map:
                val, ev = env_map[k]
                return val, evs + [ev]
            continue
        if p in consts:
            c_expr, c_ev = consts[p]
            evs.append(c_ev)
            val, sub_evs = _resolve_js_expr(c_expr, {k: v for k, v in consts.items() if k != p}, env_map)
            if val is not None:
                return val, evs + sub_evs
            continue
        m_str = re.fullmatch(r"['\"`]([^'\"`]*)['\"`]", p)
        if m_str:
            return m_str.group(1), evs
        num = _eval_num_js(p)
        if num is not None:
            return str(num), evs
    return None, evs


def _eval_js_timeout_expr(ctx: ScanContext, expr: str, ev: Evidence, consts: dict, env_map: dict) -> TimeValue:
    val, extra_evs = _resolve_js_expr(expr, consts, env_map)
    all_evs = [ev] + [ctx.ev(e) for e in extra_evs]
    if val is not None:
        num = _eval_num_js(val)
        if num is not None:
            if num == 0:
                return TimeValue(Interval.unbounded((ev.id,)), SourceKind.UNBOUNDED, all_evs, "timeout: 0 表示无超时")
            ctx.unit_checks.append(("int_ms", num, ev))
            return TimeValue(Interval.exact(num, tuple(e.id for e in all_evs)), SourceKind.EXPLICIT, all_evs)
    ctx.unresolved.append(Unresolved("DYNAMIC_CODE", f"axios timeout 无法静态求值: {expr}", all_evs))
    return TimeValue(Interval.unknown((ev.id,)), SourceKind.UNKNOWN, all_evs)


def _extract_js_timeout(ctx: ScanContext, obj_nc: str, rel: str, lidx: LineIndex,
                        base_off: int, consts: dict, env_map: dict) -> TimeValue | None:
    m = re.search(r"\btimeout\s*:\s*([^,}\n]+)", obj_nc)
    if not m:
        return None
    ev = ctx.ev(Evidence(rel, lidx.line(base_off + m.start()), "axios.timeout", m.group(0).strip()))
    return _eval_js_timeout_expr(ctx, m.group(1), ev, consts, env_map)


def _extract_js_baseurl(obj_nc: str, consts: dict, env_map: dict) -> tuple[str | None, SourceKind]:
    m = re.search(r"\bbaseURL\s*:\s*([^,}\n]+)", obj_nc)
    if not m:
        return None, SourceKind.EXPLICIT
    val, _ = _resolve_js_expr(m.group(1), consts, env_map)
    return (val, SourceKind.EXPLICIT) if val is not None else (None, SourceKind.UNKNOWN)


def _parse_axios_retry(ctx: ScanContext, call_nc: str, ev: Evidence, consts: dict) -> RetryPolicy:
    rm = re.search(r"\bretries\s*:\s*([^,}\n]+)", call_nc)
    evs = [ev]
    if rm:
        val, extra = _resolve_js_expr(rm.group(1), consts, {})
        evs.extend(ctx.ev(e) for e in extra)
        num = _eval_num_js(val) if val is not None else None
        if num is not None:
            n = max(1, int(num) + 1)
            att = Interval.exact(n, (ev.id,))
            src = SourceKind.EXPLICIT
        else:
            unk_max = float("inf")
            att = Interval(1.0, unk_max, (ev.id,))
            src = SourceKind.UNKNOWN
            ctx.unresolved.append(Unresolved("DYNAMIC_CODE", f"axios-retry retries 非常量: {rm.group(0)}", evs))
    elif re.match(r"\s*\w+\s*,\s*[^\s{]", call_nc):
        att = Interval(1.0, float("inf"), (ev.id,))
        src = SourceKind.UNKNOWN
        ctx.unresolved.append(Unresolved("DYNAMIC_CODE", "axios-retry 配置对象无法静态求值", [ev]))
    else:
        d_ev = ctx.ev(defaults.evidence("axios-retry.retries"))
        evs.append(d_ev)
        n = int(defaults.raw("axios-retry.retries")) + 1
        att = Interval.exact(n, (d_ev.id,))
        src = SourceKind.FRAMEWORK_DEFAULT

    # retryCondition
    cm = re.search(r"\bretryCondition\s*:\s*([^,}\n]+)", call_nc)
    known_condition = cm is None or re.fullmatch(r"(?:axiosRetry\.)?isNetworkOrIdempotentRequestError", cm.group(1).strip())
    methods = None
    if not known_condition or re.match(r"\s*\w+\s*,\s*[^\s{]", call_nc):
        conf = "MEDIUM"
        src = SourceKind.UNKNOWN
        att = Interval(1.0, att.hi, att.prov)
        ctx.unresolved.append(Unresolved("DYNAMIC_CODE", "axios-retry retryCondition 自定义或动态，无法确定何种失败会重试", [ev]))
    else:
        # 默认谓词：HTTP 5xx 仅幂等方法，网络错误可能重试 POST 等写请求。
        # 当前模型按潜在风险聚合失败类型，不能用幂等方法白名单排除写请求。
        condition_ev = ctx.ev(Evidence(ev.file, ev.line, ev.key + ".retryCondition",
                                      "isNetworkOrIdempotentRequestError",
                                      "HTTP 5xx 仅重试幂等方法；网络错误可能重试任意方法（包含 POST），具体错误码仍受库判断约束"))
        evs.append(condition_ev)
        conf = "HIGH"

    # retryDelay
    args = split_top(call_nc)
    options = args[1].strip() if len(args) > 1 else "{}"
    delay_field = next((p for p in split_top(options[1:-1]) if re.match(r"\s*retryDelay\s*:", p)), "")
    dm = re.match(r"\s*retryDelay\s*:\s*(.*)", delay_field, re.S)
    cnt = max(0, int(att.hi if not att.has_inf else 4) - 1)
    backoffs: list[Interval] = []
    exp = False
    jit = False
    if dm:
        d_expr = dm.group(1)
        if "exponentialDelay" in d_expr:
            exp = True
            jit = True
            bm = re.search(r"exponentialDelay\s*\([^,]+,[^,]+,\s*(\d+)", d_expr)
            base = float(bm.group(1)) if bm else float(defaults.raw("axios-retry.exponentialDelay.base"))
            b_ev = ev if bm else ctx.ev(defaults.evidence("axios-retry.exponentialDelay.base"))
            if b_ev not in evs:
                evs.append(b_ev)
            # retryCount 从 1 开始：2^retryCount * base，含 20% 抖动上限
            base_verified = bm is not None or defaults.table()["axios-retry.exponentialDelay.base"]["status"] == "corroborated"
            backoffs = [Interval((2 ** (k + 1)) * base, (2 ** (k + 1)) * base * 1.2, (b_ev.id,)) if base_verified
                        else Interval.unknown((b_ev.id,)) for k in range(cnt)]
            if not base_verified:
                ctx.unresolved.append(Unresolved("DYNAMIC_CODE", "axios-retry 指数退避默认基数未核实", [b_ev]))
        else:
            num = 0.0 if re.fullmatch(r"\s*axiosRetry\.noDelay\s*", d_expr) else _eval_num_js(d_expr)
            if num is None:
                fm = re.search(r"=>\s*(\d+(?:\s*\*\s*\d+)*)", d_expr)
                num = _eval_num_js(fm.group(1)) if fm else None
            if num is not None:
                backoffs = [Interval.exact(num, (ev.id,)) for _ in range(cnt)]
            else:
                backoffs = [Interval.unknown((ev.id,)) for _ in range(cnt)]
                ctx.unresolved.append(Unresolved("DYNAMIC_CODE", f"axios-retry retryDelay 无法静态求值: {d_expr}", [ev]))

    # 4.5.0 内置 delay（含默认 noDelay）还会读取服务端 Retry-After。
    # 静态输入无法限制响应头；显式不读取头的常量回调仍可保持有限上界。
    reads_retry_after = dm is None or bool(re.search(r"\b(?:exponentialDelay|noDelay)\b", dm.group(1)))
    if reads_retry_after and cnt:
        backoffs = [Interval(b.lo, float("inf"), b.prov) for b in backoffs] or [Interval.unknown((ev.id,))]
        ctx.unresolved.append(Unresolved("DYNAMIC_CODE", "axios-retry 内置退避受服务端 Retry-After 影响，退避上界未知；共享总预算仍生效", [ev]))

    return RetryPolicy(
        mechanism="axios-retry",
        attempts=att,
        backoff_ms=backoffs,
        jitter=jit,
        exponential=exp,
        applies_to_methods=methods,
        confidence=conf,
        source=src,
        evidence=evs,
        order=10,
    )


def _match_backend(ctx: ScanContext, base_url: str | None, ev: Evidence) -> tuple[str, str]:
    gws = ctx.gateways()
    if base_url and "://" in base_url:
        parsed = urlparse(base_url)
        svc = ctx.service_by_port(parsed.port)
        if svc:
            return svc.node_id, ("FE_GW" if svc.is_gateway else "FE_SVC")
    if gws:
        return gws[0].node_id, "FE_GW"
    if len(ctx.services) == 1:
        only = next(iter(ctx.services.values()))
        return only.node_id, "FE_SVC"
    nid = "ext:backend"
    if nid not in ctx.graph.nodes:
        tv = TimeValue(Interval.unknown((ev.id,)), SourceKind.UNKNOWN, [ev], "未找到网关或后端服务")
        ctx.graph.add_node(Node(id=nid, kind="EXT", name="backend", work=tv))
        ctx.unresolved.append(Unresolved("UNMATCHED", "前端请求未能匹配到仓内网关或服务，按外部节点 [0, ∞] 估算", [ev], nid))
    return nid, "FE_SVC"
