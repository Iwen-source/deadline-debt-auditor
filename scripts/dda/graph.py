"""调用图：节点、边，以及扫描上下文。"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from .discover import FrontendApp, Module, VersionInfo
from .javasrc import JavaFile
from .model import Edge, Evidence, Node, Unresolved
from .props import PropertySet

if TYPE_CHECKING:
    from .java_index import JavaIndex


@dataclass
class Service:
    name: str
    module: Module
    props: PropertySet
    is_gateway: bool
    port: int | None
    profiles: list[str]
    config_files: list[str]
    version: VersionInfo | None = None
    _java: list[JavaFile] | None = None
    identity: str = ''
    java_read_errors: list[tuple[str, str]] = field(default_factory=list)

    @property
    def node_id(self) -> str:
        return self.identity or f"{'gw' if self.is_gateway else 'svc'}:{self.name}"

    def java(self, root: Path) -> list[JavaFile]:
        if self._java is None:
            self._java = []
            for p in self.module.java_files:
                rel = p.relative_to(root).as_posix()
                try:
                    self._java.append(JavaFile(p.read_text(encoding="utf-8", errors="replace"), rel))
                except OSError as err:
                    self.java_read_errors.append((rel, str(err)))
        return self._java


@dataclass
class Graph:
    nodes: dict[str, Node] = field(default_factory=dict)
    edges: dict[str, Edge] = field(default_factory=dict)

    def add_node(self, n: Node) -> Node:
        return self.nodes.setdefault(n.id, n)

    def add_edge(self, e: Edge) -> Edge:
        base, i = e.id, 2
        while e.id in self.edges:
            e.id = f"{base}#{i}"
            i += 1
        self.edges[e.id] = e
        return e

    def out_edges(self, node_id: str) -> list[Edge]:
        return sorted((e for e in self.edges.values() if e.caller == node_id), key=lambda e: e.id)

    def in_degree(self, node_id: str) -> int:
        return sum(1 for e in self.edges.values() if e.callee == node_id)


@dataclass
class ScanContext:
    root: Path
    cfg: dict
    versions: VersionInfo
    services: dict[str, Service] = field(default_factory=dict)
    fronts: list[FrontendApp] = field(default_factory=list)
    graph: Graph = field(default_factory=Graph)
    unresolved: list[Unresolved] = field(default_factory=list)
    evidence: dict[str, Evidence] = field(default_factory=dict)
    unit_checks: list[tuple[str, float, Evidence] | tuple[str, float, Evidence, str | None]] = field(default_factory=list)   # (kind, 解析值, 证据[, owner_id])
    ineffective_tl: list[tuple[str, Evidence, str]] = field(default_factory=list)  # (edge_id, 证据, 原因)
    resource_parts: dict[str, dict] = field(default_factory=dict)
    frontend_overrides: list[Evidence] = field(default_factory=list)
    infos: list[tuple[str, str, list[Evidence]]] = field(default_factory=list)      # (rule, message, evidence)
    degraded: bool = False
    frontend_stats: dict[str, int] = field(default_factory=dict)
    modules: list[Module] = field(default_factory=list)
    module_versions: dict[str, VersionInfo] = field(default_factory=dict)
    java_index: JavaIndex | None = None
    skipped_links: list[str] = field(default_factory=list)

    def ev(self, e: Evidence) -> Evidence:
        if e.id not in self.evidence:
            self.evidence[e.id] = e
            if e.file == "defaults.json" and "未核实" in e.note:
                self.unresolved.append(Unresolved("UNVERIFIED_DEFAULT", f"{e.key}: {e.note}", [e],
                                                  "默认值仅供核对，不构成当前依赖版本的已知上界"))
        return e

    def service_by_port(self, port: int | None) -> Service | None:
        if port is None:
            return None
        matches = [s for s in self.services.values() if s.port == port]
        return matches[0] if len(matches) == 1 else None

    def gateways(self) -> list[Service]:
        return [s for s in self.services.values() if s.is_gateway]
