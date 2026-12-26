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


def walk(
    root: Path,
    excludes: list[str],
    skipped_links: list[str] | None = None,
) -> tuple[list[Module], list[FrontendApp]]:
    modules: list[Module] = []
    fronts: list[FrontendApp] = []
    resolved_root = root.resolve()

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

    for dirpath, dirnames, filenames in os.walk(root):
        d = Path(dirpath)
        rel = d.relative_to(root).as_posix()
        rel = "" if rel == "." else rel
        kept_dirs: list[str] = []
        for x in sorted(dirnames):
            if x in SKIP_DIRS or x.startswith(".") or _excluded(f"{rel}/{x}".lstrip("/"), excludes):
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
            pom_text = pom.read_text(encoding="utf-8", errors="replace") if has_pom else ""
            jfiles = [p for p in sorted(java.rglob("*.java")) if within(p)] if java_ok else []
            modules.append(Module(d, rel, pom_text, res, jfiles))
        if "package.json" in filenames and within(d / "package.json"):
            try:
                pkg = json.loads((d / "package.json").read_text(encoding="utf-8", errors="replace"))
            except (json.JSONDecodeError, OSError):
                pkg = {}
            deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
            if "vue" in deps or "axios" in deps:
                src = d / "src"
                files = []
                src_ok = (src.is_dir() or src.is_symlink()) and within(src) and src.is_dir()
                if src_ok:
                    for ext in ("*.js", "*.ts", "*.vue", "*.jsx", "*.tsx", "*.mjs"):
                        files.extend(p for p in src.rglob(ext) if "node_modules" not in p.parts and within(p))
                envs = sorted(p for p in d.iterdir() if p.name.startswith(".env") and within(p) and p.is_file())
                fronts.append(FrontendApp(d, rel, pkg.get("name") or d.name, deps, sorted(files), envs))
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
