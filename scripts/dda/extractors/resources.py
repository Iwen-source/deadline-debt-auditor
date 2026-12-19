"""资源层提取：数据源（Hikari 连接等待 + MyBatis 语句超时）与 Redis 命令超时。"""
from __future__ import annotations

from ..graph import ScanContext
from ..model import Node, SourceKind, TimeValue
from . import register_extractor, resolve_time


@register_extractor("resources")
def extract_resources(ctx: ScanContext) -> None:
    local_ops_cfg = ctx.cfg.get("local_ops", {})
    for svc in ctx.services.values():
        ps = svc.props
        svc_node = ctx.graph.nodes[svc.node_id]
        resource_scope = svc.node_id.split(':', 1)[1]
        operations = local_ops_cfg.get(svc.node_id, local_ops_cfg.get(svc.name, {}))
        svc_ops = operations if isinstance(operations, dict) else {}

        # 1) 数据库（存在 spring.datasource.* 或 mybatis* 配置时建模）
        has_db = (
            ps.has_prefix("spring.datasource")
            or ps.has_prefix("mybatis.configuration")
            or ps.has_prefix("mybatis-plus.configuration")
        )
        if has_db:
            if ps.has_prefix("spring.datasource.dynamic"):
                ctx.infos.append(("MULTI_DATASOURCE", f"{svc.name}: 检测到动态多数据源配置，按主 Hikari/MyBatis 超时估算", []))

            hk_res = ps.get("spring.datasource.hikari.connection-timeout")
            hk_tv = resolve_time(ctx, hk_res, "int_ms", default_id="hikari.connection-timeout")

            hit = ps.first(
                "mybatis-plus.configuration.default-statement-timeout",
                "mybatis.configuration.default-statement-timeout",
            )
            stmt_res = hit[1] if hit else None
            stmt_tv = resolve_time(ctx, stmt_res, "int_seconds", default_id="mybatis.default-statement-timeout")

            total_iv = hk_tv.interval + stmt_tv.interval
            if stmt_tv.source == SourceKind.UNBOUNDED or hk_tv.source == SourceKind.UNBOUNDED:
                src = SourceKind.UNBOUNDED
            elif SourceKind.UNKNOWN in (hk_tv.source, stmt_tv.source):
                src = SourceKind.UNKNOWN
            elif SourceKind.FRAMEWORK_DEFAULT in (hk_tv.source, stmt_tv.source):
                src = SourceKind.FRAMEWORK_DEFAULT
            elif SourceKind.PLACEHOLDER_DEFAULT in (hk_tv.source, stmt_tv.source):
                src = SourceKind.PLACEHOLDER_DEFAULT
            else:
                src = SourceKind.EXPLICIT

            evs = list(dict.fromkeys(hk_tv.evidence + stmt_tv.evidence))
            note = f"hikari_wait={hk_tv.interval.fmt()} + stmt_timeout={stmt_tv.interval.fmt()}"
            rid = f"res:{resource_scope}/db"
            db_ops = int(svc_ops.get("db", 1))
            ctx.graph.add_node(
                Node(
                    id=rid,
                    kind="RES",
                    name=f"{svc.name}/db",
                    module_path=svc.module.rel,
                    work=TimeValue(total_iv, src, evs, note),
                    ops=db_ops,
                )
            )
            svc_node.resources.append(rid)
            ctx.resource_parts[rid] = {"hikari": hk_tv, "statement": stmt_tv}

        # 2) Redis（存在 spring.data.redis.* 或 spring.redis.* 时建模）
        has_redis = ps.has_prefix("spring.data.redis") or ps.has_prefix("spring.redis")
        if has_redis:
            if ps.has_prefix("spring.data.redis") and ps.has_prefix("spring.redis"):
                ctx.infos.append(("ALIAS_CONFLICT", f"{svc.name}: 同时存在 spring.data.redis 与 spring.redis，优先取 spring.data.redis", []))
            hit = ps.first("spring.data.redis.timeout", "spring.redis.timeout")
            r_res = hit[1] if hit else None
            r_tv = resolve_time(ctx, r_res, "duration", default_id="redis.lettuce.timeout")
            rid = f"res:{resource_scope}/redis"
            redis_ops = int(svc_ops.get("redis", 1))
            ctx.graph.add_node(
                Node(
                    id=rid,
                    kind="RES",
                    name=f"{svc.name}/redis",
                    module_path=svc.module.rel,
                    work=r_tv,
                    ops=redis_ops,
                )
            )
            svc_node.resources.append(rid)
            ctx.resource_parts[rid] = {"redis": r_tv}
