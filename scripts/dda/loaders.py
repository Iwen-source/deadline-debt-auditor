"""带行号的配置加载：YAML（PyYAML 优先，缺失时降级行级解析）、properties、.env。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

yaml: Any = None
try:  # PyYAML 可选
    import yaml  # type: ignore
    HAS_YAML = True
except Exception:  # pragma: no cover
    yaml = None
    HAS_YAML = False


@dataclass
class RawFact:
    key: str
    value: str
    file: str
    line: int
    doc_index: int = 0
    doc_profile: str | None = None   # 文档级 profile 条件（on-profile / spring.profiles）


class LoadError(Exception):
    pass


class _Budget:
    """同时限制事实与合并键展开，允许正常锚点复用。"""
    def __init__(self) -> None:
        self.nodes = 0
        self.facts = 0

    def visit(self, depth: int, fact: bool = False) -> None:
        self.nodes += 1
        self.facts += int(fact)
        if self.nodes > 60000 or self.facts > 20000 or depth > 100:
            raise LoadError("YAML 展开超过预算（60000 节点、20000 条事实或 100 层深度），该文件未计入")


_PROFILE_KEYS = ("springconfigactivateonprofile", "springprofiles")


def _profile_of(facts: list[RawFact]) -> str | None:
    for f in facts:
        k = f.key.lower().replace("-", "").replace("_", "").replace(".", "")
        if k in _PROFILE_KEYS:
            return f.value
    return None


# ---------------- YAML ----------------
def load_yaml(text: str, rel: str, force_fallback: bool = False) -> tuple[list[RawFact], bool]:
    """返回 (facts, degraded)。"""
    if len(text.encode("utf-8")) > 2 * 1024 * 1024:
        raise LoadError(f"{rel}: YAML 超过 2MiB 大小预算")
    if HAS_YAML and not force_fallback:
        try:
            docs = list(yaml.compose_all(text, Loader=yaml.SafeLoader))
        except yaml.YAMLError as e:  # type: ignore
            raise LoadError(f"YAML 语法错误: {str(e).splitlines()[0]}") from e
        except RecursionError as e:
            raise LoadError(f"{rel}: YAML 嵌套超过解析深度预算") from e
        out: list[RawFact] = []
        budget = _Budget()
        for i, node in enumerate(docs):
            if node is None:
                continue
            facts: list[RawFact] = []
            _flatten(node, "", rel, i, facts, budget=budget)
            prof = _profile_of(facts)
            for f in facts:
                f.doc_profile = prof
            out.extend(facts)
        return out, False
    return _fallback_yaml(text, rel), True


def _join(prefix: str, seg: str) -> str:
    if not prefix:
        return seg
    if seg.startswith("["):
        return prefix + seg
    return prefix + "." + seg


def _mapping_entries(node: Any, rel: str, ancestors: frozenset[int], budget: _Budget) -> list[tuple[str, Any]]:
    """展开 MappingNode 的显式键与无循环 YAML `<<:` 合并键（显式键覆盖合并键）。"""
    explicit: list[tuple[str, Any]] = []
    explicit_keys: set[str] = set()
    merge_nodes: list[Any] = []
    for k, v in node.value:
        if not isinstance(k, yaml.ScalarNode):
            raise LoadError(f"{rel}:{k.start_mark.line + 1}: 配置键必须为标量")
        if k.tag == "tag:yaml.org,2002:merge":
            merge_nodes.append(v)
            continue
        if k.value in explicit_keys:
            raise LoadError(f"{rel}:{k.start_mark.line + 1}: 重复 YAML 键 {k.value!r}")
        explicit_keys.add(k.value)
        explicit.append((str(k.value), v))

    merged: dict[str, Any] = {}
    for mv in merge_nodes:
        targets = mv.value if isinstance(mv, yaml.SequenceNode) else [mv]
        for target in targets:
            if not isinstance(target, yaml.MappingNode):
                raise LoadError(f"{rel}:{target.start_mark.line + 1}: YAML 合并键目标必须为映射")
            if id(target) in ancestors:
                raise LoadError(f"{rel}:{target.start_mark.line + 1}: 不支持循环 YAML 别名")
            budget.visit(len(ancestors))
            for mk, mval in _mapping_entries(target, rel, ancestors | {id(target)}, budget):
                if mk not in explicit_keys and mk not in merged:
                    merged[mk] = mval
    return [*merged.items(), *explicit]


def _flatten(node, prefix: str, rel: str, doc: int, out: list[RawFact], ancestors: frozenset[int] = frozenset(),
             budget: _Budget | None = None) -> None:
    if budget is None:
        budget = _Budget()
    budget.visit(len(ancestors), isinstance(node, yaml.ScalarNode)
                 or isinstance(node, yaml.SequenceNode) and not node.value)
    if id(node) in ancestors:
        raise LoadError(f"{rel}:{node.start_mark.line + 1}: 不支持循环 YAML 别名")
    ancestors = ancestors | {id(node)}
    if isinstance(node, yaml.MappingNode):
        for k_str, v in _mapping_entries(node, rel, ancestors, budget):
            _flatten(v, _join(prefix, k_str), rel, doc, out, ancestors, budget)
    elif isinstance(node, yaml.SequenceNode):
        if not node.value:
            out.append(RawFact(prefix, "", rel, node.start_mark.line + 1, doc))
        for i, v in enumerate(node.value):
            _flatten(v, f"{prefix}[{i}]", rel, doc, out, ancestors, budget)
    elif isinstance(node, yaml.ScalarNode):
        val = "" if node.tag == "tag:yaml.org,2002:null" and node.style is None else str(node.value)
        out.append(RawFact(prefix, val, rel, node.start_mark.line + 1, doc))


def _strip_comment(line: str) -> str:
    q = None
    for i, ch in enumerate(line):
        if ch in "'\"":
            q = None if q == ch else (q or ch)
        elif ch == "#" and q is None and (i == 0 or line[i - 1] in " \t"):
            return line[:i].rstrip()
    return line.rstrip()


def _unquote(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        return v[1:-1]
    return v


def _fallback_yaml(text: str, rel: str) -> list[RawFact]:
    """极简行级 YAML 解析：缩进映射、- 列表、多文档。锚点/块标量等不支持。"""
    docs: list[list[RawFact]] = [[]]
    stack: list[tuple[int, str]] = []
    counters: dict[str, int] = {}
    declared: set[str] = set()

    def path() -> str:
        p = ""
        for _, s in stack:
            p = _join(p, s)
        return p

    def handle_key(indent: int, content: str, lineno: int) -> None:
        m = re.match(r"^(\"[^\"]*\"|'[^']*'|[^:]+?)\s*:(\s+(.*))?$", content)
        if not m:
            return
        key = _unquote(m.group(1))
        val = (m.group(3) or "").strip()
        full_key = _join(path(), key)
        if full_key in declared:
            raise LoadError(f"{rel}:{lineno}: 重复 YAML 键 {key!r}")
        declared.add(full_key)
        if val.startswith(("{", "[", "&", "*", "!", "|", ">")) or key == "<<":
            raise LoadError(f"{rel}:{lineno}: 简化 YAML 解析器不支持此语法，请安装 PyYAML 或提供展开后的配置")
        if val == "":
            stack.append((indent, key))
        else:
            docs[-1].append(RawFact(_join(path(), key), _unquote(val), rel, lineno, len(docs) - 1))

    for lineno, raw in enumerate(text.splitlines(), 1):
        if raw.strip() == "---":
            docs.append([])
            stack.clear()
            counters.clear()
            declared.clear()
            continue
        s = _strip_comment(raw)
        if not s.strip():
            continue
        indent = len(s) - len(s.lstrip())
        content = s.strip()
        if content == "-" or content.startswith("- "):
            while stack and (stack[-1][0] > indent or (stack[-1][0] == indent and stack[-1][1].startswith("["))):
                stack.pop()
            parent = path()
            idx = counters.get(parent, -1) + 1
            counters[parent] = idx
            stack.append((indent, f"[{idx}]"))
            item = content[1:].lstrip()
            if not item:
                continue
            item_indent = indent + (len(content) - len(item))
            if re.match(r"^(\"[^\"]*\"|'[^']*'|[^:\s][^:]*?)\s*:(\s|$)", item):
                handle_key(item_indent, item, lineno)
            else:
                docs[-1].append(RawFact(path(), _unquote(item), rel, lineno, len(docs) - 1))
            continue
        while stack and stack[-1][0] >= indent:
            stack.pop()
        handle_key(indent, content, lineno)

    out: list[RawFact] = []
    for facts in docs:
        prof = _profile_of(facts)
        for f in facts:
            f.doc_profile = prof
        out.extend(facts)
    return out


# ---------------- properties ----------------
def load_properties(text: str, rel: str) -> list[RawFact]:
    out: list[RawFact] = []
    doc = 0
    lines = text.splitlines()
    i = 0
    docs: list[list[RawFact]] = [[]]
    while i < len(lines):
        start = i
        line = lines[i]
        stripped = line.strip()
        if stripped == "#---":
            docs.append([])
            doc += 1
            i += 1
            continue
        if not stripped or stripped[0] in "#!":
            i += 1
            continue
        buf = stripped
        while buf.endswith("\\") and i + 1 < len(lines):
            i += 1
            buf = buf[:-1] + lines[i].strip()
        i += 1
        m = re.match(r"^((?:\\.|[^=:\s])+)\s*[=:\s]\s*(.*)$", buf)
        if m:
            docs[-1].append(RawFact(m.group(1).replace("\\", ""), m.group(2).strip(), rel, start + 1, doc))
        else:
            docs[-1].append(RawFact(buf, "", rel, start + 1, doc))
    for facts in docs:
        prof = _profile_of(facts)
        for f in facts:
            f.doc_profile = prof
        out.extend(facts)
    return out


# ---------------- .env ----------------
def load_env(text: str, rel: str) -> list[RawFact]:
    out: list[RawFact] = []
    for n, line in enumerate(text.splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = re.match(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_.]*)\s*=\s*(.*)$", s)
        if m:
            out.append(RawFact(m.group(1), _unquote(m.group(2)), rel, n))
    return out
