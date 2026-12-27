"""轻量 Java/TS 源码扫描：剥离注释/字符串（保持长度与行号）、括号配平、成员与注解解析。不做完整 AST。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

_PAIRS = {"(": ")", "{": "}", "[": "]"}


def mask(text: str, js: bool = False) -> tuple[str, str]:
    """返回 (nc, ns)：nc 去注释保留字符串；ns 再把字符串内容替换为空格。两者与原文等长。"""
    nc = list(text)
    ns = list(text)
    i, n = 0, len(text)
    quotes = "\"'`" if js else "\"'"
    while i < n:
        c = text[i]
        if text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            for k in range(i, j):
                nc[k] = ns[k] = " "
            i = j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            for k in range(i, j):
                if text[k] != "\n":
                    nc[k] = ns[k] = " "
            i = j
        elif c in quotes:
            if not js and text.startswith('"""', i):  # Java 文本块
                j = text.find('"""', i + 3)
                j = n if j < 0 else j + 3
                for k in range(i + 3, max(i + 3, j - 3)):
                    if text[k] != "\n":
                        ns[k] = " "
                i = j
                continue
            j = i + 1
            while j < n and text[j] != c:
                if text[j] == "\\":
                    j += 1
                elif text[j] == "\n" and c != "`":
                    break
                j += 1
            for k in range(i + 1, min(j, n)):
                if text[k] != "\n":
                    ns[k] = " "
            i = j + 1
        else:
            i += 1
    return "".join(nc), "".join(ns)


def match(ns: str, pos: int) -> int:
    """ns[pos] 为开括号，返回对应闭括号下标；失败返回 -1。"""
    open_c = ns[pos]
    close_c = _PAIRS[open_c]
    depth = 0
    for i in range(pos, len(ns)):
        ch = ns[i]
        if ch == open_c:
            depth += 1
        elif ch == close_c:
            depth -= 1
            if depth == 0:
                return i
    return -1


class LineIndex:
    def __init__(self, text: str):
        self.starts = [0]
        for i, ch in enumerate(text):
            if ch == "\n":
                self.starts.append(i + 1)

    def line(self, pos: int) -> int:
        lo, hi = 0, len(self.starts) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self.starts[mid] <= pos:
                lo = mid
            else:
                hi = mid - 1
        return lo + 1


def split_top(s: str, sep: str = ",") -> list[str]:
    out, buf, depth, q = [], "", 0, None
    escaped = False
    for ch in s:
        if q:
            buf += ch
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == q:
                q = None
            continue
        if ch in "\"'`":
            q = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == sep and depth == 0:
            out.append(buf)
            buf = ""
        else:
            buf += ch
    if buf.strip():
        out.append(buf)
    return out


def literal(v: str) -> str | None:
    v = v.strip()
    m = re.fullmatch(r'"((?:\\.|[^"\\])*)"', v) or re.fullmatch(r"'((?:\\.|[^'\\])*)'", v)
    return m.group(1) if m else None


def parse_args(args: str) -> dict[str, str]:
    """注解参数：'a = 1, b = "x"' 或 '"x"'（→ value）。值保留原文。"""
    out: dict[str, str] = {}
    for part in split_top(args):
        m = re.match(r"^\s*([A-Za-z_]\w*)\s*=\s*(.*)$", part, re.S)
        if m and not part.strip().startswith('"'):
            out[m.group(1)] = m.group(2).strip()
        elif part.strip():
            out["value"] = part.strip()
    return out


@dataclass
class Annotation:
    name: str           # 简单名
    args: dict[str, str]
    raw: str
    line: int


@dataclass
class Member:
    kind: str                     # type / method / field / other
    name: str
    annotations: list[Annotation]
    line: int
    header: str = ""
    type_kind: str = ""           # class / interface / enum / record
    return_type: str = ""         # method 返回类型 / field 类型
    params: str = ""
    body: tuple[int, int] | None = None   # 方法/类体在 ns 中的 [start, end]
    members: list["Member"] = field(default_factory=list)


_MODS = r"\b(public|private|protected|static|final|abstract|synchronized|default|native|transient|volatile|strictfp|sealed|non-sealed)\b"
_ANN = re.compile(r"@\s*([A-Za-z_][\w.]*)")


