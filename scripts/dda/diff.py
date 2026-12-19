"""Diff 模式（见设计方案 v2 第 12 节）：基于 git archive 导出基线至 <repo>/.dda/base-<sha>（不落 C 盘）并对比链路与问题。"""
from __future__ import annotations

import shutil
import subprocess
import tarfile
import io
from pathlib import Path

from .model import SEVERITY_ORDER, Finding
from .pipeline import ScanResult, run_scan

RELEVANT_EXTS = (".yml", ".yaml", ".properties", ".java", ".js", ".ts", ".vue", ".xml", ".json")


class DiffError(RuntimeError):
    pass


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
) -> tuple[dict, str, int]:
    """返回 (diff_json, diff_markdown, exit_code)。"""
    root = repo.resolve()
    sha = _git(root, "rev-parse", "--verify", base_ref).decode("utf-8").strip()
    short_sha = sha[:8]

    # 检查是否有相关文件变更（含未提交工作区变更）
    changed_raw = _git(root, "diff", "--name-only", sha).decode("utf-8", "replace").splitlines()
    untracked_raw = _git(root, "ls-files", "--others", "--exclude-standard").decode("utf-8", "replace").splitlines()
    changed_files = sorted({f.strip() for f in (changed_raw + untracked_raw) if f.strip()})
    relevant = [
        f for f in changed_files
        if f.endswith(RELEVANT_EXTS) or Path(f).name.startswith(".env") or Path(f).name == ".dda.yml"
    ]
    if changed_files and not relevant:
        data = {
            "base_ref": base_ref,
            "base_sha": sha,
            "relevant_changes": False,
            "changed_files": changed_files,
            "new_findings": [],
            "resolved_findings": [],
            "chain_deltas": [],
            "exit_code": 0,
        }
        md = f"# 超时链 Diff 报告（基线 `{base_ref}` @ `{short_sha}`）\n\n无超时/重试相关文件变更，跳过全量对比。\n"
        return data, md, 0

    # 导出基线到 <repo>/.dda/base-<short_sha>，禁止使用系统 C 盘临时目录
    dda_dir = root / ".dda"
    dda_dir.mkdir(parents=True, exist_ok=True)
    base_dir = dda_dir / f"base-{short_sha}"
    if base_dir.exists():
        shutil.rmtree(base_dir)
    base_dir.mkdir(parents=True, exist_ok=True)

    try:
        tar_bytes = _git(root, "archive", "--format=tar", sha)
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tf:
            tf.extractall(path=base_dir)

        base_res = run_scan(
            base_dir, profile=profile, frontend_mode=frontend_mode, extra_configs=extra_configs,
            entries=entries, slo_ms=slo_ms, config_path=config_path, fail_on=fail_on, deterministic=deterministic,
        )
    finally:
        if base_dir.exists():
            shutil.rmtree(base_dir, ignore_errors=True)

    head_res = run_scan(
        root, profile=profile, frontend_mode=frontend_mode, extra_configs=extra_configs,
        entries=entries, slo_ms=slo_ms, config_path=config_path, fail_on=fail_on, deterministic=deterministic,
    )
    return _compare_results(base_ref, sha, changed_files, base_res, head_res, slo_ms, fail_on)


def _fkey(f: Finding) -> tuple:
    return (f.rule, tuple(f.edge_ids), f.method_class)


