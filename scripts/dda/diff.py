"""Git 基线与工作区的环境、链路指标和风险对比；基线临时目录位于系统临时目录，不写入目标仓库。"""
from __future__ import annotations

import io
import posixpath
import re
import subprocess
import tarfile
import tempfile
from pathlib import Path

from .discover import is_within_root
from .model import SEVERITY_ORDER, Evidence, Finding, Unresolved
from .analysis import chain_analysis_gaps
from .pipeline import ScanResult, run_scan, discover_all_profiles
from .redact import redact_text, scrub_json
from .report import scan_status


class DiffError(RuntimeError):
    pass


_LINK_FILTER_ERRORS = tuple(
    getattr(tarfile, name)
    for name in ("AbsoluteLinkError", "LinkOutsideDestinationError", "LinkFallbackError")
    if hasattr(tarfile, name)
)


def _extract_baseline(tar_bytes: bytes, base_dir: Path) -> list[str]:
    """安全展开 Git 基线归档：放行仓内符号链接，跳过指向仓外的链接，危险路径或特殊条目报错。"""
    skipped_links: list[str] = []
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as archive:
        if hasattr(tarfile, "data_filter"):
            def safe_member(member: tarfile.TarInfo, dest: str):
                try:
                    return tarfile.data_filter(member, dest)
                except tarfile.FilterError as exc:
                    if (member.issym() or member.islnk()) and (
                        not _LINK_FILTER_ERRORS or isinstance(exc, _LINK_FILTER_ERRORS)
                    ):
                        skipped_links.append(member.name)
                        return None
                    raise

            try:
                archive.extractall(path=base_dir, filter=safe_member)
            except tarfile.FilterError as exc:
                raise DiffError(f"Git 基线包含无法安全展开的路径或条目: {exc}") from exc
            return sorted(set(skipped_links))

        # 兼容未包含 tarfile.data_filter 的旧补丁版 Python（3.10.0–3.10.11 / 3.11.0–3.11.3）
        safe_members: list[tarfile.TarInfo] = []
        link_paths: set[str] = set()
        for member in archive.getmembers():
            name = member.name.replace("\\", "/")
            if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
                raise DiffError(f"Git 基线包含无法安全展开的路径: {member.name}")
            norm_name = posixpath.normpath(name)
            if norm_name == "." and member.isdir():
                safe_members.append(member)
                continue
            if norm_name in ("..", ".") or norm_name.startswith("../"):
                raise DiffError(f"Git 基线包含无法安全展开的路径: {member.name}")
            if not (member.isreg() or member.isdir() or member.issym() or member.islnk()):
                raise DiffError(f"Git 基线包含无法安全展开的特殊条目: {member.name}")
            if member.issym() or member.islnk():
                linkname = member.linkname.replace("\\", "/")
                if linkname.startswith("/") or re.match(r"^[A-Za-z]:", linkname):
                    skipped_links.append(member.name)
                    continue
                if member.issym():
                    parent = posixpath.dirname(norm_name)
                    joined = posixpath.normpath(posixpath.join(parent, linkname)) if parent else posixpath.normpath(linkname)
                else:
                    joined = posixpath.normpath(linkname)
                if joined == ".." or joined.startswith("../") or joined.startswith("/"):
                    skipped_links.append(member.name)
                    continue
                if member.issym():
                    # 旧版 tarfile 不转换分隔符，Windows 会创建含正斜杠却无法读取的相对链接。
                    member.linkname = str(Path(member.linkname))
                link_paths.add(norm_name)
            safe_members.append(member)
        for member in safe_members:
            norm_name = posixpath.normpath(member.name.replace("\\", "/"))
            parts = norm_name.split("/")
            for i in range(1, len(parts)):
                if "/".join(parts[:i]) in link_paths:
                    raise DiffError(f"Git 基线包含经由符号链接目录展开的路径: {member.name}")
        archive.extractall(path=base_dir, members=safe_members)
        for rel_link in sorted(link_paths):
            extracted = base_dir / rel_link
            if extracted.is_symlink() and not is_within_root(extracted, base_dir):
                extracted.unlink(missing_ok=True)
                skipped_links.append(rel_link)
    return sorted(set(skipped_links))


