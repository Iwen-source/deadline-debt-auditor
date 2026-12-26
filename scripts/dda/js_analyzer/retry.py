"""前端重试识别：axios-retry、自定义拦截器、有界循环重试、一次重调回调与定时器退避。"""
from __future__ import annotations

from collections.abc import Callable
import json
import math
from typing import Any

from ..interval import Interval
from ..model import RetryPolicy, SourceKind
from .state import AnalysisState
from .syntax import (
    UNKNOWN,
    Env,
    Function,
    Instance,
    Module,
    child,
    descendants,
    function_params,
)


class RetryAnalyzer:
    def __init__(
        self,
        state: AnalysisState,
        eval_value: Callable[[Any, Env, Module, str], Any],
        eval_statement: Callable[[Any, Env, Module], Any],
    ):
        self.state = state
        self._eval_value = eval_value
        self._eval_statement = eval_statement

    def detect_callback_retry_targets(
        self, body: Any, handler: Any, env: Env, mod: Module
    ) -> set[str]:
        """识别 try/catch 中同参重调的高阶回调，避免普通降级或 UI helper 误报。"""
        if not handler:
            return set()
        try_calls: dict[str, set[str]] = {}
        for c in descendants(body):
            if c.type == "call_expression":
                target = child(c, "function")
                name = mod.text(target)
                if target.type == "identifier" and isinstance(env.get(name), Function):
                    args_text = mod.text(child(c, "arguments")).strip()
                    try_calls.setdefault(name, set()).add(args_text)
        if not try_calls:
            return set()
        catch_calls: dict[str, set[str]] = {}
        for c in descendants(handler):
            if c.type == "call_expression":
                target = child(c, "function")
                name = mod.text(target)
                if target.type == "identifier" and name in try_calls:
                    args_text = mod.text(child(c, "arguments")).strip()
                    catch_calls.setdefault(name, set()).add(args_text)
        repeated: set[str] = set()
        for name, c_args in catch_calls.items():
            # 同一回调以相同参数（或均无参）重调才视为重试；明显不同参数视为降级调用
            if try_calls[name] & c_args:
                repeated.add(name)
        return repeated

    def handle_axios_retry_call(
        self, n: Any, args: list[Any], args_node: Any, env: Env, mod: Module
    ) -> None:
        st = self.state
        if args and args[0] == ("builtin", "axios"):
            args[0] = st.default_instance(mod)
        if args and isinstance(args[0], Instance):
            from ..extractors.frontend_axios import _parse_axios_retry

            inst = args[0]
            raw = mod.text(args_node)[1:-1]
            if len(args) > 1 and isinstance(args[1], dict):
                raw = inst.name + "," + self.render_config(args[1])
            constants = {
                k: (
                    str(v).lower() if isinstance(v, bool) else str(v),
                    st.evidence(mod, n, k),
                )
                for k, v in env.items()
                if isinstance(v, (str, int, float, bool))
            }
            rp = _parse_axios_retry(
                st.ctx, raw, st.evidence(mod, n, "axios-retry"), constants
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
                st.gap(
                    mod,
                    n,
                    "DYNAMIC_RETRY",
                    "axios-retry shouldResetTimeout 无法静态求值",
                )
        else:
            st.gap(
                mod,
                n,
                "DYNAMIC_RETRY",
                f"axios-retry 目标实例无法解析: {mod.text(args_node)}",
            )

    def handle_interceptor_retry_call(
        self, n: Any, fn: Any, args: list[Any], env: Env, mod: Module
    ) -> None:
        st = self.state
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
            ev = st.evidence(mod, n, "custom interceptor retry")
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
                    order=15,
                    conditions=["拦截器重新发出请求，终止和错误条件需核对"],
                )
            )
            st.gap(
                mod,
                n,
                "DYNAMIC_RETRY",
                "自定义响应拦截器重新发送请求，次数与条件无法证明",
            )

    def retry_policy(
        self,
        attempts: int | None,
        node: Any,
        env: Env,
        mod: Module,
        mechanism: str,
    ) -> RetryPolicy:
        st = self.state
        ev = st.evidence(mod, node, mechanism)
        conditions = [
            "停止重试条件: " + mod.text(child(c, "condition")).strip("()")
            for c in descendants(node)
            if c.type == "if_statement"
        ]
        delays: list[Interval] = []
        # 捕获局部退避变量；调用仅检查 await 的参数，不执行等待。
        local = Env(env)
        for c in descendants(node):
            if c.type in ("lexical_declaration", "variable_declaration"):
                self._eval_statement(c, local, mod)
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
                st.gap(mod, node, "DYNAMIC_RETRY", "重试等待无法静态求值")
        if attempts is None:
            st.gap(mod, node, "DYNAMIC_RETRY", "循环重试次数或终止条件无法证明")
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
            order=5,
            conditions=conditions,
        )

    def delay_bound(self, call: Any, env: Env, mod: Module) -> Interval | None:
        """只有可追踪到定时器的等待才解释为退避，不按函数名或首参数猜。"""
        target = self._eval_value(child(call, "function"), env, mod, "")
        args = child(call, "arguments").named_children
        local = Env(env)
        owner = mod
        nodes: list[Any] = [call]
        if isinstance(target, Function):
            owner = target.module
            local = Env(target.env)
            for i, param in enumerate(function_params(target)):
                key = owner.text(
                    child(param, "left") or child(param, "pattern") or param
                )
                local[key] = (
                    self._eval_value(args[i], env, mod, "")
                    if i < len(args)
                    else UNKNOWN
                )
            body = child(target.node, "body")
            if body is not None:
                for stmt in body.named_children:
                    if stmt.type in ("lexical_declaration", "variable_declaration"):
                        self._eval_statement(stmt, local, owner)
            nodes = list(descendants(body)) if body is not None else []
        bounds: list[Interval] = []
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
                value = self._eval_value(arguments[1], local, owner, "")
                if isinstance(value, (int, float)) and value >= 0:
                    bounds.append(Interval.exact(float(value)))
                elif isinstance(value, Interval):
                    bounds.append(value)
        if not bounds:
            return None
        return Interval(min(b.lo for b in bounds), max(b.hi for b in bounds))

    def render_config(self, value: Any) -> str:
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
            return str(value[1])
        if isinstance(value, (str, bool, int, float)) or value is None:
            return json.dumps(value)
        return "DYNAMIC"

    def loop_policy(self, n: Any, env: Env, mod: Module) -> RetryPolicy | None:
        st = self.state
        handler = next((x for x in descendants(n) if x.type == "catch_clause"), None)
        if not handler:
            if any(x.type == "call_expression" for x in descendants(n)):
                st.gap(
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
            st.gap(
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
        count: int | None = None
        condition = child(n, "condition")
        if condition and condition.type == "binary_expression":
            left, right = child(condition, "left"), child(condition, "right")
            start = self._eval_value(left, env, mod, "")
            limit = self._eval_value(right, env, mod, "")
            op_node = condition.child_by_field_name("operator")
            op = mod.text(op_node) if op_node else mod.text(condition.children[1])
            update = child(n, "increment")
            same_counter = bool(
                update
                and mod.text(child(update, "argument") or child(update, "left"))
                == mod.text(left)
            )
            upd_op = update.child_by_field_name("operator") if update else None
            upd_op_text = (
                mod.text(upd_op)
                if upd_op
                else (
                    mod.text(update.children[1])
                    if update and len(update.children) > 1
                    else ""
                )
            )
            unit_increment = bool(
                update
                and (
                    ("++" in mod.text(update))
                    or (
                        update.type == "augmented_assignment_expression"
                        and upd_op_text == "+="
                        and self._eval_value(child(update, "right"), env, mod, "") == 1
                    )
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
