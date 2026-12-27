"""前端分析器包：组合显式状态、模块加载、重试分析、表达式求值与路由绑定。"""
from __future__ import annotations

from typing import Any

from ..discover import FrontendApp
from ..graph import ScanContext
from .binding import RequestBinder
from .expressions import ExpressionEvaluator
from .imports import ModuleLoader
from .retry import RetryAnalyzer
from .state import AnalysisState
from .syntax import (
    UNKNOWN,
    Env,
    Function,
    Instance,
    Module,
    Unknown,
    arithmetic,
    child,
    create_parsers,
    descendants,
    union,
)
from .tracker import ExecutionTracker


class FrontendAnalyzer:
    """基于组合架构的前端请求与重试分析器。"""

    def __init__(
        self,
        ctx: ScanContext,
        app: FrontendApp,
        env_values: dict[str, tuple[Any, Any]],
        node_id: str | None = None,
    ):
        self.state = AnalysisState(
            ctx=ctx,
            app=app,
            env_values=env_values,
            node_id=node_id or f"fe:{app.name}",
            parsers=create_parsers(),
        )
        self.binder = RequestBinder(self.state)
        self.tracker = ExecutionTracker(self.state, self.binder)
        self.retry = RetryAnalyzer(
            self.state,
            eval_value=self.tracker.value,
            eval_statement=self.tracker.statement,
        )
        self.loader = ModuleLoader(
            self.state,
            eval_value=self.tracker.value,
            eval_statement=self.tracker.statement,
        )
        self.tracker.attach(self.loader.resolve_module, self.retry)
        self.state.aliases = self.loader.load_aliases()
        self.state.proxy_rules = self.loader.load_proxy_rules()

    def run(self) -> dict[str, int]:
        st = self.state
        for path in st.app.src_files:
            try:
                self.loader.module(path)
            except OSError:
                st.gap(None, None, "PARSE_ERROR", f"源码文件 {path.name} 无法读取")
        # 公共函数与框架回调可能由运行时调用，保留其请求；已被具体调用实例化的函数不再套缺省参数重复计算。
        index = 0
        while index < len(st.functions) and index < 3000:
            f = st.functions[index]
            index += 1
            if (str(f.module.path), f.node.start_byte) not in st.called:
                self.tracker.invoke(f, [])
        if index >= 3000:
            st.gap(None, None, "DYNAMIC_CODE", "前端函数分析数量达到上限")
        for inst in st.instances:
            if not inst.used:
                # 只声明客户端时仍提供配置盘点；关联不明会保持 partial。
                self.binder.record_request(
                    inst, UNKNOWN, None, {}, inst.node, inst.module
                )
        for key, edge in st.records.items():
            inst = st.record_instances[key]
            edge.analysis_gaps = list(dict.fromkeys([*edge.analysis_gaps, *inst.gaps]))
            snapshot = st.record_snapshots.get(key)
            if snapshot is not None and snapshot != (inst.config.get("timeout"), len(inst.retries)):
                # 请求记录后实例 timeout/重试被修改：快照值未必等于运行时生效值。
                edge.analysis_gaps = list(dict.fromkeys([
                    *edge.analysis_gaps,
                    "实例 timeout/重试在请求记录后被修改，执行顺序与生效值需核对",
                ]))
            st.ctx.graph.add_edge(edge)
        return self.binder.build_stats()


__all__ = [
    "AnalysisState",
    "ExecutionTracker",
    "ExpressionEvaluator",
    "FrontendAnalyzer",
    "ModuleLoader",
    "RequestBinder",
    "RetryAnalyzer",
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
