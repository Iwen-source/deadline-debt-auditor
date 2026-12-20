"""使用 Tree-sitter 的前端符号索引与有限解释；从不执行目标项目代码。"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from .interval import Interval
from .model import (
    Edge,
    Endpoint,
    Evidence,
    Node,
    RetryPolicy,
    SourceKind,
    TimeValue,
    TimeoutPolicy,
    Unresolved,
    stable_id,
)


class Unknown:
    def __repr__(self):
        return "UNKNOWN"


UNKNOWN = Unknown()


class Env(dict):
    def __init__(self, parent=None):
        super().__init__()
        self.parent = parent

    def get(self, key, default=UNKNOWN):
        return dict.get(
            self,
            key,
            self.parent.get(key, default) if self.parent is not None else default,
        )

    def assign(self, key, value):
        if key in self or self.parent is None:
            self[key] = value
        else:
            self.parent.assign(key, value)

    def snapshot(self):
        def clone(value):
            if isinstance(value, dict):
                return {k: clone(v) for k, v in value.items()}
            if isinstance(value, list):
                return [clone(v) for v in value]
            return value

        result = self.parent.snapshot() if self.parent is not None else Env()
        result.update({k: clone(v) for k, v in self.items()})
        return result


@dataclass
class Function:
    node: object
    module: object
    env: Env
    name: str


@dataclass
class Instance:
    module: object
    name: str
    config: dict
    node: object
    retries: list = field(default_factory=list)
    reset: bool | None = True
    used: bool = False
    gaps: list[str] = field(default_factory=list)


@dataclass
class Module:
    path: Path
    source: bytes
    tree: object
    env: Env
    exports: dict = field(default_factory=dict)
    loading: bool = False
    loaded: bool = False

    def text(self, node):
        return (
            self.source[node.start_byte : node.end_byte].decode("utf-8") if node else ""
        )


def descendants(node):
    yield node
    for child in node.named_children:
        yield from descendants(child)


def child(node, name):
    return node.child_by_field_name(name) if node else None


def union(a, b):
    if a == b:
        return a
    if all(
        isinstance(v, (int, float, Interval)) and not isinstance(v, bool)
        for v in (a, b)
    ):
        x = a if isinstance(a, Interval) else Interval.exact(a)
        y = b if isinstance(b, Interval) else Interval.exact(b)
        return Interval(min(x.lo, y.lo), max(x.hi, y.hi))
    return UNKNOWN


def arithmetic(a, b, operator):
    if isinstance(a, Interval) or isinstance(b, Interval):
        if not all(isinstance(v, (Interval, int, float)) for v in (a, b)):
            return UNKNOWN
        x = a if isinstance(a, Interval) else Interval.exact(a)
        y = b if isinstance(b, Interval) else Interval.exact(b)
        return x + y if operator == "+" else x.mul(y) if operator == "*" else UNKNOWN
    try:
        return {
            "+": lambda: a + b,
            "-": lambda: a - b,
            "*": lambda: a * b,
            "/": lambda: a / b,
        }.get(operator, lambda: UNKNOWN)()
    except (TypeError, ZeroDivisionError):
        return UNKNOWN


class FrontendAnalyzer:
    def __init__(self, ctx, app, env_values):
        from tree_sitter import Language, Parser
        import tree_sitter_javascript as js
        import tree_sitter_typescript as ts

        self.parsers = {
            "js": Parser(Language(js.language())),
            "ts": Parser(Language(ts.language_typescript())),
            "tsx": Parser(Language(ts.language_tsx())),
        }
        self.ctx, self.app, self.env_values = ctx, app, env_values
        self.modules = {}
        self.instances = []
        self.functions = []
        self.called = set()
        self.stack = []
        self.call_scopes = []
        self.call_evidence = []
        self.policies = []
        self.callback_retry_hooks = []
        self.context_gaps = []
        self.records = {}
        self.record_instances = {}
        self.request_count = 0
        self.steps = 0
        self.default_instances = {}
        self.aliases = self._aliases()
        self.proxy_rules = self._proxy_rules()

    def _proxy_rules(self):
        """开发代理只在显式 development 模式应用；不运行配置文件。"""
        if self.ctx.cfg.get("frontend_mode") not in ("development", "dev"):
            return {}
        for filename in ("vite.config.ts", "vite.config.js", "vite.config.mjs"):
            path = self.app.path / filename
            if not path.exists():
                continue
            mod = self.module(path)
            config = mod.exports.get("default", UNKNOWN)
            if isinstance(config, dict):
                server = config.get("server", {})
                return server.get("proxy", {}) if isinstance(server, dict) else {}
        return {}

    def default_instance(self, mod):
        if mod.path not in self.default_instances:
            instance = Instance(mod, "axios", {}, mod.tree.root_node)
            self.default_instances[mod.path] = instance
            self.instances.append(instance)
        return self.default_instances[mod.path]

    def _aliases(self):
        aliases = {}
        for name in ("tsconfig.json", "jsconfig.json"):
            p = self.app.path / name
            if p.exists():
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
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

    def evidence(self, mod, node, key, note=""):
        return self.ctx.ev(
            Evidence(
                mod.path.relative_to(self.ctx.root).as_posix(),
                node.start_point.row + 1,
                key,
                mod.text(node)[:180],
                note,
            )
        )

    def gap(self, mod, node, kind, message):
        ev = [self.evidence(mod, node, kind)] if mod and node else []
        self.ctx.unresolved.append(Unresolved(kind, message, ev, self.app.name))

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
        raw = path.read_text(encoding="utf-8", errors="replace")
        suffix = path.suffix
        if suffix == ".vue":
            # 仅提取 script 内容；字符均置为空白以保留行与列。
            matches = list(
                re.finditer(r"<script\b([^>]*)>([\s\S]*?)</script\s*>", raw, re.I)
            )
            masked = list(raw)
            for i, c in enumerate(masked):
                if c != "\n":
                    masked[i] = " "
            for m in matches:
                masked[m.start(2) : m.end(2)] = raw[m.start(2) : m.end(2)]
            raw = "".join(masked)
            suffix = (
                ".ts"
                if any(
                    re.search(r"lang\s*=\s*[\"\']tsx?[\"\']", m.group(1))
                    for m in matches
                )
                else ".js"
            )
        src = raw.encode("utf-8")
        parser = self.parsers[
            "tsx" if suffix == ".tsx" else "ts" if suffix == ".ts" else "js"
        ]
        tree = parser.parse(src)
        if (
            tree.root_node.has_error
            and suffix in (".js", ".jsx")
            and any(
                node.type.startswith("jsx_") for node in descendants(tree.root_node)
            )
        ):
            # TSX 语法也覆盖 JSX，兼容 JS grammar 对 class 等 JSX 属性的解析缺口。
            jsx_tree = self.parsers["tsx"].parse(src)
            if not jsx_tree.root_node.has_error:
                tree = jsx_tree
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
            *(target / ("index" + ext) for ext in (".ts", ".js")),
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

    def function(self, node, env, mod, name=""):
        f = Function(
            node, mod, env, name or mod.text(child(node, "name")) or "<callback>"
        )
        self.functions.append(f)
        return f

    def params(self, f):
        p = child(f.node, "parameters")
        return (
            p.named_children
            if p
            else [child(f.node, "parameter")] if child(f.node, "parameter") else []
        )

    def source_identity(self, mod, node):
        """语法位置身份不包含字节偏移、行号或预算字面量。"""
        address = []
        current = node
        while current.parent is not None:
            siblings = [n for n in current.parent.named_children if n.type != "comment"]
            address.append(
                str(
                    next(
                        i
                        for i, sibling in enumerate(siblings)
                        if sibling.id == current.id
                    )
                )
            )
            current = current.parent
        file = mod.path.relative_to(self.ctx.root).as_posix()
        return f"{file}:{node.type}:{'.'.join(reversed(address))}"

    def invoke(self, f, args, callsite=None, callsite_evidence=None):
        key = (str(f.module.path), f.node.start_byte)
        self.called.add(key)
        if len(self.stack) >= 12 or key in self.stack:
            self.gap(
                f.module, f.node, "DYNAMIC_CODE", f"函数 {f.name} 递归或超过分析深度"
            )
            return UNKNOWN
        self.stack.append(key)
        self.call_scopes.append(callsite or self.source_identity(f.module, f.node))
        self.call_evidence.append(callsite_evidence)
        env = Env(f.env)
        for i, param in enumerate(self.params(f)):
            name_node = child(param, "left") or child(param, "pattern") or param
            if name_node.type in ("required_parameter", "optional_parameter"):
                name_node = child(name_node, "pattern") or name_node.named_children[0]
            default = child(param, "right") or child(param, "value")
            env[f.module.text(name_node)] = (
                args[i]
                if i < len(args)
                else self.value(default, env, f.module) if default else UNKNOWN
            )
        result = self.statement(child(f.node, "body"), env, f.module)
        self.stack.pop()
        self.call_scopes.pop()
        self.call_evidence.pop()
        return result

    def statement(self, n, env, mod):
        if n is None:
            return UNKNOWN
        typ = n.type
        if typ in ("program", "statement_block"):
            if typ == "statement_block":
                env = Env(env)
            result = UNKNOWN
            for c in n.named_children:
                if c.type in ("function_declaration", "generator_function_declaration"):
                    env[mod.text(child(c, "name"))] = self.function(c, env, mod)
            for c in n.named_children:
                if c.type not in (
                    "function_declaration",
                    "generator_function_declaration",
                ):
                    value = self.statement(c, env, mod)
                    if c.type == "return_statement":
                        result = value
                        break
            return result
        if typ in (
            "import_statement",
            "comment",
            "type_alias_declaration",
            "interface_declaration",
        ):
            return UNKNOWN
        if typ == "export_statement":
            src = child(n, "source")
            imported = (
                self.resolve_module(mod, self.value(src, env, mod)) if src else None
            )
            clause = next(
                (c for c in n.named_children if c.type == "export_clause"), None
            )
            if clause:
                for item in clause.named_children:
                    name = mod.text(child(item, "name"))
                    alias = mod.text(child(item, "alias")) or name
                    mod.exports[alias] = (
                        imported.exports.get(name, UNKNOWN)
                        if isinstance(imported, Module)
                        else env.get(name)
                    )
            else:
                decl = child(n, "declaration") or child(n, "value")
                if decl:
                    if decl.type == "function_declaration":
                        name = mod.text(child(decl, "name"))
                        val = env.get(name)
                        if not isinstance(val, Function):
                            val = self.function(decl, env, mod)
                            env[name] = val
                    else:
                        val = self.statement(decl, env, mod)
                    if re.match(r"export\s+default\b", mod.text(n)):
                        mod.exports["default"] = val
                    elif decl.type in ("lexical_declaration", "variable_declaration"):
                        for item in decl.named_children:
                            name = mod.text(child(item, "name"))
                            mod.exports[name] = env.get(name)
                    else:
                        mod.exports[mod.text(child(decl, "name"))] = val
                elif isinstance(imported, Module):
                    mod.exports.update(imported.exports)
            return UNKNOWN
        if typ in ("lexical_declaration", "variable_declaration"):
            value = UNKNOWN
            for d in n.named_children:
                name = mod.text(child(d, "name"))
                value = self.value(child(d, "value"), env, mod, name)
                env[name] = value
            return value
        if typ in ("function_declaration", "generator_function_declaration"):
            name = mod.text(child(n, "name"))
            value = self.function(n, env, mod, name)
            env[name] = value
            return value
        if typ in ("expression_statement", "return_statement", "throw_statement"):
            return (
                self.value(n.named_children[0], env, mod)
                if n.named_children
                else UNKNOWN
            )
        if typ == "if_statement":
            condition = self.value(child(n, "condition"), env, mod)
            if isinstance(condition, (bool, int, str)):
                return self.statement(
                    child(n, "consequence") if condition else child(n, "alternative"),
                    env,
                    mod,
                )
            left_env, right_env = env.snapshot(), env.snapshot()
            a = self.statement(child(n, "consequence"), left_env, mod)
            b = self.statement(child(n, "alternative"), right_env, mod)
            for key in env.snapshot():
                env.assign(key, union(left_env.get(key), right_env.get(key)))
            return union(a, b)
        if typ in (
            "for_statement",
            "while_statement",
            "do_statement",
            "for_in_statement",
        ):
            local = Env(env)
            self.statement(child(n, "initializer"), local, mod)
            rp = self.loop_policy(n, local, mod)
            if rp:
                self.policies.append(rp)
            else:
                self.context_gaps.append("循环中的调用次数和控制流未纳入重试模型")
            result = self.statement(child(n, "body"), local, mod)
            if rp:
                self.policies.pop()
            else:
                self.context_gaps.pop()
            return result
        if typ == "try_statement":
            handler = child(n, "handler")
            # 只有 try/catch 均调用同一高阶回调（且该回调本身发起请求、非不同参数降级）时，
            # 才仅对该回调的调用点挂载 callback-retry，避免普通 try/catch 本地降级/UI helper 误报。
            body = child(n, "body")
            try_calls: dict[str, set[str]] = {}
            if handler:
                for c in descendants(body):
                    if c.type == "call_expression":
                        target = child(c, "function")
                        name = mod.text(target)
                        if target.type == "identifier" and isinstance(
                            env.get(name), Function
                        ):
                            args_text = mod.text(child(c, "arguments")).strip()
                            try_calls.setdefault(name, set()).add(args_text)
            repeated = set()
            if handler and try_calls:
                catch_calls: dict[str, set[str]] = {}
                for c in descendants(handler):
                    if c.type == "call_expression":
                        target = child(c, "function")
                        name = mod.text(target)
                        if target.type == "identifier" and name in try_calls:
                            args_text = mod.text(child(c, "arguments")).strip()
                            catch_calls.setdefault(name, set()).add(args_text)
                for name, c_args in catch_calls.items():
                    t_args = try_calls[name]
                    # 同一回调以相同参数（或均无参）重调才视为重试；明显不同参数视为降级调用
                    if t_args & c_args:
                        repeated.add(name)
            if repeated:
                rp = self.retry_policy(2, handler, env, mod, "callback-retry")
                state = {"triggered": False}
                self.callback_retry_hooks.append((repeated, rp, state))
                result = self.statement(body, env, mod)
                self.callback_retry_hooks.pop()
                if state["triggered"]:
                    return result
                local = Env(env)
                local[mod.text(child(handler, "parameter"))] = UNKNOWN
                self.statement(child(handler, "body"), local, mod)
                return result
            result = self.statement(body, env, mod)
            if handler:
                local = Env(env)
                local[mod.text(child(handler, "parameter"))] = UNKNOWN
                self.statement(child(handler, "body"), local, mod)
            return result
        if typ in ("else_clause", "finally_clause"):
            return self.statement(n.named_children[-1], env, mod)
        return self.value(n, env, mod)

    def value(self, n, env, mod, name=""):
        if n is None:
            return UNKNOWN
        self.steps += 1
        if self.steps > 200000:
            if self.steps == 200001:
                self.gap(mod, n, "DYNAMIC_CODE", "前端分析达到操作数上限")
            return UNKNOWN
        typ, text = n.type, mod.text(n)
        if typ in (
            "identifier",
            "property_identifier",
            "shorthand_property_identifier",
        ):
            return env.get(text)
        if typ == "number":
            try:
                return float(text.replace("_", ""))
            except ValueError:
                return UNKNOWN
        if typ in ("true", "false"):
            return typ == "true"
        if typ in ("null", "undefined"):
            return None
        if typ == "string":
            try:
                return (
                    json.loads(text)
                    if text.startswith('"')
                    else text[1:-1].replace("\\'", "'")
                )
            except ValueError:
                return UNKNOWN
        if typ == "template_string":
            out = ""
            for c in n.named_children:
                val = (
                    self.value(c.named_children[0], env, mod)
                    if c.type == "template_substitution"
                    else mod.text(c)
                )
                if not isinstance(val, (str, int, float)):
                    return UNKNOWN
                out += str(val)
            return out
        if typ in (
            "parenthesized_expression",
            "await_expression",
            "as_expression",
            "satisfies_expression",
            "non_null_expression",
        ):
            return self.value(n.named_children[0], env, mod)
        if typ in ("arrow_function", "function_expression", "method_definition"):
            return self.function(n, env, mod, name)
        if typ == "object":
            result = {}
            for p in n.named_children:
                if p.type == "pair":
                    key = child(p, "key")
                    k = (
                        self.value(key, env, mod)
                        if key.type == "string"
                        else mod.text(key)
                    )
                    result[k] = self.value(child(p, "value"), env, mod, str(k))
                elif p.type == "spread_element":
                    spread = self.value(p.named_children[0], env, mod)
                    if isinstance(spread, dict):
                        result.update(spread)
                    else:
                        result = {k: UNKNOWN for k in result}
                        result["*"] = UNKNOWN
                elif p.type == "method_definition":
                    result[mod.text(child(p, "name"))] = self.function(p, env, mod)
                elif p.type == "shorthand_property_identifier":
                    result[mod.text(p)] = env.get(mod.text(p))
            return result
        if typ == "array":
            return [self.value(c, env, mod) for c in n.named_children]
        if typ in ("member_expression", "subscript_expression"):
            if text.startswith("import.meta.env.") or text.startswith("process.env."):
                return self.env_values.get(text.rsplit(".", 1)[-1], (None, None))[0]
            obj = self.value(child(n, "object"), env, mod)
            prop = child(n, "property")
            key = mod.text(prop) if prop else self.value(child(n, "index"), env, mod)
            if isinstance(obj, dict):
                return obj.get(key, obj.get("*", None))
            if obj == ("builtin", "axiosRetry"):
                return ("builtin", "axiosRetry." + str(key))
            if isinstance(obj, (list, str)) and key == "length":
                return len(obj)
            if isinstance(obj, list):
                if (
                    isinstance(key, (int, float))
                    and float(key).is_integer()
                    and 0 <= int(key) < len(obj)
                ):
                    return obj[int(key)]
                result = obj[0] if obj else UNKNOWN
                for item in obj[1:]:
                    result = union(result, item)
                return result
            return UNKNOWN
        if typ == "binary_expression":
            a = self.value(child(n, "left"), env, mod)
            op = n.child_by_field_name("operator")
            operator = mod.text(op) if op else mod.text(n.children[1])
            if operator in ("||", "??", "&&"):
                if isinstance(a, Unknown):
                    before = len(self.records)
                    self.context_gaps.append("请求受未知逻辑短路条件控制")
                    self.value(child(n, "right"), env, mod)
                    self.context_gaps.pop()
                    if len(self.records) > before:
                        self.gap(
                            mod, n, "DYNAMIC_CODE", "HTTP请求受未知逻辑短路条件控制"
                        )
                    return UNKNOWN
                if operator == "??":
                    return self.value(child(n, "right"), env, mod) if a is None else a
                return (
                    self.value(child(n, "right"), env, mod)
                    if (bool(a) if operator == "&&" else not bool(a))
                    else a
                )
            b = self.value(child(n, "right"), env, mod)
            if isinstance(a, Unknown) or isinstance(b, Unknown):
                return UNKNOWN
            if operator in ("+", "-", "*", "/"):
                return arithmetic(a, b, operator)
            try:
                return {
                    "+": lambda: a + b,
                    "-": lambda: a - b,
                    "*": lambda: a * b,
                    "/": lambda: a / b,
                    "<": lambda: a < b,
                    "<=": lambda: a <= b,
                    ">": lambda: a > b,
                    ">=": lambda: a >= b,
                    "===": lambda: a == b,
                    "!==": lambda: a != b,
                    "==": lambda: a == b,
                    "!=": lambda: a != b,
                }.get(operator, lambda: UNKNOWN)()
            except (TypeError, ZeroDivisionError):
                return UNKNOWN
        if typ == "ternary_expression":
            condition = self.value(child(n, "condition"), env, mod)
            if not isinstance(condition, Unknown):
                return self.value(
                    child(n, "consequence") if condition else child(n, "alternative"),
                    env,
                    mod,
                )
            return union(
                self.value(child(n, "consequence"), env, mod),
                self.value(child(n, "alternative"), env, mod),
            )
        if typ == "unary_expression":
            val = self.value(child(n, "argument"), env, mod)
            if isinstance(val, Unknown):
                return UNKNOWN
            if text.startswith("!"):
                return not bool(val)
            if text.startswith("-") and isinstance(val, (int, float)):
                return -val
            return UNKNOWN
        if typ in ("assignment_expression", "augmented_assignment_expression"):
            left = child(n, "left")
            right = self.value(child(n, "right"), env, mod)
            if typ == "augmented_assignment_expression":
                before = self.value(left, env, mod)
                operator = mod.text(n.children[1])
                right = arithmetic(before, right, operator[:-1])
            if left.type == "identifier":
                env.assign(mod.text(left), right)
            elif left.type == "member_expression":
                obj = self.value(child(left, "object"), env, mod)
                key = mod.text(child(left, "property"))
                if isinstance(obj, dict):
                    obj[key] = right
                # 动态实例配置改变不能当作仍然使用创建时的值。
                target = mod.text(left).split(".")[0]
                inst = env.get(target)
                if isinstance(inst, Instance) and ".defaults." in mod.text(left):
                    inst.config[key] = right
                    inst.gaps.append("运行时修改实例默认配置，具体执行顺序需核对")
                    self.gap(mod, n, "DYNAMIC_CODE", inst.gaps[-1])
                elif inst == ("builtin", "axios") and ".defaults." in mod.text(left):
                    self.default_instance(mod).config[key] = right
            return right
        if typ == "call_expression":
            return self.call(n, env, mod, name)
        # 不支持的表达式仍查看嵌套调用，保留其请求事实。
        for c in n.named_children:
            if c.type not in ("type_annotation", "type_arguments"):
                self.value(c, env, mod)
        return UNKNOWN

    def call(self, n, env, mod, name):
        fn = child(n, "function")
        args_node = child(n, "arguments")
        args = (
            [self.value(a, env, mod) for a in args_node.named_children]
            if args_node
            else []
        )
        text = mod.text(fn)
        obj = (
            self.value(child(fn, "object"), env, mod)
            if fn.type == "member_expression"
            else None
        )
        prop = mod.text(child(fn, "property")) if fn.type == "member_expression" else ""
        target = (
            self.value(fn, env, mod)
            if fn.type != "member_expression"
            else obj.get(prop, UNKNOWN) if isinstance(obj, dict) else UNKNOWN
        )
        if prop in (
            "get",
            "post",
            "put",
            "delete",
            "patch",
            "head",
            "options",
            "request",
        ) and obj == ("builtin", "axios"):
            obj = self.default_instance(mod)
        if obj == ("builtin", "axios") and prop == "create":
            inst = Instance(
                mod,
                name or "default",
                args[0] if args and isinstance(args[0], dict) else {"*": UNKNOWN},
                n,
            )
            self.instances.append(inst)
            return inst
        if isinstance(obj, Instance) and prop in (
            "get",
            "post",
            "put",
            "delete",
            "patch",
            "head",
            "options",
            "request",
        ):
            if prop == "request":
                config = (
                    args[0] if args and isinstance(args[0], dict) else {"*": UNKNOWN}
                )
                url = config.get("url", UNKNOWN)
                method = config.get("method", "GET")
            else:
                index = 2 if prop in ("post", "put", "patch") else 1
                config = args[index] if len(args) > index else {}
                url, method = args[0] if args else UNKNOWN, prop.upper()
            self.request(obj, url, method, config, n, mod)
            return UNKNOWN
        if isinstance(target, Instance):
            config = args[0] if args and isinstance(args[0], dict) else {"*": UNKNOWN}
            self.request(
                target,
                config.get("url", UNKNOWN),
                config.get("method", "GET"),
                config,
                n,
                mod,
            )
            return UNKNOWN
        if target == ("builtin", "axiosRetry"):
            if args and args[0] == ("builtin", "axios"):
                args[0] = self.default_instance(mod)
            if args and isinstance(args[0], Instance):
                from .extractors.frontend_axios import _parse_axios_retry

                inst = args[0]
                raw = mod.text(args_node)[1:-1]
                if len(args) > 1 and isinstance(args[1], dict):
                    raw = inst.name + "," + self.render_config(args[1])
                constants = {
                    k: (
                        str(v).lower() if isinstance(v, bool) else str(v),
                        self.evidence(mod, n, k),
                    )
                    for k, v in env.items()
                    if isinstance(v, (str, int, float, bool))
                }
                rp = _parse_axios_retry(
                    self.ctx, raw, self.evidence(mod, n, "axios-retry"), constants
                )
                inst.retries.append(rp)
                opts = args[1] if len(args) > 1 else {}
                reset = (
                    opts.get("shouldResetTimeout", False)
                    if isinstance(opts, dict)
                    else UNKNOWN
                )
                inst.reset = reset if isinstance(reset, bool) else None
                if inst.reset is None:
                    self.gap(
                        mod,
                        n,
                        "DYNAMIC_RETRY",
                        "axios-retry shouldResetTimeout 无法静态求值",
                    )
            else:
                self.gap(
                    mod,
                    n,
                    "DYNAMIC_RETRY",
                    f"axios-retry 目标实例无法解析: {mod.text(args_node)}",
                )
            return UNKNOWN
        if isinstance(target, Function):
            matched_hook = None
            if fn.type == "identifier" and self.callback_retry_hooks:
                for hook in reversed(self.callback_retry_hooks):
                    if text in hook[0]:
                        matched_hook = hook
                        break
            if matched_hook is not None:
                before_reqs = self.request_count
                self.policies.append(matched_hook[1])
                try:
                    res = self.invoke(
                        target,
                        args,
                        self.source_identity(mod, n),
                        self.evidence(mod, n, "wrapper invocation"),
                    )
                finally:
                    self.policies.pop()
                if self.request_count > before_reqs:
                    matched_hook[2]["triggered"] = True
                return res
            return self.invoke(
                target,
                args,
                self.source_identity(mod, n),
                self.evidence(mod, n, "wrapper invocation"),
            )
        if text in ("defineConfig", "vite.defineConfig") and args:
            return args[0]
        if text.endswith(".interceptors.response.use"):
            root = fn
            while root and root.type == "member_expression":
                root = child(root, "object")
            instance = env.get(mod.text(root))
            callbacks = [arg for arg in args if isinstance(arg, Function)]
            if isinstance(instance, Instance) and any(
                c.type == "call_expression"
                and mod.text(child(c, "function"))
                in (instance.name, instance.name + ".request", "axios", "axios.request")
                for callback in callbacks
                for c in descendants(callback.node)
            ):
                ev = self.evidence(mod, n, "custom interceptor retry")
                instance.retries.append(
                    RetryPolicy(
                        "custom-interceptor",
                        Interval(1, float("inf")),
                        [Interval.unknown()],
                        False,
                        False,
                        None,
                        "LOW",
                        SourceKind.UNKNOWN,
                        [ev],
                        conditions=["拦截器重新发出请求，终止和错误条件需核对"],
                    )
                )
                self.gap(
                    mod,
                    n,
                    "DYNAMIC_RETRY",
                    "自定义响应拦截器重新发送请求，次数与条件无法证明",
                )
        if text == "Number":
            try:
                return float(args[0]) if args and args[0] is not None else float("nan")
            except (TypeError, ValueError):
                return UNKNOWN
        if text == "Number.isFinite":
            return (
                math.isfinite(args[0])
                if args and isinstance(args[0], (int, float))
                else UNKNOWN if args and isinstance(args[0], Unknown) else False
            )
        if text in ("Math.min", "Math.max"):
            if all(isinstance(a, (int, float)) for a in args):
                return (min if text.endswith("min") else max)(args)
            known = [a for a in args if isinstance(a, (int, float))]
            if known and text.endswith("min"):
                return Interval(0, max(0, min(known)))
            return UNKNOWN
        if isinstance(obj, str):
            if (
                prop in ("replace", "replaceAll")
                and len(args) >= 2
                and isinstance(args[1], str)
            ):
                pattern = mod.text(args_node.named_children[0])
                if pattern in (r"/\/$/", r"/\/+$/", r"/\/api$/"):
                    return re.sub(pattern[1 : pattern.rfind("/")], args[1], obj)
                if isinstance(args[0], str):
                    return obj.replace(args[0], args[1])
            if prop in ("trim", "toUpperCase", "toLowerCase"):
                return (
                    obj.strip()
                    if prop == "trim"
                    else obj.upper() if prop == "toUpperCase" else obj.lower()
                )
        return UNKNOWN

    def retry_policy(self, attempts, node, env, mod, mechanism):
        ev = self.evidence(mod, node, mechanism)
        conditions = [
            "停止重试条件: " + mod.text(child(c, "condition")).strip("()")
            for c in descendants(node)
            if c.type == "if_statement"
        ]
        delays = []
        # 捕获局部退避变量；调用仅检查 await 的参数，不执行等待。
        local = Env(env)
        for c in descendants(node):
            if c.type in ("lexical_declaration", "variable_declaration"):
                self.statement(c, local, mod)
            if (
                c.type == "await_expression"
                and c.named_children
                and c.named_children[0].type == "call_expression"
            ):
                call = c.named_children[0]
                arguments = child(call, "arguments")
                if arguments and arguments.named_children:
                    delay = self.delay_bound(call, local, mod)
                    if delay is not None:
                        delays.append(delay)
        if not delays:
            has_wait = any(c.type == "await_expression" for c in descendants(node))
            if has_wait:
                delays = [Interval.unknown()]
                self.gap(mod, node, "DYNAMIC_RETRY", "重试等待无法静态求值")
        if attempts is None:
            self.gap(mod, node, "DYNAMIC_RETRY", "循环重试次数或终止条件无法证明")
        return RetryPolicy(
            mechanism,
            Interval(1, attempts if attempts is not None else float("inf")),
            delays,
            False,
            False,
            None,
            "HIGH" if attempts else "LOW",
            SourceKind.CODE_LITERAL if attempts else SourceKind.UNKNOWN,
            [ev],
            conditions=conditions,
        )

    def delay_bound(self, call, env, mod):
        """只有可追踪到定时器的等待才解释为退避，不按函数名或首参数猜。"""
        target = self.value(child(call, "function"), env, mod)
        args = child(call, "arguments").named_children
        local = Env(env)
        owner = mod
        nodes = [call]
        if isinstance(target, Function):
            owner = target.module
            local = Env(target.env)
            for i, param in enumerate(self.params(target)):
                key = owner.text(
                    child(param, "left") or child(param, "pattern") or param
                )
                local[key] = self.value(args[i], env, mod) if i < len(args) else UNKNOWN
            nodes = list(descendants(child(target.node, "body")))
        bounds = []
        for node in nodes:
            if node.type != "call_expression":
                continue
            if owner.text(child(node, "function")) not in (
                "setTimeout",
                "window.setTimeout",
                "globalThis.setTimeout",
            ):
                continue
            arguments = child(node, "arguments").named_children
            if len(arguments) > 1:
                value = self.value(arguments[1], local, owner)
                if isinstance(value, (int, float)) and value >= 0:
                    bounds.append(Interval.exact(value))
                elif isinstance(value, Interval):
                    bounds.append(value)
        if not bounds:
            return None
        return Interval(min(b.lo for b in bounds), max(b.hi for b in bounds))

    def render_config(self, value):
        """仅将已解析配置传给既有 axios-retry 语义解释器，不求值代码字符串。"""
        if isinstance(value, dict):
            return (
                "{"
                + ",".join(
                    str(k) + ":" + self.render_config(v) for k, v in value.items()
                )
                + "}"
            )
        if isinstance(value, Function):
            return value.module.text(value.node)
        if isinstance(value, tuple) and value[0] == "builtin":
            return value[1]
        if isinstance(value, (str, bool, int, float)) or value is None:
            return json.dumps(value)
        return "DYNAMIC"

    def loop_policy(self, n, env, mod):
        handler = next((x for x in descendants(n) if x.type == "catch_clause"), None)
        if not handler:
            if any(x.type == "call_expression" for x in descendants(n)):
                self.gap(
                    mod,
                    n,
                    "DYNAMIC_RETRY",
                    "循环中的调用缺少可证明失败重试结构，重复次数待核对",
                )
            return None
        success_body = next(
            (child(x, "body") for x in descendants(n) if x.type == "try_statement"),
            None,
        )
        if not success_body or not any(
            x.type in ("return_statement", "break_statement")
            for x in descendants(success_body)
        ):
            self.gap(
                mod, n, "DYNAMIC_RETRY", "循环缺少成功后停止的结构，不能证明为失败重试"
            )
            return None
        # for...of / for...in 遍历候选列表（如候选 ID、多地址故障转移），每个元素只尝试一次，
        # 不是对同一请求的失败重试；除非循环变量仅用于 catch 退避等待而不传入 try 请求。
        if n.type == "for_in_statement":
            left_node = child(n, "left")
            iter_vars = {
                mod.text(x)
                for x in (descendants(left_node) if left_node else [])
                if x.type == "identifier"
            }
            used_in_try = any(
                x.type == "identifier" and mod.text(x) in iter_vars
                for x in descendants(success_body)
            )
            used_in_catch_await = any(
                c.type == "await_expression"
                and any(
                    x.type == "identifier" and mod.text(x) in iter_vars
                    for x in descendants(c)
                )
                for c in descendants(handler)
            )
            if used_in_try or not used_in_catch_await:
                return None
        count = None
        condition = child(n, "condition")
        if condition and condition.type == "binary_expression":
            left, right = child(condition, "left"), child(condition, "right")
            start, limit = self.value(left, env, mod), self.value(right, env, mod)
            op = mod.text(condition.children[1])
            update = child(n, "increment")
            same_counter = update and mod.text(
                child(update, "argument") or child(update, "left")
            ) == mod.text(left)
            unit_increment = update and (
                ("++" in mod.text(update))
                or (
                    update.type == "augmented_assignment_expression"
                    and mod.text(update.children[1]) == "+="
                    and self.value(child(update, "right"), env, mod) == 1
                )
            )
            if (
                isinstance(start, (int, float))
                and isinstance(limit, (int, float))
                and math.isfinite(limit)
                and same_counter
                and unit_increment
                and op in ("<", "<=")
            ):
                count = max(1, int(limit - start + (1 if op == "<=" else 0)))
            # 下标遍历候选数组（如 for (let i = 0; i < list.length; i++) { try { api(list[i]) } catch {} }）
            # 若 catch 无任何重试条件或等待，且循环变量被用于下标访问，视为候选遍历而非失败重试。
            if same_counter and left and left.type == "identifier":
                idx_name = mod.text(left)
                indexed_in_try = any(
                    x.type == "subscript_expression"
                    and any(
                        t.type == "identifier" and mod.text(t) == idx_name
                        for t in descendants(child(x, "index") or x)
                    )
                    for x in descendants(success_body)
                )
                catch_has_retry_signal = any(
                    x.type in ("if_statement", "await_expression")
                    for x in descendants(handler)
                )
                if indexed_in_try and not catch_has_retry_signal:
                    return None
        handler_body = child(handler, "body")
        if count is None and (not handler_body or not handler_body.named_children):
            return None
        return self.retry_policy(count, handler, env, mod, "loop-retry")

    def timeout(self, value, ev):
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and value >= 0
        ):
            self.ctx.unit_checks.append(("int_ms", value, ev))
            return TimeValue(
                Interval.unbounded() if value == 0 else Interval.exact(value),
                SourceKind.UNBOUNDED if value == 0 else SourceKind.EXPLICIT,
                [ev],
            )
        self.gap(None, None, "DYNAMIC_CODE", "请求 timeout 无法静态求值")
        return TimeValue(Interval.unknown(), SourceKind.UNKNOWN, [ev])

    def bind(self, url, ev):
        self.binding_evidence = [ev]
        mappings = self.ctx.cfg.get("frontend_targets", {})
        key = self.app.rel if self.app.rel in mappings else self.app.name
        rules = mappings.get(key, {})
        if isinstance(url, str):
            clean = url.split("?", 1)[0].split("#", 1)[0]
            hits = [
                (prefix, target)
                for prefix, target in rules.items()
                if clean == prefix.rstrip("/")
                or clean.startswith(prefix.rstrip("/") + "/")
            ]
            if hits:
                prefix, target = max(hits, key=lambda hit: len(hit[0]))
                services = [s for s in self.ctx.services.values() if s.name == target]
                if len(services) == 1:
                    source = self.ctx.cfg.get("_config_evidence")
                    file, line = (
                        source
                        if isinstance(source, (tuple, list)) and len(source) == 2
                        else (self.ctx.cfg.get("_config_source", ".dda.yml"), 1)
                    )
                    line = self.ctx.cfg.get("_config_lines", {}).get(
                        f"frontend_targets.{key}.{prefix}", line
                    )
                    evidence = self.ctx.ev(
                        Evidence(
                            str(file),
                            int(line),
                            "frontend_targets",
                            f"{key}: {prefix} -> {target}",
                            "用户显式提供的部署目标映射",
                        )
                    )
                    self.binding_evidence.append(evidence)
                    svc = services[0]
                    return (
                        svc.node_id,
                        "FE_GW" if svc.is_gateway else "FE_SVC",
                        "RESOLVED",
                    )
                self.gap(
                    None,
                    None,
                    "AMBIGUOUS_TARGET",
                    f"frontend_targets 的目标 {target} 不存在或不唯一",
                )
        status = "UNKNOWN"
        parsed = urlparse(url) if isinstance(url, str) else None
        candidates = []
        if parsed and parsed.hostname:
            host = parsed.hostname
            candidates = [
                s
                for s in self.ctx.services.values()
                if host == s.name
                or (host in ("localhost", "127.0.0.1", "::1") and s.port == parsed.port)
            ]
        if len(candidates) == 1:
            svc = candidates[0]
            return svc.node_id, "FE_GW" if svc.is_gateway else "FE_SVC", "RESOLVED"
        if len(candidates) > 1:
            status = "AMBIGUOUS"
        # 相对路径（如 /api/v1/auth-service/login）在未配置 frontend_targets 时，
        # 尝试匹配仓内 Spring Cloud Gateway 路由表中的具体 Path 谓词（不匹配过宽的 /** 根通配）。
        if (
            status == "UNKNOWN"
            and isinstance(url, str)
            and url.startswith("/")
            and not (parsed and parsed.hostname)
        ):
            clean_path = url.split("?", 1)[0].split("#", 1)[0]
            gw_hits = self._match_gateway_routes(clean_path)
            if len(gw_hits) == 1:
                gw_nid, route_ev = next(iter(gw_hits.items()))
                if route_ev is not None:
                    self.binding_evidence.append(route_ev)
                return gw_nid, "FE_GW", "INFERRED"
            if len(gw_hits) > 1:
                status = "AMBIGUOUS"
        origin = (
            f"{parsed.scheme}://{parsed.netloc}"
            if parsed and parsed.hostname
            else "unknown:" + ev.file
        )
        nid = "ext:" + origin
        self.ctx.graph.add_node(
            Node(
                nid,
                "EXT",
                origin,
                work=TimeValue(
                    Interval.unknown(), SourceKind.UNKNOWN, [ev], "未匹配仓内服务"
                ),
            )
        )
        if status == "AMBIGUOUS":
            msg = f"前端目标 {origin} 匹配到多个候选服务，无法唯一关联；请在 .dda.yml 的 frontend_targets.{self.app.name} 中显式指定目标服务"
        elif isinstance(url, str) and url.startswith("/"):
            clean_path = url.split("?", 1)[0].split("#", 1)[0]
            segs = [s for s in clean_path.split("/") if s]
            suggested_prefix = "/" + segs[0] if segs else "/"
            has_vite = any(
                (self.app.path / name).exists()
                for name in ("vite.config.ts", "vite.config.js", "vite.config.mjs")
            )
            dev_hint = "（或开发联调时传入 --frontend-mode development 读取 vite.config 代理）" if has_vite else ""
            msg = (
                f"前端相对路径 {clean_path} 未匹配仓内网关路由表，无法关联目标服务；"
                f"请在 .dda.yml 中配置 frontend_targets.{self.app.name}.{suggested_prefix}: <服务名>{dev_hint}"
            )
        else:
            msg = f"前端目标 {origin} 无法唯一关联仓内服务（动态或外部地址）；若指向仓内服务，请在 .dda.yml 的 frontend_targets.{self.app.name} 中显式映射"
        self.ctx.unresolved.append(
            Unresolved(
                "AMBIGUOUS_TARGET" if status == "AMBIGUOUS" else "UNMATCHED",
                msg,
                [ev],
                nid,
            )
        )
        return nid, "FE_SVC", status

    def _match_gateway_routes(self, clean_path: str) -> dict[str, Evidence | None]:
        """按仓内 Gateway 路由表的具体 Path 谓词匹配相对路径；拒绝 /** 或 / 根通配。"""
        from .chains import _path_matches

        matched: dict[str, Evidence | None] = {}
        for edge in self.ctx.graph.edges.values():
            if edge.kind != "GW_SVC":
                continue
            for ep in edge.endpoints:
                pattern = (ep.path or "").strip()
                if not pattern or pattern in ("/", "/*", "/**"):
                    continue
                # 至少包含一个非通配路径段，防止把任意路径盲目绑到网关
                concrete_segs = [
                    seg for seg in pattern.split("/")
                    if seg and not any(ch in seg for ch in ("*", "?", "{", "}"))
                ]
                if not concrete_segs:
                    continue
                if _path_matches(pattern, clean_path):
                    if edge.caller not in matched:
                        base_ev = edge.evidence[0] if edge.evidence else None
                        route_ev = (
                            self.ctx.ev(
                                Evidence(
                                    base_ev.file,
                                    base_ev.line,
                                    "gateway_route_match",
                                    f"Path={pattern} -> {edge.caller}",
                                    "由仓内网关路由表 Path 谓词唯一匹配（若生产反代改写路径，请在 .dda.yml frontend_targets 覆盖）",
                                )
                            )
                            if base_ev
                            else None
                        )
                        matched[edge.caller] = route_ev
                    break
        return matched

    def request(self, inst, url, method, config, node, mod):
        self.request_count += 1
        inst.used = True
        config = config if isinstance(config, dict) else {"*": UNKNOWN}
        merged = dict(inst.config)
        if "*" in merged:
            merged.setdefault("timeout", UNKNOWN)
            merged.setdefault("baseURL", UNKNOWN)
        if "*" in config:
            merged.update(timeout=UNKNOWN, baseURL=UNKNOWN)
        merged.update(config)
        base = merged.get("baseURL", "")
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            full = url
        elif isinstance(base, str) and isinstance(url, str):
            full = base.rstrip("/") + "/" + url.lstrip("/")
        else:
            full = UNKNOWN
        ev = self.evidence(mod, node, "http request")
        proxy_gap = ""
        if isinstance(full, str) and full.startswith("/") and self.proxy_rules:
            hits = [
                (prefix, rule)
                for prefix, rule in self.proxy_rules.items()
                if full.startswith(prefix)
            ]
            if hits:
                prefix, rule = max(hits, key=lambda item: len(item[0]))
                target = (
                    rule
                    if isinstance(rule, str)
                    else rule.get("target") if isinstance(rule, dict) else UNKNOWN
                )
                if isinstance(rule, dict) and "rewrite" in rule:
                    proxy_gap = "开发代理包含未解析 rewrite，目标路径待核对"
                    self.gap(mod, node, "DYNAMIC_CODE", proxy_gap)
                if isinstance(target, str):
                    full = target.rstrip("/") + full
        path = (
            urlparse(full).path
            if isinstance(full, str)
            else url if isinstance(url, str) else "UNKNOWN"
        )
        method = method.upper() if isinstance(method, str) else None
        tv = self.timeout(merged.get("timeout", 0), ev)
        invocation_evidence = [evidence for evidence in self.call_evidence if evidence]
        tv.evidence = list(dict.fromkeys([*tv.evidence, *invocation_evidence]))
        target, kind, status = self.bind(full, ev)
        retries = [*inst.retries, *self.policies]
        deadline = (
            tv
            if inst.reset is False
            else (
                TimeValue(Interval.unknown(), SourceKind.UNKNOWN, [ev])
                if inst.reset is None
                else None
            )
        )
        context = ">".join([*self.call_scopes, self.source_identity(mod, node)])
        scope = f'{context}:{method or "ANY"}:{path}'
        key = (
            scope,
            target,
            tv.interval.lo,
            tv.interval.hi,
            tuple((r.mechanism, r.attempts.lo, r.attempts.hi) for r in retries),
        )
        if key in self.records:
            self.records[key].analysis_gaps = list(
                dict.fromkeys([*self.records[key].analysis_gaps, *self.context_gaps])
            )
            return
        gaps = [*inst.gaps, *self.context_gaps]
        if proxy_gap:
            gaps.append(proxy_gap)
        edge = Edge(
            "fe:" + self.app.name + "->" + target + ":" + stable_id(scope),
            "fe:" + self.app.name,
            target,
            kind,
            inst.name,
            endpoints=[Endpoint(method, path, ev)],
            timeout=TimeoutPolicy(
                total_per_attempt=tv, total_deadline=deadline, label="timeout"
            ),
            retries=list(retries),
            evidence=list(
                dict.fromkeys(
                    [
                        self.evidence(inst.module, inst.node, "axios.create"),
                        ev,
                        *invocation_evidence,
                    ]
                )
            ),
            binding_status=status,
            binding_evidence=self.binding_evidence,
            request_scope=scope,
            analysis_gaps=gaps,
            retry_status=(
                "UNKNOWN" if any(r.attempts.has_inf for r in retries) else "KNOWN"
            ),
        )
        self.records[key] = edge
        self.record_instances[key] = inst

    def run(self):
        for path in self.app.src_files:
            try:
                self.module(path)
            except OSError:
                self.gap(None, None, "PARSE_ERROR", f"源码文件 {path.name} 无法读取")
        # 公共函数与框架回调可能由运行时调用，保留其请求；已被具体调用实例化的函数不再套缺省参数重复计算。
        index = 0
        while index < len(self.functions) and index < 3000:
            f = self.functions[index]
            index += 1
            if (str(f.module.path), f.node.start_byte) not in self.called:
                self.invoke(f, [])
        if index >= 3000:
            self.gap(None, None, "DYNAMIC_CODE", "前端函数分析数量达到上限")
        for inst in self.instances:
            if not inst.used:
                # 只声明客户端时仍提供配置盘点；关联不明会保持 partial。
                self.request(inst, UNKNOWN, None, {}, inst.node, inst.module)
        for key, edge in self.records.items():
            inst = self.record_instances[key]
            edge.analysis_gaps = list(dict.fromkeys([*edge.analysis_gaps, *inst.gaps]))
            self.ctx.graph.add_edge(edge)
        return {
            "requests": len(self.records),
            "resolved": sum(
                e.binding_status == "RESOLVED" for e in self.records.values()
            ),
            "unknown_targets": sum(
                e.binding_status != "RESOLVED" for e in self.records.values()
            ),
            "unknown_strategies": sum(
                bool(e.retry_status == "UNKNOWN" or e.analysis_gaps)
                for e in self.records.values()
            ),
        }
