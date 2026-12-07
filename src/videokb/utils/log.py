"""日志脱敏：过滤 API Key / Cookie / Token 等敏感值。"""
from __future__ import annotations

import re

_SENSITIVE_KEYS = (
    "api_key", "apikey", "token", "cookie", "secret", "password",
    "sessionid", "session_id", "msToken", "ttwid", "passport",
)

_PATTERNS = [
    re.compile(r"(sk-[A-Za-z0-9_-]{8,})", re.IGNORECASE),
    re.compile(r"(AIza[0-9A-Za-z_-]{10,})"),
    re.compile(r"(gh[pousr]_[A-Za-z0-9]{20,})"),
    re.compile(r"(AKIA[0-9A-Z]{16})"),
]


def redact_secrets(text: str) -> str:
    """把疑似敏感信息替换为 ***。"""
    out = text
    for key in _SENSITIVE_KEYS:
        out = re.sub(
            rf"({re.escape(key)}\s*[=:]\s*)([^\s\"']+)",
            r"\1***",
            out,
            flags=re.IGNORECASE,
        )
    for pat in _PATTERNS:
        out = pat.sub("***", out)
    return out
