"""前端语句执行、函数调用与请求封装跟踪。"""
from __future__ import annotations

from collections.abc import Callable
import math
import re
from typing import Any

from ..interval import Interval
from ..model import Evidence
from .binding import RequestBinder
from .expressions import ExpressionEvaluator
from .retry import RetryAnalyzer
from .state import AnalysisState
from .syntax import (
    UNKNOWN,
    Env,
    Function,
    Instance,
    Module,
    Unknown,
    child,
    function_params,
    union,
)

_HTTP_METHODS = frozenset(
    {"get", "post", "put", "delete", "patch", "head", "options", "request"}
)
_LOOP_TYPES = frozenset(
    {"for_statement", "while_statement", "do_statement", "for_in_statement"}
)
_IGNORED_STMT_TYPES = frozenset(
    {"import_statement", "comment", "type_alias_declaration", "interface_declaration"}
)


class ExecutionTracker:
    def __init__(
        self,
        state: AnalysisState,
        binder: RequestBinder,
    ):
        self.state = state
        self.binder = binder
        self.expressions = ExpressionEvaluator(state, self.call)
        self._resolve_module: Callable[[Module, Any], Any] | None = None
        self._retry: RetryAnalyzer | None = None

    def attach(
        self,
        resolve_module: Callable[[Module, Any], Any],
        retry: RetryAnalyzer,
    ) -> None:
        self._resolve_module = resolve_module
        self._retry = retry

    def value(self, n: Any, env: Env, mod: Module, name: str = "") -> Any:
        return self.expressions.eval_value(n, env, mod, name)

    def invoke(
        self,
        f: Function,
        args: list[Any],
        callsite: str | None = None,
        callsite_evidence: Evidence | None = None,
    ) -> Any:
        st = self.state
        key = (str(f.module.path), f.node.start_byte)
        st.called.add(key)
        if len(st.stack) >= 12 or key in st.stack:
            st.gap(
                f.module, f.node, "DYNAMIC_CODE", f"函数 {f.name} 递归或超过分析深度"
            )
            return UNKNOWN
        st.stack.append(key)
        st.call_scopes.append(callsite or st.source_identity(f.module, f.node))
        st.call_evidence.append(callsite_evidence)
        env = Env(f.env)
        for i, param in enumerate(function_params(f)):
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
        st.stack.pop()
        st.call_scopes.pop()
        st.call_evidence.pop()
        return result

    def statement(self, n: Any, env: Env, mod: Module) -> Any:
        if n is None:
            return UNKNOWN
        typ = n.type
        if typ in ("program", "statement_block"):
            return self._exec_block(n, env, mod, typ)
        if typ in _IGNORED_STMT_TYPES:
            return UNKNOWN
        if typ == "export_statement":
            return self._exec_export(n, env, mod)
        if typ in ("lexical_declaration", "variable_declaration"):
            val: Any = UNKNOWN
            for d in n.named_children:
                name = mod.text(child(d, "name"))
                val = self.value(child(d, "value"), env, mod, name)
                env[name] = val
            return val
        if typ in ("function_declaration", "generator_function_declaration"):
            name = mod.text(child(n, "name"))
            fn_val = self.state.make_function(n, env, mod, name)
            env[name] = fn_val
            return fn_val
        if typ in ("expression_statement", "return_statement", "throw_statement"):
            return (
                self.value(n.named_children[0], env, mod)
                if n.named_children
                else UNKNOWN
            )
        if typ == "if_statement":
            return self._exec_if(n, env, mod)
        if typ in _LOOP_TYPES:
            return self._exec_loop(n, env, mod)
        if typ == "try_statement":
            return self._exec_try(n, env, mod)
        if typ in ("else_clause", "finally_clause"):
            return self.statement(n.named_children[-1], env, mod)
        return self.value(n, env, mod)

    def _exec_block(self, n: Any, env: Env, mod: Module, typ: str) -> Any:
        if typ == "statement_block":
            env = Env(env)
        result: Any = UNKNOWN
        for c in n.named_children:
            if c.type in ("function_declaration", "generator_function_declaration"):
                env[mod.text(child(c, "name"))] = self.state.make_function(c, env, mod)
        for c in n.named_children:
            if c.type not in ("function_declaration", "generator_function_declaration"):
                val = self.statement(c, env, mod)
                if c.type == "return_statement":
                    result = val
                    break
        return result

    def _exec_export(self, n: Any, env: Env, mod: Module) -> Any:
        assert self._resolve_module is not None
        src = child(n, "source")
        imported = (
            self._resolve_module(mod, self.value(src, env, mod)) if src else None
        )
        clause = next((c for c in n.named_children if c.type == "export_clause"), None)
        if clause:
            for item in clause.named_children:
                name = mod.text(child(item, "name"))
                alias = mod.text(child(item, "alias")) or name
                mod.exports[alias] = (
                    imported.exports.get(name, UNKNOWN)
                    if isinstance(imported, Module)
                    else env.get(name)
                )
            return UNKNOWN
        decl = child(n, "declaration") or child(n, "value")
        if decl:
            if decl.type == "function_declaration":
                name = mod.text(child(decl, "name"))
                val = env.get(name)
                if not isinstance(val, Function):
                    val = self.state.make_function(decl, env, mod)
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

    def _exec_if(self, n: Any, env: Env, mod: Module) -> Any:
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

    def _exec_loop(self, n: Any, env: Env, mod: Module) -> Any:
        assert self._retry is not None
        st = self.state
        local = Env(env)
        self.statement(child(n, "initializer"), local, mod)
        rp = self._retry.loop_policy(n, local, mod)
        if rp:
            st.policies.append(rp)
        else:
            st.context_gaps.append("循环中的调用次数和控制流未纳入重试模型")
        result = self.statement(child(n, "body"), local, mod)
        if rp:
            st.policies.pop()
        else:
            st.context_gaps.pop()
        return result

    def _exec_try(self, n: Any, env: Env, mod: Module) -> Any:
        assert self._retry is not None
        st = self.state
        handler = child(n, "handler")
        body = child(n, "body")
        finalizer = child(n, "finalizer")
        repeated = self._retry.detect_callback_retry_targets(body, handler, env, mod)
        if repeated:
            rp = self._retry.retry_policy(2, handler, env, mod, "callback-retry")
            hook_state = {"triggered": False}
            st.callback_retry_hooks.append((repeated, rp, hook_state))
            result = self.statement(body, env, mod)
            st.callback_retry_hooks.pop()
            if not hook_state["triggered"]:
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

    def call(self, n: Any, env: Env, mod: Module, name: str) -> Any:
        assert self._retry is not None
        st = self.state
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
        if prop in _HTTP_METHODS and obj == ("builtin", "axios"):
            obj = st.default_instance(mod)
        if obj == ("builtin", "axios") and prop == "create":
            cfg_dict = (
                args[0]
                if (args and isinstance(args[0], dict))
                else ({} if not args else {"*": UNKNOWN})
            )
            # 真实 axios：create 在创建时合并全局 defaults，之后全局修改不影响已创建实例。
            global_cfg = (
                dict(st.global_axios_instance.config)
                if st.global_axios_instance is not None
                else {}
            )
            merged = {**global_cfg, **cfg_dict}
            inst = Instance(mod, name or "default", merged, n)
            st.instances.append(inst)
            return inst
        if target == ("builtin", "axios"):
            # 全局 axios 本体即默认实例：axios({method,url,...}) 与 axios(url, config)。
            inst = st.default_instance(mod)
            if args and isinstance(args[0], dict):
                config = args[0]
                self.binder.record_request(
                    inst,
                    config.get("url", UNKNOWN),
                    config.get("method", "GET"),
                    config,
                    n,
                    mod,
                )
            elif args and isinstance(args[0], str):
                config = args[1] if len(args) > 1 and isinstance(args[1], dict) else {}
                self.binder.record_request(
                    inst, args[0], config.get("method", "GET"), config, n, mod
                )
            else:
                self.binder.record_request(
                    inst, UNKNOWN, None, {"*": UNKNOWN}, n, mod
                )
            return UNKNOWN
        if isinstance(obj, Instance) and prop in _HTTP_METHODS:
            self._call_axios_method(obj, prop, args, n, mod)
            return UNKNOWN
        if isinstance(target, Instance):
            config = args[0] if args and isinstance(args[0], dict) else {"*": UNKNOWN}
            self.binder.record_request(
                target,
                config.get("url", UNKNOWN),
                config.get("method", "GET"),
                config,
                n,
                mod,
            )
            return UNKNOWN
        if target == ("builtin", "axiosRetry"):
            self._retry.handle_axios_retry_call(n, args, args_node, env, mod)
            return UNKNOWN
        if isinstance(target, Function):
            return self._call_function(target, fn, text, args, n, mod)
        if text in ("defineConfig", "vite.defineConfig") and args:
            return args[0]
        if text.endswith(".interceptors.response.use"):
            self._retry.handle_interceptor_retry_call(n, fn, args, env, mod)
        builtin_val = self._call_builtin_helper(text, args)
        if builtin_val is not None:
            return builtin_val
        if isinstance(obj, str):
            return self._call_string_method(obj, prop, args, args_node, mod)
        return UNKNOWN

    def _call_axios_method(
        self, inst: Instance, prop: str, args: list[Any], n: Any, mod: Module
    ) -> None:
        if prop == "request":
            config = args[0] if args and isinstance(args[0], dict) else {"*": UNKNOWN}
            url = config.get("url", UNKNOWN)
            method = config.get("method", "GET")
        else:
            index = 2 if prop in ("post", "put", "patch") else 1
            config = args[index] if len(args) > index else {}
            url, method = args[0] if args else UNKNOWN, prop.upper()
        self.binder.record_request(inst, url, method, config, n, mod)

    def _call_function(
        self,
        target: Function,
        fn: Any,
        text: str,
        args: list[Any],
        n: Any,
        mod: Module,
    ) -> Any:
        st = self.state
        matched_hook = None
        if fn.type == "identifier" and st.callback_retry_hooks:
            for hook in reversed(st.callback_retry_hooks):
                if text in hook[0]:
                    matched_hook = hook
                    break
        if matched_hook is not None:
            before_reqs = st.request_count
            st.policies.append(matched_hook[1])
            try:
                res = self.invoke(
                    target,
                    args,
                    st.source_identity(mod, n),
                    st.evidence(mod, n, "wrapper invocation"),
                )
            finally:
                st.policies.pop()
            if st.request_count > before_reqs:
                matched_hook[2]["triggered"] = True
            return res
        return self.invoke(
            target,
            args,
            st.source_identity(mod, n),
            st.evidence(mod, n, "wrapper invocation"),
        )

    @staticmethod
    def _call_builtin_helper(text: str, args: list[Any]) -> Any:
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
            if all(
                isinstance(a, (int, float)) and not isinstance(a, bool) for a in args
            ):
                return (min if text.endswith("min") else max)(args)
            known = [
                a
                for a in args
                if isinstance(a, (int, float)) and not isinstance(a, bool)
            ]
            if known and text.endswith("min"):
                return Interval(0, max(0, min(known)))
            return UNKNOWN
        return None

    @staticmethod
    def _call_string_method(
        obj: str, prop: str, args: list[Any], args_node: Any, mod: Module
    ) -> Any:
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
