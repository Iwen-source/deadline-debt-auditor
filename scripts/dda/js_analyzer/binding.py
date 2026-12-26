"""前端请求超时提取、目标路由绑定、调用边记录与执行入口。"""
from __future__ import annotations

from dataclasses import replace
import math
from urllib.parse import urlparse

from ..interval import Interval
from ..model import (
    Edge,
    Endpoint,
    Evidence,
    Node,
    SourceKind,
    TimeValue,
    TimeoutPolicy,
    Unresolved,
    stable_id,
)
from .syntax import UNKNOWN


class BindingMixin:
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

    def bind(self, url, ev, method: str | None = None):
        binding_evidence = [ev]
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
                    binding_evidence.append(evidence)
                    svc = services[0]
                    return (
                        svc.node_id,
                        "FE_GW" if svc.is_gateway else "FE_SVC",
                        "RESOLVED",
                        binding_evidence,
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
            return svc.node_id, "FE_GW" if svc.is_gateway else "FE_SVC", "RESOLVED", binding_evidence
        if len(candidates) > 1:
            status = "AMBIGUOUS"
        # 相对路径（如 /api/v1/auth-service/login）在未配置 frontend_targets 时，
        # 尝试匹配仓内 Spring Cloud Gateway 路由表中的具体 Path/Method 谓词（不匹配过宽的 /** 根通配）。
        if (
            status == "UNKNOWN"
            and isinstance(url, str)
            and url.startswith("/")
            and not (parsed and parsed.hostname)
        ):
            clean_path = url.split("?", 1)[0].split("#", 1)[0]
            gw_hits = self._match_gateway_routes(clean_path, method=method)
            if len(gw_hits) == 1:
                gw_nid, route_ev = next(iter(gw_hits.items()))
                if route_ev is not None:
                    binding_evidence.append(route_ev)
                return gw_nid, "FE_GW", "INFERRED", binding_evidence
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
        return nid, "FE_SVC", status, binding_evidence

    def _match_gateway_routes(self, clean_path: str, method: str | None = None) -> dict[str, Evidence | None]:
        """按仓内 Gateway 路由表的具体 Path/Method 谓词匹配相对路径；拒绝 /** 或 / 根通配。"""
        from ..chains import _path_matches

        req_method = method.upper() if isinstance(method, str) and method else None
        matched: dict[str, Evidence | None] = {}
        for edge in self.ctx.graph.edges.values():
            if edge.kind != "GW_SVC":
                continue
            for ep in edge.endpoints:
                if req_method and ep.method and req_method != ep.method.upper():
                    continue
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
        if (
            "timeout" in config
            and "timeout" in inst.config
            and config["timeout"] != inst.config["timeout"]
            and ev not in self.ctx.frontend_overrides
        ):
            self.ctx.frontend_overrides.append(ev)
        tv = self.timeout(merged.get("timeout", 0), ev)
        invocation_evidence = [evidence for evidence in self.call_evidence if evidence]
        tv.evidence = list(dict.fromkeys([*tv.evidence, *invocation_evidence]))
        target, kind, status, binding_evidence = self.bind(full, ev, method=method)
        deadline = (
            tv
            if inst.reset is False
            else (
                TimeValue(Interval.unknown(), SourceKind.UNKNOWN, [ev])
                if inst.reset is None
                else None
            )
        )
        # 当存在外层循环/回调重试包裹 axios-retry 时，将共享预算下沉到 axios-retry 策略层，避免错误截断外层循环重试。
        if deadline is not None and self.policies and any(r.mechanism == "axios-retry" for r in inst.retries):
            inst_retries = [
                replace(r, shared_deadline=deadline) if r.mechanism == "axios-retry" else r
                for r in inst.retries
            ]
            edge_deadline = None
        else:
            inst_retries = list(inst.retries)
            edge_deadline = deadline
        retries = [*inst_retries, *self.policies]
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
            self.node_id + "->" + target + ":" + stable_id(scope),
            self.node_id,
            target,
            kind,
            inst.name,
            endpoints=[Endpoint(method, path, ev)],
            timeout=TimeoutPolicy(
                total_per_attempt=tv, total_deadline=edge_deadline, label="timeout"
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
            binding_evidence=binding_evidence,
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
            "inferred": sum(
                e.binding_status == "INFERRED" for e in self.records.values()
            ),
            "unknown_targets": sum(
                e.binding_status in ("UNKNOWN", "AMBIGUOUS") for e in self.records.values()
            ),
            "unknown_strategies": sum(
                bool(e.retry_status == "UNKNOWN" or e.analysis_gaps)
                for e in self.records.values()
            ),
        }
