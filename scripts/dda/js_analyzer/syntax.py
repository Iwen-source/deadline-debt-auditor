"""前端语法解析、Tree-sitter 封装与核心符号数据结构。"""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Any

from ..interval import Interval


class Unknown:
    def __repr__(self) -> str:
        return "UNKNOWN"


UNKNOWN = Unknown()


class Env(dict[str, Any]):
    def __init__(self, parent: Env | None = None):
        super().__init__()
        self.parent = parent

    def get(self, key: str, default: Any = UNKNOWN) -> Any:
        return dict.get(
            self,
            key,
            self.parent.get(key, default) if self.parent is not None else default,
        )

    def assign(self, key: str, value: Any) -> None:
        if key in self or self.parent is None:
            self[key] = value
        else:
            self.parent.assign(key, value)

    def snapshot(self) -> Env:
        def clone(value: Any) -> Any:
            if isinstance(value, dict):
                return {k: clone(v) for k, v in value.items()}
            if isinstance(value, list):
                return [clone(v) for v in value]
            return value

        result = self.parent.snapshot() if self.parent is not None else Env()
        result.update({k: clone(v) for k, v in self.items()})
        return result


@dataclass
class Module:
    path: Path
    source: bytes
    tree: Any
    env: Env
    exports: dict[str, Any] = field(default_factory=dict)
    loading: bool = False
    loaded: bool = False

    def text(self, node: Any) -> str:
        return (
            self.source[node.start_byte : node.end_byte].decode("utf-8") if node else ""
        )


@dataclass
class Function:
    node: Any
    module: Module
    env: Env
    name: str


@dataclass
class Instance:
    module: Module
    name: str
    config: dict[Any, Any]
    node: Any
    retries: list[Any] = field(default_factory=list)
    reset: bool | None = True
    used: bool = False
    gaps: list[str] = field(default_factory=list)


def descendants(node: Any) -> Iterator[Any]:
    yield node
    for child_node in node.named_children:
        yield from descendants(child_node)


def child(node: Any, name: str) -> Any:
    return node.child_by_field_name(name) if node else None


def union(a: Any, b: Any) -> Any:
    if a == b:
        return a
    if all(
        isinstance(v, (int, float, Interval)) and not isinstance(v, bool)
        for v in (a, b)
    ):
        x = a if isinstance(a, Interval) else Interval.exact(a)
        y = b if isinstance(b, Interval) else Interval.exact(b)
        return Interval(min(x.lo, y.lo), max(x.hi, y.hi))
    return UNKNOWN


def arithmetic(a: Any, b: Any, operator: str) -> Any:
    if isinstance(a, Interval) or isinstance(b, Interval):
        if not all(isinstance(v, (Interval, int, float)) for v in (a, b)):
            return UNKNOWN
        x = a if isinstance(a, Interval) else Interval.exact(a)
        y = b if isinstance(b, Interval) else Interval.exact(b)
        return x + y if operator == "+" else x.mul(y) if operator == "*" else UNKNOWN
    try:
        return {
            "+": lambda: a + b,
            "-": lambda: a - b,
            "*": lambda: a * b,
            "/": lambda: a / b,
        }.get(operator, lambda: UNKNOWN)()
    except (TypeError, ZeroDivisionError):
        return UNKNOWN


def create_parsers() -> dict[str, Any]:
    from tree_sitter import Language, Parser
    import tree_sitter_javascript as js
    import tree_sitter_typescript as ts

    return {
        "js": Parser(Language(js.language())),
        "ts": Parser(Language(ts.language_typescript())),
        "tsx": Parser(Language(ts.language_tsx())),
    }


def parse_source(parsers: dict[str, Any], path: Path) -> tuple[bytes, Any]:
    raw = path.read_text(encoding="utf-8", errors="replace")
    suffix = path.suffix
    if suffix == ".vue":
        # 仅提取 script 内容；字符均置为空白以保留行与列。
        matches = list(
            re.finditer(r"<script\b([^>]*)>([\s\S]*?)</script\s*>", raw, re.I)
        )
        masked = list(raw)
        for i, c in enumerate(masked):
            if c != "\n":
                masked[i] = " "
        for m in matches:
            masked[m.start(2) : m.end(2)] = raw[m.start(2) : m.end(2)]
        raw = "".join(masked)
        if any(
            re.search(r"lang\s*=\s*[\"\']tsx[\"\']", m.group(1), re.I) for m in matches
        ):
            suffix = ".tsx"
        elif any(
            re.search(r"lang\s*=\s*[\"\']ts[\"\']", m.group(1), re.I) for m in matches
        ):
            suffix = ".ts"
        else:
            suffix = ".js"
    src = raw.encode("utf-8")
    parser = parsers["tsx" if suffix == ".tsx" else "ts" if suffix == ".ts" else "js"]
    tree = parser.parse(src)
    if (
        tree.root_node.has_error
        and suffix in (".js", ".jsx")
        and any(node.type.startswith("jsx_") for node in descendants(tree.root_node))
    ):
        # TSX 语法也覆盖 JSX，兼容 JS grammar 对 class 等 JSX 属性的解析缺口。
        jsx_tree = parsers["tsx"].parse(src)
        if not jsx_tree.root_node.has_error:
            tree = jsx_tree
    return src, tree


def function_params(f: Function) -> list[Any]:
    p = child(f.node, "parameters")
    if p:
        return list(p.named_children)
    single = child(f.node, "parameter")
    return [single] if single else []


def source_identity(root: Path, mod: Module, node: Any) -> str:
    """语法位置身份不包含字节偏移、行号或预算字面量。"""
    address: list[str] = []
    current = node
    while current.parent is not None:
        siblings = [n for n in current.parent.named_children if n.type != "comment"]
        address.append(
            str(
                next(
                    i
                    for i, sibling in enumerate(siblings)
                    if sibling.id == current.id
                )
            )
        )
        current = current.parent
    file = mod.path.relative_to(root).as_posix()
    return f"{file}:{node.type}:{'.'.join(reversed(address))}"
