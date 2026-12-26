"""只读仓内 Maven 模型：父链、属性、实际依赖和逐模块版本。"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET

from .discover import Module, VersionInfo, _strip_ns, _line_of
from .model import Evidence


def substitute(value: str | None, props: dict[str, str]) -> str | None:
    if value is None:
        return None
    for _ in range(20):
        changed = re.sub(r"\$\{([^}]+)}", lambda m: props.get(m[1], m[0]), value)
        if changed == value:
            break
        value = changed
    return None if "${" in value else value.strip()


class MavenIndex:
    def __init__(self, modules: list[Module]):
        self.modules = {m.rel: m for m in modules}
        self.xml: dict[str, ET.Element] = {}
        self.parents: dict[str, str] = {}
        self.issues: list[tuple[str, str]] = []
        self._props: dict[str, dict[str, str]] = {}
        self._visible: dict[str, set[str]] = {}
        for m in modules:
            if not m.pom_text:
                continue
            try:
                doc = ET.fromstring(m.pom_text)
                _strip_ns(doc)
                self.xml[m.rel] = doc
            except ET.ParseError as err:
                self.issues.append((m.rel, f"POM解析失败: {err}"))
        by_path = {(m.path / "pom.xml").resolve(): m.rel for m in modules}
        for rel, doc in self.xml.items():
            if doc.find("profiles") is not None:
                self.issues.append((rel, "Maven profiles可能改变依赖或属性，当前仅解析基础模型"))
            parent = doc.find("parent")
            if parent is None:
                continue
            rp = parent.find("relativePath")
            if rp is not None and not (rp.text or "").strip():
                continue
            target = (self.modules[rel].path / ((rp.text or "").strip() if rp is not None else "../pom.xml")).resolve()
            if target.is_dir():
                target /= "pom.xml"
            candidate = by_path.get(target)
            if candidate in self.xml:
                other = self.xml[candidate]
                # relativePath只是候选，坐标冲突时不能继承同目录的另一个父项目。
                if all(not parent.findtext(key) or not self._raw_coord(other, key) or
                       parent.findtext(key) == self._raw_coord(other, key) or
                       "${" in (parent.findtext(key) or "") for key in ("groupId", "artifactId", "version")):
                    self.parents[rel] = candidate
                else:
                    self.issues.append((rel, "parent.relativePath 指向的POM坐标不匹配；未继承"))

    @staticmethod
    def _raw_coord(doc, key):
        return doc.findtext(key) or (doc.findtext(f"parent/{key}") if key != "artifactId" else None)

    def lineage(self, rel: str) -> list[str]:
        chain = []
        while rel in self.xml:
            if rel in chain:
                item = (rel, "Maven父链存在循环，未构造完整有效模型")
                if item not in self.issues:
                    self.issues.append(item)
                break
            chain.append(rel)
            rel = self.parents.get(rel, "\0")
        return chain

    def props(self, rel: str) -> dict[str, str]:
        if rel not in self._props:
            props = {}
            for item in reversed(self.lineage(rel)):
                doc = self.xml[item]
                group = doc.find("properties")
                if group is not None:
                    props.update({p.tag: p.text.strip() for p in group if p.text})
                for key in ("groupId", "artifactId", "version"):
                    value = self._raw_coord(doc, key)
                    if value:
                        props[f"project.{key}"] = value
                        props[f"pom.{key}"] = value
            self._props[rel] = props
        return self._props[rel]

    def coordinate(self, rel: str) -> tuple[str | None, str | None, str | None]:
        doc = self.xml[rel]
        p = self.props(rel)
        return (
            substitute(self._raw_coord(doc, "groupId"), p),
            substitute(self._raw_coord(doc, "artifactId"), p),
            substitute(self._raw_coord(doc, "version"), p),
        )

    def _managed_versions(
        self,
        rel: str,
        props: dict[str, str],
        seen: frozenset[str] = frozenset(),
    ) -> dict[tuple[str | None, str | None], str | None]:
        """收集依赖管理版本表，支持展开仓内 BOM（scope=import, type=pom）并防循环。"""
        if rel in seen or rel not in self.xml:
            return {}
        seen = seen | {rel}
        managed: dict[tuple[str | None, str | None], str | None] = {}
        for item in reversed(self.lineage(rel)):
            doc = self.xml[item]
            imported: dict[tuple[str | None, str | None], str | None] = {}
            direct: dict[tuple[str | None, str | None], str | None] = {}
            for dep in doc.findall("dependencyManagement/dependencies/dependency"):
                group = substitute(dep.findtext("groupId"), props)
                art = substitute(dep.findtext("artifactId"), props)
                ver = substitute(dep.findtext("version"), props)
                scope = substitute(dep.findtext("scope"), props)
                dtype = substitute(dep.findtext("type"), props)
                if scope == "import" and dtype == "pom":
                    coord = (group, art, ver)
                    if all(coord):
                        cands = [name for name in self.xml if self.coordinate(name) == coord]
                        if len(cands) == 1 and cands[0] not in seen:
                            bom_rel = cands[0]
                            bom_managed = self._managed_versions(bom_rel, self.props(bom_rel), seen)
                            for bk, bv in bom_managed.items():
                                imported.setdefault(bk, bv)
                else:
                    direct[(group, art)] = ver
            managed.update(imported)
            managed.update(direct)
        return managed

    def dependencies(self, rel: str):
        """返回实际基础依赖；management本身不激活依赖，子声明覆盖父声明。"""
        props = self.props(rel)
        managed = self._managed_versions(rel, props)
        declared = {}
        for item in reversed(self.lineage(rel)):
            doc = self.xml[item]
            for dep in doc.findall("dependencies/dependency"):
                key: tuple[str | None, str | None] = (
                    substitute(dep.findtext("groupId"), props),
                    substitute(dep.findtext("artifactId"), props),
                )
                declared[key] = dep
        for key, dep in declared.items():
            scope = substitute(dep.findtext("scope") or "compile", props)
            if scope == "test":
                continue
            if scope not in ("compile", "runtime", "provided", "system"):
                self.issues.append((rel, f"无法确定依赖 {key} 的scope: {scope}"))
                continue
            version = substitute(dep.findtext("version"), props) or managed.get(key)
            excludes = {tuple(substitute(x.findtext(k), props) for k in ("groupId", "artifactId"))
                        for x in dep.findall("exclusions/exclusion")}
            yield (*key, version), dep.findtext("optional") == "true", excludes, scope

    def visible(self, rel: str) -> set[str]:
        if rel in self._visible:
            return self._visible[rel]
        result = {rel}
        pending: list[tuple[str, frozenset[tuple[str | None, str | None]], int]] = [(rel, frozenset(), 0)]
        visited = set()
        while pending:
            current, excluded, depth = pending.pop()
            if (current, excluded) in visited:
                continue
            visited.add((current, excluded))
            for coord, optional, exclusions, scope in self.dependencies(current):
                if coord[:2] in excluded or (depth and (optional or scope == "provided")):
                    continue
                candidates = [name for name in self.xml if self.coordinate(name) == coord and all(coord)]
                if len(candidates) == 1:
                    child = candidates[0]
                    result.add(child)
                    pending.append((child, excluded | frozenset(exclusions), depth + 1))
                elif len(candidates) > 1:
                    self.issues.append((rel, f"仓内依赖坐标 {coord} 对应多个模块，未选择"))
                elif any(self.coordinate(name)[:2] == coord[:2] for name in self.xml):
                    self.issues.append((rel, f"仓内依赖 {coord} 版本缺失或不匹配，未假定可见"))
        self._visible[rel] = result
        return result

    def has_dependency(
        self,
        rel: str,
        artifact_ids: set[str] | frozenset[str],
        *,
        prefixes: tuple[str, ...] = (),
    ) -> bool:
        """沿有效依赖树（含父 POM 与仓内传递模块，忽略 dependencyManagement/exclusions/test）判断依赖是否启用。"""
        if rel not in self.xml:
            return False

        def _matches(art: str | None) -> bool:
            if not art:
                return False
            return art in artifact_ids or any(art.startswith(p) for p in prefixes)

        def _is_excluded(group: str | None, art: str | None, excluded: frozenset) -> bool:
            for eg, ea in excluded:
                g_ok = eg in (None, "*") or eg == group
                a_ok = ea in (None, "*") or ea == art
                if g_ok and a_ok:
                    return True
            return False

        pending: list[tuple[str, frozenset, int]] = [(rel, frozenset(), 0)]
        visited: set[tuple[str, frozenset]] = set()
        while pending:
            current, excluded, depth = pending.pop()
            if (current, excluded) in visited:
                continue
            visited.add((current, excluded))
            for coord, optional, exclusions, scope in self.dependencies(current):
                group, art = coord[0], coord[1]
                if _is_excluded(group, art, excluded) or (depth and (optional or scope == "provided")):
                    continue
                if _matches(art):
                    return True
                candidates = [name for name in self.xml if self.coordinate(name) == coord and all(coord)]
                if len(candidates) == 1:
                    pending.append((candidates[0], excluded | frozenset(exclusions), depth + 1))
        return False

    def versions(self, rel: str) -> VersionInfo:
        info = VersionInfo()
        props = self.props(rel)
        mappings = {"spring-boot-dependencies": "spring_boot", "spring-boot-starter-parent": "spring_boot",
                    "spring-cloud-dependencies": "spring_cloud", "spring-cloud-alibaba-dependencies": "spring_cloud_alibaba"}
        for item in self.lineage(rel):
            doc = self.xml[item]
            parent = doc.find("parent")
            declarations = ([parent] if parent is not None else []) + doc.findall("dependencyManagement/dependencies/dependency") + doc.findall("dependencies/dependency")
            for dep in declarations:
                artifact = dep.findtext("artifactId")
                if not artifact:
                    continue
                field = mappings.get(artifact)
                if field and getattr(info, field) is None:
                    value = substitute(dep.findtext("version"), props)
                    if value:
                        setattr(info, field, value)
                        mod = self.modules[item]
                        info.evidence.append(Evidence(f"{item}/pom.xml".lstrip("/"), _line_of(mod.pom_text, artifact), field, value))
        return info

    def summary(self) -> VersionInfo:
        infos = [self.versions(rel) for rel in self.xml]
        result = VersionInfo()
        for key in ("spring_boot", "spring_cloud", "spring_cloud_alibaba"):
            values = {getattr(info, key) for info in infos if getattr(info, key)}
            if len(values) == 1:
                setattr(result, key, values.pop())
        result.evidence = list({e.id: e for info in infos for e in info.evidence}.values())
        return result
