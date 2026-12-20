"""CLI --version 参数回归测试（P1-1）。"""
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
