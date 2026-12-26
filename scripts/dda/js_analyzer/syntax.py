"""前端语法解析、Tree-sitter 封装与核心符号数据结构。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from ..interval import Interval


class Unknown:
    def __repr__(self):
        return "UNKNOWN"


UNKNOWN = Unknown()


class Env(dict):
    def __init__(self, parent=None):
        super().__init__()
        self.parent = parent

    def get(self, key, default=UNKNOWN):
        return dict.get(
            self,
            key,
            self.parent.get(key, default) if self.parent is not None else default,
        )

    def assign(self, key, value):
        if key in self or self.parent is None:
            self[key] = value
        else:
            self.parent.assign(key, value)

    def snapshot(self):
        def clone(value):
            if isinstance(value, dict):
                return {k: clone(v) for k, v in value.items()}
            if isinstance(value, list):
                return [clone(v) for v in value]
            return value

        result = self.parent.snapshot() if self.parent is not None else Env()
        result.update({k: clone(v) for k, v in self.items()})
        return result


@dataclass
class Function:
    node: object
    module: object
    env: Env
    name: str


@dataclass
class Instance:
    module: object
    name: str
    config: dict
    node: object
    retries: list = field(default_factory=list)
    reset: bool | None = True
    used: bool = False
    gaps: list[str] = field(default_factory=list)


@dataclass
class Module:
    path: Path
    source: bytes
    tree: object
    env: Env
    exports: dict = field(default_factory=dict)
    loading: bool = False
    loaded: bool = False

    def text(self, node):
        return (
            self.source[node.start_byte : node.end_byte].decode("utf-8") if node else ""
        )


def descendants(node):
    yield node
    for child_node in node.named_children:
        yield from descendants(child_node)


def child(node, name):
    return node.child_by_field_name(name) if node else None


def union(a, b):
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


def arithmetic(a, b, operator):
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


def create_parsers() -> dict:
    from tree_sitter import Language, Parser
    import tree_sitter_javascript as js
    import tree_sitter_typescript as ts

    return {
        "js": Parser(Language(js.language())),
        "ts": Parser(Language(ts.language_typescript())),
        "tsx": Parser(Language(ts.language_tsx())),
    }


class SyntaxMixin:
    def _parse_source(self, path: Path) -> tuple[bytes, object]:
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
            if any(re.search(r"lang\s*=\s*[\"\']tsx[\"\']", m.group(1), re.I) for m in matches):
                suffix = ".tsx"
            elif any(re.search(r"lang\s*=\s*[\"\']ts[\"\']", m.group(1), re.I) for m in matches):
                suffix = ".ts"
            else:
                suffix = ".js"
        src = raw.encode("utf-8")
        parser = self.parsers[
            "tsx" if suffix == ".tsx" else "ts" if suffix == ".ts" else "js"
        ]
        tree = parser.parse(src)
        if (
            tree.root_node.has_error
            and suffix in (".js", ".jsx")
            and any(
                node.type.startswith("jsx_") for node in descendants(tree.root_node)
            )
        ):
            # TSX 语法也覆盖 JSX，兼容 JS grammar 对 class 等 JSX 属性的解析缺口。
            jsx_tree = self.parsers["tsx"].parse(src)
            if not jsx_tree.root_node.has_error:
                tree = jsx_tree
        return src, tree

    def params(self, f):
        p = child(f.node, "parameters")
        return (
            p.named_children
            if p
            else [child(f.node, "parameter")] if child(f.node, "parameter") else []
        )

    def source_identity(self, mod, node):
        """语法位置身份不包含字节偏移、行号或预算字面量。"""
        address = []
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
        file = mod.path.relative_to(self.ctx.root).as_posix()
        return f"{file}:{node.type}:{'.'.join(reversed(address))}"
