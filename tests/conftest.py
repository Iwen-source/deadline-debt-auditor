"""测试公共夹具：将 scripts 加入 sys.path，并将临时目录隔离在系统临时目录（或 DDA_TEST_TMPDIR）下，不污染仓库。"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


@pytest.fixture
def work_tmp():
    tmp_root = Path(os.environ.get("DDA_TEST_TMPDIR") or tempfile.gettempdir()) / "dda-pytest"
    tmp_root.mkdir(parents=True, exist_ok=True)
    d = tmp_root / f"run-{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True, exist_ok=True)
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)