def _record_skipped_links(res: ScanResult, skipped: list[str], side_label: str) -> None:
    if not skipped:
        return
    res.ctx.skipped_links = sorted(set(res.ctx.skipped_links) | set(skipped))
    existing = {(u.kind, u.message, u.impact) for u in res.ctx.unresolved}
    for rel_link in skipped:
        ev = res.ctx.ev(Evidence(rel_link, 0, "symlink", rel_link))
        msg = f"{side_label}跳过指向仓库外部的符号链接: {rel_link}"
        impact = "外部链接目标未纳入静态分析，可能导致配置或源码遗漏"
        if ("SKIPPED_SYMLINK", msg, impact) not in existing:
            res.ctx.unresolved.append(Unresolved("SKIPPED_SYMLINK", msg, [ev], impact))
            existing.add(("SKIPPED_SYMLINK", msg, impact))


def _git(repo: Path, *args: str) -> bytes:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if proc.returncode != 0:
        raise DiffError(f"git {' '.join(args)} 失败: {proc.stderr.decode('utf-8', 'replace').strip()}")
    return proc.stdout


def run_diff(
    repo: Path,
    base_ref: str,
    profile: str | None = None,
    frontend_mode: str | None = None,
    extra_configs: list[Path] | None = None,
    entries: list[str] | None = None,
    slo_ms: int | None = None,
    config_path: Path | None = None,
    fail_on: str = "high",
    deterministic: bool = False,
    all_profiles: bool = False,
) -> tuple[dict, str, int]:
    """比较同一环境、同一配置来源的 Git 基线与当前工作区。"""
    root = repo.resolve()
    if not base_ref or base_ref.startswith("-") or any(ord(ch) < 32 or ord(ch) == 127 for ch in base_ref):
        raise DiffError(f"非法的 Git 基线引用: {base_ref!r}")
    sha = _git(root, "rev-parse", "--verify", "--end-of-options", f"{base_ref}^{{commit}}").decode("utf-8").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{40,64}", sha):
        raise DiffError(f"无法解析为有效的 Git 提交 SHA: {sha!r}")
    changed_raw = _git(root, "diff", "--name-only", "-z", sha, "--").decode("utf-8", "replace").split("\0")
    untracked_raw = _git(root, "ls-files", "--others", "--exclude-standard", "-z").decode("utf-8", "replace").split("\0")
    changed_files = sorted(set(filter(None, changed_raw + untracked_raw)))
    # 每次在系统临时目录创建独立基线目录，避免写入或污染目标仓库（支持只读仓库）。
    with tempfile.TemporaryDirectory(prefix="dda-base-") as temporary:
        base_dir = Path(temporary).resolve()
        base_skipped_links = _extract_baseline(_git(root, "archive", "--format=tar", sha, "--"), base_dir)

        def baseline_path(path: Path) -> Path:
            resolved = path.resolve()
            try:
                return base_dir / resolved.relative_to(root)
            except ValueError:
                return resolved

        baseline_config = baseline_path(config_path) if config_path else None
        baseline_extra = [baseline_path(p) for p in extra_configs or []]
        if baseline_config and not baseline_config.exists():
            raise DiffError("指定的仓库内 --config 在 Git 基线中不存在，无法完成同口径对比")
        if any(not p.exists() for p in baseline_extra):
            raise DiffError("指定的仓库内 --extra-config 在 Git 基线中不存在，无法完成同口径对比")
        configured_paths = list(extra_configs or []) + ([config_path] if config_path else [])
        shared_override = any(not p.resolve().is_relative_to(root) for p in configured_paths)
        profiles: list[str | None] = [profile]
        if all_profiles:
            profiles = list(sorted(set(discover_all_profiles(root, config_path, extra_configs)) |
                                   set(discover_all_profiles(base_dir, baseline_config, baseline_extra))))
        reports = {}
        markdown = []
        for selected in profiles:
            base_res = run_scan(
                base_dir,
                profile=selected,
                frontend_mode=frontend_mode,
                entries=entries,
                extra_configs=baseline_extra,
                slo_ms=slo_ms,
                config_path=baseline_config,
                fail_on=fail_on,
                deterministic=deterministic,
            )
            _record_skipped_links(base_res, base_skipped_links, "基线")
            head_res = run_scan(
                root,
                profile=selected,
                frontend_mode=frontend_mode,
                entries=entries,
                extra_configs=extra_configs,
                slo_ms=slo_ms,
                config_path=config_path,
                fail_on=fail_on,
                deterministic=deterministic,
            )
            data, md, code = _compare_results(
                base_ref, sha, changed_files, base_res, head_res, slo_ms, fail_on,
                base_skipped_links=base_skipped_links,
            )
            data["profile"] = head_res.profile
            data["shared_external_override"] = shared_override
            if shared_override:
                md += "\n> 仓库外配置作为同一份共享覆盖应用于基线和当前版本；没有历史外部快照对比。\n"
            reports[selected or head_res.profile] = data
            markdown.append(f"## 环境 {head_res.profile}\n\n{md}")
        if not all_profiles:
            return data, md, code
        worst = max(item["exit_code"] for item in reports.values())
        all_base_skipped = sorted({p for item in reports.values() for p in item.get("skipped_links", {}).get("base", [])})
        all_head_skipped = sorted({p for item in reports.values() for p in item.get("skipped_links", {}).get("head", [])})
        data = {"base_ref": base_ref, "base_sha": sha, "profiles": reports,
                "skipped_links": {"base": all_base_skipped, "head": all_head_skipped},
                "exit_code": worst, "changed_files": changed_files}
        md = f"# 多环境超时链 Diff 报告\n\n退出码：`{worst}`\n\n" + "\n\n".join(markdown)
        return data, md, worst


