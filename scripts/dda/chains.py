"""建链：入口选择、DFS 路径枚举、环路截断、按方法类拆分变体、兄弟调用标注（见第 7 节）。"""
from __future__ import annotations

from .graph import Graph
from .model import (
    IDEMPOTENT,
    METHOD_CLASSES,
    NON_IDEMPOTENT,
    Chain,
    Edge,
    method_class,
    stable_id,
)


def select_entries(graph: Graph, entry_filters: list[str] | None = None) -> list[str]:
    if entry_filters:
        matched: list[str] = []
        for ef in entry_filters:
            for nid, n in graph.nodes.items():
                if ef in (nid, n.name) and n.kind != "RES":
                    matched.append(nid)
            # 也支持按网关路由 client_name 过滤
            for e in graph.edges.values():
                if e.client_name == ef and e.caller not in matched:
                    matched.append(e.caller)
        return sorted(set(matched))

    fes = sorted(n.id for n in graph.nodes.values() if n.kind == "FE")
    if fes:
        return fes
    gws = sorted(n.id for n in graph.nodes.values() if n.kind == "GW")
    if gws:
        return gws
    svcs = sorted(n.id for n in graph.nodes.values() if n.kind == "SVC")
    roots = [s for s in svcs if graph.in_degree(s) == 0]
    return roots if roots else svcs


def _edge_supports_mc(edge: Edge, mc: str) -> bool:
    """若一条边的所有 Endpoint HTTP 方法都已知，且全不属于 mc，则该变体不走此边。"""
    if not edge.endpoints:
        return True
    known = [method_class(ep.method) for ep in edge.endpoints]
    if any(k is None for k in known):
        return True
    return mc in known


def build_chains(
    graph: Graph,
    entry_filters: list[str] | None = None,
    max_depth: int = 10,
    max_chains: int = 500,
) -> tuple[list[Chain], int]:
    """返回 (chains, 被 max_chains 截断的数量)。"""
    entries = select_entries(graph, entry_filters)
    route_filter = set(entry_filters or [])

    raw_paths: list[tuple[list[str], list[str], bool, bool]] = []  # 节点、边、环截断、深度截断

    def dfs(curr: str, nodes: list[str], edges: list[str], depth: int) -> None:
        outs = [e for e in graph.out_edges(curr) if graph.nodes[e.callee].kind != "RES"]
        if route_filter and curr.startswith("gw:"):
            filtered = [e for e in outs if e.client_name in route_filter or e.callee in route_filter or graph.nodes[e.callee].name in route_filter]
            if filtered:
                outs = filtered
        if not outs or depth >= max_depth:
            raw_paths.append((list(nodes), list(edges), False, bool(outs)))
            return
        for e in outs:
            if e.callee in nodes:
                # 环路：把回到环点的这条边加入并截断
                raw_paths.append((nodes + [e.callee], edges + [e.id], True, False))
            else:
                dfs(e.callee, nodes + [e.callee], edges + [e.id], depth + 1)

    for en in entries:
        dfs(en, [en], [], 0)

    # 深度优先保留更深路径
    raw_paths.sort(key=lambda p: (-len(p[1]), p[0], p[1]))

    chains: list[Chain] = []
    seen_ids: set[str] = set()
    truncated_count = 0

    for nodes, edges, is_cyc, depth_cut in raw_paths:
        has_sib = any(
            graph.nodes[nid].kind == "SVC"
            and len({(e.callee, e.client_name) for e in graph.out_edges(nid) if e.kind == "FEIGN"}) >= 2
            for nid in nodes[:-1] if nid in graph.nodes
        )
        for mc in METHOD_CLASSES:
            # 沿路径截断到该 mc 支持的最远位置
            sub_nodes = [nodes[0]]
            sub_edges: list[str] = []
            sub_cyc = is_cyc
            note = ""
            for i, eid in enumerate(edges):
                e = graph.edges[eid]
                if not _edge_supports_mc(e, mc):
                    sub_cyc = False
                    note = f"边 {e.client_name} 无 {mc} 方法，路径在此终止"
                    break
                sub_edges.append(eid)
                sub_nodes.append(nodes[i + 1])
            if edges and not sub_edges:
                continue
            cid = stable_id(sub_nodes[0], "->".join(sub_edges), mc, n=8)
            if cid in seen_ids:
                continue
            seen_ids.add(cid)
            if len(chains) >= max_chains:
                truncated_count += 1
                continue
            chains.append(
                Chain(
                    id=cid,
                    entry=sub_nodes[0],
                    nodes=sub_nodes,
                    edges=sub_edges,
                    method_class=mc,
                    has_siblings=has_sib,
                    truncated_cycle=sub_cyc,
                    note=note,
                    truncated_depth=depth_cut and len(sub_edges) == len(edges),
                )
            )

    chains.sort(key=lambda c: c.id)
    return chains, truncated_count
