""".dda.yml 项目配置读取（见设计方案第 14 节）。"""
from __future__ import annotations

import re
from pathlib import Path

from .loaders import HAS_YAML, load_yaml

DEFAULTS = {
    "exclude": [],
    "profile": None,
    "frontend_mode": "production",
    "extra_config_map": {},
    "env": {},
    "local_ms": {},
    "local_ops": {},
    "p99_ms": {},
    "thresholds": {
        "amplification": 4,
        "max_default_ms": 30000,
        "unknown_attempts_max": 5,
        "margin_ratio": 0.1,
        "max_depth": 10,
        "max_chains": 500,
    },
    "idempotency_markers": ["Idempotency-Key", "Idempotent", "X-Request-Id", "requestId", "idempotencyKey", "dedupKey"],
    "suppress": [],
}


def _unflatten(facts) -> dict:
    root: dict = {}
    for f in facts:
        cur = root
        parts = re.findall(r"[^.\[\]]+|\[\d+\]", f.key)
        for i, p in enumerate(parts):
            last = i == len(parts) - 1
            nxt_is_idx = not last and parts[i + 1].startswith("[")
            if p.startswith("["):
                idx = int(p[1:-1])
                while len(cur) <= idx:
                    cur.append({} if not last else None)
                if last:
                    cur[idx] = f.value
                else:
                    if not isinstance(cur[idx], (dict, list)):
                        cur[idx] = [] if nxt_is_idx else {}
                    cur = cur[idx]
            else:
                if last:
                    cur[p] = f.value
                else:
                    if p not in cur or not isinstance(cur[p], (dict, list)):
                        cur[p] = [] if nxt_is_idx else {}
                    cur = cur[p]
    return root


def load_config(path: Path | None) -> tuple[dict, list[str]]:
    """返回 (合并后的配置, 警告列表)。"""
    cfg = {k: (dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v) for k, v in DEFAULTS.items()}
    warns: list[str] = []
    if not path or not path.exists():
        return cfg, warns
    text = path.read_text(encoding="utf-8", errors="replace")
    if HAS_YAML:
        import yaml  # type: ignore
        data = yaml.safe_load(text) or {}
    else:
        facts, _ = load_yaml(text, path.name, force_fallback=True)
        data = _unflatten(facts)
    for k, v in data.items():
        if k == "thresholds" and isinstance(v, dict):
            cfg["thresholds"].update({kk: float(vv) if isinstance(vv, str) and re.fullmatch(r"[\d.]+", vv) else vv
                                      for kk, vv in v.items()})
        elif k in cfg:
            cfg[k] = v
        else:
            warns.append(f".dda.yml 未知字段: {k}")
    return cfg, warns
