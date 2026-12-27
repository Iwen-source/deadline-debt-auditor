"""发现：Maven 模块、Spring 服务、网关、axios 前端应用（JS/TS/Vue）、Spring Boot/Cloud 版本。"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from .model import Evidence

SKIP_DIRS = {".git", "node_modules", "target", "dist", "build", ".idea", ".vscode", ".dda", "out", ".gradle",
             "__pycache__", ".mvn", "coverage", ".nuxt", ".output"}


@dataclass
class Module:
    path: Path
    rel: str
    pom_text: str
    resource_dir: Path
    java_files: list[Path] = field(default_factory=list)


@dataclass
class FrontendApp:
    path: Path
    rel: str
    name: str
    deps: dict
    src_files: list[Path] = field(default_factory=list)
    env_files: list[Path] = field(default_factory=list)


@dataclass
class VersionInfo:
    spring_boot: str | None = None
    spring_cloud: str | None = None
    spring_cloud_alibaba: str | None = None
    evidence: list[Evidence] = field(default_factory=list)

    @property
    def boot_major(self) -> int | None:
        if self.spring_boot and re.match(r"\d", self.spring_boot):
            return int(self.spring_boot.split(".")[0])
        return None

    def to_json(self) -> dict:
        return {"spring_boot": self.spring_boot, "spring_cloud": self.spring_cloud,
                "spring_cloud_alibaba": self.spring_cloud_alibaba,
                "source": [e.loc for e in self.evidence]}


def _excluded(rel: str, excludes: list[str]) -> bool:
    return any(fnmatch.fnmatch(rel, g) or fnmatch.fnmatch(rel + "/", g) for g in excludes)


def is_within_root(path: Path, root: Path) -> bool:
    """判断路径解析后是否仍位于仓库根目录内（用于限制符号链接不逃逸出仓库）。"""
    try:
        return path.resolve().is_relative_to(root.resolve())
    except OSError:
        return False


DEFAULT_FRONTEND_SRC_DIRS = ("src", "app", "pages", "api", "utils")
DEFAULT_MAX_FILE_BYTES = 2 * 1024 * 1024


def walk(
    root: Path,
    excludes: list[str],
    skipped_links: list[str] | None = None,
    *,
    frontend_src_dirs: list[str] | tuple[str, ...] | None = None,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    skipped_large_files: list[str] | None = None,
    skipped_dirs: list[str] | None = None,
) -> tuple[list[Module], list[FrontendApp]]:
    modules: list[Module] = []
    fronts: list[FrontendApp] = []
    resolved_root = root.resolve()
    src_dir_names = tuple(dict.fromkeys(frontend_src_dirs or DEFAULT_FRONTEND_SRC_DIRS))
    hoisted_frontend_roots: list[tuple[Path, dict]] = []

    def record_skip(p: Path) -> None:
        if skipped_links is None:
            return
        try:
            rel_p = p.relative_to(root).as_posix()
        except ValueError:
            rel_p = p.as_posix()
        if rel_p not in skipped_links:
            skipped_links.append(rel_p)

    def within(p: Path) -> bool:
        if is_within_root(p, resolved_root):
            return True
        record_skip(p)
        return False

    def size_ok(p: Path) -> bool:
        if max_file_bytes <= 0:
            return True
        try:
            if p.stat().st_size > max_file_bytes:
                if skipped_large_files is not None:
                    try:
                        rel_p = p.relative_to(root).as_posix()
                    except ValueError:
                        rel_p = p.as_posix()
                    if rel_p not in skipped_large_files:
                        skipped_large_files.append(rel_p)
                return False
        except OSError:
            return True
        return True

    def collect_frontend_files(app_dir: Path) -> list[Path]:
        seen: set[Path] = set()
        found: list[Path] = []
        for sname in src_dir_names:
            sub = app_dir / sname
            if not ((sub.is_dir() or sub.is_symlink()) and within(sub) and sub.is_dir()):
                continue
            for ext in ("*.js", "*.ts", "*.vue", "*.jsx", "*.tsx", "*.mjs"):
                for p in sub.rglob(ext):
                    if p in seen:
                        continue
                    rel_parts = p.relative_to(app_dir).parts[:-1]
                    # src 等源码目录内只跳 node_modules 与隐藏目录；build/out/target/
                    # dist/coverage 可能是业务代码目录，静默跳过会整段漏审。
                    if any(part == "node_modules" or part.startswith(".") for part in rel_parts):
                        continue
                    if within(p) and size_ok(p):
                        seen.add(p)
                        found.append(p)
        return sorted(found)

    for dirpath, dirnames, filenames in os.walk(root):
        d = Path(dirpath)
        rel = d.relative_to(root).as_posix()
        rel = "" if rel == "." else rel
        kept_dirs: list[str] = []
        for x in sorted(dirnames):
            # src 树内的 build/out/dist 等可能是业务目录，不按产物目录剪枝。
            in_src_tree = "src" in rel.split("/")
            if (x in SKIP_DIRS and not (in_src_tree and x not in ("node_modules",))) \
                    or x.startswith(".") or _excluded(f"{rel}/{x}".lstrip("/"), excludes):
                if skipped_dirs is not None and x in ("build", "out", "dist", "coverage"):
                    # 产物名目录被剪枝且内含源码文件时留痕，避免静默漏审。
                    sub_dir = d / x
                    try:
                        has_source = any(
                            p.suffix in (".java", ".js", ".ts", ".vue", ".jsx", ".tsx")
                            for p in list(sub_dir.rglob("*"))[:200]
                            if p.is_file()
                        )
                    except OSError:
                        has_source = False
                    if has_source:
                        rel_skip = f"{rel}/{x}".lstrip("/")
                        if rel_skip not in skipped_dirs:
                            skipped_dirs.append(rel_skip)
                continue
            sub = d / x
            if sub.is_symlink() and not is_within_root(sub, resolved_root):
                record_skip(sub)
                continue
            kept_dirs.append(x)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            fp = d / fname
            rel_f = f"{rel}/{fname}".lstrip("/")
            if fp.is_symlink() and not _excluded(rel_f, excludes) and not is_within_root(fp, resolved_root):
                record_skip(fp)

        res = d / "src" / "main" / "resources"
        java = d / "src" / "main" / "java"
        res_ok = (res.is_dir() or res.is_symlink()) and within(res) and res.is_dir()
        java_ok = (java.is_dir() or java.is_symlink()) and within(java) and java.is_dir()
        pom = d / "pom.xml"
        has_pom = "pom.xml" in filenames and within(pom) and pom.exists()
        if res_ok or java_ok or has_pom:
            # pom.xml 同样受文件大小上限约束，超限留痕而非整文件读入内存
            pom_text = (pom.read_text(encoding="utf-8", errors="replace")
                        if has_pom and size_ok(pom) else "")
            jfiles = [p for p in sorted(java.rglob("*.java")) if within(p) and size_ok(p)] if java_ok else []
            modules.append(Module(d, rel, pom_text, res, jfiles))
        if "package.json" in filenames and within(d / "package.json") and size_ok(d / "package.json"):
            try:
                pkg = json.loads((d / "package.json").read_text(encoding="utf-8", errors="replace"))
            except (json.JSONDecodeError, OSError):
                pkg = {}
            if not isinstance(pkg, dict):
                pkg = {}
            raw_deps = pkg.get("dependencies")
            raw_dev_deps = pkg.get("devDependencies")
            deps: dict[str, str] = {
                str(k): str(v)
                for src in (raw_deps, raw_dev_deps) if isinstance(src, dict)
                for k, v in src.items()
            }
            direct_fe = "vue" in deps or "axios" in deps
            if direct_fe:
                hoisted_frontend_roots.append((d, deps))
            hoisted_deps: dict = {}
            for anc_dir, anc_deps in hoisted_frontend_roots:
                if d != anc_dir and d.is_relative_to(anc_dir):
                    hoisted_deps.update(anc_deps)
            merged_deps = {**hoisted_deps, **deps}
            is_workspace_root = bool(pkg.get("workspaces"))
            if direct_fe or ("vue" in merged_deps or "axios" in merged_deps):
                files = collect_frontend_files(d)
                # monorepo 根 package.json 若仅用于提升依赖（无自身源码），不建空前端节点；子包有源码或非 workspace 根正常纳入
                if (direct_fe and (not is_workspace_root or files)) or (not direct_fe and files):
                    envs = sorted(p for p in d.iterdir() if p.name.startswith(".env") and within(p) and p.is_file())
                    pkg_name = pkg.get("name")
                    fronts.append(FrontendApp(
                        d, rel,
                        pkg_name if isinstance(pkg_name, str) and pkg_name else d.name,
                        merged_deps, files, envs,
                    ))
    return modules, fronts


def _strip_ns(root: ET.Element) -> None:
    for el in root.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]


def _line_of(text: str, needle: str) -> int:
    i = text.find(needle)
    return text.count("\n", 0, i) + 1 if i >= 0 else 0


def detect_versions(root: Path, modules: list[Module]) -> VersionInfo:
    from .maven import MavenIndex
    return MavenIndex(modules).summary()


def has_dep(pom_text: str, artifact: str) -> bool:
    """检查 pom.xml 的有效 <dependencies> 中是否声明指定 artifactId（排除注释、dependencyManagement、exclusions 与 test scope）。"""
    if not pom_text or not pom_text.strip():
        return False
    try:
        doc = ET.fromstring(pom_text)
        _strip_ns(doc)
        for dep in doc.findall("dependencies/dependency"):
            scope = (dep.findtext("scope") or "compile").strip()
            if scope == "test":
                continue
            art = (dep.findtext("artifactId") or "").strip()
            if art == artifact:
                return True
        return False
    except ET.ParseError:
        # 仅在 POM 无法解析为 XML 时做保守回退：剥离注释、dependencyManagement 和 exclusions
        cleaned = re.sub(r"<!--.*?-->", "", pom_text, flags=re.S)
        cleaned = re.sub(r"<dependencyManagement\b.*?</dependencyManagement>", "", cleaned, flags=re.S)
        cleaned = re.sub(r"<exclusions\b.*?</exclusions>", "", cleaned, flags=re.S)
        return f"<artifactId>{artifact}</artifactId>" in cleaned.replace(" ", "")
