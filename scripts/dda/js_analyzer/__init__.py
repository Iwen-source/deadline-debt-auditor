"""前端分析器包：组合语法解析、import 解析、重试识别、封装跟踪与路由绑定。"""
from __future__ import annotations

from ..model import Evidence, Unresolved
from .binding import BindingMixin
from .imports import ImportMixin
from .retry import RetryMixin
from .syntax import (
    UNKNOWN,
    Env,
    Function,
    Instance,
    Module,
    SyntaxMixin,
    Unknown,
    arithmetic,
    child,
    create_parsers,
    descendants,
    union,
)
from .tracker import TrackerMixin


class FrontendAnalyzer(
    SyntaxMixin,
    ImportMixin,
    RetryMixin,
    TrackerMixin,
    BindingMixin,
):
    def __init__(self, ctx, app, env_values, node_id: str | None = None):
        self.parsers = create_parsers()
        self.ctx, self.app, self.env_values = ctx, app, env_values
        self.node_id = node_id or f"fe:{app.name}"
        self.modules = {}
        self.instances = []
        self.functions = []
        self.called = set()
        self.stack = []
        self.call_scopes = []
        self.call_evidence = []
        self.policies = []
        self.callback_retry_hooks = []
        self.context_gaps = []
        self.records = {}
        self.record_instances = {}
        self.request_count = 0
        self.steps = 0
        self.default_instances = {}
        self.global_axios_instance = None
        self.aliases = self._aliases()
        self.proxy_rules = self._proxy_rules()

    def evidence(self, mod, node, key, note=""):
        return self.ctx.ev(
            Evidence(
                mod.path.relative_to(self.ctx.root).as_posix(),
                node.start_point.row + 1,
                key,
                mod.text(node)[:180],
                note,
            )
        )

    def gap(self, mod, node, kind, message):
        ev = [self.evidence(mod, node, kind)] if mod and node else []
        self.ctx.unresolved.append(Unresolved(kind, message, ev, self.app.name))


__all__ = [
    "FrontendAnalyzer",
    "UNKNOWN",
    "Unknown",
    "Env",
    "Function",
    "Instance",
    "Module",
    "descendants",
    "child",
    "union",
    "arithmetic",
]