def _stable_scope(scope: str) -> str:
    """request_scope 含 AST 兄弟序号，加一行无关代码即变；签名只保留文件与业务标识。"""
    if ">" in scope or ":call_expression:" in scope or ":function_declaration:" in scope:
        files = []
        for part in scope.split(">"):
            head = part.split(":", 1)[0]
            if head and head not in files:
                files.append(head)
        tail = scope.rsplit(":", 2)
        return ">".join(files) + (":" + ":".join(tail[-2:]) if len(tail) >= 3 else "")
    return scope


def _stable_edge_key(res: ScanResult, edge_id: str) -> tuple:
    edge = res.ctx.graph.edges.get(edge_id)
    if edge is None:
        return (edge_id,)
    return (
        edge.caller, edge.callee, edge.kind, edge.client_name,
        _stable_scope(edge.request_scope),
        tuple(ep.label for ep in edge.endpoints),
    )


def _fkey(f: Finding, res: ScanResult | None = None) -> tuple:
    # 资源、单位规则可能没有调用边；按配置字段区分，避免多个问题互相覆盖。
    # 不使用行号或原始值，使无关换行和同一字段数值变化保持同一身份。
    evidence_key = tuple(sorted({(e.file, e.key) for e in f.evidence}))
    edge_key = tuple(_stable_edge_key(res, eid) if res is not None else (eid,) for eid in f.edge_ids)
    return (f.rule, edge_key, f.method_class, evidence_key)


