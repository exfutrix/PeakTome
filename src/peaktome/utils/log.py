"""日志脱敏：过滤 API Key / Cookie / Token / URL 凭据 / PEM 私钥等敏感值。"""
from __future__ import annotations

import re

_SENSITIVE_KEYS = (
    "api_key",
    "api-key",
    "x-api-key",
    "apikey",
    "access_token",
    "refresh_token",
    "token",
    "set-cookie",
    "cookiefile",
    "cookie",
    "client_secret",
    "secret",
    "password",
    "passwd",
    "sessionid",
    "session_id",
    "msToken",
    "ttwid",
    "passport",
)

_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY(?: BLOCK)?-----"
    r"[\s\S]*?"
    r"(?:-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY(?: BLOCK)?-----|$)"
)

_URL_CREDS_RE = re.compile(
    r"((?:https?|socks5h?)://)([^/\s:@\"'<>]+):([^/\s@\"'<>]+)@",
    re.IGNORECASE,
)

_AUTH_HEADER_RE = re.compile(
    r"(?i)((?:[\"']?authorization[\"']?\s*[:=]\s*[\"']?)(?:bearer|basic)\s+)([^\s\"',;}\]\r\n]+)"
)

_STANDALONE_BEARER_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])(bearer\s+)([A-Za-z0-9._~+/-]{12,}=*)"
)

_KEY_QUOTED_PATTERNS = [
    pat
    for key in _SENSITIVE_KEYS
    for pat in (
        re.compile(
            rf'(?<![A-Za-z0-9_-])(["\']?{re.escape(key)}["\']?\s*[:=]\s*")((?:\\.|[^"\\\r\n])+)(")',
            re.IGNORECASE,
        ),
        re.compile(
            rf"(?<![A-Za-z0-9_-])([\"']?{re.escape(key)}[\"']?\s*[:=]\s*')((?:\\.|[^'\\\r\n])+)(')",
            re.IGNORECASE,
        ),
    )
]

_KEY_UNQUOTED_PATTERNS = [
    re.compile(
        rf"(?<![A-Za-z0-9_-])({re.escape(key)}\s*[:=]\s*)([^\s\"',;}}\]\r\n]+)",
        re.IGNORECASE,
    )
    for key in _SENSITIVE_KEYS
]

_TOKEN_PREFIX_PATTERNS = [
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}", re.IGNORECASE),
    re.compile(r"\bAIza[0-9A-Za-z_-]{10,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bhf_[A-Za-z0-9]{20,}"),
    re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}"),
]


def redact_secrets(text: str) -> str:
    """把疑似敏感信息替换为 ***，同时尽量保留普通文本与非敏感字段完整。"""
    if not text:
        return text
    out = _PEM_BLOCK_RE.sub("***", text)
    out = _URL_CREDS_RE.sub(r"\1***:***@", out)
    out = _AUTH_HEADER_RE.sub(r"\1***", out)
    out = _STANDALONE_BEARER_RE.sub(r"\1***", out)
    for pat in _KEY_QUOTED_PATTERNS:
        out = pat.sub(r"\1***\3", out)
    for pat in _KEY_UNQUOTED_PATTERNS:
        out = pat.sub(r"\1***", out)
    for pat in _TOKEN_PREFIX_PATTERNS:
        out = pat.sub("***", out)
    return out
