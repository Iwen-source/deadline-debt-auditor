""".dda.yml 项目配置读取。"""
from __future__ import annotations

import re
import math
from copy import deepcopy
from pathlib import Path

from .loaders import HAS_YAML, load_yaml

DEFAULTS = {
    "exclude": [],
    "profile": None,
    "frontend_mode": "production",
    "frontend_src_dirs": ["src", "app", "pages", "api", "utils"],
    "extra_config_map": {},
    "frontend_targets": {},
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
    "idempotency_markers": ["Idempotency-Key", "Idempotent", "idempotencyKey", "dedupKey"],
    "suppress": [],
    # Resilience4j 切面顺序：retry-outer（默认，A7）/ timelimiter-outer
    "resilience4j_order": "retry-outer",
}


def _unflatten(facts) -> dict:
    root: dict = {}
    for f in facts:
        cur: object = root
        parts = re.findall(r"[^.\[\]]+|\[\d+\]", f.key)
        for i, p in enumerate(parts):
            last = i == len(parts) - 1
            nxt_is_idx = not last and parts[i + 1].startswith("[")
            if p.startswith("["):
                assert isinstance(cur, list)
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
                assert isinstance(cur, dict)
                if last:
                    cur[p] = f.value
                else:
                    if p not in cur or not isinstance(cur[p], (dict, list)):
                        cur[p] = [] if nxt_is_idx else {}
                    cur = cur[p]
    return root


def load_config(path: Path | None) -> tuple[dict, list[str]]:
    """返回 (合并后的配置, 警告列表)。"""
    cfg: dict = deepcopy(DEFAULTS)
    warns: list[str] = []
    if not path or not path.exists():
        return cfg, warns
    if path.stat().st_size > 2 * 1024 * 1024:
        raise ValueError("项目配置超过 2MiB 上限")
    text = path.read_text(encoding="utf-8", errors="replace")
    # 先用统一加载器检查重复键，避免项目配置与业务配置的解析规则不同。
    from .loaders import LoadError
    try:
        facts, _ = load_yaml(text, path.name)
        if HAS_YAML:
            import yaml  # type: ignore
            try:
                data = yaml.safe_load(text)
            except yaml.YAMLError as err:
                raise ValueError("项目配置必须是单文档、标准 YAML 映射") from err
            data = {} if data is None else data
        else:
            data = _unflatten(facts)
    except LoadError as err:
        raise ValueError(f"项目配置无法解析: {err}") from err
    if not isinstance(data, dict):
        raise ValueError("项目配置顶层必须是映射")
    for k, v in data.items():
        if k == "thresholds" and isinstance(v, dict):
            known_thresholds = DEFAULTS["thresholds"]
            assert isinstance(known_thresholds, dict)
            for tk in v:
                if tk not in known_thresholds:
                    warns.append(f".dda.yml 未知 thresholds 字段: {tk}（未生效，请核对拼写）")
            cfg["thresholds"].update(v)
        elif k in cfg:
            cfg[k] = v
        else:
            warns.append(f".dda.yml 未知字段: {k}")
    _validate(cfg)
    cfg['_config_source'] = f'project-config:{path.name}'
    cfg['_config_lines'] = {fact.key: fact.line for fact in facts}
    if "unknown_attempts_max" in (data.get("thresholds") or {}):
        warns.append("thresholds.unknown_attempts_max 已弃用；无法确定的重试次数按 [1, ∞]，不以分析截断值冒充真实上限")
    # 门禁相关覆盖必须在报告中显式可见，不能靠仓库内配置静默放宽阻断。
    gate_overrides = []
    if isinstance(data.get("thresholds"), dict) and data["thresholds"]:
        gate_overrides.append("thresholds")
    if data.get("suppress"):
        gate_overrides.append("suppress")
    if data.get("exclude"):
        gate_overrides.append("exclude")
    if gate_overrides:
        warns.append(
            ".dda.yml 覆盖了门禁相关设置（" + "/".join(gate_overrides)
            + "），报告结论与退出码已受其影响，请核对理由"
        )
    return cfg, warns


