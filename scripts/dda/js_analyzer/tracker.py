"""前端语句/表达式有限解释与请求封装调用跟踪。"""
from __future__ import annotations

import json
import math
import re

from ..interval import Interval
from .syntax import (
    UNKNOWN,
    Env,
    Function,
    Instance,
    Module,
    Unknown,
    arithmetic,
    child,
    union,
)


class TrackerMixin:
    def default_instance(self, mod):
        if self.global_axios_instance is None:
            instance = Instance(mod, "axios", {}, mod.tree.root_node)
            self.global_axios_instance = instance
            self.instances.append(instance)
        self.default_instances[mod.path] = self.global_axios_instance
        return self.global_axios_instance

    def function(self, node, env, mod, name=""):
        f = Function(
            node, mod, env, name or mod.text(child(node, "name")) or "<callback>"
        )
        self.functions.append(f)
        return f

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
            if isinstance(condition, (bool, int, float, str)) and not (
                isinstance(condition, float) and math.isnan(condition)
            ):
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
            body = child(n, "body")
            finalizer = child(n, "finalizer")
            repeated = self._detect_callback_retry_targets(body, handler, env, mod)
            if repeated:
                rp = self.retry_policy(2, handler, env, mod, "callback-retry")
                state = {"triggered": False}
                self.callback_retry_hooks.append((repeated, rp, state))
                result = self.statement(body, env, mod)
                self.callback_retry_hooks.pop()
                if not state["triggered"]:
                    local = Env(env)
                    local[mod.text(child(handler, "parameter"))] = UNKNOWN
                    self.statement(child(handler, "body"), local, mod)
                if finalizer:
                    self.statement(finalizer, env, mod)
                return result
            result = self.statement(body, env, mod)
            if handler:
                local = Env(env)
                local[mod.text(child(handler, "parameter"))] = UNKNOWN
                self.statement(child(handler, "body"), local, mod)
            if finalizer:
                self.statement(finalizer, env, mod)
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
            num_s = text.replace("_", "")
            try:
                if re.fullmatch(r"(?:0[xX][0-9a-fA-F]+|0[bB][01]+|0[oO][0-7]+|\d+)", num_s):
                    return int(num_s, 0)
                val = float(num_s)
                return int(val) if math.isfinite(val) and val.is_integer() and "." not in num_s and "e" not in num_s.lower() else val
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
                if not isinstance(val, (str, int, float)) or isinstance(val, bool):
                    return UNKNOWN
                if isinstance(val, float) and math.isfinite(val) and val.is_integer():
                    out += str(int(val))
                else:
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
                op_node = n.child_by_field_name("operator")
                operator = mod.text(op_node) if op_node else mod.text(n.children[1])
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
            cfg_dict = (
                args[0]
                if (args and isinstance(args[0], dict))
                else ({} if not args else {"*": UNKNOWN})
            )
            inst = Instance(
                mod,
                name or "default",
                cfg_dict,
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
            self._handle_axios_retry_call(n, args, args_node, env, mod)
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
            self._handle_interceptor_retry_call(n, fn, args, env, mod)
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
            if not args:
                return UNKNOWN
            if all(isinstance(a, (int, float)) and not isinstance(a, bool) for a in args):
                return (min if text.endswith("min") else max)(args)
            known = [a for a in args if isinstance(a, (int, float)) and not isinstance(a, bool)]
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
