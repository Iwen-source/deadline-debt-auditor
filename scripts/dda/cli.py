"""命令行入口（scan / diff / explain）。"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import tempfile
import traceback
from pathlib import Path
from typing import Any

from . import __version__
from .diff import DiffError, run_diff
from .interval import INF, Interval
from .model import stable_id
from .pipeline import ScanResult, discover_all_profiles, run_scan
from .redact import redact_value, scrub_json
from .report import build_json_report, render_json, render_markdown


def _default_out_dir(repo: Path, cmd: str) -> Path:
    """默认报告输出至系统临时目录，避免在被审查业务仓库内写入文件。

    目录名含随机后缀：共享 /tmp 下可预测路径可被预置符号链接重定向覆盖。
    """
    tag = stable_id(repo.as_posix(), n=8)
    return (Path(tempfile.gettempdir()) / "deadline-debt-auditor"
            / f"{repo.name}-{tag}-{secrets.token_hex(4)}" / cmd)


def _add_common_scan_args(p: argparse.ArgumentParser, *, include_dump_stage: bool = True) -> None:
    p.add_argument("repo", help="目标仓库根目录")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--profile", help="指定 Spring profile（逗号分隔）")
    g.add_argument("--all-profiles", action="store_true", help="扫描所有发现的 profile 并输出对比表")
    p.add_argument("--frontend-mode", default=None, help="前端 .env 模式（默认 production）")
    p.add_argument("--extra-config", action="append", default=[], help="本地导出的 Nacos/外部配置目录或文件（可多次指定）")
    p.add_argument("--entry", action="append", default=None, help="限定入口（前端应用名、服务名或网关路由 id）")
    p.add_argument("--slo", type=int, default=None, help="端到端 SLO（毫秒），给出时运行预算求解器")
    p.add_argument("--config", default=None, help=".dda.yml 路径（默认 <repo>/.dda.yml）")
    p.add_argument("--out", default=None, help="报告输出目录（默认写入系统临时目录，不修改目标仓库）")
    p.add_argument("--format", default="md,json", help="输出格式：md,json / md / json")
    p.add_argument("--fail-on", choices=("high", "med", "low", "none"), default="high", help="阻断退出码(2)阈值")
    p.add_argument("--deterministic", action="store_true", help="确定性输出（省略时间戳与绝对路径，供黄金测试对比）")
    if include_dump_stage:
        p.add_argument(
            "--dump-stage",
            choices=("discover", "resolved", "graph", "chains", "metrics"),
            default=None,
            help="输出指定中间阶段 JSON 到 stdout 便于调试",
        )


def _fmt_profile_interval(iv: Interval, unit: str) -> str:
    """区分明确无上限 [∞, ∞] 与未知上界 [lo, ∞]。"""
    if iv.lo == INF:
        return "无上限"
    u = f" {unit}" if unit and unit != "x" else unit
    if iv.hi == INF:
        lo_s = str(int(iv.lo)) if float(iv.lo).is_integer() else f"{iv.lo:.1f}"
        return f"≥ {lo_s}{u}（未知上界）"
    hi_s = str(int(iv.hi)) if float(iv.hi).is_integer() else f"{iv.hi:.1f}"
    return f"{hi_s}{u}"


def build_parser() -> argparse.ArgumentParser:
    ver_str = f"dda {__version__}"
    parser = argparse.ArgumentParser(prog="dda.py", description="deadline-debt-auditor：Spring Cloud + axios 超时链债务审计器")
    parser.add_argument("--version", action="version", version=ver_str)
    sub = parser.add_subparsers(dest="cmd")

    p_scan = sub.add_parser("scan", help="扫描仓库并生成超时链审计报告")
    p_scan.add_argument("--version", action="version", version=ver_str)
    _add_common_scan_args(p_scan)

    p_diff = sub.add_parser("diff", help="与 Git 基线对比受影响链路与新增问题")
    p_diff.add_argument("--version", action="version", version=ver_str)
    _add_common_scan_args(p_diff, include_dump_stage=False)
    p_diff.add_argument("--base", required=True, help="对比基线 git ref（如 HEAD、main）")

    p_exp = sub.add_parser("explain", help="打印单条链或单条边的完整算式推导与证据")
    p_exp.add_argument("--version", action="version", version=ver_str)
    p_exp.add_argument("repo", help="目标仓库根目录")
    p_exp.add_argument("--profile", default=None)
    p_exp.add_argument("--frontend-mode", default=None)
    p_exp.add_argument("--entry", action="append", default=None)
    p_exp.add_argument("--extra-config", action="append", default=[])
    p_exp.add_argument("--config", default=None)
    grp = p_exp.add_mutually_exclusive_group(required=True)
    grp.add_argument("--chain", help="链 ID")
    grp.add_argument("--edge", help="边 ID（支持子串匹配）")
    return parser


def _write_outputs(out_dir: Path, fmts: set[str], md: str, jdata: dict, stem: str = "report") -> None:
    # 拒绝跟随符号链接：输出目录或目标文件为链接时报错，防预置链接重定向覆盖。
    if out_dir.is_symlink():
        raise ValueError(f"输出目录是符号链接，拒绝写入: {out_dir}")
    out_dir.mkdir(parents=True, exist_ok=True)
    if out_dir.is_symlink():
        raise ValueError(f"输出目录是符号链接，拒绝写入: {out_dir}")
    outputs = []
    if "md" in fmts:
        outputs.append((out_dir / f"{stem}.md", md))
    if "json" in fmts:
        outputs.append((out_dir / f"{stem}.json", render_json(jdata)))
    for target, content in outputs:
        if target.is_symlink():
            raise ValueError(f"输出文件是符号链接，拒绝覆盖: {target}")
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(target, flags, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)


def _dump_stage(res: ScanResult, stage: str) -> str:
    ctx = res.ctx
    payload: Any
    if stage == "discover":
        payload = {
            "versions": ctx.versions.to_json(),
            "services": [
                {"name": s.name, "node_id": s.node_id, "is_gateway": s.is_gateway, "port": s.port,
                 "profiles": s.profiles, "config_files": s.config_files}
                for s in ctx.services.values()
            ],
            "frontends": [{"name": f.name, "rel": f.rel} for f in ctx.fronts],
        }
    elif stage == "resolved":
        # 调试输出同样脱敏：密钥类配置值不得打到 stdout/CI 日志。
        payload = {
            s.name: {p.key: {"value": redact_value(p.key, p.raw), "file": p.file, "line": p.line}
                     for p in s.props.entries.values()}
            for s in ctx.services.values()
        }
    elif stage == "graph":
        payload = {
            "nodes": [ctx.graph.nodes[k].to_json() for k in sorted(ctx.graph.nodes)],
            "edges": [ctx.graph.edges[k].to_json() for k in sorted(ctx.graph.edges)],
        }
    elif stage == "chains":
        payload = [c.to_json() for c in res.chains]
    else:
        payload = [res.metrics_map[c.id].to_json() for c in res.chains]
    return json.dumps(scrub_json(payload), ensure_ascii=False, indent=2)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        return 0 if e.code == 0 else 3

    if not args.cmd:
        parser.print_help()
        return 3

    try:
        repo = Path(args.repo).resolve()
        if not repo.exists() or not repo.is_dir():
            print(f"错误: 仓库目录不存在: {repo}", file=sys.stderr)
            return 3

        extra_paths = [Path(p).resolve() for p in getattr(args, "extra_config", []) or []]
        for ep in extra_paths:
            if not ep.exists():
                print(f"错误: --extra-config 路径不存在: {ep}", file=sys.stderr)
                return 3
        cfg_path = Path(args.config).resolve() if getattr(args, "config", None) else None
        if cfg_path and not cfg_path.exists():
            print(f"错误: --config 文件不存在: {cfg_path}", file=sys.stderr)
            return 3

        if getattr(args, "slo", None) is not None and args.slo <= 0:
            raise ValueError("--slo 必须为正整数毫秒")
        if args.cmd in ("scan", "diff"):
            fmts = {x.strip().lower() for x in args.format.split(",") if x.strip()}
            if not fmts or not fmts.issubset({"md", "json"}):
                raise ValueError(f"非法 --format: {args.format}")

        if args.cmd == "scan":
            out_dir = Path(args.out) if args.out else _default_out_dir(repo, "scan")

            if args.all_profiles:
                if args.dump_stage:
                    raise ValueError("--all-profiles 与 --dump-stage 互斥，请指定单个 --profile")
                profs = discover_all_profiles(repo, cfg_path, extra_paths)
                comparison: list[dict] = []
                profile_reports: dict[str, dict] = {}
                profile_markdown: list[str] = []
                primary: ScanResult | None = None
                worst_code = 0
                for pf in profs:
                    r = run_scan(
                        repo, profile=pf, frontend_mode=args.frontend_mode, extra_configs=extra_paths,
                        entries=args.entry, slo_ms=args.slo, config_path=cfg_path, fail_on=args.fail_on,
                        deterministic=args.deterministic,
                    )
                    profile_reports[pf] = r.json_data
                    profile_markdown.append(f"## 环境 {pf}\n\n{r.markdown}")
                    if primary is None or r.exit_code > primary.exit_code:
                        primary = r
                    worst_code = max(worst_code, r.exit_code)
                    act = [f for f in r.findings if not f.suppressed]
                    uw_list = [r.metrics_map[c.id].user_worst for c in r.chains]
                    am_list = [r.metrics_map[c.id].amplification for c in r.chains]
                    max_uw_iv = max(uw_list, key=lambda iv: (iv.lo == INF, iv.hi, iv.lo), default=Interval.ZERO)
                    max_am_iv = max(am_list, key=lambda iv: (iv.lo == INF, iv.hi, iv.lo), default=Interval.ONE)
                    comparison.append({
                        "profile": pf,
                        "high": sum(1 for f in act if f.severity == "HIGH"),
                        "med": sum(1 for f in act if f.severity == "MED"),
                        "low": sum(1 for f in act if f.severity == "LOW"),
                        "max_user_worst": _fmt_profile_interval(max_uw_iv, "ms"),
                        "max_amp": _fmt_profile_interval(max_am_iv, "x"),
                        "exit_code": r.exit_code,
                    })
                assert primary is not None
                jdata = build_json_report(
                    primary.ctx, primary.profile, primary.chains, primary.metrics_map,
                    primary.findings, primary.solver_results, worst_code, args.deterministic,
                    primary.truncated_chains, comparison,
                )
                md = render_markdown(
                    primary.ctx, primary.profile, primary.chains, primary.metrics_map,
                    primary.findings, primary.solver_results, worst_code, args.deterministic,
                    primary.truncated_chains, comparison,
                )
                jdata["profiles"] = profile_reports
                md += "\n\n" + "\n\n".join(profile_markdown)
                _write_outputs(out_dir, fmts, md, jdata)
                print(f"扫描完成（{len(profs)} profiles），报告输出至: {out_dir}，exit_code={worst_code}")
                return worst_code

            res = run_scan(
                repo, profile=args.profile, frontend_mode=args.frontend_mode, extra_configs=extra_paths,
                entries=args.entry, slo_ms=args.slo, config_path=cfg_path, fail_on=args.fail_on,
                deterministic=args.deterministic,
            )
            if args.dump_stage:
                print(_dump_stage(res, args.dump_stage))
                return res.exit_code
            _write_outputs(out_dir, fmts, res.markdown, res.json_data)
            print(f"扫描完成 (profile={res.profile})，报告输出至: {out_dir}，exit_code={res.exit_code}")
            return res.exit_code

        if args.cmd == "diff":
            out_dir = Path(args.out) if args.out else _default_out_dir(repo, "diff")
            jdata, md, code = run_diff(
                repo, base_ref=args.base, profile=args.profile, frontend_mode=args.frontend_mode,
                extra_configs=extra_paths, entries=args.entry, slo_ms=args.slo, config_path=cfg_path,
                fail_on=args.fail_on, deterministic=args.deterministic, all_profiles=args.all_profiles,
            )
            _write_outputs(out_dir, fmts, md, jdata, stem="diff")
            print(f"Diff 完成 (base={args.base})，报告输出至: {out_dir}，exit_code={code}")
            return code

        if args.cmd == "explain":
            res = run_scan(repo, profile=args.profile, frontend_mode=args.frontend_mode, entries=args.entry, extra_configs=extra_paths, config_path=cfg_path)
            if args.chain:
                matches = [c for c in res.chains if c.id == args.chain or c.id.startswith(args.chain)]
                if not matches:
                    print(f"未找到链: {args.chain}", file=sys.stderr)
                    return 3
                for ch in matches:
                    cm = res.metrics_map[ch.id]
                    p_str = " -> ".join(res.ctx.graph.nodes[n].name for n in ch.nodes)
                    print(f"=== 链 {ch.id} [{ch.method_class}]: {p_str} ===")
                    for line in cm.formula_trace:
                        print(" ", line)
                    print("关联证据:")
                    for eid in ch.edges:
                        ed = res.ctx.graph.edges[eid]
                        for ev in ed.evidence:
                            print(f"  - [{ed.client_name}] {ev.loc}: {ev.raw}")
                return 0
            if args.edge:
                edge_matches = [e for e in res.ctx.graph.edges.values() if args.edge in e.id or args.edge == e.client_name]
                if not edge_matches:
                    print(f"未找到边: {args.edge}", file=sys.stderr)
                    return 3
                for edge_item in edge_matches:
                    print(json.dumps(edge_item.to_json(), ensure_ascii=False, indent=2))
                    print("证据明细:")
                    evs = list(edge_item.evidence)
                    for tv in (edge_item.timeout.connect, edge_item.timeout.read, edge_item.timeout.total_per_attempt, edge_item.timeout.total_deadline):
                        if tv:
                            evs.extend(tv.evidence)
                    for rp in edge_item.retries:
                        evs.extend(rp.evidence)
                    for ev in dict.fromkeys(evs):
                        print(f"  - {ev.id} @ {ev.loc}: {ev.raw} ({ev.note})")
                return 0

        return 3
    except ValueError as e:
        print(f"参数错误: {e}", file=sys.stderr)
        return 3
    except DiffError as e:
        print(f"Git Diff 错误: {e}", file=sys.stderr)
        return 3
    except Exception as e:
        print(f"内部错误: {e}", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        return 3
