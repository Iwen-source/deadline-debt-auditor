"""建链：入口选择、DFS 路径枚举、环路截断、按方法类拆分变体、兄弟调用标注（见第 7 节）。"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from .graph import Graph
from .model import (
    METHOD_CLASSES,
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


def chain_edge_method_class(chain: Chain, graph: Graph, index: int) -> str | None:
    """入口与网关转发沿用请求方法；服务发起的下游调用使用自己的方法。"""
    if index == 0:
        return chain.method_class
    edge = graph.edges[chain.edges[index]]
    previous = graph.edges[chain.edges[index - 1]]
    if graph.nodes[edge.caller].kind == "GW" and previous.kind in ("FE_GW", "FE_SVC"):
        return chain.method_class
    return None


def _path_matches(pattern: str, path: str) -> bool:
    """匹配常见 Gateway Path 模式（支持含嵌套量词的正则变量如 {id:[0-9]{1,5}}），不把单段通配符扩展成任意子路径。"""
    if pattern.endswith('/**') and path == pattern[:-3]:
        return True
    parts: list[str] = []
    i, n = 0, len(pattern)
    while i < n:
        if pattern.startswith("**", i):
            parts.append(".*")
            i += 2
        elif pattern[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            parts.append("[^/]")
            i += 1
        elif pattern[i] == "{":
            depth = 1
            j = i + 1
            while j < n and depth > 0:
                if pattern[j] == "{":
                    depth += 1
                elif pattern[j] == "}":
                    depth -= 1
                j += 1
            if depth == 0:
                parts.append("[^/]+")
                i = j
            else:
                parts.append(re.escape(pattern[i]))
                i += 1
        else:
            parts.append(re.escape(pattern[i]))
            i += 1
    return re.fullmatch("".join(parts), path) is not None


def _route_compatible(request: Edge, route: Edge) -> bool:
    if request.route_ids is not None and route.client_name not in request.route_ids:
        return False
    if not request.endpoints:
        return False
    for source in request.endpoints:
        if not source.path:
            continue
        path = urlsplit(source.path).path
        for target in route.endpoints or []:
            if source.method and target.method and source.method.upper() != target.method.upper():
                continue
            if _path_matches(target.path, path):
                return True
    return False


def build_chains(
    graph: Graph,
    entry_filters: list[str] | None = None,
    max_depth: int = 10,
    max_chains: int = 500,
) -> tuple[list[Chain], int]:
    """返回 (chains, 被 max_chains 截断的数量)。"""
    entries = select_entries(graph, entry_filters)
    route_filter = set(entry_filters or [])

    raw_paths: list[tuple[list[str], list[str], bool, bool, list[tuple[int, str]]]] = []
    raw_limit = max(1, max_chains * len(METHOD_CLASSES))
    omitted_branches = 0

    def dfs(curr: str, nodes: list[str], edges: list[str], depth: int, path_gaps: list[tuple[int, str]]) -> None:
        nonlocal omitted_branches
        if len(raw_paths) >= raw_limit:
            omitted_branches += 1
            return
        outs = [e for e in graph.out_edges(curr) if graph.nodes[e.callee].kind != "RES"]
        gaps = list(path_gaps)
        if graph.nodes[curr].kind == "GW" and edges:
            incoming = graph.edges[edges[-1]]
            if incoming.kind in ("FE_GW", "FE_SVC"):
                outs = [e for e in outs if _route_compatible(incoming, e)]
                if not outs:
                    gaps.append((len(edges), f"请求 {incoming.request_scope or incoming.client_name} 未能匹配网关路由；未推断后续服务"))
                elif len(outs) > 1:
                    gaps.append((len(edges), "请求匹配多个网关路由；尚未证明运行时路由选择顺序，分别保留候选"))
        if route_filter and curr.startswith("gw:"):
            filtered = [e for e in outs if e.client_name in route_filter or e.callee in route_filter or graph.nodes[e.callee].name in route_filter]
            if filtered:
                outs = filtered
        if not outs or depth >= max_depth:
            raw_paths.append((list(nodes), list(edges), False, bool(outs), gaps))
            return
        for index, e in enumerate(outs):
            if len(raw_paths) >= raw_limit:
                omitted_branches += len(outs) - index
                break
            if e.callee in nodes:
                # 环路：把回到环点的这条边加入并截断
                raw_paths.append((nodes + [e.callee], edges + [e.id], True, False, gaps))
            else:
                dfs(e.callee, nodes + [e.callee], edges + [e.id], depth + 1, gaps)

    for en in entries:
        dfs(en, [en], [], 0, [])

    # 深度优先保留更深路径
    raw_paths.sort(key=lambda p: (-len(p[1]), p[0], p[1]))

    chains: list[Chain] = []
    seen_ids: set[str] = set()
    truncated_count = omitted_branches

    for nodes, edges, is_cyc, depth_cut, gaps in raw_paths:
        has_sib = any(
            graph.nodes[nid].kind == "SVC"
            and len({(e.callee, e.client_name) for e in graph.out_edges(nid) if e.kind == "FEIGN"}) >= 2
            for nid in nodes[:-1] if nid in graph.nodes
        )
        for mc in METHOD_CLASSES:
            # 方法类约束入口；下游服务可用不同 HTTP 方法发起独立请求。
            sub_nodes = [nodes[0]]
            sub_edges: list[str] = []
            sub_cyc = is_cyc
            note = ""
            for i, eid in enumerate(edges):
                e = graph.edges[eid]
                forwarded = i > 0 and graph.nodes[e.caller].kind == "GW" and graph.edges[edges[i - 1]].kind in ("FE_GW", "FE_SVC")
                if (i == 0 or forwarded) and not _edge_supports_mc(e, mc):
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
                    analysis_gaps=[msg for at_len, msg in gaps if at_len <= len(sub_edges)],
                )
            )

    chains.sort(key=lambda c: c.id)
    return chains, truncated_count
