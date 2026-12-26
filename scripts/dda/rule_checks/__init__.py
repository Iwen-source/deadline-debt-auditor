"""按类别分组的规则集合，共用单一注册表 RULES。"""
from __future__ import annotations

from .registry import RULES, register_rule
from . import retry_rules, timeout_rules, topology_rules  # noqa: F401 (触发规则注册)

__all__ = [
    "RULES",
    "register_rule",
    "timeout_rules",
    "retry_rules",
    "topology_rules",
]
