"""扫描主流水线：组装 discover -> props -> extractors -> chains -> calculator -> rules -> solver -> report。"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .calculator import compute_chain
from .chains import build_chains
from .config import load_config
from .discover import Module, detect_versions, has_dep, walk
from .extractors import run_all_extractors
from .graph import ScanContext, Service
from .interval import Interval
from .model import Chain, ChainMetrics, Evidence, Finding, Node, SourceKind, Unresolved
from .props import EXTS, build_property_set, list_profiles
from .report import build_json_report, compute_exit_code, render_json, render_markdown
from .rules import evaluate_rules
from .solver import ChainSolveResult, solve_for_chains
from .units import UnitError, parse_int


@dataclass
class ScanResult:
    ctx: ScanContext
    profile: str
    chains: list[Chain]
    metrics_map: dict[str, ChainMetrics]
    findings: list[Finding]
    solver_results: list[ChainSolveResult] | None
    truncated_chains: int
    exit_code: int
    json_data: dict
    markdown: str


def _collect_extra_files(extra_dirs: list[Path]) -> list[Path]:
    files: list[Path] = []
    for d in extra_dirs:
        if d.is_file() and d.suffix in EXTS:
            files.append(d)
        elif d.is_dir():
            for p in sorted(d.rglob("*")):
                if p.is_file() and p.suffix in EXTS:
                    files.append(p)
    return files


def _map_extra_files_to_service(
    svc_name: str,
    active_profiles: list[str],
    ps_probe,
    extra_files: list[Path],
    root: Path,
    explicit_map: dict,
) -> tuple[list[Path], set[Path]]:
    """按第 6.8 节把外部配置（如 Nacos 本地快照）映射到具体服务。返回 (该服务匹配的文件, 所有被识别的文件)。"""
    matched: list[Path] = []
    claimed: set[Path] = set()

    # shared-configs / extension-configs 中引用的 dataId
    shared_ids: set[str] = set()
    for key_root in ("spring.cloud.nacos.config.shared-configs", "spring.cloud.nacos.config.extension-configs"):
        i = 0
        while ps_probe.has_prefix(f"{key_root}[{i}]"):
            r = ps_probe.get(f"{key_root}[{i}].data-id") or ps_probe.get(f"{key_root}[{i}].dataId")
            if r and r.value:
                shared_ids.add(r.value.strip())
            i += 1
        for rv in ps_probe.list_values(key_root):
            shared_ids.add(rv.value.strip())

    # explicit_map: {"nacos/common.yaml": ["order-service", "product-service"]}
    for ef in extra_files:
        try:
            rel = ef.relative_to(root).as_posix()
        except ValueError:
            rel = ef.as_posix()
        hit_explicit = False
        for mk, targets in (explicit_map or {}).items():
            if rel.endswith(mk) or ef.name == mk:
                claimed.add(ef)
                if isinstance(targets, list) and (svc_name in targets or "*" in targets):
                    matched.append(ef)
                    hit_explicit = True
        if hit_explicit:
            continue

        if ef.name in shared_ids or ef.stem in shared_ids:
            matched.append(ef)
            claimed.add(ef)
            continue

        stem = ef.stem
        cands = {svc_name} | {f"{svc_name}-{p}" for p in active_profiles}
        if stem in cands:
            matched.append(ef)
            claimed.add(ef)
    return matched, claimed


def run_scan(
    repo: Path,
    profile: str | None = None,
    frontend_mode: str | None = None,
    extra_configs: list[Path] | None = None,
    entries: list[str] | None = None,
    slo_ms: int | None = None,
    config_path: Path | None = None,
    fail_on: str = "high",
    deterministic: bool = False,
    force_fallback_yaml: bool = False,
) -> ScanResult:
    root = repo.resolve()
    cfg_file = config_path or (root / ".dda.yml")
    cfg, cfg_warns = load_config(cfg_file if cfg_file.exists() else None)
    if frontend_mode:
        cfg["frontend_mode"] = frontend_mode
    eff_profile = profile or cfg.get("profile")

    modules, fronts = walk(root, cfg.get("exclude") or [])
    versions = detect_versions(root, modules)
    ctx = ScanContext(root=root, cfg=cfg, versions=versions, fronts=fronts)
    for w in cfg_warns:
        ctx.infos.append(("CONFIG_WARN", w, []))
    if modules and not versions.spring_boot and not versions.spring_cloud:
        ctx.unresolved.append(
            Unresolved("UNKNOWN_VERSION", "未能从 pom.xml 识别 Spring Boot / Spring Cloud 版本，按通用别名与默认值处理")
        )

    extra_files = _collect_extra_files(extra_configs or [])
    all_claimed: set[Path] = set()
    active_seen: list[str] = []

    # 第一遍：加载每个模块基础配置以识别服务名、端口、是否网关
    probed: list[tuple[Module, object, list[str], list[str], list[Unresolved], bool]] = []
    for mod in modules:
        ps0, act, ufiles, unres, deg = build_property_set(
            mod.rel or root.name, mod.resource_dir, root, eff_profile, [], cfg.get("env") or {}, force_fallback_yaml
        )
        ctx.degraded = ctx.degraded or deg
        probed.append((mod, ps0, act, ufiles, unres, deg))

    for mod, ps0, act, ufiles, unres, _ in probed:
        name_res = ps0.get("spring.application.name")
        is_gw = has_dep(mod.pom_text, "spring-cloud-starter-gateway") or has_dep(
            mod.pom_text, "spring-cloud-starter-gateway-server-webflux"
        ) or ps0.has_prefix("spring.cloud.gateway")
        if name_res is None and not is_gw:
            # 无 spring.application.name 的普通库模块不建服务节点，但保留解析错误
            ctx.unresolved.extend(u for u in unres if u.kind == "PARSE_ERROR")
            continue

        svc_name = (
            name_res.value.strip()
            if (name_res and name_res.source != SourceKind.UNKNOWN and name_res.value.strip())
            else (Path(mod.rel).name if mod.rel else root.name)
        )
        matched_extra, claimed = _map_extra_files_to_service(
            svc_name, act, ps0, extra_files, root, cfg.get("extra_config_map") or {}
        )
        all_claimed |= claimed
        if matched_extra:
            ps, act, ufiles, unres, deg = build_property_set(
                svc_name, mod.resource_dir, root, eff_profile, matched_extra, cfg.get("env") or {}, force_fallback_yaml
            )
            ctx.degraded = ctx.degraded or deg
        else:
            ps = ps0

        ctx.unresolved.extend(unres)
        for p in act:
            if p not in active_seen:
                active_seen.append(p)

        port: int | None = None
        port_res = ps.get("server.port")
        if port_res and port_res.source != SourceKind.UNKNOWN:
            try:
                port = parse_int(port_res.value)
            except UnitError:
                pass

        svc = Service(
            name=svc_name,
            module=mod,
            props=ps,
            is_gateway=is_gw,
            port=port,
            profiles=act,
            config_files=ufiles,
        )
        ctx.services[svc_name] = svc
        local_v = float((cfg.get("local_ms") or {}).get(svc_name, 0))
        ctx.graph.add_node(
            Node(
                id=svc.node_id,
                kind="GW" if is_gw else "SVC",
                name=svc_name,
                module_path=mod.rel,
                port=port,
                local_ms=Interval.exact(local_v),
            )
        )

    for ef in extra_files:
        if ef not in all_claimed:
            try:
                rel = ef.relative_to(root).as_posix()
            except ValueError:
                rel = ef.as_posix()
            ctx.infos.append(("UNMAPPED_EXTRA_CONFIG", f"外部配置文件 {rel} 未匹配到任何服务", [Evidence(rel, 1, ef.name, rel)]))

    run_all_extractors(ctx)
    for svc in ctx.services.values():
        ctx.unresolved.extend(svc.props.unresolved)

    th = cfg["thresholds"]
    chains, truncated = build_chains(
        ctx.graph,
        entry_filters=entries,
        max_depth=int(th.get("max_depth", 10)),
        max_chains=int(th.get("max_chains", 500)),
    )
    metrics_map = {ch.id: compute_chain(ch, ctx.graph) for ch in chains}
    findings = evaluate_rules(ctx, chains, metrics_map)
    solver_res = solve_for_chains(ctx, chains, metrics_map, slo_ms) if slo_ms is not None else None

    prof_label = eff_profile or (",".join(active_seen) if active_seen else "default")
    exit_code = compute_exit_code(findings, fail_on)
    jdata = build_json_report(
        ctx, prof_label, chains, metrics_map, findings, solver_res, exit_code, deterministic, truncated
    )
    md = render_markdown(
        ctx, prof_label, chains, metrics_map, findings, solver_res, exit_code, deterministic, truncated
    )
    return ScanResult(ctx, prof_label, chains, metrics_map, findings, solver_res, truncated, exit_code, jdata, md)


def discover_all_profiles(repo: Path) -> list[str]:
    root = repo.resolve()
    cfg_file = root / ".dda.yml"
    cfg, _ = load_config(cfg_file if cfg_file.exists() else None)
    modules, _ = walk(root, cfg.get("exclude") or [])
    profs: set[str] = {"default"}
    for m in modules:
        profs.update(list_profiles(m.resource_dir, root))
    return sorted(profs)
