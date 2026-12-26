"""规则公共注册表与证据/严重级别辅助函数。"""
from __future__ import annotations

from typing import Callable

from .. import defaults
from ..graph import ScanContext
from ..model import Edge, Evidence, SourceKind

RULES: list[tuple[str, str, Callable]] = []


def register_rule(rule_id: str, default_severity: str):
    def deco(fn: Callable):
        RULES.append((rule_id, default_severity, fn))
        return fn
    return deco


def _downgrade(sev: str) -> str:
    return {"HIGH": "MED", "MED": "LOW", "LOW": "INFO", "INFO": "INFO"}[sev]


def _prov_evidence(ctx: ScanContext, prov: tuple) -> list[Evidence]:
    return [ctx.evidence[eid] for eid in prov if eid in ctx.evidence]


def _edge_timeout_evidence(edge: Edge) -> list[Evidence]:
    evs: list[Evidence] = []
    for tv in (edge.timeout.connect, edge.timeout.read, edge.timeout.total_per_attempt, edge.timeout.total_deadline):
        if tv:
            evs.extend(tv.evidence)
    for _, tv in edge.extra_caps:
        evs.extend(tv.evidence)
    return list(dict.fromkeys(evs or edge.evidence))


def _unverified_default_candidate(tv) -> tuple[str, object] | None:
    if tv is None or tv.source != SourceKind.UNKNOWN:
        return None
    tbl = defaults.table()
    for ev in tv.evidence:
        if ev.file == "defaults.json" and ev.key in tbl:
            return ev.key, tbl[ev.key].get("value")
    return None
