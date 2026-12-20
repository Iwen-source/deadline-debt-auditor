"""CLI --version 参数回归测试（P1-1）。"""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from dda import __version__


@pytest.mark.parametrize("args", [["--version"], ["scan", "--version"], ["diff", "--version"], ["explain", "--version"]])
def test_cli_version_option(args):
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, str(root / "scripts/dda.py"), *args],
        capture_output=True,
        env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    assert result.stdout.decode("utf-8").strip() == f"dda {__version__}"


def test_version_consistency_across_manifests():
    """锁定版本号一致性（P2-3）：任意清单漂移即红。"""
    root = Path(__file__).resolve().parents[2]
    pkg = json.loads((root / "package.json").read_text(encoding="utf-8"))
    plugin = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
    claude_plugin = json.loads((root / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
    marketplace = json.loads((root / ".claude-plugin/marketplace.json").read_text(encoding="utf-8"))

    assert pkg["version"] == __version__
    assert plugin["version"] == __version__
    assert claude_plugin["version"] == __version__
    assert all(p["version"] == __version__ for p in marketplace["plugins"])
