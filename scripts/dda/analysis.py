"""按调用边和候选链传播分析缺口，避免全仓扫描状态替代局部证据。"""
from __future__ import annotations

from typing import TYPE_CHECKING

from .model import Chain, Edge, SourceKind

if TYPE_CHECKING:
    from .graph import ScanContext


ALL_DIMENSIONS = frozenset({"retry", "backoff", "timeout", "work"})


def edge_analysis_gaps(edge: Edge, *, dimensions: frozenset[str] = ALL_DIMENSIONS) -> list[str]:
    gaps = list(edge.analysis_gaps)
    if edge.binding_status != "RESOLVED":
        gaps.append(f"{edge.id}: 调用目标关联为 {edge.binding_status}")
    if "retry" in dimensions and edge.retry_status != "KNOWN":
        gaps.append(f"{edge.id}: 重试控制流尚未确定")
    for policy in edge.retries:
        if "retry" in dimensions and (policy.source == SourceKind.UNKNOWN or policy.attempts.has_inf):
            gaps.append(f"{edge.id}: {policy.mechanism} 重试次数或作用域未知")
        if "backoff" in dimensions and any(delay.has_inf for delay in policy.backoff_ms):
            gaps.append(f"{edge.id}: {policy.mechanism} 退避上界未知")
        if "timeout" in dimensions and policy.shared_deadline and policy.shared_deadline.source == SourceKind.UNKNOWN:
            gaps.append(f"{edge.id}: {policy.mechanism} 共享预算尚未确定")
    timeout = edge.timeout
    values = [timeout.connect, timeout.read, timeout.total_deadline]
    if timeout.effective:
        values.append(timeout.total_per_attempt)
    values.extend(value for _, value in edge.extra_caps)
    if "timeout" in dimensions and any(value and value.source == SourceKind.UNKNOWN for value in values):
        gaps.append(f"{edge.id}: 有效超时配置尚未确定")
    return list(dict.fromkeys(gaps))


def chain_analysis_gaps(ctx: ScanContext, chain: Chain, *, dimensions: frozenset[str] = ALL_DIMENSIONS) -> list[str]:
    gaps = [*chain.analysis_gaps,
            *(gap for edge_id in chain.edges
              for gap in edge_analysis_gaps(ctx.graph.edges[edge_id], dimensions=dimensions))]
    # 环路/深度截断只影响预算完整性；拓扑事实本身（如 CALL_CYCLE，dimensions 为空）
    # 的确定性不因截断标记而降级，否则环路永远失去 gate 资格。
    if dimensions and (chain.truncated_cycle or chain.truncated_depth):
        gaps.append("候选调用链被环路或深度限制截断")
    affected = set(chain.edges) | set(chain.nodes)
    for node_id in chain.nodes:
        node = ctx.graph.nodes[node_id]
        if "work" in dimensions:
            affected.update(node.resources)
        for resource_id in node.resources:
            resource = ctx.graph.nodes[resource_id]
            if "work" in dimensions and resource.work and resource.work.source == SourceKind.UNKNOWN:
                gaps.append(f"{resource_id}: 资源等待预算未知")
        if "work" in dimensions and node.work and node.work.source == SourceKind.UNKNOWN:
            gaps.append(f"{node_id}: 下游工作预算未知")
    evidence_files = {
        evidence.file for edge_id in chain.edges
        for evidence in [*ctx.graph.edges[edge_id].evidence, *ctx.graph.edges[edge_id].binding_evidence]
    }
    modules = [ctx.graph.nodes[n].module_path.rstrip('/') for n in chain.nodes
               if ctx.graph.nodes[n].module_path]
    for diagnostic in ctx.unresolved:
        # impact 是权威作用域；只有缺少 impact 时才以证据文件定位解析失败。
        scoped = diagnostic.impact in affected
        if not diagnostic.impact and diagnostic.kind in ("PARSE_ERROR", "BLINDSPOT", "REMOTE_CONFIG", "MAVEN_MODEL_GAP", "JAVA_PARSE_GAP"):
            scoped = any(e.file in evidence_files or any(e.file.startswith(m + '/') for m in modules)
                         for e in diagnostic.evidence)
        if scoped:
            gaps.append(f"{diagnostic.kind}: {diagnostic.message}")
    return list(dict.fromkeys(gaps))


def chain_is_gate_eligible(ctx: ScanContext, chain: Chain) -> bool:
    return not chain_analysis_gaps(ctx, chain)
