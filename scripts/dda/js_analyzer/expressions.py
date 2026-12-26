"""前端 JS/TS 表达式有限求值器（从 Tracker 拆分，按表达式类别分派）。"""
from __future__ import annotations

from collections.abc import Callable
import json
import math
import re
from typing import Any

from .state import AnalysisState
from .syntax import (
    UNKNOWN,
    Env,
    Instance,
    Module,
    Unknown,
    arithmetic,
    child,
    union,
)

_UNWRAP_TYPES = frozenset(
    {
        "parenthesized_expression",
        "await_expression",
        "as_expression",
        "satisfies_expression",
        "non_null_expression",
    }
)
_FUNC_TYPES = frozenset({"arrow_function", "function_expression", "method_definition"})
_IDENT_TYPES = frozenset(
    {"identifier", "property_identifier", "shorthand_property_identifier"}
)
_INT_LITERAL_RE = re.compile(r"(?:0[xX][0-9a-fA-F]+|0[bB][01]+|0[oO][0-7]+|\d+)")


class ExpressionEvaluator:
    def __init__(
        self,
        state: AnalysisState,
        call_handler: Callable[[Any, Env, Module, str], Any],
    ):
        self.state = state
        self._call = call_handler

    def eval_value(self, n: Any, env: Env, mod: Module, name: str = "") -> Any:
        if n is None:
            return UNKNOWN
        st = self.state
        st.steps += 1
        if st.steps > 200000:
            if st.steps == 200001:
                st.gap(mod, n, "DYNAMIC_CODE", "前端分析达到操作数上限")
            return UNKNOWN
        typ, text = n.type, mod.text(n)
        if typ in _IDENT_TYPES:
            return env.get(text)
        if typ == "number":
            return self._eval_number(text)
        if typ in ("true", "false"):
            return typ == "true"
        if typ in ("null", "undefined"):
            return None
        if typ == "string":
            return self._eval_string(text)
        if typ == "template_string":
            return self._eval_template_string(n, env, mod)
        if typ in _UNWRAP_TYPES:
            return self.eval_value(n.named_children[0], env, mod)
        if typ in _FUNC_TYPES:
            return st.make_function(n, env, mod, name)
        if typ == "object":
            return self._eval_object(n, env, mod)
        if typ == "array":
            return [self.eval_value(c, env, mod) for c in n.named_children]
        if typ in ("member_expression", "subscript_expression"):
            return self._eval_member(n, env, mod, text)
        if typ == "binary_expression":
            return self._eval_binary(n, env, mod)
        if typ == "ternary_expression":
            return self._eval_ternary(n, env, mod)
        if typ == "unary_expression":
            return self._eval_unary(n, env, mod, text)
        if typ in ("assignment_expression", "augmented_assignment_expression"):
            return self._eval_assignment(n, env, mod, typ)
        if typ == "call_expression":
            return self._call(n, env, mod, name)
        # 不支持的表达式仍查看嵌套调用，保留其请求事实。
        for c in n.named_children:
            if c.type not in ("type_annotation", "type_arguments"):
                self.eval_value(c, env, mod)
        return UNKNOWN

    @staticmethod
    def _eval_number(text: str) -> Any:
        num_s = text.replace("_", "")
        try:
            if _INT_LITERAL_RE.fullmatch(num_s):
                return int(num_s, 0)
            val = float(num_s)
            if (
                math.isfinite(val)
                and val.is_integer()
                and "." not in num_s
                and "e" not in num_s.lower()
            ):
                return int(val)
            return val
        except ValueError:
            return UNKNOWN

    @staticmethod
    def _eval_string(text: str) -> Any:
        try:
            return (
                json.loads(text)
                if text.startswith('"')
                else text[1:-1].replace("\\'", "'")
            )
        except ValueError:
            return UNKNOWN

    def _eval_template_string(self, n: Any, env: Env, mod: Module) -> Any:
        out = ""
        for c in n.named_children:
            val = (
                self.eval_value(c.named_children[0], env, mod)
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

    def _eval_object(self, n: Any, env: Env, mod: Module) -> dict[Any, Any]:
        result: dict[Any, Any] = {}
        for p in n.named_children:
            if p.type == "pair":
                key = child(p, "key")
                k = (
                    self.eval_value(key, env, mod)
                    if key.type == "string"
                    else mod.text(key)
                )
                result[k] = self.eval_value(child(p, "value"), env, mod, str(k))
            elif p.type == "spread_element":
                spread = self.eval_value(p.named_children[0], env, mod)
                if isinstance(spread, dict):
                    result.update(spread)
                else:
                    result = {k: UNKNOWN for k in result}
                    result["*"] = UNKNOWN
            elif p.type == "method_definition":
                result[mod.text(child(p, "name"))] = self.state.make_function(
                    p, env, mod
                )
            elif p.type == "shorthand_property_identifier":
                result[mod.text(p)] = env.get(mod.text(p))
        return result

    def _eval_member(self, n: Any, env: Env, mod: Module, text: str) -> Any:
        if text.startswith("import.meta.env.") or text.startswith("process.env."):
            return self.state.env_values.get(text.rsplit(".", 1)[-1], (None, None))[0]
        obj = self.eval_value(child(n, "object"), env, mod)
        prop = child(n, "property")
        key = mod.text(prop) if prop else self.eval_value(child(n, "index"), env, mod)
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

    def _eval_binary(self, n: Any, env: Env, mod: Module) -> Any:
        st = self.state
        a = self.eval_value(child(n, "left"), env, mod)
        op = n.child_by_field_name("operator")
        operator = mod.text(op) if op else mod.text(n.children[1])
        if operator in ("||", "??", "&&"):
            if isinstance(a, Unknown):
                before = len(st.records)
                st.context_gaps.append("请求受未知逻辑短路条件控制")
                self.eval_value(child(n, "right"), env, mod)
                st.context_gaps.pop()
                if len(st.records) > before:
                    st.gap(mod, n, "DYNAMIC_CODE", "HTTP请求受未知逻辑短路条件控制")
                return UNKNOWN
            if operator == "??":
                return self.eval_value(child(n, "right"), env, mod) if a is None else a
            return (
                self.eval_value(child(n, "right"), env, mod)
                if (bool(a) if operator == "&&" else not bool(a))
                else a
            )
        b = self.eval_value(child(n, "right"), env, mod)
        if isinstance(a, Unknown) or isinstance(b, Unknown):
            return UNKNOWN
        if operator in ("+", "-", "*", "/"):
            return arithmetic(a, b, operator)
        try:
            ops: dict[str, Callable[[], Any]] = {
                "<": lambda: a < b,
                "<=": lambda: a <= b,
                ">": lambda: a > b,
                ">=": lambda: a >= b,
                "===": lambda: a == b,
                "!==": lambda: a != b,
                "==": lambda: a == b,
                "!=": lambda: a != b,
            }
            return ops.get(operator, lambda: UNKNOWN)()
        except (TypeError, ZeroDivisionError):
            return UNKNOWN

    def _eval_ternary(self, n: Any, env: Env, mod: Module) -> Any:
        condition = self.eval_value(child(n, "condition"), env, mod)
        if not isinstance(condition, Unknown):
            return self.eval_value(
                child(n, "consequence") if condition else child(n, "alternative"),
                env,
                mod,
            )
        return union(
            self.eval_value(child(n, "consequence"), env, mod),
            self.eval_value(child(n, "alternative"), env, mod),
        )

    def _eval_unary(self, n: Any, env: Env, mod: Module, text: str) -> Any:
        val = self.eval_value(child(n, "argument"), env, mod)
        if isinstance(val, Unknown):
            return UNKNOWN
        if text.startswith("!"):
            return not bool(val)
        if text.startswith("-") and isinstance(val, (int, float)):
            return -val
        return UNKNOWN

    def _eval_assignment(self, n: Any, env: Env, mod: Module, typ: str) -> Any:
        st = self.state
        left = child(n, "left")
        right = self.eval_value(child(n, "right"), env, mod)
        if typ == "augmented_assignment_expression":
            before = self.eval_value(left, env, mod)
            op_node = n.child_by_field_name("operator")
            operator = mod.text(op_node) if op_node else mod.text(n.children[1])
            right = arithmetic(before, right, operator[:-1])
        if left.type == "identifier":
            env.assign(mod.text(left), right)
        elif left.type == "member_expression":
            obj = self.eval_value(child(left, "object"), env, mod)
            key = mod.text(child(left, "property"))
            if isinstance(obj, dict):
                obj[key] = right
            # 动态实例配置改变不能当作仍然使用创建时的值。
            left_text = mod.text(left)
            target = left_text.split(".")[0]
            inst = env.get(target)
            if isinstance(inst, Instance) and ".defaults." in left_text:
                inst.config[key] = right
                inst.gaps.append("运行时修改实例默认配置，具体执行顺序需核对")
                st.gap(mod, n, "DYNAMIC_CODE", inst.gaps[-1])
            elif inst == ("builtin", "axios") and ".defaults." in left_text:
                st.default_instance(mod).config[key] = right
        return right
