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
    _layer_lists: set = field(default_factory=set)   # 本层已触碰的列表前缀

    def begin_layer(self) -> None:
        """新配置层（更高优先级来源）：列表按整表替换而非逐下标合并。"""
        self._layer_lists = set()

    def put(self, f: RawFact) -> None:
        n = norm_key(f.key)
        segs = n.split(".")
        list_at = next((i for i, s in enumerate(segs) if s.startswith("[")), None)
        if list_at is not None:
            prefix = ".".join(segs[:list_at])
            if prefix not in self._layer_lists:
                self._layer_lists.add(prefix)
                # 高优先级层首次定义该列表：删除低优先级层的全部旧下标，
                # 避免 routes[0] 来自 profile、routes[1] 残留 base 的拼凑配置。
                stale = [k for k in self.entries
                         if k == prefix or k.startswith(prefix + ".[")]
                for k in stale:
                    del self.entries[k]
                    self.order.remove(k)
        else:
            # 标量覆盖旧列表（或反之由上面处理）：删除同前缀列表残留
            stale = [k for k in self.entries if k.startswith(n + ".[")]
            for k in stale:
                del self.entries[k]
                self.order.remove(k)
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

    def _env_lookup(self, name: str) -> str | None:
        if name in self.env:
            return str(self.env[name])
        # relaxed 形式：READ_TO / read-to / readTo 视为同一环境变量名
        target = re.sub(r"[^a-z0-9]", "", name.lower())
        for k, v in self.env.items():
            if re.sub(r"[^a-z0-9]", "", str(k).lower()) == target:
                return str(v)
        return None

    def _lookup(self, name: str, default: str | None, depth: int):
        # Spring 优先级：环境变量/外部配置覆盖配置文件值。 .dda.yml env 代表
        # 部署环境变量，必须先于文件 entries 查询，否则取到已被覆盖的旧值。
        env_hit = self._env_lookup(name)
        if env_hit is not None:
            return env_hit, SourceKind.EXPLICIT, f"${{{name}}} 取自 .dda.yml env（环境变量优先于配置文件）"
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
        if resolved_path.stat().st_size > 2 * 1024 * 1024:
            return None, Unresolved(
                "PARSE_ERROR", f"{rel}: 配置文件超过 2MiB 上限，未计入",
                [Evidence(rel, 0, "", "")], "该文件配置未计入",
            )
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

    # 1) 确定活动 profile：显式参数 > 环境变量 SPRING_PROFILES_ACTIVE >
    #    spring.profiles.active；include 追加、group 展开、default 兜底。
    probe = PropertySet(owner, env)
    for base in ("bootstrap", "application"):
        for p in groups.get(base, []):
            lf = load(p)
            probe.begin_layer()
            for f in (lf.facts if lf else []):
                if f.doc_profile is None:
                    probe.put(f)

    def _profile_list(key: str) -> list[str]:
        vals = [rv.value for rv in probe.list_values(key) if rv.source != SourceKind.UNKNOWN]
        return [x.strip() for v in vals for x in v.split(",") if x.strip()]

    if profile:
        active = [x.strip() for x in profile.split(",") if x.strip()]
    else:
        env_active = probe._env_lookup("SPRING_PROFILES_ACTIVE")
        if env_active:
            active = [x.strip() for x in env_active.split(",") if x.strip()]
        else:
            active = _profile_list("spring.profiles.active")
        if not active:
            env_default = probe._env_lookup("SPRING_PROFILES_DEFAULT")
            active = ([x.strip() for x in env_default.split(",") if x.strip()]
                      if env_default else _profile_list("spring.profiles.default"))
        if not active:
            active = ["default"]
    for inc in _profile_list("spring.profiles.include"):
        if inc not in active:
            active.append(inc)
    # profile group 展开（可嵌套，防循环）
    expanded: list[str] = []
    queue = list(active)
    seen_groups: set[str] = set()
    while queue:
        name = queue.pop(0)
        if name not in expanded:
            expanded.append(name)
        if name in seen_groups:
            continue
        seen_groups.add(name)
        for member in _profile_list(f"spring.profiles.group.{name}"):
            if member not in expanded and member not in queue:
                queue.append(member)
    active = expanded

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
        # 无条件文档先、匹配 profile 的文档后；每个文档为一层（列表整表替换）
        for conditional in (False, True):
            docs_seen: set[int] = set()
            for f in lf.facts:
                if conditional:
                    if f.doc_profile is None or not _profile_match(f.doc_profile, active):
                        continue
                elif f.doc_profile is not None:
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
