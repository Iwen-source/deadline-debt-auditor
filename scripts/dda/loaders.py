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


# 展开预算：锚点别名/合并键逐次重展开时，几百字节输入即可膨胀到千万级 facts。
# 超限整文件降级为 PARSE_ERROR 并留痕，绝不无界展开（防 OOM）。
MAX_FACTS = 20000
MAX_EXPANDED_NODES = 60000
MAX_DEPTH = 100


class _Budget:
    def __init__(self, rel: str) -> None:
        self.rel = rel
        self.nodes = 0
        self.facts = 0

    def visit(self, depth: int) -> None:
        self.nodes += 1
        if self.nodes > MAX_EXPANDED_NODES or depth > MAX_DEPTH:
            raise LoadError(
                f"{self.rel}: YAML 展开超过预算（节点>{MAX_EXPANDED_NODES} 或深度>{MAX_DEPTH}），"
                "疑似锚点膨胀，该文件未计入"
            )

    def fact(self) -> None:
        self.facts += 1
        if self.facts > MAX_FACTS:
            raise LoadError(
                f"{self.rel}: YAML 展开超过预算（facts>{MAX_FACTS}），疑似锚点膨胀，该文件未计入"
            )


_PROFILE_KEYS = ("springconfigactivateonprofile", "springprofiles")


def _profile_of(facts: list[RawFact]) -> str | None:
    # 支持标量写法与 YAML 列表写法（on-profile: [prod, staging] 展开为 [0]/[1] 事实）。
    listed: list[str] = []
    for f in facts:
        k = f.key.lower().replace("-", "").replace("_", "").replace(".", "")
        if k in _PROFILE_KEYS:
            return f.value
        m = re.fullmatch(r"(.+)\[(\d+)\]", k)
        if m and m.group(1) in _PROFILE_KEYS:
            listed.append(f.value)
    return ",".join(listed) if listed else None


# ---------------- YAML ----------------
def load_yaml(text: str, rel: str, force_fallback: bool = False) -> tuple[list[RawFact], bool]:
    """返回 (facts, degraded)。"""
    if HAS_YAML and not force_fallback:
        try:
            docs = list(yaml.compose_all(text, Loader=yaml.SafeLoader))
        except yaml.YAMLError as e:  # type: ignore
            raise LoadError(f"YAML 语法错误: {str(e).splitlines()[0]}") from e
        out: list[RawFact] = []
        budget = _Budget(rel)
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


def _mapping_entries(node: Any, rel: str, ancestors: frozenset[int],
                     budget: _Budget | None = None, depth: int = 0) -> list[tuple[str, Any]]:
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
            if budget is not None:
                budget.visit(depth + 1)
            for mk, mval in _mapping_entries(target, rel, ancestors | {id(target)}, budget, depth + 1):
                if mk not in explicit_keys and mk not in merged:
                    merged[mk] = mval
    return [*merged.items(), *explicit]


def _flatten(node, prefix: str, rel: str, doc: int, out: list[RawFact],
             ancestors: frozenset[int] = frozenset(), budget: _Budget | None = None,
             depth: int = 0) -> None:
    if budget is None:
        budget = _Budget(rel)
    budget.visit(depth)
    if id(node) in ancestors:
        raise LoadError(f"{rel}:{node.start_mark.line + 1}: 不支持循环 YAML 别名")
    ancestors = ancestors | {id(node)}
    if isinstance(node, yaml.MappingNode):
        for k_str, v in _mapping_entries(node, rel, ancestors, budget, depth):
            _flatten(v, _join(prefix, k_str), rel, doc, out, ancestors, budget, depth + 1)
    elif isinstance(node, yaml.SequenceNode):
        if not node.value:
            budget.fact()
            out.append(RawFact(prefix, "", rel, node.start_mark.line + 1, doc))
        for i, v in enumerate(node.value):
            _flatten(v, f"{prefix}[{i}]", rel, doc, out, ancestors, budget, depth + 1)
    elif isinstance(node, yaml.ScalarNode):
        budget.fact()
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
    if text.count("\n") > MAX_FACTS * 2:
        raise LoadError(f"{rel}: YAML 展开超过预算（facts>{MAX_FACTS}），该文件未计入")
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
    fact_count = 0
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
        fact_count += 1
        if fact_count > MAX_FACTS:
            raise LoadError(f"{rel}: properties 展开超过预算（facts>{MAX_FACTS}），该文件未计入")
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
            if len(out) >= MAX_FACTS:
                raise LoadError(f"{rel}: .env 展开超过预算（facts>{MAX_FACTS}），该文件未计入")
            out.append(RawFact(m.group(1), _unquote(m.group(2)), rel, n))
    return out
