"""前端模块加载、import/export 解析、tsconfig/jsconfig 别名与 Vite 开发代理读取。"""
from __future__ import annotations

import json
import re
from pathlib import Path

from ..javasrc import mask as strip_c_comments
from .syntax import UNKNOWN, Env, Module, child


class ImportMixin:
    def _proxy_rules(self):
        """开发代理只在显式 development 模式应用；不运行配置文件。"""
        if self.ctx.cfg.get("frontend_mode") not in ("development", "dev"):
            return {}
        for filename in ("vite.config.ts", "vite.config.js", "vite.config.mjs"):
            path = self.app.path / filename
            if not path.exists() or not path.resolve().is_relative_to(self.ctx.root):
                continue
            mod = self.module(path)
            config = mod.exports.get("default", UNKNOWN)
            if isinstance(config, dict):
                server = config.get("server", {})
                return server.get("proxy", {}) if isinstance(server, dict) else {}
        return {}

    def _aliases(self):
        aliases = {}
        for name in ("tsconfig.json", "jsconfig.json"):
            p = self.app.path / name
            if p.exists() and p.resolve().is_relative_to(self.ctx.root):
                try:
                    raw_text = p.read_text(encoding="utf-8")
                    no_comments, _ = strip_c_comments(raw_text)
                    cleaned = re.sub(r",(\s*[}\]])", r"\1", no_comments)
                    data = json.loads(cleaned)
                    base = self.app.path / data.get("compilerOptions", {}).get(
                        "baseUrl", "."
                    )
                    for key, paths in (
                        data.get("compilerOptions", {}).get("paths", {}).items()
                    ):
                        if len(paths) == 1:
                            aliases[key.removesuffix("*")] = (
                                base / paths[0].removesuffix("*")
                            ).resolve()
                except (ValueError, OSError, TypeError):
                    self.gap(
                        None,
                        None,
                        "IMPORT_CONFIG",
                        f"{name} 无法静态解析，路径别名待核对",
                    )
        return aliases

    def module(self, path):
        path = path.resolve()
        if path in self.modules:
            mod = self.modules[path]
            if mod.loading:
                self.gap(
                    mod,
                    mod.tree.root_node,
                    "DYNAMIC_CODE",
                    "循环模块导入，相关符号无法证明",
                )
            return mod
        src, tree = self._parse_source(path)
        env = Env()
        # 兼容全局 axios 脚本；显式 import 的词法绑定会覆盖。
        env["axios"] = ("builtin", "axios")
        env["axiosRetry"] = ("builtin", "axiosRetry")
        mod = Module(path, src, tree, env)
        self.modules[path] = mod
        if tree.root_node.has_error:
            self.gap(
                mod, tree.root_node, "PARSE_ERROR", f"{path.name}: JS/TS 语法解析不完整"
            )
        self.load(mod)
        return mod

    def resolve_module(self, mod, spec):
        if spec in ("axios", "axios-retry"):
            return ("builtin", "axios" if spec == "axios" else "axiosRetry")
        if not isinstance(spec, str):
            return UNKNOWN
        if spec.startswith("."):
            target = (mod.path.parent / spec).resolve()
        else:
            hit = next(
                (
                    (key, val)
                    for key, val in self.aliases.items()
                    if spec.startswith(key)
                ),
                None,
            )
            if hit is None:
                return UNKNOWN
            target = Path(str(hit[1]) + "/" + spec[len(hit[0]) :])
        for p in (
            target,
            *(
                Path(str(target) + ext)
                for ext in (".ts", ".js", ".tsx", ".jsx", ".mjs", ".vue")
            ),
            *(
                target / ("index" + ext)
                for ext in (".ts", ".js", ".tsx", ".jsx", ".mjs")
            ),
        ):
            if p.is_file() and p.resolve().is_relative_to(self.ctx.root):
                if p.suffix not in (
                    ".js",
                    ".mjs",
                    ".cjs",
                    ".jsx",
                    ".ts",
                    ".tsx",
                    ".vue",
                ):
                    return UNKNOWN
                return self.module(p)
        self.gap(
            mod, mod.tree.root_node, "UNRESOLVED_IMPORT", f"本地导入 {spec} 无法解析"
        )
        return UNKNOWN

    def load(self, mod):
        if mod.loaded or mod.loading:
            return
        mod.loading = True
        for n in mod.tree.root_node.named_children:
            if n.type == "import_statement":
                spec = self.value(child(n, "source"), mod.env, mod)
                imported = self.resolve_module(mod, spec)
                clause = next(
                    (c for c in n.named_children if c.type == "import_clause"), None
                )
                if clause:
                    for item in clause.named_children:
                        if item.type == "identifier":
                            mod.env[mod.text(item)] = (
                                imported.exports.get("default", UNKNOWN)
                                if isinstance(imported, Module)
                                else imported
                            )
                            if (
                                isinstance(imported, Module)
                                and "default" not in imported.exports
                            ):
                                self.gap(
                                    mod,
                                    item,
                                    "UNRESOLVED_IMPORT",
                                    f"导入 {spec} 的 default 导出不存在或无法求值",
                                )
                        elif item.type == "namespace_import":
                            mod.env[mod.text(item.named_children[-1])] = (
                                imported.exports
                                if isinstance(imported, Module)
                                else imported
                                if isinstance(imported, tuple) and imported[0] == "builtin"
                                else UNKNOWN
                            )
                        else:
                            for field in item.named_children:
                                name = mod.text(child(field, "name"))
                                local = mod.text(child(field, "alias")) or name
                                mod.env[local] = (
                                    imported.exports.get(name, UNKNOWN)
                                    if isinstance(imported, Module)
                                    else imported
                                )
                                if (
                                    isinstance(imported, Module)
                                    and name not in imported.exports
                                ):
                                    self.gap(
                                        mod,
                                        field,
                                        "UNRESOLVED_IMPORT",
                                        f"导入 {spec} 的 {name} 导出不存在或无法求值",
                                    )
        for n in mod.tree.root_node.named_children:
            declaration = child(n, "declaration") if n.type == "export_statement" else n
            if declaration and declaration.type == "function_declaration":
                name = mod.text(child(declaration, "name"))
                mod.env[name] = self.function(declaration, mod.env, mod, name)
        for n in mod.tree.root_node.named_children:
            if n.type == "function_declaration":
                continue
            self.statement(n, mod.env, mod)
        mod.loading, mod.loaded = False, True
