"""测试公共夹具：将 scripts 加入 sys.path，并把所有临时目录固定在仓库内 tests/.tmp 下。"""
from __future__ import annotations

import shutil
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

TMP_ROOT = ROOT / "tests" / ".tmp"


@pytest.fixture
def work_tmp():
    TMP_ROOT.mkdir(parents=True, exist_ok=True)
    d = TMP_ROOT / f"run-{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True, exist_ok=True)
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)
