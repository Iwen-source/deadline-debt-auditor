"""报告、证据和终端输出共用的敏感值脱敏。"""
from __future__ import annotations

import re
from typing import Any

MASK = "***REDACTED***"
_SECRET = r"password|passwd|pwd|secret|token|api[-_]?key|access[-_]?key|private[-_]?key|credential|authorization|cookie"
_ASSIGNMENT = re.compile(
    rf"(?i)(\b[\w.-]*(?:{_SECRET})[\w.-]*['\"]?\s*[:=]\s*)"
    r"(?:'[^']*'|\"[^\"]*\"|[^\s,;)}\]]+)"
)
_URL_CREDENTIALS = re.compile(r"(\b[A-Za-z][A-Za-z0-9+.-]*://)[^/@\s]+@")
_NETLOC_CREDENTIALS = re.compile(r"(?:(?<=ext:)|(?<![\w.:%+\-]))[\w.%+-]+:[^/@\s:]+@")
_AUTH = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+")


def is_secret_key(key: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", key.lower())
    return any(part in normalized for part in (
        "password", "passwd", "secret", "apikey", "accesstoken", "refreshtoken",
        "privatekey", "credential", "authorization", "accesskey", "connectionstring",
    )) or normalized.endswith("token") or bool(re.search(r"(?i)(?:^|[._-])(?:pwd|cookie|auth|dsn)(?:$|[._-])", key))


def redact_text(text: str) -> str:
    out = _AUTH.sub(lambda match: match[1] + " " + MASK, text)
    out = _ASSIGNMENT.sub(lambda match: match[1] + MASK, out)
    out = _URL_CREDENTIALS.sub(lambda match: match[1] + MASK + "@", out)
    # 节点名也可能只保留 urlparse.netloc，已不含 URL scheme。
    return _NETLOC_CREDENTIALS.sub(MASK + "@", out)


def redact_value(key: str, value: str) -> str:
    return MASK if is_secret_key(key) else redact_text(value)


def redact_raw(key: str, raw: str) -> str:
    if is_secret_key(key):
        return key + "=" + MASK
    return redact_text(raw)


def scrub_json(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [scrub_json(item) for item in value]
    if isinstance(value, dict):
        return {redact_text(key) if isinstance(key, str) else key:
                MASK if isinstance(key, str) and is_secret_key(key) and isinstance(item, str)
                else scrub_json(item) for key, item in value.items()}
    return value
