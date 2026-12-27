"""前端 axios（JS / TS / Vue script）与重试提取（axios.create、defaults.timeout、.env、axios-retry、自定义拦截器重试）。"""

from __future__ import annotations

import re

from .. import defaults
from ..discover import FrontendApp
from ..graph import ScanContext
from ..interval import Interval
from ..javasrc import split_top
from ..loaders import LoadError, load_env
from ..model import Evidence, Node, RetryPolicy, SourceKind, Unresolved, stable_id
from . import register_extractor


@register_extractor("frontend_axios")
def extract_frontend_axios(ctx: ScanContext) -> None:
    """AST 事实进入现有预算模型；缺依赖时保留明确诊断。"""
    try:
        from ..js_analysis import FrontendAnalyzer
        import tree_sitter  # noqa: F401
        import tree_sitter_javascript  # noqa: F401
        import tree_sitter_typescript  # noqa: F401
    except ImportError:
        if ctx.fronts:
            ctx.unresolved.append(
                Unresolved(
                    "BLINDSPOT",
                    "缺少 Tree-sitter 前端解析依赖；前端调用未分析，请安装 requirements.txt",
                )
            )
        return
    totals = {
        "requests": 0,
        "resolved": 0,
        "inferred": 0,
        "unknown_targets": 0,
        "unknown_strategies": 0,
    }
    name_counts: dict[str, int] = {}
    for app in ctx.fronts:
        name_counts[app.name.lower()] = name_counts.get(app.name.lower(), 0) + 1
    for app in ctx.fronts:
        fe_nid = (
            f"fe:{app.name}@{stable_id(app.rel)}"
            if name_counts[app.name.lower()] > 1
            else f"fe:{app.name}"
        )
        ctx.graph.add_node(
            Node(id=fe_nid, kind="FE", name=app.name, module_path=app.rel)
        )
        env = _load_app_env(ctx, app, ctx.cfg.get("frontend_mode", "production"))
        stats = FrontendAnalyzer(ctx, app, env, node_id=fe_nid).run()
        for key, value in stats.items():
            totals[key] = totals.get(key, 0) + value
    ctx.frontend_stats = totals


def _load_app_env(
    ctx: ScanContext, app: FrontendApp, mode: str
) -> dict[str, tuple[str, Evidence]]:
    out: dict[str, tuple[str, Evidence]] = {}
    order = [".env", ".env.local", f".env.{mode}", f".env.{mode}.local"]
    by_name = {p.name: p for p in app.env_files}
    for name in order:
        p = by_name.get(name)
        if not p:
            continue
        rel = p.relative_to(ctx.root).as_posix()
        try:
            facts = load_env(p.read_text(encoding="utf-8", errors="replace"), rel)
        except (LoadError, OSError) as err:
            ctx.unresolved.append(Unresolved("PARSE_ERROR", f"{rel}: {err}", [Evidence(rel, 0, "", "")]))
            continue
        for f in facts:
            # 不把全部 .env 变量登记为证据：未被代码引用的密钥不得进入报告。
            # Evidence 创建时已按密钥键名脱敏；此处仅保留引用时可追溯的位置信息。
            out[f.key] = (
                f.value,
                Evidence(rel, f.line, f.key, f"{f.key}={f.value}"),
            )
    # Vite/构建模式内建变量：按 --frontend-mode 求值，避免 prod/dev 分支误选。
    builtin_ev = Evidence(app.rel, 0, "frontend_mode", mode)
    out.setdefault("MODE", (mode, builtin_ev))
    out.setdefault("NODE_ENV", (mode, builtin_ev))
    out.setdefault("PROD", (mode == "production", builtin_ev))  # type: ignore[arg-type]
    out.setdefault("DEV", (mode != "production", builtin_ev))  # type: ignore[arg-type]
    return out


def _eval_num_js(expr: str) -> float | None:
    s = expr.strip().replace("_", "")
    if re.fullmatch(r"\d+(?:\.\d+)?(?:\s*\*\s*\d+(?:\.\d+)?)*", s):
        v = 1.0
        for p in s.split("*"):
            v *= float(p.strip())
        return v
    return None


def _resolve_js_expr(
    expr: str, consts: dict, env_map: dict
) -> tuple[str | None, list[Evidence]]:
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
            val, sub_evs = _resolve_js_expr(
                c_expr, {k: v for k, v in consts.items() if k != p}, env_map
            )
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


