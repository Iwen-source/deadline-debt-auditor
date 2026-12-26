"""环境检查脚本与默认仓外输出目录回归测试。"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

from dda.cli import main as cli_main
from dda.diff import run_diff

ROOT = Path(__file__).resolve().parents[2]


def _load_check_env():
    spec = importlib.util.spec_from_file_location("check_env", ROOT / "scripts/check_env.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def test_check_env_cli_passes_in_test_venv():
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts/check_env.py"), "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["python"]["ok"] is True
    assert any(p["name"] == "tree-sitter" and p["ok"] for p in data["packages"])


def test_check_env_detects_missing_or_mismatched_package(work_tmp):
    mod = _load_check_env()
    req = work_tmp / "bad-reqs.txt"
    req.write_text("nonexistent-dda-pkg-xyz==1.0.0\ntree-sitter==99.0.0\n", encoding="utf-8")
    res = mod.check_environment(req)
    assert res["ok"] is False
    by_name = {p["name"]: p for p in res["packages"]}
    assert by_name["nonexistent-dda-pkg-xyz"]["ok"] is False
    assert "未安装" in by_name["nonexistent-dda-pkg-xyz"]["error"]
    assert by_name["tree-sitter"]["ok"] is False
    assert "版本不匹配" in by_name["tree-sitter"]["error"]


def test_default_out_and_diff_do_not_write_into_target_repo(work_tmp, monkeypatch):
    repo = work_tmp / "readonly-like-repo"
    _write(
        repo,
        "svc/src/main/resources/application.yml",
        "spring:\n  application: {name: svc}\n  data:\n    redis:\n      timeout: 1s\n",
    )
    for cmd in (["init"], ["config", "user.name", "tester"], ["config", "user.email", "t@e.invalid"], ["add", "."], ["commit", "-m", "init"]):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True, capture_output=True)

    ext_tmp = work_tmp / "external-temp"
    ext_tmp.mkdir()
    monkeypatch.setenv("TEMP", str(ext_tmp))
    monkeypatch.setenv("TMP", str(ext_tmp))
    monkeypatch.setenv("TMPDIR", str(ext_tmp))
    import tempfile
    monkeypatch.setattr(tempfile, "tempdir", str(ext_tmp))

    # 1. scan 省略 --out 时输出至仓外临时目录，不在目标仓内创建 .dda
    code_scan = cli_main(["scan", str(repo), "--deterministic"])
    assert code_scan in (0, 1)
    assert not (repo / ".dda").exists()
    assert list(ext_tmp.rglob("report.json"))

    # 2. diff 省略 --out 时既不在目标仓创建基线目录也不写入报告
    code_diff = cli_main(["diff", str(repo), "--base", "HEAD", "--deterministic"])
    assert code_diff in (0, 1)
    assert not (repo / ".dda").exists()
    assert list(ext_tmp.rglob("diff.json"))

    # 3. 直接调用 run_diff 也不在目标仓创建 .dda
    _, _, code_api = run_diff(repo, "HEAD", deterministic=True)
    assert code_api in (0, 1)
    assert not (repo / ".dda").exists()
