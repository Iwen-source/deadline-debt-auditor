#!/usr/bin/env python3
"""环境与依赖自检脚本（仅使用 Python 标准库，可在安装依赖前直接运行）。"""
from __future__ import annotations

import argparse
import importlib
import importlib.metadata as importlib_metadata
import json
import platform
import re
import sys
import tarfile
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parent.parent
REQUIREMENTS_FILE = SKILL_ROOT / "requirements.txt"

IMPORT_MAP = {
    "PyYAML": "yaml",
    "tree-sitter": "tree_sitter",
    "tree-sitter-javascript": "tree_sitter_javascript",
    "tree-sitter-typescript": "tree_sitter_typescript",
    "tree-sitter-java": "tree_sitter_java",
}

_SPEC_RE = re.compile(r"^\s*([A-Za-z0-9_.-]+)\s*(.*)$")
_CLAUSE_RE = re.compile(r"^\s*(==|!=|>=|<=|>|<)\s*([0-9]+(?:\.[0-9]+)*)\s*$")


def _ver_tuple(ver: str) -> tuple[int, ...]:
    nums: list[int] = []
    for part in ver.split("."):
        m = re.match(r"^(\d+)", part)
        if not m:
            break
        nums.append(int(m.group(1)))
    return tuple(nums)


def _compare(installed: str, op: str, target: str) -> bool:
    a, b = _ver_tuple(installed), _ver_tuple(target)
    n = max(len(a), len(b))
    a = a + (0,) * (n - len(a))
    b = b + (0,) * (n - len(b))
    return {
        "==": a == b,
        "!=": a != b,
        ">=": a >= b,
        "<=": a <= b,
        ">": a > b,
        "<": a < b,
    }[op]


def _satisfies(installed: str, spec: str) -> bool:
    if not spec.strip():
        return True
    for clause in spec.split(","):
        clause = clause.strip()
        if not clause:
            continue
        m = _CLAUSE_RE.match(clause)
        if not m:
            continue
        if not _compare(installed, m.group(1), m.group(2)):
            return False
    return True


def parse_requirements(path: Path = REQUIREMENTS_FILE) -> list[tuple[str, str]]:
    reqs: list[tuple[str, str]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        m = _SPEC_RE.match(line)
        if m:
            reqs.append((m.group(1), m.group(2).strip()))
    return reqs


def check_environment(requirements_path: Path = REQUIREMENTS_FILE) -> dict:
    py_ok = sys.version_info >= (3, 10)
    has_data_filter = hasattr(tarfile, "data_filter")
    packages: list[dict] = []
    all_ok = py_ok

    for pkg_name, spec in parse_requirements(requirements_path):
        entry: dict = {"name": pkg_name, "spec": spec, "installed": None, "ok": False, "error": None}
        try:
            installed = importlib_metadata.version(pkg_name)
            entry["installed"] = installed
            if not _satisfies(installed, spec):
                entry["error"] = f"版本不匹配（需要 {spec}，当前 {installed}）"
            else:
                mod_name = IMPORT_MAP.get(pkg_name)
                if mod_name:
                    importlib.import_module(mod_name)
                entry["ok"] = True
        except importlib_metadata.PackageNotFoundError:
            entry["error"] = "未安装"
        except Exception as exc:  # pragma: no cover - 原生扩展加载异常
            entry["error"] = f"导入失败: {exc}"
        if not entry["ok"]:
            all_ok = False
        packages.append(entry)

    notes: list[str] = []
    if py_ok and not has_data_filter:
        notes.append("当前 Python 未内置 tarfile.data_filter（需 3.10.12+/3.11.4+/3.12+），diff 将使用内置等价安全过滤。")

    return {
        "ok": all_ok,
        "skill_root": SKILL_ROOT.as_posix(),
        "python": {
            "executable": sys.executable,
            "version": platform.python_version(),
            "ok": py_ok,
            "has_tarfile_data_filter": has_data_filter,
        },
        "packages": packages,
        "notes": notes,
    }


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="check_env.py", description="检查 deadline-debt-auditor 运行环境与依赖")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出检查结果")
    args = parser.parse_args(argv)

    result = check_environment()
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 1

    py = result["python"]
    print(f"Python: {py['version']} ({py['executable']}) - {'OK' if py['ok'] else '需要 Python 3.10+'}")
    for pkg in result["packages"]:
        status = f"OK ({pkg['installed']})" if pkg["ok"] else f"FAIL ({pkg['error']})"
        print(f"  - {pkg['name']}{pkg['spec']}: {status}")
    for note in result["notes"]:
        print(f"提示: {note}")

    if not result["ok"]:
        req_path = REQUIREMENTS_FILE.as_posix()
        print("\n准备虚拟环境与依赖示例：")
        print("  python -m venv <venv-dir>")
        print(f'  <venv-python> -m pip install -r "{req_path}"')
        return 1
    print("\n环境检查通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
