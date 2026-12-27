"""Spring Cloud LoadBalancer 重试、Netflix Ribbon 超时/重试、Hystrix 超时提取（兼容 Boot 2.x / 3.x）。"""
from __future__ import annotations

from .. import defaults
from ..discover import has_dep
from ..graph import ScanContext, Service
from ..model import RetryPolicy, SourceKind
from . import register_extractor, resolve_bool, resolve_count, resolve_time


def _merge_retry_src(a: SourceKind, b: SourceKind) -> SourceKind:
    for kind in (SourceKind.UNKNOWN, SourceKind.PLACEHOLDER_DEFAULT, SourceKind.EXPLICIT):
        if kind in (a, b):
            return kind
    return SourceKind.FRAMEWORK_DEFAULT


def _resolve_hystrix_timeout(ctx: ScanContext, svc: Service, edge, hy_ev):
    ps = svc.props
    callee_name = ctx.graph.nodes[edge.callee].name
    cmd_keys = ps.children("hystrix.command")
    candidates: list[str] = []
    for k in cmd_keys:
        if k == "default":
            continue
        if k == edge.client_name or k == callee_name or k.startswith(f"{edge.client_name}#"):
            candidates.append(k)
    hy_to = None
    for ck in candidates:
        hy_to = ps.get(f"hystrix.command.{ck}.execution.isolation.thread.timeoutInMilliseconds")
        if hy_to is not None:
            break
    if hy_to is None:
        hy_to = ps.get("hystrix.command.default.execution.isolation.thread.timeoutInMilliseconds")
    tv = resolve_time(ctx, hy_to, "int_ms", default_id="hystrix.timeout", owner_id=edge.id)
    tv.evidence = [hy_ev] + [e for e in tv.evidence if e != hy_ev]
    return tv


