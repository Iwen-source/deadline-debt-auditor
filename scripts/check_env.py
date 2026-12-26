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
from typing import Any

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
_CLAUSE_RE = re.compile(
    r"^\s*(==|!=|>=|<=|>|<|~=)\s*([0-9]+(?:\.[0-9]+)*(?:(?:a|b|rc|alpha|beta|pre|preview)\d*|\.post\d+|\.dev\d+)?)\s*$",
    re.I,
)
_VER_RE = re.compile(
    r"^\s*(?:(?P<epoch>\d+)!)?"
    r"(?P<release>\d+(?:\.\d+)*)"
    r"(?:[-_.]?(?P<pre_l>a|alpha|b|beta|c|rc|pre|preview)[-_.]?(?P<pre_n>\d*))?"
    r"(?:[-_.]?(?:post|rev|r)[-_.]?(?P<post_n>\d*))?"
    r"(?:[-_.]?dev[-_.]?(?P<dev_n>\d*))?"
    r"(?:\+[A-Za-z0-9._-]+)?\s*$",
    re.I,
)
_PRE_RANK = {"a": 1, "alpha": 1, "b": 2, "beta": 2, "c": 3, "rc": 3, "pre": 3, "preview": 3}


def _ver_key(ver: str) -> tuple | None:
    """按 PEP 440 规则解析版本排序键：dev < a < b < rc < 正式版 < post。"""
    m = _VER_RE.match(ver.strip())
    if not m:
        return None
    epoch = int(m.group("epoch") or 0)
    release = tuple(int(x) for x in m.group("release").split("."))
    # 尾部 0 归一化（0.26 == 0.26.0）
    trimmed = list(release)
    while len(trimmed) > 1 and trimmed[-1] == 0:
        trimmed.pop()
    rel_norm = tuple(trimmed)

    pre_l = m.group("pre_l")
    post_n = m.group("post_n")
    dev_n = m.group("dev_n")
    stage: tuple[Any, ...]
    if pre_l is None and post_n is None and dev_n is not None:
        stage = (0, 0, int(dev_n or 0))
    elif pre_l is not None:
        dev_part = (0, int(dev_n or 0)) if dev_n is not None else (1, 0)
        stage = (1, _PRE_RANK[pre_l.lower()], int(m.group("pre_n") or 0), dev_part)
    elif post_n is not None:
        dev_part = (0, int(dev_n or 0)) if dev_n is not None else (1, 0)
        stage = (3, int(post_n or 0), dev_part)
    else:
        stage = (2, 0, 0)
    return (epoch, rel_norm, stage, release)


def _ver_tuple(ver: str) -> tuple[int, ...]:
    key = _ver_key(ver)
    return key[3] if key is not None else ()


def _cmp_key(key: tuple) -> tuple:
    return key[:3]


def _compare(installed: str, op: str, target: str) -> bool:
    ka, kb = _ver_key(installed), _ver_key(target)
    if ka is None or kb is None:
        return False
    a, b = _cmp_key(ka), _cmp_key(kb)
    if op == "~=":
        rel = kb[3]
        if len(rel) < 2:
            return False
        prefix = list(rel[:-1])
        prefix[-1] += 1
        upper_ver = ".".join(str(x) for x in prefix)
        ku = _ver_key(upper_ver)
        assert ku is not None
        return a >= b and a < _cmp_key(ku)
    return {
        "==": a == b,
        "!=": a != b,
        ">=": a >= b,
        "<=": a <= b,
        ">": a > b,
        "<": a < b,
    }[op]


def _satisfies_detail(installed: str, spec: str) -> tuple[bool, str | None]:
    if not spec.strip():
        return True, None
    for clause in spec.split(","):
        clause = clause.strip()
        if not clause:
            continue
        m = _CLAUSE_RE.match(clause)
        if not m:
            return False, f"无法解析的版本约束: {clause!r}"
        if not _compare(installed, m.group(1), m.group(2)):
            return False, f"版本不匹配（需要 {spec}，当前 {installed}）"
    return True, None


def _satisfies(installed: str, spec: str) -> bool:
    ok, _ = _satisfies_detail(installed, spec)
    return ok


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
            ok_ver, err_msg = _satisfies_detail(installed, spec)
            if not ok_ver:
                entry["error"] = err_msg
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
