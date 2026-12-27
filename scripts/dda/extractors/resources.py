"""资源层提取：数据源（Hikari 连接等待 + MyBatis 语句超时）与 Redis 命令超时。"""
from __future__ import annotations

from ..discover import has_dep
from ..graph import ScanContext
from ..interval import Interval
from ..model import Node, SourceKind, TimeValue
from . import register_extractor, resolve_time


MYBATIS_ARTIFACTS = frozenset({
    "mybatis",
    "mybatis-spring",
    "mybatis-spring-boot-starter",
    "mybatis-plus",
    "mybatis-plus-boot-starter",
    "mybatis-plus-spring-boot3-starter",
    "mapper-spring-boot-starter",
})
MYBATIS_PREFIXES = ("mybatis-",)


def _has_mybatis_dep(ctx: ScanContext, svc) -> bool:
    maven = getattr(ctx.java_index, "maven", None) if ctx.java_index is not None else None
    if maven is not None and svc.module.rel in maven.xml:
        return maven.has_dependency(svc.module.rel, MYBATIS_ARTIFACTS, prefixes=MYBATIS_PREFIXES)
    pom_text = svc.module.pom_text or ""
    return any(has_dep(pom_text, art) for art in MYBATIS_ARTIFACTS)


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
        has_mybatis_cfg = ps.has_prefix("mybatis.configuration") or ps.has_prefix("mybatis-plus.configuration")
        has_db = ps.has_prefix("spring.datasource") or has_mybatis_cfg
        if has_db:
            if ps.has_prefix("spring.datasource.dynamic"):
                ctx.infos.append(("MULTI_DATASOURCE", f"{svc.name}: 检测到动态多数据源配置，按主 Hikari/MyBatis 超时估算", []))

            rid = f"res:{resource_scope}/db"
            hk_res = ps.get("spring.datasource.hikari.connection-timeout")
            hk_tv = resolve_time(ctx, hk_res, "int_ms", default_id="hikari.connection-timeout", owner_id=rid)

            hit = ps.first(
                "mybatis-plus.configuration.default-statement-timeout",
                "mybatis.configuration.default-statement-timeout",
            )
            stmt_res = hit[1] if hit else None
            # 仅在存在 MyBatis 依赖/配置或无 pom.xml（最小配置夹具）时才附加 MyBatis 语句超时默认值，
            # 避免纯 spring-boot-starter-jdbc / JPA 服务无端附加 MyBatis UNKNOWN。
            pom_text = svc.module.pom_text or ""
            uses_mybatis = (
                has_mybatis_cfg
                or stmt_res is not None
                or not pom_text.strip()
                or _has_mybatis_dep(ctx, svc)
            )
            if uses_mybatis:
                stmt_tv = resolve_time(ctx, stmt_res, "int_seconds", default_id="mybatis.default-statement-timeout", owner_id=rid, zero="unbounded")
            else:
                stmt_tv = TimeValue(
                    Interval.unknown(),
                    SourceKind.UNKNOWN,
                    list(hk_tv.evidence),
                    "未检测到 MyBatis 依赖，JDBC/JPA SQL 语句超时未静态配置（由驱动 queryTimeout/socketTimeout 决定）",
                )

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
            note = (
                f"hikari_wait={hk_tv.interval.fmt()} + stmt_timeout={stmt_tv.interval.fmt()}"
                if uses_mybatis
                else f"hikari_wait={hk_tv.interval.fmt()} + jdbc_stmt_timeout=UNKNOWN（无 MyBatis 依赖）"
            )
            parts = {"hikari": hk_tv, "statement": stmt_tv}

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
            ctx.resource_parts[rid] = parts

        # 2) Redis（存在 spring.data.redis.* 或 spring.redis.* 时建模）
        has_redis = ps.has_prefix("spring.data.redis") or ps.has_prefix("spring.redis")
        if has_redis:
            if ps.has_prefix("spring.data.redis") and ps.has_prefix("spring.redis"):
                ctx.infos.append(("ALIAS_CONFLICT", f"{svc.name}: 同时存在 spring.data.redis 与 spring.redis，优先取 spring.data.redis", []))
            hit = ps.first("spring.data.redis.timeout", "spring.redis.timeout")
            r_res = hit[1] if hit else None
            rid = f"res:{resource_scope}/redis"
            r_tv = resolve_time(ctx, r_res, "duration", default_id="redis.lettuce.timeout", owner_id=rid, zero="unbounded")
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
