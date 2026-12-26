"""Git Diff 与工作区符号链接安全处理回归测试。"""
from __future__ import annotations

import io
import json
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

from dda.cli import main as cli_main
from dda.diff import DiffError, _extract_baseline, run_diff
from dda.pipeline import run_scan


def _write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _git(repo: Path, *args: str, input_bytes: bytes | None = None) -> bytes:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        input=input_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    return proc.stdout


def _init_git(repo: Path) -> None:
    _git(repo, "init")
    _git(repo, "config", "user.name", "tester")
    _git(repo, "config", "user.email", "test@example.invalid")


def _stage_git_symlink(repo: Path, rel_path: str, target: str) -> None:
    """直接向 Git index 写入 120000 符号链接条目（Windows 无特权环境下也能构造真实 symlink 归档）。"""
    blob = _git(repo, "hash-object", "-w", "--stdin", input_bytes=target.encode("utf-8")).decode("utf-8").strip()
    _git(repo, "update-index", "--add", "--cacheinfo", f"120000,{blob},{rel_path}")


def _can_os_symlink(tmp: Path) -> bool:
    src = tmp / ".sym_probe_src"
    dst = tmp / ".sym_probe_dst"
    src.write_text("ok", encoding="utf-8")
    try:
        os.symlink("." + os.sep + src.name, dst)
        return True
    except OSError:
        return False
    finally:
        dst.unlink(missing_ok=True)
        src.unlink(missing_ok=True)


def _build_tar(entries: list[tuple[str, bytes | str, bytes]]) -> bytes:
    """构造测试用 tar 归档；entries 为 (name, payload_or_linkname, kind)。"""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, payload, kind in entries:
            ti = tarfile.TarInfo(name)
            ti.type = kind
            if kind == tarfile.REGTYPE:
                raw = payload if isinstance(payload, bytes) else payload.encode("utf-8")
                ti.size = len(raw)
                tf.addfile(ti, io.BytesIO(raw))
            elif kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
                ti.linkname = str(payload)
                tf.addfile(ti)
            else:
                tf.addfile(ti)
    return buf.getvalue()


@pytest.mark.parametrize("legacy", [False, True])
def test_extract_baseline_allows_internal_skips_external_and_rejects_dangerous(work_tmp, monkeypatch, legacy):
    if legacy:
        if hasattr(tarfile, "fully_trusted_filter"):
            # 新版解释器模拟旧版默认解压行为，避免触发 3.14 默认策略变更警告。
            monkeypatch.setattr(tarfile.TarFile, "extraction_filter", staticmethod(tarfile.fully_trusted_filter))
        monkeypatch.delattr(tarfile, "data_filter", raising=False)
        original_symlink = os.symlink

        def native_symlink(target, destination):
            if os.name == "nt":
                # Windows 可成功创建含正斜杠却无法读取的相对链接；无创建权限时也要检出该问题。
                assert "/" not in target, "Windows 相对链接目标必须使用本机路径分隔符"
            return original_symlink(target, destination)

        monkeypatch.setattr(os, "symlink", native_symlink)

    tar_ok = _build_tar([
        ("svc/src/main/resources/application.yml", "../../../../shared/application.yml", tarfile.SYMTYPE),
        ("shared/application.yml", b"spring:\n  application: {name: svc}\n", tarfile.REGTYPE),
        ("link_out", "../outside.txt", tarfile.SYMTYPE),
        ("abs_out", "/etc/passwd", tarfile.SYMTYPE),
    ])
    out = work_tmp / "base"
    out.mkdir()
    skipped = _extract_baseline(tar_ok, out)
    assert skipped == ["abs_out", "link_out"]
    assert (out / "svc/src/main/resources/application.yml").read_text(encoding="utf-8").startswith("spring:")
    assert not (out / "link_out").exists()
    assert not (out / "abs_out").exists()

    # 路径穿越普通文件仍必须拒绝
    tar_escape = _build_tar([("../evil.txt", b"boom", tarfile.REGTYPE)])
    out_bad = work_tmp / "bad"
    out_bad.mkdir()
    with pytest.raises(DiffError):
        _extract_baseline(tar_escape, out_bad)

    # 特殊条目（FIFO）仍必须拒绝
    tar_fifo = _build_tar([("pipe", b"", tarfile.FIFOTYPE)])
    out_fifo = work_tmp / "fifo"
    out_fifo.mkdir()
    with pytest.raises(DiffError):
        _extract_baseline(tar_fifo, out_fifo)


def test_diff_allows_intra_repo_symlink(work_tmp):
    """回归 1：仓库内符号链接不再以退出码 3 失败。"""
    repo = work_tmp / "repo-in"
    _write(repo, "a.txt", "hi\n")
    _init_git(repo)
    _git(repo, "add", "a.txt")
    _stage_git_symlink(repo, "link", "a.txt")
    _git(repo, "commit", "-m", "init")

    out = repo / ".dda/out"
    code = cli_main(["diff", str(repo), "--base", "HEAD", "--out", str(out), "--deterministic"])
    # 样例无可审查服务，退出码应为 1 而非 3
    assert code == 1
    data = json.loads((out / "diff.json").read_text(encoding="utf-8"))
    assert data["skipped_links"] == {"base": [], "head": []}