def _number(value, label: str, minimum: float = 0, integer: bool = False) -> float | int:
    try:
        number = float(value)
    except (TypeError, ValueError) as err:
        raise ValueError(f"{label} 必须是有限数值") from err
    if isinstance(value, bool) or not math.isfinite(number) or number < minimum or (integer and not number.is_integer()):
        raise ValueError(f"{label} 必须是 ≥ {minimum:g} 的有限{'整数' if integer else '数值'}")
    return int(number) if integer else number


def _validate(cfg: dict) -> None:
    for key in ("thresholds", "env", "extra_config_map", "frontend_targets", "local_ms", "local_ops", "p99_ms"):
        if not isinstance(cfg[key], dict):
            raise ValueError(f"{key} 必须是映射")
    for key in ("exclude", "idempotency_markers", "frontend_src_dirs"):
        if not isinstance(cfg[key], list) or any(not isinstance(v, str) for v in cfg[key]):
            raise ValueError(f"{key} 必须是字符串列表")
    if not isinstance(cfg["suppress"], list) or any(not isinstance(v, dict) for v in cfg["suppress"]):
        raise ValueError("suppress 必须是映射列表")
    for item in cfg["suppress"]:
        for key in ("rule", "reason", "edge"):
            if key in item and item[key] is not None and not isinstance(item[key], str):
                raise ValueError(f"suppress.{key} 必须是字符串")
        if not str(item.get("rule") or "").strip():
            raise ValueError("suppress.rule 必填且必须是非空字符串")
    for key, value in cfg["env"].items():
        if not isinstance(value, (str, int, float, bool)) or value is None:
            raise ValueError(f"env.{key} 必须是标量值")
    for key in ("profile", "frontend_mode"):
        if cfg[key] is not None and not isinstance(cfg[key], str):
            raise ValueError(f"{key} 必须是字符串")
    if cfg.get("resilience4j_order") not in ("retry-outer", "timelimiter-outer"):
        raise ValueError("resilience4j_order 必须是 retry-outer 或 timelimiter-outer")
    thresholds = cfg["thresholds"]
    for key in ("amplification", "max_default_ms", "unknown_attempts_max", "max_depth", "max_chains"):
        thresholds[key] = _number(thresholds[key], f"thresholds.{key}", 0 if key == "max_default_ms" else 1,
                                  integer=key in ("max_depth", "max_chains"))
    thresholds["margin_ratio"] = _number(thresholds["margin_ratio"], "thresholds.margin_ratio")
    if thresholds["margin_ratio"] >= 1:
        raise ValueError("thresholds.margin_ratio 必须小于 1")
    for key in ("local_ms", "p99_ms"):
        for name, value in cfg[key].items():
            cfg[key][name] = _number(value, f"{key}.{name}")
            if key == "p99_ms" and cfg[key][name] == 0:
                raise ValueError(f"p99_ms.{name} 必须大于 0")
    for service, operations in cfg["local_ops"].items():
        if not isinstance(operations, dict):
            raise ValueError(f"local_ops.{service} 必须是映射")
        for name, value in operations.items():
            operations[name] = _number(value, f"local_ops.{service}.{name}", integer=True)
    for name, targets in cfg["extra_config_map"].items():
        if not isinstance(targets, list) or any(not isinstance(v, str) for v in targets):
            raise ValueError(f"extra_config_map.{name} 必须是服务名列表")
    for app, targets in cfg['frontend_targets'].items():
        if not isinstance(app, str) or not app.strip() or not isinstance(targets, dict):
            raise ValueError('frontend_targets 必须按前端名称或目录映射 URL 前缀与服务名')
        for prefix, service in targets.items():
            if (not isinstance(prefix, str) or not prefix.startswith(('/', 'https://', 'http://'))
                    or '*' in prefix or not isinstance(service, str) or not service.strip()):
                raise ValueError('frontend_targets 的键必须是明确 URL 前缀，值必须是非空服务名')
