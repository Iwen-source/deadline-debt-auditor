"""命令行管道不依赖宿主系统能否使用中文编码。"""
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize('stream_encoding', ['ascii', 'cp1252'])
def test_cli_uses_utf8_with_non_chinese_pipe_encoding(work_tmp, stream_encoding):
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run([
        sys.executable, str(root / 'scripts/dda.py'), 'scan',
        str(root / 'tests/fixtures/fx-healthy'), '--out', str(work_tmp / 'report'),
    ], capture_output=True, env=dict(os.environ, PYTHONUTF8='0', PYTHONIOENCODING=stream_encoding,
                                   PYTHONDONTWRITEBYTECODE='1'))
    assert result.returncode == 0, result.stderr.decode('utf-8', errors='replace')
    assert '扫描完成' in result.stdout.decode('utf-8')