def test_diff_skips_external_symlink_and_marks_incomplete(work_tmp):
    """回归 2：指向仓库外的符号链接被跳过、写入报告，并将基线标为分析不完整。"""
    repo = work_tmp / "repo-ext"
    _write(
        repo,
        "svc/src/main/resources/application.yml",
        "spring:\n  application: {name: svc}\n  data:\n    redis:\n      timeout: 1s\n",
    )
    _init_git(repo)
    _git(repo, "add", ".")
    _stage_git_symlink(repo, "docs/external-note.txt", "../../outside.txt")
    _git(repo, "commit", "-m", "init")

    out = repo / ".dda/out"
    code = cli_main(["diff", str(repo), "--base", "HEAD", "--out", str(out), "--deterministic"])
    assert code == 1
    data = json.loads((out / "diff.json").read_text(encoding="utf-8"))
    md = (out / "diff.md").read_text(encoding="utf-8")
    assert data["skipped_links"]["base"] == ["docs/external-note.txt"]
    assert data["base_scan_status"] == "partial"
    assert any(u["kind"] == "SKIPPED_SYMLINK" and "docs/external-note.txt" in u["message"] for u in data["base_unresolved"])
    assert "docs/external-note.txt" in md
    assert "跳过指向仓库外部的符号链接" in md


def test_diff_config_symlink_intra_and_external(work_tmp):
    """回归 3：链接到配置文件（仓内配置链接正常参与对比；仓外配置链接跳过并标为不完整）。"""
    # 3A. 仓内配置文件符号链接正常参与基线扫描与变更对比
    repo_in = work_tmp / "cfg-in"
    _write(
        repo_in,
        "shared/application.yml",
        "spring:\n  application: {name: svc}\n  data:\n    redis:\n      timeout: 1s\n",
    )
    _init_git(repo_in)
    _git(repo_in, "add", "shared/application.yml")
    _stage_git_symlink(repo_in, "svc/src/main/resources/application.yml", "../../../../shared/application.yml")
    _git(repo_in, "commit", "-m", "init")

    # 工作区写入新超时配置（制造明确变更）
    _write(
        repo_in,
        "svc/src/main/resources/application.yml",
        "spring:\n  application: {name: svc}\n  data:\n    redis:\n      timeout: 5s\n",
    )
    data_in, _, code_in = run_diff(repo_in, "HEAD", slo_ms=2000, deterministic=True)
    assert code_in == 2
    assert data_in["skipped_links"] == {"base": [], "head": []}
    assert data_in["slo_breached"] is True

    # 3B. 基线中配置文件是指向仓外的符号链接：跳过、不报错退出码 3、报告中提示分析不完整
    repo_out = work_tmp / "cfg-out"
    _write(repo_out, "README.md", "demo\n")
    _init_git(repo_out)
    _git(repo_out, "add", "README.md")
    _stage_git_symlink(repo_out, "svc/src/main/resources/application.yml", "../../../../../outside/application.yml")
    _git(repo_out, "commit", "-m", "init")
    _write(
        repo_out,
        "svc/src/main/resources/application.yml",
        "spring:\n  application: {name: svc}\n  data:\n    redis:\n      timeout: 1s\n",
    )
    data_out, md_out, code_out = run_diff(repo_out, "HEAD", deterministic=True)
    assert code_out != 3
    assert code_out >= 1
    assert data_out["skipped_links"]["base"] == ["svc/src/main/resources/application.yml"]
    assert data_out["base_scan_status"] != "complete"
    assert any(u["kind"] == "SKIPPED_SYMLINK" for u in data_out["base_unresolved"])
    assert "svc/src/main/resources/application.yml" in md_out


def test_workspace_skips_external_config_symlink(work_tmp, monkeypatch):
    """工作区一侧与基线保持同一规则：指向仓外的配置链接不读取、不崩溃、记 SKIPPED_SYMLINK。"""
    outside = work_tmp / "outside"
    outside_cfg = _write(
        outside,
        "application.yml",
        "spring:\n  application: {name: leaked}\n  data:\n    redis:\n      timeout: 9s\n",
    )
    repo = work_tmp / "ws-repo"
    _write(
        repo,
        "ok/src/main/resources/application.yml",
        "spring:\n  application: {name: ok}\n  data:\n    redis:\n      timeout: 1s\n",
    )
    link_path = repo / "leaked/src/main/resources/application.yml"
    link_path.parent.mkdir(parents=True, exist_ok=True)

    if _can_os_symlink(work_tmp):
        os.symlink(outside_cfg, link_path)
    else:
        # Windows 无创建符号链接权限时，模拟该文件为指向仓外的符号链接
        link_path.write_text("placeholder", encoding="utf-8")
        orig_is_symlink = Path.is_symlink
        orig_resolve = Path.resolve

        def fake_is_symlink(self: Path) -> bool:
            if self == link_path:
                return True
            return orig_is_symlink(self)

        def fake_resolve(self: Path, strict: bool = False) -> Path:
            if self == link_path:
                return orig_resolve(outside_cfg, strict=strict)
            return orig_resolve(self, strict=strict)

        monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)
        monkeypatch.setattr(Path, "resolve", fake_resolve)

    res = run_scan(repo, deterministic=True)
    assert "leaked" not in res.ctx.services
    assert "ok" in res.ctx.services
    assert "leaked/src/main/resources/application.yml" in res.ctx.skipped_links
    assert any(u.kind == "SKIPPED_SYMLINK" for u in res.ctx.unresolved)
    assert res.json_data["scan_status"] == "partial"
    assert res.exit_code >= 1
