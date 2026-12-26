"""使用 Tree-sitter 的前端符号索引与有限解释（兼容门面，实现已拆分至 dda.js_analyzer）。"""
from __future__ import annotations

from .js_analyzer import (
    UNKNOWN,
    Env,
    FrontendAnalyzer,
    Function,
    Instance,
    Module,
    Unknown,
    arithmetic,
    child,
    descendants,
    union,
)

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
