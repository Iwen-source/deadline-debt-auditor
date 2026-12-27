"""判定规则执行入口（见 references/rules.md）：汇总分组规则、按边去重与 .dda.yml 抑制。"""
from __future__ import annotations

from dataclasses import replace
from typing import Any

from .analysis import ALL_DIMENSIONS, chain_analysis_gaps, edge_analysis_gaps
from .graph import ScanContext
from .model import SEVERITY_ORDER, Chain, ChainMetrics, Finding
from .rule_checks import RULES, register_rule
from .rule_checks.retry_rules import (
    check_multi_layer_retry,
    check_no_backoff_jitter,
    check_non_idempotent_retry,
    check_retry_amplification,
)
from .rule_checks.timeout_rules import (
    check_budget_overflow,
    check_connect_read_imbalance,
    check_hidden_default_timelimiter,
    check_ineffective_timelimiter,
    check_unbounded_wait,
    check_unit_suspicious,
)
from .rule_checks.topology_rules import (
    check_call_cycle,
    check_frontend_bypass_gateway,
)

__all__ = [
    "RULES",
    "register_rule",
    "evaluate_rules",
    "check_budget_overflow",
    "check_unbounded_wait",
    "check_retry_amplification",
    "check_multi_layer_retry",
    "check_non_idempotent_retry",
    "check_no_backoff_jitter",
    "check_ineffective_timelimiter",
    "check_hidden_default_timelimiter",
    "check_unit_suspicious",
    "check_connect_read_imbalance",
    "check_call_cycle",
    "check_frontend_bypass_gateway",
]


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
            if not finding.message.startswith("待核实的候选风险："):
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
        dedup_key: tuple[Any, ...] = (f.rule, tuple(f.edge_ids), f.method_class)
        # 同规则同边若 message 区分（如 NO_BACKOFF vs NO_JITTER 或不同属性 UNIT_SUSPICIOUS），把 severity/首证据纳入键
        if f.rule in ("NO_BACKOFF_JITTER", "UNIT_SUSPICIOUS", "INEFFECTIVE_TIMELIMITER", "ALIAS_CONFLICT"):
            dedup_key = (f.rule, tuple(f.edge_ids), f.severity, f.message)
        if dedup_key in dedup:
            existing = dedup[dedup_key]
            existing.chain_ids = sorted(set(existing.chain_ids) | set(f.chain_ids))
            existing.evidence = list(dict.fromkeys([*existing.evidence, *f.evidence]))
            f_rank = (f.gate_eligible, f.certainty == "DEFINITE", SEVERITY_ORDER[f.severity])
            e_rank = (existing.gate_eligible, existing.certainty == "DEFINITE", SEVERITY_ORDER[existing.severity])
            if f_rank > e_rank:
                was_possible = existing.certainty != "DEFINITE"
                existing.severity = f.severity
                existing.certainty = f.certainty
                existing.gate_eligible = f.gate_eligible
                existing.message = f.message
                if f.certainty == "DEFINITE" and was_possible:
                    existing.assumptions = list(f.assumptions)
                else:
                    existing.assumptions = list(dict.fromkeys([*existing.assumptions, *f.assumptions]))
            elif f_rank == e_rank:
                if f.certainty != "DEFINITE" or f.assumptions:
                    existing.assumptions = list(dict.fromkeys([*existing.assumptions, *f.assumptions]))
                if (
                    f.rule in ("BUDGET_OVERFLOW", "RETRY_AMPLIFICATION", "MULTI_LAYER_RETRY")
                    and f.message not in existing.message
                ):
                    existing.message = f"{existing.message}；另见：{f.message}"
            else:
                if existing.certainty != "DEFINITE":
                    existing.assumptions = list(dict.fromkeys([*existing.assumptions, *f.assumptions]))
            if existing.certainty != "DEFINITE":
                existing.gate_eligible = False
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
    known_rules = {name for name, _, _ in RULES} | {
        "INVALID_SUPPRESS", "ALIAS_CONFLICT", "CONFIG_WARN", "MULTI_DATASOURCE",
        "UNMAPPED_EXTRA_CONFIG",
    }
    for item in sup_list:
        if not isinstance(item, dict):
            continue
        rule = item.get("rule")
        if rule not in known_rules:
            findings.append(
                Finding(
                    rule="INVALID_SUPPRESS",
                    severity="INFO",
                    certainty="DEFINITE",
                    edge_ids=[],
                    message=f".dda.yml suppress 引用了未知规则 {rule!r}，抑制未生效（请核对规则名拼写）",
                    evidence=[],
                    suggestion="对照 references/rules.md 修正 suppress.rule。",
                )
            )
            continue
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