class JavaFile:
    def __init__(self, text: str, rel: str):
        self.text = text
        self.rel = rel
        self.nc, self.ns = mask(text)
        self.idx = LineIndex(text)
        self.members = self._scan(0, len(text))
        self.static_imports = re.findall(r"\bimport\s+static\s+([\w.*]+)\s*;", self.nc)
        self.imports = re.findall(r"\bimport\s+(?!static\b)([\w.*]+)\s*;", self.nc, re.M)
        self.package = ""
        m = re.search(r"^\s*package\s+([\w.]+)\s*;", self.ns, re.M)
        if m:
            self.package = m.group(1)

    def qualified_name(self, member: Member) -> str:
        enclosing = [t for t in self.types() if t is not member and t.body and member.body
                     and t.body[0] < member.body[0] < t.body[1]]
        enclosing.sort(key=lambda t: t.body[0] if t.body is not None else 0)
        return ".".join(filter(None, [self.package, *(t.name for t in enclosing), member.name]))

    def line(self, pos: int) -> int:
        return self.idx.line(pos)

    def types(self) -> list[Member]:
        out: list[Member] = []

        def walk(ms):
            for m in ms:
                if m.kind == "type":
                    out.append(m)
                    walk(m.members)
        walk(self.members)
        return out

    def body_text(self, m: Member, which: str = "ns") -> str:
        if not m.body:
            return ""
        s = self.ns if which == "ns" else self.nc
        return s[m.body[0]: m.body[1] + 1]

    # ---- 扫描一个区间内的同级语句 ----
    def _scan(self, start: int, end: int) -> list[Member]:
        ns = self.ns
        out: list[Member] = []
        i = start
        hs = start
        while i < end:
            ch = ns[i]
            if ch == "(" or ch == "[":
                j = match(ns, i)
                i = (j if j > 0 else end) + 1
                continue
            if ch == "{":
                j = match(ns, i)
                j = j if j > 0 else end - 1
                m = self._member(hs, i, (i, j))
                if m:
                    out.append(m)
                i = j + 1
                hs = i
                continue
            if ch == ";" or ch == "}":
                m = self._member(hs, i, None)
                if m:
                    out.append(m)
                i += 1
                hs = i
                continue
            i += 1
        return out

    def _member(self, hs: int, he: int, body: tuple[int, int] | None) -> Member | None:
        header_ns = self.ns[hs:he]
        if not header_ns.strip():
            return None
        anns: list[Annotation] = []
        rest = list(header_ns)
        for m in _ANN.finditer(header_ns):
            if m.group(1) == "interface":
                continue
            a_end = m.end()
            k = a_end
            while k < len(header_ns) and header_ns[k].isspace():
                k += 1
            args_raw = ""
            if k < len(header_ns) and header_ns[k] == "(":
                close = match(header_ns, k)
                if close > 0:
                    args_raw = self.nc[hs + k + 1: hs + close]
                    a_end = close + 1
            for x in range(m.start(), a_end):
                rest[x] = " "
            anns.append(Annotation(m.group(1).split(".")[-1], parse_args(args_raw), self.nc[hs + m.start(): hs + a_end],
                                   self.line(hs + m.start())))
        rest_s = "".join(rest)
        first = re.search(r"\S", rest_s)
        line = self.line(hs + (first.start() if first else 0))
        tm = re.search(r"\b(class|interface|enum|record)\s+([A-Za-z_]\w*)", rest_s)
        if tm and (body or tm.group(1) == "record"):
            mem = Member("type", tm.group(2), anns, line, rest_s.strip(), type_kind=tm.group(1), body=body)
            if body:
                mem.members = self._scan(body[0] + 1, body[1])
            return mem
        if re.match(r"^\s*(package|import)\b", rest_s):
            return None
        p = rest_s.find("(")
        pre = rest_s[:p] if p >= 0 else rest_s
        if p >= 0 and "=" not in pre and "->" not in pre:
            toks = pre.split()
            if not toks:
                return None
            name = toks[-1]
            if not re.fullmatch(r"[A-Za-z_$][\w$]*", name) or name in ("if", "for", "while", "switch", "catch", "return", "new", "synchronized"):
                return None
            rtype = re.sub(_MODS, " ", pre[: pre.rfind(name)])
            rtype = re.sub(r"^\s*<[^>]*>\s*", "", rtype.strip()).strip()
            close = match(self.ns, hs + p)
            params = self.nc[hs + p + 1: close] if close > 0 else ""
            return Member("method", name, anns, line, rest_s.strip(), return_type=rtype, params=params, body=body)
        if body is None:
            decl = pre.split("=")[0]
            decl = re.sub(_MODS, " ", decl).strip()
            toks = re.sub(r"<[^<>]*(<[^<>]*>[^<>]*)*>", "", decl).split()
            if len(toks) >= 2 and re.fullmatch(r"[A-Za-z_$][\w$]*", toks[-1]):
                return Member("field", toks[-1], anns, line, rest_s.strip(), return_type=toks[-2])
        return None


def ann(m: Member, name: str) -> Annotation | None:
    for a in m.annotations:
        if a.name == name:
            return a
    return None
