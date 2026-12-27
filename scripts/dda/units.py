"""单位解析：Spring Duration / 毫秒整数 / 秒整数 / 次数。返回毫秒(float)或次数(int)。"""
from __future__ import annotations

import math
import re

_SUFFIX = {"ns": 1e-6, "us": 1e-3, "ms": 1.0, "s": 1000.0, "m": 60000.0, "h": 3600000.0, "d": 86400000.0}
_SIMPLE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*(ns|us|ms|s|m|h|d)?\s*$", re.I)
_ISO = re.compile(r"^\s*P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?\s*$", re.I)


class UnitError(ValueError):
    pass


def parse_duration(raw: str) -> tuple[float, bool]:
    """Spring Duration；裸数字按 ms。返回 (毫秒, 是否带单位)。"""
    s = str(raw).strip().strip('"').strip("'")
    m = _SIMPLE.match(s)
    if m:
        num, suf = float(m.group(1)), m.group(2)
        value = num * _SUFFIX[(suf or "ms").lower()]
        if not math.isfinite(value):
            raise UnitError(f"时长数值溢出: {raw!r}")
        return value, bool(suf)
    m = _ISO.match(s)
    if m and any(m.groups()):
        d, h, mi, sec = (float(x) if x else 0.0 for x in m.groups())
        value = ((d * 24 + h) * 60 + mi) * 60000 + sec * 1000
        if not math.isfinite(value):
            raise UnitError(f"时长数值溢出: {raw!r}")
        return value, True
    raise UnitError(f"无法解析时长: {raw!r}")


def parse_int(raw: str) -> int:
    s = str(raw).strip().strip('"').strip("'")
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    raise UnitError(f"不是整数: {raw!r}")


def parse_value(raw: str, kind: str) -> tuple[float, str]:
    """按属性类型解析。返回 (值, 备注)。kind: duration / int_ms / int_seconds / int_count。"""
    if kind == "duration":
        v, has_unit = parse_duration(raw)
        return v, "" if has_unit else "裸数字按毫秒"
    if kind == "int_ms":
        try:
            return float(parse_int(raw)), ""
        except UnitError:
            v, _ = parse_duration(raw)  # 容错：有人写 5000ms
            return v, "整数毫秒属性写了单位，按时长解析"
    if kind == "int_seconds":
        return float(parse_int(raw)) * 1000.0, "秒 → 毫秒"
    if kind == "int_count":
        return float(parse_int(raw)), ""
    raise UnitError(f"未知类型 {kind}")


def parse_bool(raw: str) -> bool | None:
    s = str(raw).strip().strip('"').strip("'").lower()
    if s in ("true", "yes", "on", "1"):
        return True
    if s in ("false", "no", "off", "0"):
        return False
    return None
