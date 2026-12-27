"""扫描主流水线：组装 discover -> props -> extractors -> chains -> calculator -> rules -> solver -> report。"""
from __future__ import annotations

from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from .calculator import compute_chain
from .chains import build_chains, select_entries
from .config import load_config
from .discover import Module, has_dep, is_within_root, walk
from .extractors import run_all_extractors
from .graph import ScanContext, Service
from .interval import Interval
from .model import Chain, ChainMetrics, Evidence, Finding, Node, SourceKind, Unresolved, stable_id
from .props import EXTS, PropertySet, build_property_set, extract_profile_names, list_profiles, read_config_file
from .report import build_json_report, compute_exit_code, render_markdown, scan_status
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
    evidence_paths: dict[Path, str],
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
        rel = evidence_paths[ef]
        hit_explicit = False
        for mk, targets in (explicit_map or {}).items():
            if rel.endswith(mk) or ef.as_posix().endswith(mk) or ef.name == mk:
                claimed.add(ef)
                hit_explicit = True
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
    required_parsers = (
        ("tree-sitter", "0.26.1"),
        ("tree-sitter-javascript", "0.25.0"),
        ("tree-sitter-typescript", "0.23.2"),
        ("tree-sitter-java", "0.23.5"),
    )
    parser_version = None
    for pkg_name, req_ver in required_parsers:
        try:
            got_ver = version(pkg_name)
        except PackageNotFoundError:
            got_ver = None
        if got_ver != req_ver:
            raise ValueError(f"需要已验证的 {pkg_name}=={req_ver}，当前为 {got_ver or '未安装'}；请安装 requirements.txt")
        if pkg_name == "tree-sitter":
            parser_version = got_ver
    root = repo.resolve()
    if slo_ms is not None and slo_ms <= 0:
        raise ValueError("--slo 必须为正整数毫秒")
    skipped_links: list[str] = []
    skipped_large_files: list[str] = []
    skipped_dirs: list[str] = []
    if config_path is not None:
        cfg_file: Path | None = config_path.resolve()
    else:
        default_cfg = root / ".dda.yml"
        if default_cfg.is_symlink() and not is_within_root(default_cfg, root):
            skipped_links.append(".dda.yml")
            cfg_file = None
        else:
            cfg_file = default_cfg
    cfg, cfg_warns = load_config(cfg_file if (cfg_file and cfg_file.exists()) else None)
    cfg['_parser_version'] = parser_version
    if frontend_mode:
        cfg["frontend_mode"] = frontend_mode
    eff_profile = profile or cfg.get("profile")

    modules, fronts = walk(
        root,
        cfg.get("exclude") or [],
        skipped_links=skipped_links,
        frontend_src_dirs=cfg.get("frontend_src_dirs"),
        skipped_large_files=skipped_large_files,
        skipped_dirs=skipped_dirs,
    )
    from .maven import MavenIndex
    from .java_index import JavaIndex
    maven = MavenIndex(modules)
    versions = maven.summary()
    ctx = ScanContext(root=root, cfg=cfg, versions=versions, fronts=fronts, modules=modules,
                      module_versions={m.rel: maven.versions(m.rel) for m in modules},
                      skipped_links=sorted(set(skipped_links)))
    for rel_link in ctx.skipped_links:
        ctx.unresolved.append(Unresolved(
            "SKIPPED_SYMLINK",
            f"跳过指向仓库外部的符号链接: {rel_link}",
            [Evidence(rel_link, 0, "symlink", rel_link)],
            "外部链接目标未纳入静态分析，可能导致配置或源码遗漏",
        ))
    for rel_large in sorted(set(skipped_large_files)):
        ctx.unresolved.append(Unresolved(
            "SKIPPED_LARGE_FILE",
            f"跳过超大源码文件（超过单文件大小上限）: {rel_large}",
            [Evidence(rel_large, 0, "large_file", rel_large)],
            "超大生成/压缩文件未纳入静态分析，可能遗漏其中声明的调用或配置",
        ))
    for rel_dir in sorted(set(skipped_dirs)):
        ctx.unresolved.append(Unresolved(
            "SKIPPED_DIR",
            f"跳过产物名目录（内含源码文件，未纳入分析）: {rel_dir}",
            [Evidence(rel_dir, 0, "skipped_dir", rel_dir)],
            "若其中为业务代码，请移出产物名目录或用 .dda.yml frontend_src_dirs/exclude 调整范围",
        ))
    ctx.java_index = JavaIndex(root, modules, maven)
    for w in cfg_warns:
        ctx.infos.append(("CONFIG_WARN", w, []))
    if modules and not versions.spring_boot and not versions.spring_cloud:
        ctx.unresolved.append(
            Unresolved("UNKNOWN_VERSION", "未能从 pom.xml 识别 Spring Boot / Spring Cloud 版本，按通用别名与默认值处理")
        )

    extra_roots = [p.resolve() for p in extra_configs or []]
    extra_files = _collect_extra_files(extra_roots)
    evidence_paths: dict[Path, str] = {}
    for index, extra in enumerate(extra_roots):
        for path in _collect_extra_files([extra]):
            try:
                label = path.relative_to(root).as_posix()
            except ValueError:
                rel = path.name if extra.is_file() else path.relative_to(extra).as_posix()
                label = f"extra-config:{index}/{rel}"
            evidence_paths.setdefault(path, label)
    all_claimed: set[Path] = set()
    active_seen: list[str] = []
    staged_services = []

    # 第一遍：加载每个模块基础配置以识别服务名、端口、是否网关
    probed: list[tuple[Module, PropertySet, list[str], list[str], list[Unresolved], bool]] = []
    for mod in modules:
        ps0, act, ufiles, unres, deg = build_property_set(
            mod.rel or root.name, mod.resource_dir, root, eff_profile, [], cfg.get("env") or {}, force_fallback_yaml
        )
        ctx.degraded = ctx.degraded or deg
        probed.append((mod, ps0, act, ufiles, unres, deg))

    gw_artifacts = frozenset({"spring-cloud-starter-gateway", "spring-cloud-starter-gateway-server-webflux",
                              "spring-cloud-starter-gateway-server-webmvc"})
    extra_map = cfg.get("extra_config_map") or {}
    for mod, ps0, act, ufiles, unres, _ in probed:
        name_res = ps0.get("spring.application.name")
        has_gw_dep = (
            maven.has_dependency(mod.rel, gw_artifacts)
            if mod.rel in maven.xml
            else any(has_dep(mod.pom_text, a) for a in gw_artifacts)
        )
        is_gw = has_gw_dep or ps0.has_prefix("spring.cloud.gateway")
        fallback_name = Path(mod.rel).name if mod.rel else root.name
        pre_matched_extra: list[Path] = []
        if name_res is None and not is_gw and extra_files:
            # 若模块在本地无 spring.application.name，但通过 --extra-config（或 extra_config_map）按目录名映射了外部快照，先尝试合并外部快照。
            for cand_name in dict.fromkeys(x for x in (mod.rel, fallback_name) if x):
                m_ex, c_ex = _map_extra_files_to_service(
                    cand_name, act, ps0, extra_files, root, extra_map, evidence_paths
                )
                if m_ex:
                    pre_matched_extra = m_ex
                    all_claimed |= c_ex
                    ps0, act, ufiles, unres, deg = build_property_set(
                        cand_name, mod.resource_dir, root, eff_profile, m_ex, cfg.get("env") or {}, force_fallback_yaml, evidence_paths
                    )
                    ctx.degraded = ctx.degraded or deg
                    name_res = ps0.get("spring.application.name")
                    is_gw = has_gw_dep or ps0.has_prefix("spring.cloud.gateway")
                    break
        if name_res is None and not is_gw and not pre_matched_extra:
            # 无 spring.application.name 的普通库模块不建服务节点，但保留解析错误
            ctx.unresolved.extend(u for u in unres if u.kind == "PARSE_ERROR")
            continue

        svc_name = (
            name_res.value.strip()
            if (name_res and name_res.source != SourceKind.UNKNOWN and name_res.value.strip())
            else fallback_name
        )
        matched_extra, claimed = _map_extra_files_to_service(
            svc_name, act, ps0, extra_files, root, extra_map, evidence_paths
        )
        all_claimed |= claimed
        merged_extra = list(dict.fromkeys([*pre_matched_extra, *matched_extra]))
        if merged_extra and merged_extra != pre_matched_extra:
            ps, act, ufiles, unres, deg = build_property_set(
                svc_name, mod.resource_dir, root, eff_profile, merged_extra, cfg.get("env") or {}, force_fallback_yaml, evidence_paths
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
            version=ctx.module_versions.get(mod.rel),
            _java=list(ctx.java_index.files.get(mod.rel, [])) if ctx.java_index is not None else None,
            java_read_errors=list(ctx.java_index.read_errors.get(mod.rel, [])) if ctx.java_index is not None else [],
        )
        staged_services.append(svc)

    service_names: dict[str, list[Service]] = {}
    for svc in staged_services:
        service_names.setdefault(svc.name.lower(), []).append(svc)
    for svc in staged_services:
        duplicates = service_names[svc.name.lower()]
        if len(duplicates) > 1:
            svc.identity = f"{'gw' if svc.is_gateway else 'svc'}:{svc.name}@{stable_id(svc.module.rel)}"
        ctx.services[svc.node_id if len(duplicates) > 1 else svc.name] = svc
        local_values = cfg.get('local_ms') or {}
        local_v = float(local_values.get(svc.node_id, local_values.get(svc.name, 0)))
        ctx.graph.add_node(
            Node(
                id=svc.node_id,
                kind="GW" if svc.is_gateway else "SVC",
                name=svc.name,
                module_path=svc.module.rel,
                port=svc.port,
                local_ms=Interval.exact(local_v),
            )
        )
    for name, services in service_names.items():
        if len(services) > 1:
            ctx.unresolved.append(Unresolved(
                'AMBIGUOUS_SERVICE',
                f'服务名 {name!r} 出现在多个模块，已隔离节点；按名称关联时需要额外证据',
                [Evidence(f'{svc.module.rel}/pom.xml'.lstrip('/'), 1, 'service module', svc.module.rel)
                 for svc in services], 'service-name:' + name,
            ))

    for ef in extra_files:
        if ef not in all_claimed:
            rel = evidence_paths[ef]
            ev = ctx.ev(Evidence(rel, 1, ef.name, rel))
            message = f"外部配置文件 {rel} 未匹配到任何服务"
            ctx.infos.append(("UNMAPPED_EXTRA_CONFIG", message, [ev]))
            ctx.unresolved.append(Unresolved("UNMAPPED_EXTRA_CONFIG", message, [ev],
                                              "显式提供的配置未参与计算，需核对服务名或 extra_config_map"))

    run_all_extractors(ctx)
    for edge in ctx.graph.edges.values():
        if edge.callee.startswith('ext:ambiguous-service:'):
            edge.binding_status = 'AMBIGUOUS'
            edge.analysis_gaps.append('服务名对应多个独立模块，未选择其中一个目标')
    # 解析缺口按服务的实际可见模块和父链传播；独立子系统不互相污染。
    model_scopes = {}
    for svc in ctx.services.values():
        visible = maven.visible(svc.module.rel)
        model_scopes[svc.node_id] = visible | {
            parent for module in visible for parent in maven.lineage(module)
        }

    def record_model_gap(kind, module, file, message):
        evidence = [Evidence(file, 1, kind, message)]
        affected = [node for node, scope in model_scopes.items() if module in scope]
        for impact in affected or ['module:' + module]:
            ctx.unresolved.append(Unresolved(kind, message, evidence, impact))

    for rel, message in dict.fromkeys(ctx.java_index.issues):
        owners = [m.rel for m in modules if rel.startswith(m.rel + '/') or not m.rel]
        owner = max(owners, key=len) if owners else ''
        record_model_gap('JAVA_PARSE_GAP', owner, rel, message)
    for rel, message in dict.fromkeys(maven.issues):
        record_model_gap('MAVEN_MODEL_GAP', rel, f'{rel}/pom.xml'.lstrip('/'), message)
    for svc in ctx.services.values():
        ctx.unresolved.extend(svc.props.unresolved)
        for rel, err_msg in dict.fromkeys(svc.java_read_errors):
            ev = ctx.ev(Evidence(rel, 0, "java_read", rel))
            ctx.unresolved.append(Unresolved("PARSE_ERROR", f"{svc.name}: 无法读取 Java 文件 {rel} ({err_msg})", [ev], svc.node_id))

    if entries:
        missing = [entry for entry in entries if not select_entries(ctx.graph, [entry])]
        if missing:
            raise ValueError(f"未找到入口: {', '.join(missing)}")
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

    # 诊断同样需要可追溯原文，不能输出指向不存在证据的 JSON 引用。
    for u_item in ctx.unresolved:
        for evidence in u_item.evidence:
            ctx.ev(evidence)
    for f_item in findings:
        for evidence in f_item.evidence:
            ctx.ev(evidence)
    ctx.unresolved = list({(u.kind, u.message, u.impact, tuple(e.id for e in u.evidence)): u
                           for u in ctx.unresolved}.values())

    prof_label = eff_profile or (",".join(active_seen) if active_seen else "default")
    exit_code = compute_exit_code(findings, fail_on, scan_status(ctx, chains, truncated))
    # --slo 是门禁：求解证明不可行必须阻断（2），证据不足至少警告（1），
    # 不得出现 SLO 不可行却 exit 0 的静默放行。
    if solver_res:
        if any(s.status == "INFEASIBLE" for s in solver_res):
            exit_code = max(exit_code, 2 if fail_on.lower() != "none" else 1)
        elif any(s.status == "INSUFFICIENT_EVIDENCE" for s in solver_res):
            exit_code = max(exit_code, 1)
    jdata = build_json_report(
        ctx, prof_label, chains, metrics_map, findings, solver_res, exit_code, deterministic, truncated
    )
    md = render_markdown(
        ctx, prof_label, chains, metrics_map, findings, solver_res, exit_code, deterministic, truncated
    )
    return ScanResult(ctx, prof_label, chains, metrics_map, findings, solver_res, truncated, exit_code, jdata, md)


def discover_all_profiles(repo: Path, config_path: Path | None = None, extra_configs: list[Path] | None = None) -> list[str]:
    root = repo.resolve()
    if config_path is not None:
        cfg_file: Path | None = config_path
    else:
        default_cfg = root / ".dda.yml"
        cfg_file = None if (default_cfg.is_symlink() and not is_within_root(default_cfg, root)) else default_cfg
    cfg, _ = load_config(cfg_file if (cfg_file and cfg_file.exists()) else None)
    modules, _ = walk(root, cfg.get("exclude") or [])
    profs: set[str] = {"default"}
    for m in modules:
        profs.update(list_profiles(m.resource_dir, root))
    if cfg.get("profile"):
        profs.update(x.strip() for x in cfg["profile"].split(",") if x.strip())
    for extra in _collect_extra_files([p.resolve() for p in extra_configs or []]):
        loaded, _ = read_config_file(extra, root, evidence_path=extra.name)
        for fact in loaded.facts if loaded else []:
            if fact.doc_profile:
                profs.update(extract_profile_names(fact.doc_profile))
    return sorted(profs)