def _parse_axios_retry(
    ctx: ScanContext, call_nc: str, ev: Evidence, consts: dict
) -> RetryPolicy:
    args = split_top(call_nc)
    options_raw = args[1].strip() if len(args) > 1 else ""
    dynamic_opts = bool(options_raw) and not (options_raw.startswith("{") and options_raw.endswith("}"))
    top_fields: dict[str, str] = {}
    if options_raw.startswith("{") and options_raw.endswith("}"):
        for part in split_top(options_raw[1:-1]):
            fm = re.match(r"^\s*(['\"]?)([A-Za-z_]\w*)\1\s*:\s*(.*)$", part, re.S)
            if fm:
                top_fields[fm.group(2)] = fm.group(3).strip()

    evs = [ev]
    if "retries" in top_fields:
        r_expr = top_fields["retries"]
        val, extra = _resolve_js_expr(r_expr, consts, {})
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
            ctx.unresolved.append(
                Unresolved(
                    "DYNAMIC_CODE", f"axios-retry retries 非常量: retries: {r_expr}", evs
                )
            )
    elif dynamic_opts:
        att = Interval(1.0, float("inf"), (ev.id,))
        src = SourceKind.UNKNOWN
        ctx.unresolved.append(
            Unresolved("DYNAMIC_CODE", "axios-retry 配置对象无法静态求值", [ev])
        )
    else:
        d_ev = ctx.ev(defaults.evidence("axios-retry.retries"))
        evs.append(d_ev)
        n = int(defaults.raw("axios-retry.retries")) + 1
        att = Interval.exact(n, (d_ev.id,))
        src = SourceKind.FRAMEWORK_DEFAULT

    # retryCondition
    cond_expr = top_fields.get("retryCondition")
    known_condition = cond_expr is None or bool(
        re.fullmatch(
            r"(?:axiosRetry\.)?isNetworkOrIdempotentRequestError", cond_expr.strip()
        )
    )
    methods = None
    if not known_condition or dynamic_opts:
        conf = "MEDIUM"
        src = SourceKind.UNKNOWN
        att = Interval(1.0, att.hi, att.prov)
        ctx.unresolved.append(
            Unresolved(
                "DYNAMIC_CODE",
                "axios-retry retryCondition 自定义或动态，无法确定何种失败会重试",
                [ev],
            )
        )
    else:
        # 默认谓词：HTTP 5xx 仅幂等方法，网络错误可能重试 POST 等写请求。
        # 当前模型按潜在风险聚合失败类型，不能用幂等方法白名单排除写请求。
        condition_ev = ctx.ev(
            Evidence(
                ev.file,
                ev.line,
                ev.key + ".retryCondition",
                "isNetworkOrIdempotentRequestError",
                "HTTP 5xx 仅重试幂等方法；网络错误可能重试任意方法（包含 POST），具体错误码仍受库判断约束",
            )
        )
        evs.append(condition_ev)
        conf = "HIGH"

    # retryDelay
    d_expr = top_fields.get("retryDelay")
    cnt = max(0, int(att.hi if not att.has_inf else 4) - 1)
    backoffs: list[Interval] = []
    exp = False
    jit = False
    if d_expr is not None:
        if "exponentialDelay" in d_expr:
            exp = True
            jit = True
            bm = re.search(r"exponentialDelay\s*\([^,]+,[^,]+,\s*(\d+)", d_expr)
            base = (
                float(bm.group(1))
                if bm
                else float(defaults.raw("axios-retry.exponentialDelay.base"))
            )
            b_ev = (
                ev
                if bm
                else ctx.ev(defaults.evidence("axios-retry.exponentialDelay.base"))
            )
            if b_ev not in evs:
                evs.append(b_ev)
            # retryCount 从 1 开始：2^retryCount * base，含 20% 抖动上限
            base_verified = (
                bm is not None
                or defaults.table()["axios-retry.exponentialDelay.base"]["status"]
                == "corroborated"
            )
            backoffs = [
                (
                    Interval(
                        (2 ** (k + 1)) * base, (2 ** (k + 1)) * base * 1.2, (b_ev.id,)
                    )
                    if base_verified
                    else Interval.unknown((b_ev.id,))
                )
                for k in range(cnt)
            ]
            if not base_verified:
                ctx.unresolved.append(
                    Unresolved(
                        "DYNAMIC_CODE", "axios-retry 指数退避默认基数未核实", [b_ev]
                    )
                )
        else:
            num = (
                0.0
                if re.fullmatch(r"\s*axiosRetry\.noDelay\s*", d_expr)
                else _eval_num_js(d_expr)
            )
            if num is None:
                fm = re.search(r"=>\s*(\d+(?:\s*\*\s*\d+)*)", d_expr)
                num = _eval_num_js(fm.group(1)) if fm else None
            if num is not None:
                backoffs = [Interval.exact(num, (ev.id,)) for _ in range(cnt)]
            else:
                backoffs = [Interval.unknown((ev.id,)) for _ in range(cnt)]
                ctx.unresolved.append(
                    Unresolved(
                        "DYNAMIC_CODE",
                        f"axios-retry retryDelay 无法静态求值: {d_expr}",
                        [ev],
                    )
                )

    # 4.5.0 内置 delay（含默认 noDelay）还会读取服务端 Retry-After。
    # 静态输入无法限制响应头；显式不读取头的常量回调仍可保持有限上界。
    reads_retry_after = d_expr is None or bool(
        re.search(r"\b(?:exponentialDelay|noDelay)\b", d_expr)
    )
    if reads_retry_after and cnt:
        backoffs = [Interval(b.lo, float("inf"), b.prov) for b in backoffs] or [
            Interval.unknown((ev.id,))
        ]
        ctx.unresolved.append(
            Unresolved(
                "DYNAMIC_CODE",
                "axios-retry 内置退避受服务端 Retry-After 影响，退避上界未知；共享总预算仍生效",
                [ev],
            )
        )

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
