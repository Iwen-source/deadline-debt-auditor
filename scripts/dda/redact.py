"""报告脱敏：密钥类配置值不得进入报告、stdout 或证据原文。

策略（保守，宁可多打码）：
- 键名命中密钥语义（password/secret/token/api-key/credential 等）时，值整体打码；
- 自由文本中形如 ``secret-key=value``、URL userinfo 密码、``Bearer <token>``
  以及常见云厂商密钥形态，一律打码；
- 非密钥配置（如 timeout 数值、服务名）保持原样，保证证据可追溯。
"""
from __future__ import annotations

import re

MASK = "***REDACTED***"

# 归一化（仅保留小写字母数字）后包含这些子串即视为密钥键
_SECRET_SUBSTRINGS = (
    "password", "passwd", "secret", "apikey", "accesstoken", "refreshtoken",
    "authtoken", "idtoken", "privatekey", "credential", "authorization",
    "connectionstring", "sessionid", "clientsecret", "encryptionkey",
    "signingkey", "accesskey", "secretkey", "masterkey", "sharedkey",
)
# 键名分段（按非字母数字与驼峰拆分）恰好等于这些词时视为密钥键
_SECRET_SEGMENTS = frozenset({
    "token", "pwd", "cookie", "dsn", "auth", "passwd", "password", "secret",
    "credential", "credentials", "authorization",
})

_KV_RE = re.compile(
    r"(?i)\b([A-Za-z0-9_.\-]*(?:password|passwd|secret|token|api[-_]?key|access[-_]?key|"
    r"private[-_]?key|credential|authorization|client[-_]?secret|session[-_]?id|cookie|dsn)"
    r"[A-Za-z0-9_.\-]*\s*[:=]\s*)([^\s,;\"'}\]]+)"
)
_URL_USERINFO_RE = re.compile(r"(://[^/@\s:]+:)([^/@\s]+)(@)")
_BEARER_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._\-+/=]{8,}")
_KNOWN_TOKEN_RES = (
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),                      # AWS access key id
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),           # GitHub token
    re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b"),               # 常见 API key 前缀
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),       # PEM 私钥头
)


def _segments(key: str) -> list[str]:
    parts = re.split(r"[^A-Za-z0-9]+", key)
    out: list[str] = []
    for part in parts:
        out.extend(s.lower() for s in re.findall(r"[A-Z]+(?![a-z])|[A-Z][a-z0-9]*|[a-z0-9]+", part))
    return out


def is_secret_key(key: str) -> bool:
    if not key:
        return False
    normalized = re.sub(r"[^a-z0-9]", "", key.lower())
    if any(s in normalized for s in _SECRET_SUBSTRINGS):
        return True
    return any(seg in _SECRET_SEGMENTS for seg in _segments(key))


def redact_text(text: str) -> str:
    """打码自由文本中的密钥形态；无命中时原样返回。"""
    if not text:
        return text
    out = _BEARER_RE.sub(lambda m: m.group(1) + " " + MASK, text)
    out = _KV_RE.sub(lambda m: m.group(1) + MASK, out)
    out = _URL_USERINFO_RE.sub(lambda m: m.group(1) + MASK + m.group(3), out)
    for pat in _KNOWN_TOKEN_RES:
        out = pat.sub(MASK, out)
    return out


def redact_value(key: str, value: str) -> str:
    """按键名决定是否整体打码单个配置值。"""
    if is_secret_key(key):
        return MASK
    return redact_text(value)


def redact_raw(key: str, raw: str) -> str:
    """打码证据原文：密钥键保留键名、值打码；其余文本做形态打码。"""
    if is_secret_key(key):
        if "=" in raw:
            return raw.split("=", 1)[0] + "=" + MASK
        return MASK
    return redact_text(raw)


def scrub_json(value: object) -> object:
    """递归打码 JSON 结构中的全部字符串（报告出口的最后一道防线）。"""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [scrub_json(v) for v in value]
    if isinstance(value, dict):
        return {k: scrub_json(v) for k, v in value.items()}
    return value
