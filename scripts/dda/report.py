"""报告生成（Markdown + JSON）与退出码判定。"""
from __future__ import annotations

import datetime as dt
import json

from . import __version__
from .analysis import chain_analysis_gaps, edge_analysis_gaps
from .graph import ScanContext
from .model import (
    SEVERITY_ORDER,
    Chain,
    ChainMetrics,
    Finding,
    SourceKind,
)
from .redact import redact_text, scrub_json
from .solver import ChainSolveResult

def md_escape(text: object) -> str:
    """转义用户派生文本，防止服务名/抑制理由等注入 Markdown 结构或破坏表格。"""
    out = str(text).replace("\\", "\\\\")
    out = out.replace("|", "\\|").replace("`", "\\`")
    out = out.replace("[", "\\[").replace("]", "\\]")
    return " ".join(out.splitlines())


ASSUMPTIONS = [
    "A1 最坏情况取“下游慢失败”：每次尝试均耗尽本层单次超时上限或被调方最坏工作时长。",
    "A2 read/response-timeout 视为单次尝试的响应等待上限；持续滴答字节的慢响应不在模型内。",
    "A3 服务本地 CPU 计算耗时未配置时按 0ms（可在 .dda.yml local_ms 指定）。",
    "A4 每个请求对服务关联的每个资源（DB/Redis）默认访问 1 次（可在 .dda.yml local_ops 覆盖）。",
    "A5 服务级候选链：FeignClient 声明仅代表潜在依赖；实际分支、串并行和接口调用关系需要核对。",
    "A6 剩余工作估算假设取消未传播、下游继续执行；不代表所有框架或驱动都会产生同样的僵尸工作。",
    "A7 Resilience4j 默认切面顺序 Retry 在外、TimeLimiter 在内，TimeLimiter 限制单次尝试；实际顺序相反时在 .dda.yml 设置 resilience4j_order: timelimiter-outer，TimeLimiter 改为限制含重试的总时长。熔断器 fallback 未纳入预算模型，出现时以 BLINDSPOT 留痕。",
]


def scan_status(ctx: ScanContext, chains: list[Chain], truncated: int = 0) -> str:
    """只描述静态扫描有效性，不承诺模型覆盖了真实业务。"""
    if not chains or (not ctx.graph.edges and not any(n.kind == "RES" for n in ctx.graph.nodes.values())):
        return "unsupported"
    if ctx.degraded or ctx.unresolved or truncated or any(chain_analysis_gaps(ctx, c) for c in chains):
        return "partial"
    return "complete"


def compute_exit_code(findings: list[Finding], fail_on: str = "high", scan_status: str = "complete") -> int:
    active = [f for f in findings if not f.suppressed]
    fo = fail_on.lower()
    if fo != "none":
        target = SEVERITY_ORDER[fo.upper()]
        if any(f.gate_eligible and SEVERITY_ORDER[f.severity] >= target for f in active):
            return 2
    if any(SEVERITY_ORDER[f.severity] >= SEVERITY_ORDER["MED"] for f in active):
        return 1
    return 0 if scan_status == "complete" else 1


def compute_coverage(ctx: ScanContext) -> dict:
    edges = list(ctx.graph.edges.values())
    explicit_edges = 0
    for e in edges:
        tp = e.timeout
        tvs = [x for x in (tp.connect, tp.read, tp.total_per_attempt if tp.effective else None,
                          tp.total_deadline) if x is not None]
        if tvs and all(t.source in (SourceKind.EXPLICIT, SourceKind.CODE_LITERAL, SourceKind.PLACEHOLDER_DEFAULT) for t in tvs):
            explicit_edges += 1
    unknown_vals = sum(1 for u in ctx.unresolved if u.kind in ("PLACEHOLDER", "DYNAMIC_CODE"))
    blindspots = sum(1 for u in ctx.unresolved if u.kind in ("BLINDSPOT", "REMOTE_CONFIG"))
    return {
        "services": len(ctx.services),
        "frontends": len(ctx.fronts),
        "edges": len(edges),
        "edges_explicit_timeout": explicit_edges,
        "unknown_values": unknown_vals,
        "blindspots": blindspots,
        "parse_errors": sum(u.kind == "PARSE_ERROR" for u in ctx.unresolved),
        "framework_defaults": sum(e.file == "defaults.json" for e in ctx.evidence.values()),
        "unverified_defaults": sum(e.file == "defaults.json" and "未核实" in e.note for e in ctx.evidence.values()),
        "unknown_bindings": sum(e.binding_status in ("UNKNOWN", "AMBIGUOUS") for e in edges),
        "inferred_bindings": sum(e.binding_status == "INFERRED" for e in edges),
        "unknown_retry_scopes": sum(e.retry_status != "KNOWN" for e in edges),
        "frontend_requests": dict(ctx.frontend_stats),
    }