@register_extractor("loadbalancer")
def extract_loadbalancer(ctx: ScanContext) -> None:
    maven = getattr(ctx.java_index, "maven", None) if ctx.java_index is not None else None
    for svc in ctx.services.values():
        ps = svc.props
        feign_edges = [e for e in ctx.graph.out_edges(svc.node_id) if e.kind == "FEIGN"]
        if not feign_edges:
            continue

        # 1) Spring Cloud LoadBalancer 重试
        lb_enabled_res = ps.get("spring.cloud.loadbalancer.retry.enabled")
        has_spring_retry = (
            maven.has_dependency(svc.module.rel, frozenset({"spring-retry"}))
            if (maven is not None and svc.module.rel in maven.xml)
            else has_dep(svc.module.pom_text, "spring-retry")
        )
        # 框架默认 retry.enabled=true：classpath 有 spring-retry 即生效，
        # 无任何 LB 配置时也不能漏检（否则上界低估）。显式 enabled=false 才关闭。
        lb_default_on = lb_enabled_res is None and has_spring_retry
        if (lb_enabled_res is not None and resolve_bool(lb_enabled_res, False)) or lb_default_on:
            same_iv, s_src, s_evs, _ = resolve_count(
                ctx, ps.get("spring.cloud.loadbalancer.retry.max-retries-on-same-service-instance"),
                add_initial=True, default_id="loadbalancer.retry.max-retries-on-same-service-instance",
            )
            next_iv, n_src, n_evs, _ = resolve_count(
                ctx, ps.get("spring.cloud.loadbalancer.retry.max-retries-on-next-service-instance"),
                add_initial=True, default_id="loadbalancer.retry.max-retries-on-next-service-instance",
            )
            all_ops_res = ps.get("spring.cloud.loadbalancer.retry.retry-on-all-operations")
            all_ops = resolve_bool(all_ops_res, bool(defaults.raw("loadbalancer.retry.retry-on-all-operations")))
            attempts = same_iv.mul(next_iv)
            evs = []
            if lb_enabled_res:
                evs.append(ctx.ev(lb_enabled_res.evidence))
            elif lb_default_on:
                # 默认开启须有证据链：默认值表条目（FRAMEWORK_DEFAULT），不冒充显式配置。
                evs.append(ctx.ev(defaults.evidence("loadbalancer.retry.enabled")))
            evs.extend(e for e in s_evs + n_evs if e not in evs)
            if all_ops_res:
                evs.append(ctx.ev(all_ops_res.evidence))
            src = _merge_retry_src(s_src, n_src)
            if attempts.hi > 1:
                for edge in feign_edges:
                    edge.retries.append(
                        RetryPolicy(
                            mechanism="lb-retry",
                            attempts=attempts,
                            backoff_ms=[],
                            jitter=False,
                            exponential=False,
                            applies_to_methods=None if all_ops else {"GET"},
                            confidence="MEDIUM" if lb_default_on else "HIGH",
                            source=src,
                            evidence=evs,
                            order=60,
                            backoff_applicable=False,
                            conditions=(["LoadBalancer 重试为框架默认开启（classpath 含 spring-retry），未显式配置"]
                                        if lb_default_on else []),
                        )
                    )

        # 2) 旧栈 Ribbon（Boot 2.x 常见）：全局 ribbon.* 与 <callee>.ribbon.*
        has_ribbon = ps.has_prefix("ribbon") or any(
            ps.has_prefix(f"{ctx.graph.nodes[e.callee].name}.ribbon") for e in feign_edges
        )
        if has_ribbon:
            for edge in feign_edges:
                target = ctx.graph.nodes[edge.callee].name
                r_conn = ps.get(f"{target}.ribbon.ConnectTimeout") or ps.get("ribbon.ConnectTimeout")
                r_read = ps.get(f"{target}.ribbon.ReadTimeout") or ps.get("ribbon.ReadTimeout")
                # 显式 Ribbon 配置可覆盖缺失的 Feign 配置；未知默认值也属于“缺失”，
                # 但显式未解析的 Feign 占位符不能被当作缺失配置替换。
                conn_default = edge.timeout.connect and any(e.file == "defaults.json" for e in edge.timeout.connect.evidence)
                read_default = edge.timeout.read and any(e.file == "defaults.json" for e in edge.timeout.read.evidence)
                if r_conn and conn_default:
                    edge.timeout.connect = resolve_time(ctx, r_conn, "int_ms", owner_id=edge.id, zero="unbounded")
                if r_read and read_default:
                    edge.timeout.read = resolve_time(ctx, r_read, "int_ms", owner_id=edge.id, zero="unbounded")

                same_r = ps.get(f"{target}.ribbon.MaxAutoRetries") or ps.get("ribbon.MaxAutoRetries")
                next_r = ps.get(f"{target}.ribbon.MaxAutoRetriesNextServer") or ps.get("ribbon.MaxAutoRetriesNextServer")
                all_r = ps.get(f"{target}.ribbon.OkToRetryOnAllOperations") or ps.get("ribbon.OkToRetryOnAllOperations")
                if same_r is not None or next_r is not None or all_r is not None:
                    s_iv, s_src, s_evs, _ = resolve_count(ctx, same_r, add_initial=True, default_id="ribbon.MaxAutoRetries")
                    n_iv, n_src, n_evs, _ = resolve_count(ctx, next_r, add_initial=True, default_id="ribbon.MaxAutoRetriesNextServer")
                    all_ops = resolve_bool(all_r, False)
                    att = s_iv.mul(n_iv)
                    evs = list(dict.fromkeys(s_evs + n_evs + ([ctx.ev(all_r.evidence)] if all_r else [])))
                    src = _merge_retry_src(s_src, n_src)
                    if att.hi > 1:
                        edge.retries.append(
                            RetryPolicy(
                                mechanism="ribbon",
                                attempts=att,
                                backoff_ms=[],
                                jitter=False,
                                exponential=False,
                                applies_to_methods=None if all_ops else {"GET"},
                                confidence="HIGH",
                                source=src,
                                evidence=evs,
                                order=60,
                                backoff_applicable=False,
                            )
                        )

        # 3) 旧栈 Hystrix（feign.hystrix.enabled=true，支持按客户端/服务命令键回退到 default）
        hy_en = ps.get("feign.hystrix.enabled")
        if hy_en and resolve_bool(hy_en, False):
            hy_ev = ctx.ev(hy_en.evidence)
            for edge in feign_edges:
                tv = _resolve_hystrix_timeout(ctx, svc, edge, hy_ev)
                edge.extra_caps.append(("hystrix-timeout", tv))
