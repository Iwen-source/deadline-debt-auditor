"""前端分析器的显式共享状态与公共辅助操作。"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..discover import FrontendApp
from ..graph import ScanContext
from ..model import Edge, Evidence, RetryPolicy, Unresolved
from .syntax import Env, Function, Instance, Module, child, source_identity


@dataclass
class AnalysisState:
    """跨模块加载、解释、重试分析与路由绑定共享的显式状态容器。"""

    ctx: ScanContext
    app: FrontendApp
    env_values: dict[str, tuple[Any, Any]]
    node_id: str
    parsers: dict[str, Any]
    modules: dict[Path, Module] = field(default_factory=dict)
    instances: list[Instance] = field(default_factory=list)
    functions: list[Function] = field(default_factory=list)
    called: set[tuple[str, int]] = field(default_factory=set)
    stack: list[tuple[str, int]] = field(default_factory=list)
    call_scopes: list[str] = field(default_factory=list)
    call_evidence: list[Evidence | None] = field(default_factory=list)
    policies: list[RetryPolicy] = field(default_factory=list)
    callback_retry_hooks: list[tuple[set[str], RetryPolicy, dict[str, bool]]] = field(
        default_factory=list
    )
    context_gaps: list[str] = field(default_factory=list)
    records: dict[tuple[Any, ...], Edge] = field(default_factory=dict)
    record_instances: dict[tuple[Any, ...], Instance] = field(default_factory=dict)
    record_snapshots: dict[tuple[Any, ...], tuple[Any, int]] = field(default_factory=dict)
    request_count: int = 0
    steps: int = 0
    default_instances: dict[Path, Instance] = field(default_factory=dict)
    global_axios_instance: Instance | None = None
    aliases: dict[str, Path] = field(default_factory=dict)
    proxy_rules: dict[str, Any] = field(default_factory=dict)

    def evidence(self, mod: Module, node: Any, key: str, note: str = "") -> Evidence:
        return self.ctx.ev(
            Evidence(
                mod.path.relative_to(self.ctx.root).as_posix(),
                node.start_point.row + 1,
                key,
                mod.text(node)[:180],
                note,
            )
        )

    def gap(self, mod: Module | None, node: Any, kind: str, message: str) -> None:
        ev = [self.evidence(mod, node, kind)] if mod and node else []
        self.ctx.unresolved.append(Unresolved(kind, message, ev, self.app.name))

    def default_instance(self, mod: Module) -> Instance:
        if self.global_axios_instance is None:
            instance = Instance(mod, "axios", {}, mod.tree.root_node)
            self.global_axios_instance = instance
            self.instances.append(instance)
        self.default_instances[mod.path] = self.global_axios_instance
        return self.global_axios_instance

    def make_function(
        self, node: Any, env: Env, mod: Module, name: str = ""
    ) -> Function:
        f = Function(
            node, mod, env, name or mod.text(child(node, "name")) or "<callback>"
        )
        self.functions.append(f)
        return f

    def source_identity(self, mod: Module, node: Any) -> str:
        return source_identity(self.ctx.root, mod, node)