def _compare_results(
    base_ref: str,
    sha: str,
    changed_files: list[str],
    base: ScanResult,
    head: ScanResult,
    slo_ms: int | None,
    fail_on: str,
) -> tuple[dict, str, int]:
    base_f = {_fkey(f): f for f in base.findings if not f.suppressed}
    head_f = {_fkey(f): f for f in head.findings if not f.suppressed}

    new_f: list[Finding] = []
    worsened_f: list[tuple[Finding, Finding]] = []
    resolved_f: list[Finding] = []

    for k, hf in head_f.items():
        if k not in base_f:
            new_f.append(hf)
        elif SEVERITY_ORDER[hf.severity] > SEVERITY_ORDER[base_f[k].severity]:
            worsened_f.append((base_f[k], hf))
    for k, bf in base_f.items():
        if k not in head_f:
            resolved_f.append(bf)

    # 按路径签名（节点名序列 + method_class）对齐链路指标
    def sig(res: ScanResult, cid: str) -> tuple:
        ch = next(c for c in res.chains if c.id == cid)
        return (tuple(res.ctx.graph.nodes[n].name for n in ch.nodes), ch.method_class)

    base_m = {sig(base, c.id): base.metrics_map[c.id] for c in base.chains}
    head_m = {sig(head, c.id): (c, head.metrics_map[c.id]) for c in head.chains}

    deltas: list[dict] = []
    slo_breached = False
    for s_key, (hc, hm) in sorted(head_m.items()):
        bm = base_m.get(s_key)
        path_s = " -> ".join(s_key[0])
        if slo_ms is not None and (hm.user_worst.has_inf or hm.user_worst.hi > slo_ms):
            if bm is None or (not bm.user_worst.has_inf and bm.user_worst.hi <= slo_ms) or hm.user_worst.hi > bm.user_worst.hi:
                slo_breached = True
        if bm is None:
            deltas.append({
                "path": path_s, "method_class": s_key[1], "status": "NEW_CHAIN",
                "user_worst": f"N/A -> {hm.user_worst.fmt()}",
                "amplification": f"N/A -> {hm.amplification.fmt('x')}",
                "max_zombie": f"N/A -> {hm.max_zombie.fmt()}",
            })
        elif (
            bm.user_worst.to_json() != hm.user_worst.to_json()
            or bm.amplification.to_json() != hm.amplification.to_json()
            or bm.max_zombie.to_json() != hm.max_zombie.to_json()
        ):
            deltas.append({
                "path": path_s, "method_class": s_key[1], "status": "CHANGED",
                "user_worst": f"{bm.user_worst.fmt()} -> {hm.user_worst.fmt()}",
                "amplification": f"{bm.amplification.fmt('x')} -> {hm.amplification.fmt('x')}",
                "max_zombie": f"{bm.max_zombie.fmt()} -> {hm.max_zombie.fmt()}",
            })

    # 退出码：新增/恶化的 finding 达到 fail_on，或违反 --slo -> 2；新增 MED 警告 -> 1；否则 0
    gated = new_f + [hf for _, hf in worsened_f]
    fo = fail_on.lower()
    exit_code = 0
    if slo_breached:
        exit_code = 2
    elif fo != "none" and any(SEVERITY_ORDER[f.severity] >= SEVERITY_ORDER[fo.upper()] for f in gated):
        exit_code = 2
    elif any(SEVERITY_ORDER[f.severity] >= SEVERITY_ORDER["MED"] for f in gated):
        exit_code = 1

    data = {
        "base_ref": base_ref,
        "base_sha": sha,
        "relevant_changes": True,
        "changed_files": changed_files,
        "new_findings": [f.to_json() for f in new_f],
        "worsened_findings": [{"before": b.to_json(), "after": a.to_json()} for b, a in worsened_f],
        "resolved_findings": [f.to_json() for f in resolved_f],
        "chain_deltas": deltas,
        "slo_breached": slo_breached,
        "exit_code": exit_code,
    }

    lines = [
        f"# 超时链 Diff 报告（基线 `{base_ref}` @ `{sha[:8]}` → 当前工作区）",
        "",
        f"- **退出码**: `{exit_code}` | 新增问题: `{len(new_f)}` | 恶化问题: `{len(worsened_f)}` | 已修复问题: `{len(resolved_f)}` | 指标变化链: `{len(deltas)}`",
        "",
    ]
    if deltas:
        lines.append("## 1. 链路指标变化")
        lines.append("")
        lines.append("| 路径 | 方法类 | 状态 | 用户感知最坏 | 重试放大 | 最大僵尸时长 |")
        lines.append("|---|---|---|---|---|---|")
        for d in deltas:
            lines.append(
                f"| {d['path']} | `{d['method_class']}` | {d['status']} | {d['user_worst']} | {d['amplification']} | {d['max_zombie']} |"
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
    return data, "\n".join(lines), exit_code
