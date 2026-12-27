"""配置解析层：relaxed binding 归一化、占位符、profile 合并 → PropertySet。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .discover import is_within_root
from .loaders import LoadError, RawFact, load_properties, load_yaml
from .model import Evidence, SourceKind, Unresolved


# ---------------- binding ----------------
def split_key(key: str) -> list[str]:
    segs: list[str] = []
    buf = ""
    depth = 0
    for ch in key:
        if ch == "[" and depth == 0:
            if buf:
                segs.append(buf)
            buf = "["
            depth = 1
        elif ch == "]" and depth == 1:
            segs.append(buf + "]")
            buf = ""
            depth = 0
        elif ch == "." and depth == 0:
            if buf:
                segs.append(buf)
            buf = ""
        else:
            buf += ch
    if buf:
        segs.append(buf)
    return segs


def norm_seg(seg: str) -> str:
    if seg.startswith("[") and seg.endswith("]"):
        inner = seg[1:-1]
        return inner if not inner.isdigit() else seg
    return seg.lower().replace("-", "").replace("_", "")


def norm_key(key: str) -> str:
    return ".".join(norm_seg(s) for s in split_key(key))


# ---------------- PropertySet ----------------
@dataclass
class Prop:
    key: str
    raw: str
    file: str
    line: int


@dataclass
class Resolved:
    value: str
    source: SourceKind
    evidence: Evidence
    note: str = ""


@dataclass
class PropertySet:
    owner: str
    env: dict = field(default_factory=dict)
    entries: dict = field(default_factory=dict)      # norm -> Prop
    order: list = field(default_factory=list)        # norm 插入顺序
    unresolved: list = field(default_factory=list)
    _layer_lists: set[str] = field(default_factory=set)

    def begin_layer(self) -> None:
        self._layer_lists.clear()

    def put(self, f: RawFact) -> None:
        n = norm_key(f.key)
        segments = split_key(f.key)
        # 一个文档首次写入列表时整表替换；同层后续元素和嵌套列表保序保留。
        prefixes = [norm_key(".".join(segments[:i])) for i, segment in enumerate(segments)
                    if segment.startswith("[") and segment[1:-1].isdigit()]
        for prefix in prefixes:
            if prefix in self._layer_lists:
                continue
            self._layer_lists.add(prefix)
            for stale in [key for key in self.entries if key == prefix or key.startswith(prefix + ".[")]:
                del self.entries[stale]
                self.order.remove(stale)
        # 空列表被加载为同名空标量，同样应清除低优先级列表内容。
        for stale in [key for key in self.entries if key.startswith(n + ".[")]:
            del self.entries[stale]
            self.order.remove(stale)
        if n not in self.entries:
            self.order.append(n)
        self.entries[n] = Prop(f.key, f.value, f.file, f.line)

    def raw(self, key: str) -> Prop | None:
        return self.entries.get(norm_key(key))

    def get(self, key: str) -> Resolved | None:
        p = self.raw(key)
        if p is None:
            return None
        value, kind, note = self.resolve_placeholders(p.raw)
        ev = Evidence(p.file, p.line, p.key, f"{p.key}={p.raw}", note)
        if kind == SourceKind.UNKNOWN:
            self.unresolved.append(Unresolved("PLACEHOLDER", f"{self.owner}: {p.key} 的占位符无法解析: {p.raw}", [ev]))
        return Resolved(value, kind, ev, note)

    def first(self, *keys: str) -> tuple[str, Resolved] | None:
        for k in keys:
            r = self.get(k)
            if r is not None:
                return k, r
        return None

    def has_prefix(self, prefix: str) -> bool:
        n = norm_key(prefix) + "."
        return any(k.startswith(n) for k in self.entries)

    def children(self, prefix: str) -> list[str]:
        """prefix 下一层子段（原文形式，去重保序）。"""
        pn = [norm_seg(s) for s in split_key(prefix)]
        out: list[str] = []
        for n in self.order:
            p = self.entries[n]
            segs = split_key(p.key)
            if len(segs) <= len(pn):
                continue
            if [norm_seg(s) for s in segs[: len(pn)]] == pn:
                child = segs[len(pn)]
                if child.startswith("[") and child.endswith("]") and not child[1:-1].isdigit():
                    child = child[1:-1]
                if child not in out:
                    out.append(child)
        return out

    def list_values(self, key: str) -> list[Resolved]:
        """支持 'a,b' 字符串与 key[0]/key[1] 两种写法。"""
        r = self.get(key)
        if r is not None and r.value != "":
            vals = [v.strip() for v in r.value.strip("[]").split(",") if v.strip()]
            return [Resolved(v, r.source, r.evidence, r.note) for v in vals]
        out = []
        i = 0
        while True:
            ri = self.get(f"{key}[{i}]")
            if ri is None:
                break
            out.append(ri)
            i += 1
        return out

    # ---- 占位符 ----
    def resolve_placeholders(self, raw: str, depth: int = 0) -> tuple[str, SourceKind, str]:
        if "${" not in raw:
            return raw, SourceKind.EXPLICIT, ""
        if depth > 10:
            return raw, SourceKind.UNKNOWN, "占位符递归过深"
        out = ""
        kind = SourceKind.EXPLICIT
        notes: list[str] = []
        i = 0
        while i < len(raw):
            j = raw.find("${", i)
            if j < 0:
                out += raw[i:]
                break
            out += raw[i:j]
            k, lvl = j + 2, 1
            while k < len(raw) and lvl:
                if raw.startswith("${", k):
                    lvl += 1
                    k += 2
                    continue
                if raw[k] == "}":
                    lvl -= 1
                k += 1
            if lvl != 0:
                return raw, SourceKind.UNKNOWN, "存在未闭合占位符"
            body = raw[j + 2: k - 1]
            name, default = _split_default(body)
            val, sub_kind, note = self._lookup(name, default, depth)
            notes.append(note)
            if sub_kind == SourceKind.UNKNOWN:
                kind = SourceKind.UNKNOWN
            elif sub_kind == SourceKind.PLACEHOLDER_DEFAULT and kind == SourceKind.EXPLICIT:
                kind = SourceKind.PLACEHOLDER_DEFAULT
            out += val
            i = k
        return out, kind, "; ".join(n for n in notes if n)

    def _lookup(self, name: str, default: str | None, depth: int):
        if name in self.env:
            return str(self.env[name]), SourceKind.EXPLICIT, f"${{{name}}} 取自 .dda.yml env"
        p = self.entries.get(norm_key(name))
        if p is not None:
            v, k, n = self.resolve_placeholders(p.raw, depth + 1)
            return v, k, f"${{{name}}} 取自 {p.file}:{p.line}"
        if default is not None:
            v, k, n = self.resolve_placeholders(default, depth + 1)
            return v, (SourceKind.UNKNOWN if k == SourceKind.UNKNOWN else SourceKind.PLACEHOLDER_DEFAULT), \
                f"${{{name}}} 未定义，使用占位符默认值 {default}"
        return "${" + name + "}", SourceKind.UNKNOWN, f"${{{name}}} 未定义且无默认值"


def _split_default(body: str) -> tuple[str, str | None]:
    lvl = 0
    for i, ch in enumerate(body):
        if body.startswith("${", i):
            lvl += 1
        elif ch == "}":
            lvl -= 1
        elif ch == ":" and lvl == 0:
            return body[:i].strip(), body[i + 1:]
    return body.strip(), None


# ---------------- profile 合并 ----------------
CONFIG_BASENAMES = ("bootstrap", "application")
EXTS = (".yml", ".yaml", ".properties")


def extract_profile_names(cond: str) -> list[str]:
    """从 Spring profile 表达式中提取涉及的 profile 名称。"""
    return [tok for tok in re.split(r"[\s,|&!()]+", cond) if tok]


def _profile_match(cond: str | None, active: list[str]) -> bool:
    if cond is None:
        return True
    text = cond.strip()
    if not text:
        return True
    active_set = set(active)
    # 兼容旧逗号写法：全否定 `!dev,!test` 按 AND 语义（均不能命中）；否则交由标准布尔表达式求值。
    if "," in text and not any(op in text for op in "&|()"):
        parts = [p.strip() for p in text.split(",") if p.strip()]
        if parts and all(p.startswith("!") for p in parts):
            return all(p[1:].strip() not in active_set for p in parts)

    tokens = re.findall(r"\(|\)|!|&|\||,|[^\s()!&|,]+", text)
    if not tokens:
        return True
    pos = 0

    def peek() -> str | None:
        return tokens[pos] if pos < len(tokens) else None

    def parse_or() -> bool:
        nonlocal pos
        val = parse_and()
        while peek() in ("|", ","):
            pos += 1
            rhs = parse_and()
            val = val or rhs
        return val

    def parse_and() -> bool:
        nonlocal pos
        val = parse_not()
        while peek() == "&":
            pos += 1
            rhs = parse_not()
            val = val and rhs
        return val

    def parse_not() -> bool:
        nonlocal pos
        if peek() == "!":
            pos += 1
            return not parse_not()
        if peek() == "(":
            pos += 1
            val = parse_or()
            if peek() == ")":
                pos += 1
            return val
        tok = peek()
        if tok is None or tok in (")", "&", "|", ","):
            return False
        pos += 1
        return tok in active_set

    return parse_or()


@dataclass
class LoadedFile:
    rel: str
    facts: list[RawFact]
    degraded: bool = False


def read_config_file(path: Path, root: Path, force_fallback: bool = False, evidence_path: str | None = None) -> tuple[LoadedFile | None, Unresolved | None]:
    resolved_root = root.resolve()
    resolved_path = path.resolve()
    if evidence_path is None:
        if not resolved_path.is_relative_to(resolved_root):
            try:
                rel_raw = path.relative_to(root).as_posix()
            except ValueError:
                rel_raw = path.as_posix()
            return None, Unresolved(
                "SKIPPED_SYMLINK",
                f"跳过指向仓库外部的符号链接: {rel_raw}",
                [Evidence(rel_raw, 0, "symlink", rel_raw)],
                "外部链接目标未纳入静态分析，可能导致配置或源码遗漏",
            )
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            rel = resolved_path.relative_to(resolved_root).as_posix()
    else:
        rel = evidence_path
    try:
        text = resolved_path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return None, Unresolved("PARSE_ERROR", f"无法读取 {rel}: {e}", [Evidence(rel, 0, "", "")])
    try:
        if resolved_path.suffix == ".properties":
            return LoadedFile(rel, load_properties(text, rel)), None
        facts, degraded = load_yaml(text, rel, force_fallback)
        return LoadedFile(rel, facts, degraded), None
    except LoadError as e:
        return None, Unresolved("PARSE_ERROR", f"{rel}: {e}", [Evidence(rel, 0, "", "")], "该文件配置未计入")


def config_files(resource_dir: Path, root: Path | None = None) -> dict[str, list[Path]]:
    """按 base / profile 分组：{'bootstrap': [...], 'application': [...], 'application-prod': [...]}。
    按 Spring Boot ConfigData 优先级同时扫描 resource_dir 与 resource_dir/config（后者覆盖前者）。
    """
    groups: dict[str, list[Path]] = {}
    if not resource_dir.is_dir():
        return groups
    if root is not None and not is_within_root(resource_dir, root):
        return groups
    search_dirs: list[tuple[int, Path]] = [(0, resource_dir)]
    cfg_sub = resource_dir / "config"
    if cfg_sub.is_dir() and (root is None or is_within_root(cfg_sub, root)):
        search_dirs.append((1, cfg_sub))
    for _rank, cur_dir in search_dirs:
        cur_groups: dict[str, list[Path]] = {}
        for p in sorted(cur_dir.iterdir()):
            if p.is_file() and p.suffix in EXTS and p.stem.split("-")[0] in CONFIG_BASENAMES:
                if root is not None and not is_within_root(p, root):
                    continue
                cur_groups.setdefault(p.stem, []).append(p)
        # 同目录内 yml 先、properties 后（后者覆盖）；config/ 子目录整体排在根目录之后
        for k, paths in cur_groups.items():
            paths.sort(key=lambda x: (x.suffix == ".properties", x.name))
            groups.setdefault(k, []).extend(paths)
    return groups


def build_property_set(owner: str, resource_dir: Path, root: Path, profile: str | None,
                       extra_files: list[Path], env: dict, force_fallback: bool = False,
                       evidence_paths: dict[Path, str] | None = None):
    """返回 (PropertySet, active_profiles, loaded_files, unresolved, degraded)。"""
    unresolved: list[Unresolved] = []
    degraded = False
    groups = config_files(resource_dir, root)

    loaded: dict[str, LoadedFile] = {}

    def load(p: Path) -> LoadedFile | None:
        nonlocal degraded
        key = str(p)
        if key not in loaded:
            lf, err = read_config_file(p, root, force_fallback, (evidence_paths or {}).get(p.resolve()))
            if err:
                unresolved.append(err)
            if lf is None:
                return None
            degraded = degraded or lf.degraded
            loaded[key] = lf
        return loaded[key]

    # 1) 确定活动 profile
    if profile:
        active = [x.strip() for x in profile.split(",") if x.strip()]
    else:
        active = []
        probe = PropertySet(owner, env)
        for base in ("bootstrap", "application"):
            for p in groups.get(base, []):
                lf = load(p)
                probe.begin_layer()
                for f in (lf.facts if lf else []):
                    if f.doc_profile is None:
                        probe.put(f)
        r = probe.get("spring.profiles.active")
        if r and r.source != SourceKind.UNKNOWN and r.value:
            active = [x.strip() for x in r.value.split(",") if x.strip()]
        if not active:
            active = ["default"]

    ps = PropertySet(owner, env)
    order: list[tuple[Path, bool]] = []   # (文件, 是否只取有条件文档)
    for base in ("bootstrap", "application"):
        for p in groups.get(base, []):
            order.append((p, False))
        for prof in active:
            for p in groups.get(f"{base}-{prof}", []):
                order.append((p, False))
    # 基础文件：先无条件文档，再匹配 profile 的文档
    used_files: list[str] = []
    for p, _ in order:
        lf = load(p)
        if not lf:
            continue
        used_files.append(lf.rel)
        for conditional in (False, True):
            docs_seen: set[int] = set()
            for f in lf.facts:
                if (f.doc_profile is not None) != conditional or not _profile_match(f.doc_profile, active):
                    continue
                if f.doc_index not in docs_seen:
                    docs_seen.add(f.doc_index)
                    ps.begin_layer()
                ps.put(f)
    for p in extra_files:
        lf = load(p)
        if not lf:
            continue
        used_files.append(lf.rel)
        docs_seen = set()
        for f in lf.facts:
            if _profile_match(f.doc_profile, active):
                if f.doc_index not in docs_seen:
                    docs_seen.add(f.doc_index)
                    ps.begin_layer()
                ps.put(f)
    profile_features = [p for key, p in ps.entries.items()
                        if key.startswith("spring.profiles.include") or key.startswith("spring.profiles.group")
                        or key == "spring.profiles.default"]
    if profile_features or any(key in env for key in ("SPRING_PROFILES_ACTIVE", "SPRING_PROFILES_DEFAULT")):
        unresolved.append(Unresolved(
            "BLINDSPOT", f"{owner}: spring.profiles include/group/default 或环境变量驱动的 profile 尚未解析，需显式 --profile 核对",
            [Evidence(p.file, p.line, p.key, f"{p.key}={p.raw}") for p in profile_features],
        ))
    return ps, active, used_files, unresolved, degraded


def list_profiles(resource_dir: Path, root: Path) -> list[str]:
    profs: set[str] = set()
    for stem, paths in config_files(resource_dir, root).items():
        if "-" in stem:
            profs.add(stem.split("-", 1)[1])
        for p in paths:
            lf, _ = read_config_file(p, root)
            for f in (lf.facts if lf else []):
                if f.doc_profile:
                    profs.update(extract_profile_names(f.doc_profile))
    return sorted(profs)
