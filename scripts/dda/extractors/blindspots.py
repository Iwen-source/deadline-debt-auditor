"""静态分析盲区探测：RestTemplate、WebClient、OkHttp/HttpClient、Dubbo、@Async、Java DSL 网关路由、远程 Nacos、Sentinel。"""
from __future__ import annotations

import re

from ..discover import has_dep
from ..graph import ScanContext
from ..model import Evidence, Unresolved
from . import register_extractor

JAVA_BLINDSPOTS = [
    ("RestTemplate", re.compile(r"\bRestTemplate\b"), "发现 RestTemplate 调用/声明，未纳入 Feign 调用链"),
    ("WebClient", re.compile(r"\bWebClient\b"), "发现 WebClient 响应式调用，未纳入同步调用链"),
    ("OkHttpClient", re.compile(r"\bOkHttpClient\b"), "发现原生 OkHttpClient，超时与调用关系未纳入"),
    ("HttpClient", re.compile(r"\b(?:CloseableHttpClient|java\.net\.http\.HttpClient)\b"), "发现 HttpClient 直接调用，未纳入"),
    ("Dubbo", re.compile(r"@\s*DubboReference\b"), "发现 @DubboReference RPC 调用，不在 OpenFeign 分析范围内"),
    ("Async", re.compile(r"@\s*Async\b|CompletableFuture\s*\.\s*(?:supplyAsync|runAsync)"), "发现异步/并行调用，当前按单路径串行建模"),
    ("GatewayJavaDSL", re.compile(r"\bRouteLocatorBuilder\b"), "发现 Java DSL 网关路由（RouteLocatorBuilder），路由链可能不完整"),
]


@register_extractor("blindspots")
def extract_blindspots(ctx: ScanContext) -> None:
    for svc in ctx.services.values():
        ps = svc.props

        # 1) 远程配置中心导入（Nacos / Config Server）
        imports = ps.list_values("spring.config.import")
        imp = next((value for value in imports if 'nacos:' in value.evidence.raw), None)
        config_server = next((value for value in imports if 'configserver:' in value.evidence.raw), None)
        nacos_addr = ps.get("spring.cloud.nacos.config.server-addr")
        if imp:
            ev = ctx.ev(imp.evidence)
            ctx.unresolved.append(
                Unresolved(
                    "REMOTE_CONFIG",
                    f"{svc.name}: 使用了 spring.config.import={imp.evidence.raw.split('=', 1)[-1]}，若未通过 --extra-config 提供导出文件则配置可能不完整",
                    [ev],
                    svc.node_id,
                )
            )
        elif nacos_addr:
            ev = ctx.ev(nacos_addr.evidence)
            ctx.unresolved.append(
                Unresolved(
                    "REMOTE_CONFIG",
                    f"{svc.name}: 检测到 Nacos 配置中心地址，远程配置需通过 --extra-config 导入本地快照",
                    [ev],
                    svc.node_id,
                )
            )
        config_uri = ps.get('spring.cloud.config.uri')
        cfg_res = config_server or config_uri
        if cfg_res is not None:
            ev = ctx.ev(cfg_res.evidence)
            ctx.unresolved.append(Unresolved(
                'REMOTE_CONFIG',
                f'{svc.name}: 使用 Spring Cloud Config Server，远程生效配置需导出快照核对',
                [ev], svc.node_id,
            ))
        # 本地 spring.config.import（file:/classpath: 等）内容未纳入合并，
        # 不得静默忽略：留痕并降级完整度，提示用 --extra-config 提供。
        for value in imports:
            raw_val = value.value.strip()
            if 'nacos:' in raw_val or 'configserver:' in raw_val:
                continue
            ev = ctx.ev(value.evidence)
            ctx.unresolved.append(Unresolved(
                "BLINDSPOT",
                f"{svc.name}: 本地 spring.config.import={raw_val} 的内容未纳入配置合并，"
                "请通过 --extra-config 提供该文件后复核",
                [ev], svc.node_id,
            ))

        # 2) Sentinel 依赖提示
        maven = getattr(ctx.java_index, "maven", None) if ctx.java_index is not None else None
        has_sentinel_dep = (
            maven.has_dependency(svc.module.rel, frozenset({"spring-cloud-starter-alibaba-sentinel"}))
            if (maven is not None and svc.module.rel in maven.xml)
            else has_dep(svc.module.pom_text, "spring-cloud-starter-alibaba-sentinel")
        )
        has_sentinel_prop = ps.has_prefix("spring.cloud.sentinel")
        if has_sentinel_dep or has_sentinel_prop:
            if has_sentinel_dep:
                pom_rel = f"{svc.module.rel}/pom.xml".lstrip("/")
                needle = "spring-cloud-starter-alibaba-sentinel"
                idx = svc.module.pom_text.find(needle)
                line_no = svc.module.pom_text.count("\n", 0, idx) + 1 if idx >= 0 else 0
                ev = Evidence(pom_rel, line_no, "sentinel", needle)
            else:
                first_key = next((k for k in ps.entries if k == "spring.cloud.sentinel" or k.startswith("spring.cloud.sentinel.")), None)
                if first_key is not None:
                    pe = ps.entries[first_key]
                    ev = Evidence(pe.file, pe.line, "sentinel", f"{pe.key}={pe.raw}")
                else:
                    ev = Evidence(f"{svc.module.rel}/pom.xml".lstrip("/"), 0, "sentinel", "spring.cloud.sentinel")
            ctx.ev(ev)
            ctx.unresolved.append(
                Unresolved("BLINDSPOT", f"{svc.name}: 启用了 Sentinel，慢调用熔断规则未计入超时上限（MVP 盲区）", [ev], svc.node_id)
            )

        # 3) Java 源码盲区（同类在同服务只报首处 + 计数，避免刷屏）
        hits_by_kind: dict[str, list[Evidence]] = {}
        for jf in svc.java(ctx.root):
            for kind, pat, _ in JAVA_BLINDSPOTS:
                m = pat.search(jf.ns)
                if m:
                    line = jf.line(m.start())
                    hits_by_kind.setdefault(kind, []).append(
                        ctx.ev(Evidence(jf.rel, line, kind, m.group(0)))
                    )
        for kind, _, desc in JAVA_BLINDSPOTS:
            evs = hits_by_kind.get(kind)
            if evs:
                more = f"（共 {len(evs)} 个文件）" if len(evs) > 1 else ""
                ctx.unresolved.append(
                    Unresolved("BLINDSPOT", f"{svc.name}: {desc}{more}", evs[:3], svc.node_id)
                )