def _compare_results(
    base_ref: str,
    sha: str,
    changed_files: list[str],
    base: ScanResult,
    head: ScanResult,
    slo_ms: int | None,
    fail_on: str,
    base_skipped_links: list[str] | None = None,
) -> tuple[dict, str, int]:
    if base_skipped_links:
        _record_skipped_links(base, base_skipped_links, "基线")
    base_skipped = sorted(set(base_skipped_links or []) | set(base.ctx.skipped_links))
    head_skipped = sorted(set(head.ctx.skipped_links))
    base_f = {_fkey(f, base): f for f in base.findings if not f.suppressed}
    head_f = {_fkey(f, head): f for f in head.findings if not f.suppressed}

    new_f: list[Finding] = []
    worsened_f: list[tuple[Finding, Finding]] = []
    resolved_f: list[Finding] = []
    base_status = scan_status(base.ctx, base.chains, base.truncated_chains)
    head_status = scan_status(head.ctx, head.chains, head.truncated_chains)

    for k, hf in head_f.items():
        if k not in base_f:
            new_f.append(hf)
        elif SEVERITY_ORDER[hf.severity] > SEVERITY_ORDER[base_f[k].severity]:
            worsened_f.append((base_f[k], hf))
    for k, bf in base_f.items():
        if k not in head_f and head_status == "complete":
            resolved_f.append(bf)

    # 按稳定业务路径签名（节点名序列 + method_class + 边业务标识）对齐链路指标，不依赖易变 edge.id 序号后缀
    def sig(res: ScanResult, cid: str) -> tuple:
        ch = next(c for c in res.chains if c.id == cid)
        return (
            tuple(res.ctx.graph.nodes[n].name for n in ch.nodes),
            ch.method_class,
            tuple(
                (
                    res.ctx.graph.edges[e].kind,
                    res.ctx.graph.edges[e].client_name,
                    _stable_scope(res.ctx.graph.edges[e].request_scope),
                    tuple(ep.label for ep in res.ctx.graph.edges[e].endpoints),
                )
                for e in ch.edges
            ),
        )

    def sig_keys(res: ScanResult) -> dict[str, tuple]:
        # 同文件同路径的多个请求稳定签名相同，按原始作用域顺序加出现序消歧，
        # 无关代码插入不改变相对顺序，同一请求仍对齐。
        ordered = sorted(
            res.chains,
            key=lambda c: (sig(res, c.id),
                           tuple(res.ctx.graph.edges[e].request_scope for e in c.edges)),
        )
        counts: dict[tuple, int] = {}
        out: dict[str, tuple] = {}
        for c in ordered:
            s = sig(res, c.id)
            occ = counts.get(s, 0)
            counts[s] = occ + 1
            out[c.id] = (*s, occ)
        return out

    base_keys = sig_keys(base)
    head_keys = sig_keys(head)
    base_m = {base_keys[c.id]: base.metrics_map[c.id] for c in base.chains}
    base_chains = {base_keys[c.id]: c for c in base.chains}
    head_m = {head_keys[c.id]: (c, head.metrics_map[c.id]) for c in head.chains}

    deltas: list[dict] = []
    slo_breached = False
    possible_slo_breaches: list[dict] = []
    analysis_regressions: list[dict] = []
    for s_key, (hc, hm) in sorted(head_m.items()):
        bm = base_m.get(s_key)
        path_s = " -> ".join(s_key[0])
        head_gaps = chain_analysis_gaps(head.ctx, hc)
        base_gaps = chain_analysis_gaps(base.ctx, base_chains[s_key]) if s_key in base_chains else []
        if set(head_gaps) - set(base_gaps):
            analysis_regressions.append({"chain_id": hc.id, "path": path_s, "analysis_gaps": head_gaps})
        hm_wall = hm.user_worst_wall if hm.user_worst_wall is not None else hm.user_worst
        bm_wall = (bm.user_worst_wall if bm.user_worst_wall is not None else bm.user_worst) if bm is not None else None
        if slo_ms is not None:
            aligned_worsened = (hm.user_worst.has_inf or hm.user_worst.hi > slo_ms) and (
                bm is None
                or (not bm.user_worst.has_inf and bm.user_worst.hi <= slo_ms)
                or hm.user_worst.hi > bm.user_worst.hi
                or hm.user_worst.lo > bm.user_worst.lo
            )
            wall_worsened = (hm_wall.has_inf or hm_wall.hi > slo_ms) and (
                bm_wall is None
                or (not bm_wall.has_inf and bm_wall.hi <= slo_ms)
                or hm_wall.hi > bm_wall.hi
                or hm_wall.lo > bm_wall.lo
            )
            if aligned_worsened or wall_worsened:
                definite_aligned = aligned_worsened and hm.user_worst.lo > slo_ms
                definite_wall = wall_worsened and hm_wall.lo > slo_ms
                if not head_gaps and not base_gaps and (definite_aligned or definite_wall):
                    slo_breached = True
                else:
                    possible_slo_breaches.append({
                        "chain_id": hc.id,
                        "path": path_s,
                        "user_worst": hm.user_worst.to_json(),
                        "user_worst_wall": hm_wall.to_json(),
                        "analysis_gaps": head_gaps,
                    })
        if bm is None:
            deltas.append({
                "path": path_s, "method_class": s_key[1], "status": "NEW_CHAIN",
                "user_worst": f"N/A -> {hm.user_worst.fmt()}",
                "user_worst_wall": f"N/A -> {hm_wall.fmt()}",
                "amplification": f"N/A -> {hm.amplification.fmt('x')}",
                "max_zombie": f"N/A -> {hm.max_zombie.fmt()}",
            })
        elif (
            bm.user_worst.to_json() != hm.user_worst.to_json()
            or (bm_wall is not None and bm_wall.to_json() != hm_wall.to_json())
            or bm.amplification.to_json() != hm.amplification.to_json()
            or bm.max_zombie.to_json() != hm.max_zombie.to_json()
        ):
            bm_wall_fmt = bm_wall.fmt() if bm_wall is not None else bm.user_worst.fmt()
            deltas.append({
                "path": path_s, "method_class": s_key[1], "status": "CHANGED",
                "user_worst": f"{bm.user_worst.fmt()} -> {hm.user_worst.fmt()}",
                "user_worst_wall": f"{bm_wall_fmt} -> {hm_wall.fmt()}",
                "amplification": f"{bm.amplification.fmt('x')} -> {hm.amplification.fmt('x')}",
                "max_zombie": f"{bm.max_zombie.fmt()} -> {hm.max_zombie.fmt()}",
            })

    for s_key in sorted(set(base_m) - set(head_m)):
        bm = base_m[s_key]
        bm_wall = bm.user_worst_wall if bm.user_worst_wall is not None else bm.user_worst
        deltas.append({
            "path": " -> ".join(s_key[0]),
            "method_class": s_key[1],
            "status": "REMOVED_CHAIN",
            "user_worst": f"{bm.user_worst.fmt()} -> N/A",
            "user_worst_wall": f"{bm_wall.fmt()} -> N/A",
            "amplification": f"{bm.amplification.fmt('x')} -> N/A",
            "max_zombie": f"{bm.max_zombie.fmt()} -> N/A",
        })

    # 退出码：新增/恶化的 finding 达到 fail_on，或违反 --slo -> 2；新增 MED 警告 -> 1；否则 0
    gated = new_f + [hf for _, hf in worsened_f]
    fo = fail_on.lower()
    exit_code = 0
    if slo_breached:
        exit_code = 2
    elif fo != "none" and any(f.gate_eligible and SEVERITY_ORDER[f.severity] >= SEVERITY_ORDER[fo.upper()] for f in gated):
        exit_code = 2
    elif any(SEVERITY_ORDER[f.severity] >= SEVERITY_ORDER["MED"] for f in gated):
        exit_code = 1

    if base_status != "complete" or head_status != "complete" or base_skipped or head_skipped:
        exit_code = max(1, exit_code)
    if possible_slo_breaches or analysis_regressions:
        exit_code = max(1, exit_code)

    evidence_files = {
        e.file.replace("\\", "/")
        for res_side in (base, head)
        for e in res_side.ctx.evidence.values()
        if e.file and e.file != "defaults.json"
    }
    changed_norm = {f.replace("\\", "/") for f in changed_files}
    has_relevant_changes = bool(
        new_f
        or worsened_f
        or resolved_f
        or deltas
        or analysis_regressions
        or possible_slo_breaches
        or (changed_norm & evidence_files)
    )

    data = {
        "base_scan_status": base_status,
        "head_scan_status": head_status,
        "base_unresolved": [u.to_json() for u in base.ctx.unresolved],
        "head_unresolved": [u.to_json() for u in head.ctx.unresolved],
        "skipped_links": {"base": base_skipped, "head": head_skipped},
        "base_ref": base_ref,
        "base_sha": sha,
        "relevant_changes": has_relevant_changes,
        "changed_files": changed_files,
        "new_findings": [f.to_json() for f in new_f],
        "worsened_findings": [{"before": b.to_json(), "after": a.to_json()} for b, a in worsened_f],
        "resolved_findings": [f.to_json() for f in resolved_f],
        "chain_deltas": deltas,
        "slo_breached": slo_breached,
        "possible_slo_breaches": possible_slo_breaches,
        "analysis_regressions": analysis_regressions,
        "exit_code": exit_code,
    }

    lines = [
        f"# 超时链 Diff 报告（基线 `{base_ref}` @ `{sha[:8]}` → 当前工作区）",
        "",
        f"- **扫描状态**: 基线 `{base_status}` → 当前 `{head_status}`；不完整扫描不确认问题已消除。",
        "- SLO 门禁仅阻断新增或恶化的超限；既有未恶化超限仍需在全量扫描中核查。",
        "- 目标关联、请求作用域或重试预算未知时只报告分析缺口，不将未知上界直接判为确定的 SLO 超限。",
        f"- **退出码**: `{exit_code}` | 新增问题: `{len(new_f)}` | 恶化问题: `{len(worsened_f)}` | 已修复问题: `{len(resolved_f)}` | 指标变化链: `{len(deltas)}`",
        "",
    ]
    if base_skipped or head_skipped:
        lines.append(
            f"- **跳过指向仓库外部的符号链接（分析不完整）**：基线 `{len(base_skipped)}` 项 | 当前工作区 `{len(head_skipped)}` 项；"
            "若跳过的是配置文件链接，可能导致基线与当前版本结论不一致，需人工核对。"
        )
        if base_skipped:
            lines.append(f"  - 基线跳过：{', '.join(f'`{p}`' for p in base_skipped)}")
        if head_skipped:
            lines.append(f"  - 当前工作区跳过：{', '.join(f'`{p}`' for p in head_skipped)}")
        lines.append("")
    if analysis_regressions or possible_slo_breaches:
        lines.append(f"- 分析能力退化：`{len(analysis_regressions)}` 条链；待核实的 SLO 超限：`{len(possible_slo_breaches)}` 条链。")
        lines.append("")
    if deltas:
        lines.append("## 1. 链路指标变化")
        lines.append("")
        lines.append("| 路径 | 方法类 | 状态 | 用户感知最坏 | 墙钟上界 | 重试放大 | 最大僵尸时长 |")
        lines.append("|---|---|---|---|---|---|---|")
        for d in deltas:
            lines.append(
                f"| {d['path']} | `{d['method_class']}` | {d['status']} | {d['user_worst']} | {d['user_worst_wall']} | {d['amplification']} | {d['max_zombie']} |"
            )
        lines.append("")
    if new_f or worsened_f:
        lines.append("## 2. 新增或恶化问题")
        lines.append("")
        for f in new_f:
            lines.append(f"- **[NEW][{f.severity}] `{f.rule}`**：{f.message}")
        for bf, af in worsened_f:
            lines.append(f"- **[WORSENED {bf.severity}→{af.severity}] `{af.rule}`**：{af.message}")
        lines.append("")
    if resolved_f:
        lines.append("## 3. 已消除问题")
        lines.append("")
        for f in resolved_f:
            lines.append(f"- **[RESOLVED][{f.severity}] `{f.rule}`**：{f.message}")
        lines.append("")
    scrubbed = scrub_json(data)
    assert isinstance(scrubbed, dict)
    return scrubbed, redact_text("\n".join(lines)), exit_code
