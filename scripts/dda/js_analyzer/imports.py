"""前端模块加载、import/export 解析、tsconfig/jsconfig 别名与 Vite 开发代理读取。"""
from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path
import re
from typing import Any

from ..javasrc import mask as strip_c_comments
from .state import AnalysisState
from .syntax import UNKNOWN, Env, Module, child, parse_source


class ModuleLoader:
    def __init__(
        self,
        state: AnalysisState,
        eval_value: Callable[[Any, Env, Module, str], Any],
        eval_statement: Callable[[Any, Env, Module], Any],
    ):
        self.state = state
        self._eval_value = eval_value
        self._eval_statement = eval_statement

    def load_proxy_rules(self) -> dict[str, Any]:
        """开发代理只在显式 development 模式应用；不运行配置文件。"""
        st = self.state
        if st.ctx.cfg.get("frontend_mode") not in ("development", "dev"):
            return {}
        for filename in ("vite.config.ts", "vite.config.js", "vite.config.mjs"):
            path = st.app.path / filename
            if not path.exists() or not path.resolve().is_relative_to(st.ctx.root):
                continue
            mod = self.module(path)
            config = mod.exports.get("default", UNKNOWN)
            if isinstance(config, dict):
                server = config.get("server", {})
                return server.get("proxy", {}) if isinstance(server, dict) else {}
        return {}

    def load_aliases(self) -> dict[str, Path]:
        st = self.state
        aliases: dict[str, Path] = {}
        for name in ("tsconfig.json", "jsconfig.json"):
            p = st.app.path / name
            if p.exists() and p.resolve().is_relative_to(st.ctx.root):
                try:
                    raw_text = p.read_text(encoding="utf-8")
                    no_comments, _ = strip_c_comments(raw_text)
                    cleaned = re.sub(r",(\s*[}\]])", r"\1", no_comments)
                    data = json.loads(cleaned)
                    base = st.app.path / data.get("compilerOptions", {}).get(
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
                    st.gap(
                        None,
                        None,
                        "IMPORT_CONFIG",
                        f"{name} 无法静态解析，路径别名待核对",
                    )
        # Vite resolve.alias（不执行配置文件，文本级解析常见写法）
        for name in ("vite.config.ts", "vite.config.js", "vite.config.mjs"):
            p = st.app.path / name
            if not (p.exists() and p.resolve().is_relative_to(st.ctx.root)):
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if "alias" not in text:
                continue
            found = False
            patterns = (
                # '@': path.resolve(__dirname, 'src') / path.join(__dirname, './src')
                r"""['"]([^'"]+)['"]\s*:\s*path\.(?:resolve|join)\(\s*__dirname\s*,\s*['"]([^'"]+)['"]""",
                # '@': fileURLToPath(new URL('./src', import.meta.url))
                r"""['"]([^'"]+)['"]\s*:\s*fileURLToPath\(\s*new URL\(\s*['"]([^'"]+)['"]""",
                # '@': './src' 或 '/src'
                r"""['"]([^'"]+)['"]\s*:\s*['"](\.[^'"]*|/[^'"]*)['"]""",
                # { find: '@', replacement: path.resolve(__dirname, 'src') }
                r"""find\s*:\s*['"]([^'"]+)['"]\s*,\s*replacement\s*:\s*path\.(?:resolve|join)\(\s*__dirname\s*,\s*['"]([^'"]+)['"]""",
            )
            for pat in patterns:
                for m in re.finditer(pat, text):
                    key, target = m.group(1), m.group(2)
                    aliases.setdefault(key, (st.app.path / target.lstrip("/")).resolve())
                    found = True
            if not found:
                st.gap(None, None, "IMPORT_CONFIG",
                       f"{name} 含 resolve.alias 但无法静态解析，路径别名待核对")
        return aliases

    def module(self, path: Path) -> Module:
        st = self.state
        path = path.resolve()
        if path in st.modules:
            mod = st.modules[path]
            if mod.loading:
                st.gap(
                    mod,
                    mod.tree.root_node,
                    "DYNAMIC_CODE",
                    "循环模块导入，相关符号无法证明",
                )
            return mod
        src, tree = parse_source(st.parsers, path)
        env = Env()
        # 兼容全局 axios 脚本；显式 import 的词法绑定会覆盖。
        env["axios"] = ("builtin", "axios")
        env["axiosRetry"] = ("builtin", "axiosRetry")
        mod = Module(path, src, tree, env)
        st.modules[path] = mod
        if tree.root_node.has_error:
            st.gap(
                mod, tree.root_node, "PARSE_ERROR", f"{path.name}: JS/TS 语法解析不完整"
            )
        self.load(mod)
        return mod

    def resolve_module(self, mod: Module, spec: Any) -> Any:
        st = self.state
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
                    for key, val in sorted(st.aliases.items(), key=lambda kv: -len(kv[0]))
                    if spec == key or spec.startswith(key.rstrip("/") + "/") or spec.startswith(key)
                ),
                None,
            )
            if hit is None:
                if spec.startswith(("@/", "~/")):
                    st.gap(mod, mod.tree.root_node, "UNRESOLVED_IMPORT",
                           f"本地导入 {spec} 的路径别名无法解析")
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
            if p.is_file() and p.resolve().is_relative_to(st.ctx.root):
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
        st.gap(
            mod, mod.tree.root_node, "UNRESOLVED_IMPORT", f"本地导入 {spec} 无法解析"
        )
        return UNKNOWN

    def load(self, mod: Module) -> None:
        st = self.state
        if mod.loaded or mod.loading:
            return
        mod.loading = True
        for n in mod.tree.root_node.named_children:
            if n.type == "import_statement":
                spec = self._eval_value(child(n, "source"), mod.env, mod, "")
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
                                st.gap(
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
                                if isinstance(imported, tuple)
                                and imported[0] == "builtin"
                                else UNKNOWN
                            )
                        else:
                            for field_node in item.named_children:
                                name = mod.text(child(field_node, "name"))
                                local = mod.text(child(field_node, "alias")) or name
                                mod.env[local] = (
                                    imported.exports.get(name, UNKNOWN)
                                    if isinstance(imported, Module)
                                    else imported
                                )
                                if (
                                    isinstance(imported, Module)
                                    and name not in imported.exports
                                ):
                                    st.gap(
                                        mod,
                                        field_node,
                                        "UNRESOLVED_IMPORT",
                                        f"导入 {spec} 的 {name} 导出不存在或无法求值",
                                    )
        for n in mod.tree.root_node.named_children:
            declaration = child(n, "declaration") if n.type == "export_statement" else n
            if declaration and declaration.type == "function_declaration":
                name = mod.text(child(declaration, "name"))
                mod.env[name] = st.make_function(declaration, mod.env, mod, name)
        for n in mod.tree.root_node.named_children:
            if n.type == "function_declaration":
                continue
            self._eval_statement(n, mod.env, mod)
        mod.loading, mod.loaded = False, True
