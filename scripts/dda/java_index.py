"""仓内 Java 类型及接收者索引。只绑定可由语法与模块依赖证明的关系。"""
from __future__ import annotations

import re
from typing import Any

from .javasrc import JavaFile, Member, ann, literal, split_top, parse_args
from .model import Evidence, Unresolved

Language: Any = None
Parser: Any = None
tree_sitter_java: Any = None
try:
    from tree_sitter import Language, Parser
    import tree_sitter_java
except ImportError:
    Parser = None


def descendants(node):
    yield node
    for child in node.named_children:
        yield from descendants(child)


class JavaIndex:
    def __init__(self, root, modules, maven):
        self.maven = maven
        self.files: dict[str, list[JavaFile]] = {}
        self.types: dict[str, list[Any]] = {}
        self.asts: dict[str, Any] = {}
        self.issues: list[tuple[str, str]] = []
        self.read_errors: dict[str, list[tuple[str, str]]] = {}
        self.constants: dict[str, list[Any]] = {}
        parser = Parser(Language(tree_sitter_java.language())) if Parser else None
        for module in modules:
            files = []
            for file in module.java_files:
                rel = file.relative_to(root).as_posix()
                try:
                    source = file.read_text(encoding="utf-8")
                except (OSError, UnicodeError) as err:
                    self.issues.append((rel, f"Java源码不可读: {err}"))
                    self.read_errors.setdefault(module.rel, []).append((rel, str(err)))
                    continue
                jf = JavaFile(source, rel)
                files.append(jf)
                if parser:
                    tree = parser.parse(source.encode("utf-8"))
                    self.asts[rel] = tree.root_node
                    if tree.root_node.has_error:
                        self.issues.append((rel, "Java语法解析不完整，无法证明的调用保持未知"))
                for member in jf.types():
                    self.types.setdefault(jf.qualified_name(member), []).append((module, jf, member))
            self.files[module.rel] = files
        for fqcn, entries in self.types.items():
            for module, jf, member in entries:
                ast = self.type_ast(jf, member)
                if ast is None:
                    continue
                for declaration in ast.child_by_field_name("body").named_children:
                    if declaration.type not in ("field_declaration", "constant_declaration"):
                        continue
                    if member.type_kind != "interface" and not re.search(r"\bstatic\s+final\b|\bfinal\s+static\b", self.text(declaration)):
                        continue
                    for var in declaration.named_children:
                        if var.type == "variable_declarator":
                            key = fqcn + "." + self.text(var.child_by_field_name("name"))
                            value = self.text(var.child_by_field_name("value"))
                            self.constants.setdefault(key, []).append((module, jf, member, value))

    def visible_types(self, module):
        visible = self.maven.visible(module.rel)
        return {name: [entry for entry in entries if entry[0].rel in visible]
                for name, entries in self.types.items()
                if any(entry[0].rel in visible for entry in entries)}

    def resolve(self, jf, name, visible):
        name = re.sub(r"<.*>|\[\]", "", name).strip()
        if name in visible:
            return name if len(visible[name]) == 1 else None
        imports = jf.imports
        explicit = [value for value in imports if value.rsplit(".", 1)[-1] == name]
        if explicit:
            candidates = set(explicit)
        elif f"{jf.package}.{name}".lstrip(".") in visible:
            candidates = {f"{jf.package}.{name}".lstrip(".")}
        else:
            candidates = {value[:-1] + name for value in imports if value.endswith(".*")}
        candidates = {c for c in candidates if c in visible and len(visible[c]) == 1}
        return next(iter(candidates)) if len(candidates) == 1 else None

    @staticmethod
    def text(node):
        return node.text.decode("utf-8") if node else ""

    def type_ast(self, jf, member):
        root = self.asts.get(jf.rel)
        if root is None or root.has_error:
            return None
        matches = [n for n in descendants(root) if n.type in ("class_declaration", "interface_declaration", "record_declaration", "annotation_type_declaration")
                   and self.text(n.child_by_field_name("name")) == member.name
                   and n.start_point.row + 1 <= member.line <= n.end_point.row + 1]
        return min(matches, key=lambda n: n.end_byte-n.start_byte) if matches else None

    def string_constant(self, jf, expression, visible, owner=None, seen=frozenset()):
        """只求值字面量、字符串拼接及可唯一定位的常量引用，不执行Java。"""
        expression = expression.strip()
        value = literal(expression)
        if value is not None:
            return value
        pieces = split_top(expression, "+")
        if len(pieces) > 1:
            values = [self.string_constant(jf, p, visible, owner, seen) for p in pieces]
            return "".join(values) if all(v is not None for v in values) else None
        if not re.fullmatch(r"[\w.]+", expression) or len(seen) > 20:
            return None
        if "." in expression:
            type_name, key = expression.rsplit(".", 1)
            fqcn = self.resolve(jf, type_name, visible)
            keys = [fqcn + "." + key] if fqcn else []
        else:
            keys = [owner + "." + expression] if owner else []
            keys += [name[:-1]+expression if name.endswith(".*") else name
                     for name in jf.static_imports if name.endswith(".*") or name.rsplit(".", 1)[-1] == expression]
        found = [(key, entry) for key in keys for entry in self.constants.get(key, [])
                 if any(module.rel == entry[0].rel for module, _, _ in visible.get(key.rsplit(".", 1)[0], []))]
        if len(found) != 1 or found[0][0] in seen:
            return None
        key, (_, source, member, raw) = found[0]
        return self.string_constant(source, raw, visible, source.qualified_name(member), seen | {key})

    def receiver_fields(self, jf, member, visible):
        """返回字段名→(全限定类型, 注入证据)。不把任意同名变量认成Feign。"""
        ast = self.type_ast(jf, member)
        if ast is None:
            return {}
        result = {}
        # Java record 主构造参数即隐式注入字段
        if ast.type == "record_declaration":
            rec_params = ast.child_by_field_name("parameters")
            if rec_params is not None:
                for p in rec_params.named_children:
                    if p.type != "formal_parameter":
                        continue
                    pname = self.text(p.child_by_field_name("name"))
                    ptype = self.text(p.child_by_field_name("type"))
                    resolved = self.resolve(jf, ptype, visible)
                    if resolved and pname:
                        ev = Evidence(jf.rel, p.start_point.row + 1, f"injected {pname}", self.text(p))
                        result[pname] = (resolved, ev)
        body = ast.child_by_field_name("body")
        if body is None:
            return result
        constructors = [n for n in body.named_children if n.type == "constructor_declaration"]
        constructors = [n for n in constructors if len(constructors) == 1 or re.search(r"@(Autowired|Inject)\b", self.text(n))]
        setters = [
            n for n in body.named_children
            if n.type == "method_declaration" and re.search(r"@(Autowired|Inject|Resource)\b", self.text(n))
        ]
        assignments = set()
        for callable_node in [*constructors, *setters]:
            params_node = callable_node.child_by_field_name("parameters")
            if params_node is None:
                continue
            params = {self.text(p.child_by_field_name("name")): self.text(p.child_by_field_name("type"))
                      for p in params_node.named_children if p.type == "formal_parameter"}
            for n in descendants(callable_node):
                if n.type != "assignment_expression":
                    continue
                left, right = n.child_by_field_name("left"), n.child_by_field_name("right")
                left_name = self.text(left)
                right_name = self.text(right)
                if right_name not in params:
                    continue
                if left_name.startswith("this."):
                    assignments.add((left_name[5:], self.resolve(jf, params[right_name], visible)))
                elif left is not None and left.type == "identifier" and left_name not in params:
                    assignments.add((left_name, self.resolve(jf, params[right_name], visible)))
        lombok = bool(ann(member, "RequiredArgsConstructor") or ann(member, "AllArgsConstructor"))
        for field in body.named_children:
            if field.type != "field_declaration":
                continue
            ftype = self.text(field.child_by_field_name("type"))
            resolved = self.resolve(jf, ftype, visible)
            if not resolved:
                continue
            raw = self.text(field)
            mod_node = next((c for c in field.named_children if c.type == "modifiers"), None)
            mod_tokens = set(re.findall(r"\b[a-z]+\b", self.text(mod_node))) if mod_node else set()
            is_static = "static" in mod_tokens
            is_instance_final = "final" in mod_tokens and not is_static
            injectable = bool(re.search(r"@(Autowired|Resource|Inject)\b", raw))
            for var in [n for n in field.named_children if n.type == "variable_declarator"]:
                name = self.text(var.child_by_field_name("name"))
                if injectable or (name, resolved) in assignments or (
                    lombok and not is_static and (is_instance_final or ann(member, "AllArgsConstructor"))
                ):
                    ev = Evidence(jf.rel, field.start_point.row+1, f"injected {name}", raw)
                    result[name] = (resolved, ev)
        return result

    def method_calls(self, jf, member, method, fields):
        ast = self.type_ast(jf, member)
        if ast is None:
            return []
        methods = [n for n in ast.child_by_field_name("body").named_children
                   if n.type == "method_declaration" and self.text(n.child_by_field_name("name")) == method.name
                   and n.start_point.row + 1 <= method.line <= n.end_point.row + 1]
        if len(methods) != 1:
            return []
        node = methods[0]
        shadowed = {self.text(n.child_by_field_name("name")) for n in descendants(node)
                    if n.type in ("formal_parameter", "variable_declarator", "catch_formal_parameter")}
        calls = []
        for call in descendants(node):
            if call.type != "method_invocation":
                continue
            scope = call.parent
            while scope is not None and scope != node and scope.type not in ("class_declaration", "class_body", "record_declaration"):
                scope = scope.parent
            if scope != node:
                continue
            obj = call.child_by_field_name("object")
            raw = self.text(obj)
            name = raw[5:] if raw.startswith("this.") else raw
            if name not in fields or (not raw.startswith("this.") and name in shadowed):
                continue
            target, field_ev = fields[name]
            method_name = self.text(call.child_by_field_name("name"))
            calls.append((target, method_name, field_ev,
                          Evidence(jf.rel, call.start_point.row+1, f"call {name}.{method_name}", self.text(call))))
        return calls

    def inherited_methods(self, jf: JavaFile, member: Member, visible: dict):
        """按擦除后的参数类型合并接口方法；无法证明的继承关系保留为缺口。"""
        gaps: list[str] = []

        def signature(source, method):
            params = []
            for param in method.child_by_field_name("parameters").named_children:
                ptype = param.child_by_field_name("type")
                if ptype is None and param.type == "spread_parameter":
                    ptype = next((c for c in param.named_children if c.type != "modifiers"), None)
                raw = re.sub(r"<.*>|\s+", "", self.text(ptype))
                suffix = "[]" * raw.count("[]")
                raw = raw.replace("[]", "")
                resolved = self.resolve(source, raw, visible)
                imported = next((i for i in source.imports if i.endswith("." + raw)), raw)
                raw = resolved or imported
                if raw.startswith("java.lang."):
                    raw = raw[len("java.lang."):]
                if param.type == "spread_parameter":
                    suffix += "[]"
                suffix += self.text(param.child_by_field_name("dimensions")).replace(" ", "")
                params.append(raw + suffix)
            return self.text(method.child_by_field_name("name")), tuple(params)

        def collect(source, declaration, seen):
            fqcn = source.qualified_name(declaration)
            if fqcn in seen or len(seen) >= 32:
                gaps.append(f"Feign接口继承存在循环或深度超限: {fqcn}")
                return {}
            ast = self.type_ast(source, declaration)
            if ast is None:
                if "extends" in declaration.header:
                    gaps.append(f"无法解析Feign父接口: {fqcn}")
                return {(m.name, (m.params,)): [(source, declaration, m)]
                        for m in declaration.members if m.kind == "method"}
            result: dict[tuple, list[tuple[JavaFile, Member, Member]]] = {}
            extends = next((n for n in ast.named_children if n.type == "extends_interfaces"), None)
            if extends is not None:
                for parent in extends.named_children[0].named_children:
                    raw = self.text(parent)
                    if "<" in raw:
                        gaps.append(f"Feign父接口泛型参数替换尚未建模: {fqcn} extends {raw}")
                    name = self.resolve(source, re.sub(r"<.*>", "", raw), visible)
                    if name is None:
                        gaps.append(f"无法唯一解析Feign父接口: {fqcn} extends {raw}")
                        continue
                    _, parent_source, parent_type = visible[name][0]
                    for key, methods in collect(parent_source, parent_type, seen | {fqcn}).items():
                        for item in methods:
                            values = result.setdefault(key, [])
                            if item not in values:
                                values.append(item)
            body = ast.child_by_field_name("body")
            for method in body.named_children if body else []:
                if method.type != "method_declaration":
                    continue
                params = re.sub(r"\s+", "", self.text(method.child_by_field_name("parameters"))[1:-1])
                matches = [m for m in declaration.members if m.kind == "method"
                           and m.name == self.text(method.child_by_field_name("name"))
                           and re.sub(r"\s+", "", m.params) == params
                           and method.start_point.row + 1 <= m.line <= method.end_point.row + 1]
                if len(matches) == 1:
                    result[signature(source, method)] = [(source, declaration, matches[0])]
            return result

        methods = collect(jf, member, frozenset())
        for key, values in methods.items():
            if len(values) > 1:
                gaps.append(f"Feign多个父接口声明同一方法，映射选择待核对: {member.name}.{key[0]}")
        return [item for values in methods.values() for item in values], list(dict.fromkeys(gaps))

    def registration(self, files, fqcn, visible):
        result = []
        for jf in files:
            for member in jf.types():
                annotations = []
                for annotation in member.annotations:
                    annotations.extend(self.enable_annotations(jf, annotation, visible))
                for enable, args in annotations:
                    if self._registration_matches(jf, fqcn, visible, args, owner=jf.qualified_name(member)):
                        result.append(Evidence(jf.rel, enable.line, "EnableFeignClients", enable.raw))
        return result

    def _registration_matches(self, jf, fqcn, visible, args, owner: str | None = None):
        if "clients" in args:
            names = re.findall(r"([\w.]+)\s*\.class", args["clients"])
            hit = any(self.resolve(jf, name, visible) == fqcn for name in names)
        else:
            raw_pkgs = (args.get("basePackages") or args.get("value") or "").strip()
            if raw_pkgs.startswith("{") and raw_pkgs.endswith("}"):
                raw_pkgs = raw_pkgs[1:-1]
            packages: list[str] = []
            for item in split_top(raw_pkgs, ",") if raw_pkgs else []:
                val = self.string_constant(jf, item, visible, owner=owner)
                if val:
                    packages.append(val)
            if "basePackageClasses" in args:
                for name in re.findall(r"([\w.]+)\s*\.class", args["basePackageClasses"]):
                    resolved = self.resolve(jf, name, visible)
                    if resolved:
                        packages.append(resolved.rsplit(".", 1)[0])
            if not packages and not any(key in args for key in ("basePackages", "value", "basePackageClasses", "clients")):
                packages = [jf.package]
            hit = any(fqcn.startswith(package + ".") if package else "." not in fqcn for package in packages)
        return hit

    def enable_annotations(self, jf, annotation, visible, seen=frozenset()):
        if annotation.name == "EnableFeignClients":
            return [(annotation, dict(annotation.args))]
        fqcn = self.resolve(jf, annotation.name, visible)
        if not fqcn:
            return []
        if fqcn in seen or len(seen) > 12:
            self.issues.append((jf.rel, f"组合注解解析存在循环或深度超限: {fqcn}"))
            return []
        _, source, declaration = visible[fqcn][0]
        ast = self.type_ast(source, declaration)
        if ast is None or ast.type != "annotation_type_declaration":
            return []
        forwarded = {}
        for element in ast.child_by_field_name("body").named_children:
            if element.type != "annotation_type_element_declaration":
                continue
            name = self.text(element.child_by_field_name("name"))
            modifiers = next((c for c in element.named_children if c.type == "modifiers"), None)
            aliases = [] if modifiers is None else [n for n in modifiers.named_children if n.type == "annotation"
                                                    and self.text(n.child_by_field_name("name")).endswith("AliasFor")]
            for alias in aliases:
                arguments = alias.child_by_field_name("arguments")
                args = parse_args(self.text(arguments)[1:-1])
                if args.get("annotation", "").endswith("EnableFeignClients.class"):
                    target = literal(args.get("attribute", args.get("value", '""'))) or name
                    value = annotation.args.get(name, self.text(element.child_by_field_name("value")))
                    if value:
                        forwarded[target] = value
        result = []
        for meta in declaration.annotations:
            for _original, args in self.enable_annotations(source, meta, visible, seen | {fqcn}):
                args.update(forwarded)
                result.append((annotation, args))
        return result

    def candidates(self, ctx, svc):
        visible = self.visible_types(svc.module)
        for fqcn, entries in visible.items():
            if len(entries) > 1:
                ctx.unresolved.append(Unresolved(
                    'AMBIGUOUS_JAVA_BINDING',
                    f'{svc.name}: 重复Java全限定类型 {fqcn}，当前模块依赖内绑定存在歧义',
                    [Evidence(entry[1].rel, entry[2].line, 'Java类型', fqcn) for entry in entries],
                    svc.node_id,
                ))
        files = self.files.get(svc.module.rel, [])
        usage: dict[str, list[Evidence]] = {}
        if Parser:
            for jf in files:
                for member in jf.types():
                    fields = self.receiver_fields(jf, member, visible)
                    for method in member.members:
                        if method.kind == "method":
                            for fqcn, _called, field_ev, call_ev in self.method_calls(jf, member, method, fields):
                                usage.setdefault(fqcn, []).extend([field_ev, call_ev])
        for fqcn, entries in visible.items():
            for module, jf, member in entries:
                if ann(member, "FeignClient") is None:
                    continue
                registrations = self.registration(files, fqcn, visible)
                evidence = registrations + usage.get(fqcn, [])
                shared = module.rel != svc.module.rel
                if shared and not usage.get(fqcn):
                    # 包扫描只证明注册候选，不能把全部共享接口当成实际使用。
                    if registrations:
                        ctx.unresolved.append(Unresolved(
                            "FEIGN_UNUSED_CANDIDATE", f"{svc.name}: 注册候选 {fqcn}，未证明业务调用", registrations))
                    continue
                status = "AMBIGUOUS" if len(entries) > 1 else ("RESOLVED" if registrations and usage.get(fqcn) else "UNKNOWN")
                gaps = [] if status == "RESOLVED" else ["Feign注册或接收者调用尚未完整证明"]
                if not Parser:
                    gaps = ["缺少 tree-sitter-java，无法证明Java接收者调用"]
                yield jf, member, status, evidence, gaps
