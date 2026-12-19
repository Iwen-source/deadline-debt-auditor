"""发现：Maven 模块、Spring 服务、网关、Vue 前端、Spring Boot/Cloud 版本。"""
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


def walk(root: Path, excludes: list[str]) -> tuple[list[Module], list[FrontendApp]]:
    modules: list[Module] = []
    fronts: list[FrontendApp] = []
    for dirpath, dirnames, filenames in os.walk(root):
        d = Path(dirpath)
        rel = d.relative_to(root).as_posix()
        rel = "" if rel == "." else rel
        dirnames[:] = sorted(x for x in dirnames if x not in SKIP_DIRS and not x.startswith(".")
                             and not _excluded(f"{rel}/{x}".lstrip("/"), excludes))
        res = d / "src" / "main" / "resources"
        java = d / "src" / "main" / "java"
        if res.is_dir() or java.is_dir():
            pom = d / "pom.xml"
            pom_text = pom.read_text(encoding="utf-8", errors="replace") if pom.exists() else ""
            jfiles = sorted(java.rglob("*.java")) if java.is_dir() else []
            modules.append(Module(d, rel, pom_text, res, jfiles))
        if "package.json" in filenames:
            try:
                pkg = json.loads((d / "package.json").read_text(encoding="utf-8", errors="replace"))
            except (json.JSONDecodeError, OSError):
                pkg = {}
            deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
            if "vue" in deps or "axios" in deps:
                src = d / "src"
                files = []
                if src.is_dir():
                    for ext in ("*.js", "*.ts", "*.vue", "*.jsx", "*.tsx", "*.mjs"):
                        files.extend(p for p in src.rglob(ext) if "node_modules" not in p.parts)
                envs = sorted(p for p in d.iterdir() if p.is_file() and p.name.startswith(".env"))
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
    vi = VersionInfo()
    poms = []
    rp = root / "pom.xml"
    if rp.exists():
        poms.append((rp, rp.read_text(encoding="utf-8", errors="replace")))
    poms += [(m.path / "pom.xml", m.pom_text) for m in modules if m.pom_text]
    props: dict[str, str] = {}
    parsed = []
    for p, text in poms:
        try:
            x = ET.fromstring(text)
        except ET.ParseError:
            continue
        _strip_ns(x)
        parsed.append((p, text, x))
        pr = x.find("properties")
        if pr is not None:
            for c in pr:
                if isinstance(c.tag, str) and c.text:
                    props.setdefault(c.tag, c.text.strip())

    def res(v: str | None) -> str | None:
        if not v:
            return v
        for _ in range(5):
            m = re.search(r"\$\{([^}]+)\}", v)
            if not m or m.group(1) not in props:
                break
            v = v.replace(m.group(0), props[m.group(1)])
        return v

    for p, text, x in parsed:
        rel = p.relative_to(root).as_posix()
        par = x.find("parent")
        if par is not None and (par.findtext("artifactId") or "") in ("spring-boot-starter-parent", "spring-boot-dependencies"):
            if not vi.spring_boot:
                vi.spring_boot = res(par.findtext("version"))
                vi.evidence.append(Evidence(rel, _line_of(text, "spring-boot-starter-parent"), "spring-boot", vi.spring_boot or ""))
        for dep in x.iter("dependency"):
            aid = dep.findtext("artifactId") or ""
            ver = res(dep.findtext("version"))
            if aid == "spring-boot-dependencies" and not vi.spring_boot:
                vi.spring_boot = ver
                vi.evidence.append(Evidence(rel, _line_of(text, aid), "spring-boot", ver or ""))
            elif aid == "spring-cloud-dependencies" and not vi.spring_cloud:
                vi.spring_cloud = ver
                vi.evidence.append(Evidence(rel, _line_of(text, aid), "spring-cloud", ver or ""))
            elif aid == "spring-cloud-alibaba-dependencies" and not vi.spring_cloud_alibaba:
                vi.spring_cloud_alibaba = ver
                vi.evidence.append(Evidence(rel, _line_of(text, aid), "spring-cloud-alibaba", ver or ""))
    if not vi.spring_boot:
        for k in ("spring-boot.version", "spring.boot.version"):
            if k in props:
                vi.spring_boot = props[k]
    return vi


def has_dep(pom_text: str, artifact: str) -> bool:
    return f"<artifactId>{artifact}</artifactId>" in pom_text.replace(" ", "")