def build_json_report(
    ctx: ScanContext,
    profile_label: str,
    chains: list[Chain],
    metrics_map: dict[str, ChainMetrics],
    findings: list[Finding],
    solver_results: list[ChainSolveResult] | None,
    exit_code: int,
    deterministic: bool = False,
    truncated_chains: int = 0,
    profile_comparison: list[dict] | None = None,
) -> dict:
    cov = compute_coverage(ctx)
    cov["truncated_chains"] = truncated_chains
    data: dict = {
        "schema_version": "1.4",
        "tool_version": __version__,
        "parser_version": ctx.cfg.get('_parser_version'),
        "repo": "." if deterministic else ctx.root.as_posix(),
        "profile": profile_label,
        "versions": ctx.versions.to_json(),
        "module_versions": {name: value.to_json() for name, value in sorted(ctx.module_versions.items())},
        "degraded": ctx.degraded,
        "scan_status": scan_status(ctx, chains, truncated_chains),
        "analysis_scope": "service-level-candidates",
        "coverage": cov,
        "nodes": [ctx.graph.nodes[k].to_json() for k in sorted(ctx.graph.nodes)],
        "edges": [dict(ctx.graph.edges[k].to_json(),
                       effective_analysis_gaps=edge_analysis_gaps(ctx.graph.edges[k]))
                  for k in sorted(ctx.graph.edges)],
        "chains": [dict(c.to_json(), analysis_gaps=chain_analysis_gaps(ctx, c),
                        gate_eligible=not chain_analysis_gaps(ctx, c))
                   for c in sorted(chains, key=lambda x: x.id)],
        "metrics": [metrics_map[c.id].to_json() for c in sorted(chains, key=lambda x: x.id)],
        "findings": [f.to_json() for f in findings],
        "unresolved": [u.to_json() for u in ctx.unresolved],
        "evidence": [ctx.evidence[k].to_json() for k in sorted(ctx.evidence)],
        "assumptions": list(ASSUMPTIONS),
        "solver": [s.to_json() for s in solver_results] if solver_results is not None else None,
        "exit_code": exit_code,
    }
    if profile_comparison is not None:
        data["profile_comparison"] = profile_comparison
    if not deterministic:
        data["generated_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    # 出口最后一道防线：递归打码全部字符串中的密钥形态。
    scrubbed = scrub_json(data)
    assert isinstance(scrubbed, dict)
    return scrubbed


def render_json(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, sort_keys=False) + "\n"


def render_markdown(
    ctx: ScanContext,
    profile_label: str,
    chains: list[Chain],
    metrics_map: dict[str, ChainMetrics],
    findings: list[Finding],
    solver_results: list[ChainSolveResult] | None,
    exit_code: int,
    deterministic: bool = False,
    truncated_chains: int = 0,
    profile_comparison: list[dict] | None = None,
) -> str:
    cov = compute_coverage(ctx)
    lines: list[str] = []
    lines.append("# 超时链债务审计报告（deadline-debt-auditor）")
    lines.append("")
    lines.append("> 本报告为**静态配置层面的最坏情况估算**（服务级候选链，假设 A1–A7），不代表线上实测；运行时动态覆盖或代码热改无法检出。")
    status = scan_status(ctx, chains, truncated_chains)
    labels = {"complete": "已完成受支持输入的扫描，仍需核对模型假设",
              "partial": "扫描不完整：存在未解析项、盲区、降级解析或路径截断",
              "unsupported": "未识别有效审查范围，不能据此判定安全"}
    lines.append(f"> **扫描状态 `{status}`**：{labels[status]}。")
    lines.append("> 耗时是模型条件下的估算，放大倍数是潜在尝试次数；剩余工作假设取消未传播。字段已知比例不是业务覆盖率或准确率。")
    if ctx.degraded:
        lines.append("> ⚠ **降级模式**：当前环境未启用 PyYAML，使用内置行级 YAML 解析器。")
    lines.append("")

    # 1. 头部元数据与覆盖率
    ver_s = (
        f"Spring Boot `{ctx.versions.spring_boot or 'UNKNOWN'}` / "
        f"Spring Cloud `{ctx.versions.spring_cloud or 'UNKNOWN'}`"
    )
    if ctx.versions.spring_cloud_alibaba:
        ver_s += f" / Alibaba `{ctx.versions.spring_cloud_alibaba}`"
    lines.append("## 1. 扫描概览与覆盖率")
    lines.append("")
    lines.append(f"- **Profile**: `{profile_label}` | **退出码**: `{exit_code}`")
    lines.append(f"- **检测到框架版本**: {ver_s}")
    lines.append(
        f"- **覆盖率**: 服务 `{cov['services']}` 个 | 前端 `{cov['frontends']}` 个 | 调用边 `{cov['edges']}` 条 "
        f"（显式超时 `{cov['edges_explicit_timeout']}/{cov['edges']}`）| 未解析值 `{cov['unknown_values']}` 项 | 盲区 `{cov['blindspots']}` 项"
    )
    if truncated_chains:
        lines.append(f"- **路径截断**: 达到枚举预算，至少省略 `{truncated_chains}` 个候选或待展开分支")
    lines.append(f"- **输入质量**: 解析错误 `{cov['parse_errors']}` 项 | 默认值来源 `{cov['framework_defaults']}` 项 "
                 f"（未核实 `{cov['unverified_defaults']}` 项）")
    lines.append(
        f"- **关联质量**: 未确定目标 `{cov['unknown_bindings']}` 条 | 路由表推断目标 `{cov['inferred_bindings']}` 条 | "
        f"未确定重试作用域 `{cov['unknown_retry_scopes']}` 条"
    )
    if ctx.frontend_stats:
        counts = " | ".join(f"{key} `{value}`" for key, value in sorted(ctx.frontend_stats.items()))
        lines.append(f"- **前端请求盘点**: {counts}；这是静态发现数量，不是业务覆盖率。")
    if ctx.module_versions:
        lines.append("- 各 Maven 模块版本见 JSON 的 `module_versions`；不同子系统按自身父 POM 继承。")
    lines.append("")

    # 2. 结论摘要
    active_f = [f for f in findings if not f.suppressed]
    sup_f = [f for f in findings if f.suppressed]
    cnt = {k: sum(1 for f in active_f if f.severity == k) for k in ("HIGH", "MED", "LOW", "INFO")}
    lines.append("## 2. 结论摘要")
    lines.append("")
    lines.append(
        f"- **发现问题**: HIGH `{cnt['HIGH']}` | MED `{cnt['MED']}` | LOW `{cnt['LOW']}` | INFO `{cnt['INFO']}`"
        + (f"（另已抑制 `{len(sup_f)}` 项）" if sup_f else "")
    )
    lines.append(f"- **具备阻断依据**: `{sum(f.gate_eligible for f in active_f)}` 项；"
                 "其余结论保留为待核查线索，不以未知推断触发风险阻断。")

    def _rank_key(c: Chain):
        m = metrics_map[c.id]
        uw = 1e12 if m.user_worst.has_inf else m.user_worst.hi
        am = 1e9 if m.amplification.has_inf else m.amplification.hi
        zm = 1e12 if m.max_zombie.has_inf else m.max_zombie.hi
        return (-uw, -am, -zm, c.id)

    ranked = sorted(chains, key=_rank_key)
    if ranked:
        lines.append("- **Top 风险链路**:")
        for c in ranked[:5]:
            m = metrics_map[c.id]
            p_str = " → ".join(md_escape(ctx.graph.nodes[n].name) for n in c.nodes)
            lines.append(
                f"  - `{c.id}` [{c.method_class}] {p_str}：模型耗时 **{m.user_worst.fmt()}**，"
                f"潜在放大 **{m.amplification.fmt('x')}**，取消未传播时剩余工作 **{m.max_zombie.fmt()}**"
            )
    lines.append("")

    # 3. 链路总览表
    lines.append("## 3. 调用链总览")
    lines.append("")
    if not chains:
        lines.append("_未发现任何调用链。_")
    else:
        lines.append("| 链 ID | 方法类 | 候选路径 | 模型耗时(对齐) | 墙钟上界 | 潜在重试放大 | 剩余工作估算 | 字段已知比例 | 备注 |")
        lines.append("|---|---|---|---|---|---|---|---|---|")
        for c in ranked:
            m = metrics_map[c.id]
            p_str = " → ".join(md_escape(ctx.graph.nodes[n].name) for n in c.nodes)
            notes = []
            if c.has_siblings:
                notes.append("含兄弟调用(下界)")
            if c.truncated_cycle:
                notes.append("环路截断")
            if c.truncated_depth:
                notes.append("深度截断")
            if c.note:
                notes.append(md_escape(c.note))
            if chain_analysis_gaps(ctx, c):
                notes.append("证据不足，不生成精确预算")
            if any(len(ctx.graph.nodes[nid].resources) >= 2 for nid in c.nodes if nid in ctx.graph.nodes):
                notes.append("资源串行求和为上界假设(A4)")
            wall_s = m.user_worst_wall.fmt() if m.user_worst_wall is not None else m.user_worst.fmt()
            comp_s = f"{int(m.completeness * 100)}%" if m.completeness is not None else "无数据"
            lines.append(
                f"| `{c.id}` | `{c.method_class}` | {p_str} | {m.user_worst.fmt()} | {wall_s} | "
                f"{m.amplification.fmt('x')} | {m.max_zombie.fmt()} | {comp_s} | {'; '.join(notes)} |"
            )
    lines.append("")

    # 4. 链路逐跳详情与算式
    if ranked:
        lines.append("## 4. 链路逐跳详情与推导过程")
        lines.append("")
        for c in ranked[:10]:
            m = metrics_map[c.id]
            p_str = " → ".join(md_escape(ctx.graph.nodes[n].name) for n in c.nodes)
            lines.append(f"### 链 `{c.id}` [{c.method_class}]：{p_str}")
            lines.append("")
            for gap in chain_analysis_gaps(ctx, c):
                lines.append(f"- **待核查**：{md_escape(gap)}")
            if m.edges:
                lines.append("| 跳 (Caller → Callee) | 响应上限 / 墙钟上限 | 尝试 N | 退避 B | 调用方观察 Obs(对齐 / 墙钟上界) | 被调方工作 W | 僵尸时长 Z | 并发重复 C | 证据 |")
                lines.append("|---|---|---|---|---|---|---|---|---|")
                for em in m.edges:
                    ed = ctx.graph.edges[em.edge_id]
                    caller = md_escape(ctx.graph.nodes[ed.caller].name)
                    callee = md_escape(ctx.graph.nodes[ed.callee].name)
                    evs = _short_evs(ed)
                    rcap_s = em.response_cap.fmt() if em.response_cap is not None else em.cap.fmt()
                    cap_disp = f"{rcap_s} / {em.cap.fmt()}" if em.response_cap is not None and em.response_cap != em.cap else em.cap.fmt()
                    obs_disp = (
                        f"{em.observed.fmt()} / {em.observed_wall.fmt()}"
                        if em.observed_wall is not None and em.observed_wall != em.observed
                        else em.observed.fmt()
                    )
                    lines.append(
                        f"| {caller} → {callee} (`{md_escape(ed.client_name)}`) | {cap_disp} | {em.attempts.fmt('')} | "
                        f"{em.backoff_total.fmt()} | {obs_disp} | {em.callee_work.fmt()} | "
                        f"{em.zombie.fmt()} | {em.concurrent_dup.fmt('')} | {evs} |"
                    )
                lines.append("")
                for em in m.edges:
                    edge = ctx.graph.edges[em.edge_id]
                    if edge.request_scope:
                        paths = ", ".join(endpoint.label for endpoint in edge.endpoints)
                        lines.append(f"- 请求 `{edge.request_scope}`：`{paths}`；目标关联 `{edge.binding_status}`。")
                    for policy in edge.retries:
                        if policy.conditions:
                            lines.append(f"- 重试条件（`{edge.client_name}`）：{'；'.join(policy.conditions)}。")
            lines.append("```text")
            for tline in m.formula_trace:
                lines.append(md_escape(tline))
            lines.append("```")
            lines.append("")

    # 5. 问题清单
    lines.append("## 5. 问题清单（Findings）")
    lines.append("")
    if not active_f:
        lines.append("_未发现未抑制的问题。_")
    else:
        for f in active_f:
            cert_tag = " [可能]" if f.certainty == "POSSIBLE" else ""
            ev_locs = ", ".join(dict.fromkeys(e.loc for e in f.evidence if e.file)) or "无文件位置"
            lines.append(f"- **[{f.severity}] `{f.rule}`{cert_tag}**：{md_escape(f.message)}")
            if not f.gate_eligible or f.certainty == "POSSIBLE":
                lines.append("  - 为什么不确定 / 需确认什么：证据不完整（存在未解析项、网关路由推断绑定、未核实默认值或条件性重试），此项不触发阻断；请结合下方待核查项与源码位置核对实际运行时配置或补充 `.dda.yml`。")
            for assumption in f.assumptions:
                lines.append(f"  - 待核查：{md_escape(assumption)}")
            lines.append(f"  - 证据：`{ev_locs}`" + (f" | 关联链：{', '.join(f'`{c}`' for c in f.chain_ids[:6])}" if f.chain_ids else ""))
            if f.suggestion:
                lines.append(f"  - 建议：{md_escape(f.suggestion)}")
    if sup_f:
        lines.append("")
        lines.append("### 已抑制项（Suppressed）")
        for f in sup_f:
            lines.append(f"- ~~[{f.severity}] `{f.rule}`：{md_escape(f.message)}~~ — 理由：{md_escape(f.suppress_reason)}")
    lines.append("")

    # 6. SLO 预算建议
    if solver_results is not None:
        lines.append("## 6. SLO 预算约束求解建议")
        lines.append("")
        for sr in solver_results:
            advice_status = "候选预算：通过当前模型回代，运行时可用性待验证" if sr.feasible else "**当前建议未通过模型约束或下限校验**"
            if sr.status == "INSUFFICIENT_EVIDENCE":
                advice_status = "**证据不足：不生成精确预算或可复制配置**"
            if not sr.feasible and sr.min_feasible_slo_ms is not None:
                advice_status += f"（当前策略和已知资源约束下，最小 SLO 估计 `{sr.min_feasible_slo_ms} ms`）"
            lines.append(f"### 链 `{sr.chain_id}` [{sr.method_class}]（目标 SLO = `{sr.slo_ms} ms`）：{advice_status}")
            lines.append("")
            if sr.edges:
                lines.append("| 边 | 当前 (cap / N / B) | 建议 (cap / N / B) | 约束不等式 | 下限校验 | 配置建议 |")
                lines.append("|---|---|---|---|---|---|")
            for ad in sr.edges:
                lines.append(
                    f"| {ad.caller} → {ad.callee} | {ad.current_cap_ms} / {ad.current_attempts} / {ad.current_backoff_ms} | "
                    f"**{ad.suggested_cap_ms} ms** / **{ad.suggested_attempts}** / {ad.suggested_backoff_ms} ms | "
                    f"`{ad.inequality}` | {ad.lower_bound_check} | `{ad.yaml_hint}` |"
                )
            for rn in sr.resource_notes:
                lines.append(f"- 资源约束：{rn}")
            for gap in sr.analysis_gaps:
                lines.append(f"- 待补证据：{gap}")
            lines.append("")

    # 7. 未解析项与盲区
    lines.append("## 7. 未解析项与静态盲区")
    lines.append("")
    if not ctx.unresolved and not ctx.frontend_overrides:
        lines.append("_无未解析项或探测到的盲区。_")
    else:
        for u in ctx.unresolved:
            locs = ", ".join(e.loc for e in u.evidence if e.file)
            loc_s = f" (`{locs}`)" if locs else ""
            lines.append(f"- **[{u.kind}]** {md_escape(u.message)}{loc_s}")
        for ov in ctx.frontend_overrides:
            lines.append(f"- **[FRONTEND_OVERRIDE]** 前端单次请求覆盖了 timeout：`{md_escape(ov.raw)}` (`{ov.loc}`)")
        # 聚合未匹配的前端相对路径，生成可直接复制的 .dda.yml frontend_targets 引导片段
        unmatched_prefixes: dict[str, set[str]] = {}
        for edge in ctx.graph.edges.values():
            if edge.kind not in ("FE_GW", "FE_SVC") or edge.binding_status not in ("UNKNOWN", "AMBIGUOUS"):
                continue
            caller_node = ctx.graph.nodes.get(edge.caller)
            app_name = caller_node.name if caller_node else edge.caller
            for ep in edge.endpoints:
                p = (ep.path or "").split("?", 1)[0].split("#", 1)[0]
                if p.startswith("/") and len(p) > 1:
                    segs = [s for s in p.split("/") if s]
                    if segs:
                        unmatched_prefixes.setdefault(app_name, set()).add("/" + segs[0])
        if unmatched_prefixes:
            svc_names = sorted({s.name for s in ctx.services.values()})
            svc_hint = ", ".join(svc_names[:8]) + (" 等" if len(svc_names) > 8 else "") if svc_names else "<spring.application.name>"
            lines.append("")
            lines.append("### 未匹配前端相对路径配置引导（`.dda.yml`）")
            lines.append("")
            lines.append(
                f"以下前端相对路径未匹配仓内网关路由表（且默认生产模式不采用开发代理），因而保留 `UNKNOWN`。"
                f"可在目标项目根目录新建 `.dda.yml` 并填入目标服务（已发现服务：{svc_hint}），或开发联调时使用 `--frontend-mode development`："
            )
            lines.append("")
            lines.append("```yaml")
            lines.append("frontend_targets:")
            for app_name in sorted(unmatched_prefixes):
                lines.append(f"  {app_name}:")
                for pref in sorted(unmatched_prefixes[app_name]):
                    lines.append(f"    {pref}: <目标服务名>")
            lines.append("```")
    lines.append("")

    # 多 profile 对比表
    if profile_comparison:
        lines.append("## 8. 多 Profile 关键指标对比")
        lines.append("")
        lines.append("| Profile | HIGH | MED | LOW | 最大用户最坏耗时 | 最大放大倍数 | 退出码 |")
        lines.append("|---|---|---|---|---|---|---|")
        for row in profile_comparison:
            lines.append(
                f"| `{row['profile']}` | {row['high']} | {row['med']} | {row['low']} | "
                f"{row['max_user_worst']} | {row['max_amp']} | `{row['exit_code']}` |"
            )
        lines.append("")

    # 假设
    lines.append("## 附录：建模假设")
    lines.append("")
    for a in ASSUMPTIONS:
        lines.append(f"- {a}")
    lines.append("")
    return redact_text("\n".join(lines))


def _short_evs(edge) -> str:
    evs = []
    for tv in (edge.timeout.connect, edge.timeout.read, edge.timeout.total_per_attempt, edge.timeout.total_deadline):
        if tv:
            evs.extend(tv.evidence)
    for r in edge.retries:
        evs.extend(r.evidence)
    locs = list(dict.fromkeys(e.loc for e in evs if e.file))
    return ", ".join(f"`{x}`" for x in locs[:3]) or "-"
