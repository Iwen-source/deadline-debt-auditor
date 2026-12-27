"""区间算术：所有时长/次数都用 [lo, hi] 表示，hi 可为 INF。UNKNOWN 不当 0。"""
from __future__ import annotations

import math
from dataclasses import dataclass

INF = math.inf


def _mul(a: float, b: float) -> float:
    if a == 0 or b == 0:
        return 0.0
    return a * b


def _sub0(a: float, b: float) -> float:
    """max(0, a - b)，约定 b 为 INF 时结果为 0（调用方永远等待 → 无僵尸）。"""
    if b == INF:
        return 0.0
    if a == INF:
        return INF
    return max(0.0, a - b)


@dataclass(frozen=True)
class Interval:
    lo: float
    hi: float
    prov: tuple = ()

    def __post_init__(self) -> None:
        # 时长/次数区间不变量：非 NaN、lo ≤ hi、lo 非负（hi 可为 INF 表示无上限）。
        if math.isnan(self.lo) or math.isnan(self.hi):
            raise ValueError(f"区间含 NaN: [{self.lo}, {self.hi}]")
        if self.lo < 0 or self.lo > self.hi:
            raise ValueError(f"非法区间: [{self.lo}, {self.hi}]")

    # ---- 构造 ----
    @staticmethod
    def exact(v: float, prov: tuple = ()) -> "Interval":
        return Interval(float(v), float(v), tuple(prov))

    @staticmethod
    def unknown(prov: tuple = ()) -> "Interval":
        return Interval(0.0, INF, tuple(prov))

    @staticmethod
    def unbounded(prov: tuple = ()) -> "Interval":
        return Interval(INF, INF, tuple(prov))

    ZERO: "Interval" = None  # type: ignore  # 在模块底部赋值
    ONE: "Interval" = None  # type: ignore

    # ---- 运算 ----
    def __add__(self, o: "Interval") -> "Interval":
        return Interval(self.lo + o.lo, self.hi + o.hi, _merge(self.prov, o.prov))

    def mul(self, o: "Interval") -> "Interval":
        return Interval(_mul(self.lo, o.lo), _mul(self.hi, o.hi), _merge(self.prov, o.prov))

    def min(self, o: "Interval") -> "Interval":
        return Interval(min(self.lo, o.lo), min(self.hi, o.hi), _merge(self.prov, o.prov))

    def max(self, o: "Interval") -> "Interval":
        return Interval(max(self.lo, o.lo), max(self.hi, o.hi), _merge(self.prov, o.prov))

    def zombie_over(self, cap: "Interval") -> "Interval":
        """max(0, self - cap) 的区间形式。"""
        return Interval(_sub0(self.lo, cap.hi), _sub0(self.hi, cap.lo), _merge(self.prov, cap.prov))

    def ceil_div(self, o: "Interval") -> "Interval":
        def d(a, b):
            if a == 0:
                return 0.0
            if b == 0 or b == INF:
                return 1.0 if b == INF else INF
            if a == INF:
                return INF
            return float(math.ceil(a / b))
        return Interval(d(self.lo, o.hi), d(self.hi, o.lo), _merge(self.prov, o.prov))

    # ---- 查询 ----
    @property
    def is_exact(self) -> bool:
        return self.lo == self.hi

    @property
    def has_inf(self) -> bool:
        return self.hi == INF

    def fmt(self, unit: str = "ms") -> str:
        u = f" {unit}" if unit else ""
        if self.lo == INF:
            return "无上限"
        if self.is_exact:
            return f"{_n(self.lo)}{u}"
        if self.hi == INF:
            return f"≥ {_n(self.lo)}{u}（无上限）"
        return f"{_n(self.lo)}–{_n(self.hi)}{u}"

    def to_json(self) -> dict:
        return {"lo": _j(self.lo), "hi": _j(self.hi)}


def compare_exceeds(inner: Interval, cap: Interval) -> str | None:
    """inner 是否超过 cap：DEFINITE / POSSIBLE / None。"""
    if cap.lo == INF:
        return None
    if inner.lo > cap.hi:
        return "DEFINITE"
    if inner.hi > cap.lo:
        return "POSSIBLE"
    return None


def _merge(a: tuple, b: tuple) -> tuple:
    if not b:
        return a
    if not a:
        return b
    seen = dict.fromkeys(a)
    seen.update(dict.fromkeys(b))
    return tuple(seen)


def _n(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else f"{v:.1f}"


def _j(v: float):
    if v == INF:
        return "inf"
    return int(v) if float(v).is_integer() else round(v, 3)


Interval.ZERO = Interval(0.0, 0.0)
Interval.ONE = Interval(1.0, 1.0)
