"""框架默认值表查询。status: corroborated（多源佐证）/ unverified（未核实，报告中标注）。"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from .interval import Interval
from .model import Evidence, SourceKind, TimeValue

_PATH = Path(__file__).parent / "data" / "defaults.json"


@lru_cache(maxsize=1)
def table() -> dict[str, dict]:
    return {d["id"]: d for d in json.loads(_PATH.read_text(encoding="utf-8"))}


def raw(did: str):
    return table()[did]["value"]


def evidence(did: str) -> Evidence:
    d = table()[did]
    note = "默认值未核实" if d["status"] != "corroborated" else "框架默认值"
    if d.get("note"):
        note += f"；{d['note']}"
    return Evidence("defaults.json", 0, did, f"{did}={d['value']} ({d['source']})", note)


def time_value(did: str) -> TimeValue:
    """返回默认时长；value 为 null 表示无上限。"""
    d = table()[did]
    ev = evidence(did)
    v = d["value"]
    if d["status"] != "corroborated":
        return TimeValue(Interval.unknown((ev.id,)), SourceKind.UNKNOWN, [ev],
                         f"候选默认值 {v!r} 未核实，不能据此证明有限上限")
    if v is None or (did == "axios.timeout" and v == 0):
        return TimeValue(Interval.unbounded((ev.id,)), SourceKind.UNBOUNDED, [ev], "框架默认无上限")
    return TimeValue(Interval.exact(v, (ev.id,)), SourceKind.FRAMEWORK_DEFAULT, [ev], ev.note)


def all_evidence() -> list[Evidence]:
    return [evidence(k) for k in table()]
