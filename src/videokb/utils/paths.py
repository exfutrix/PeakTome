"""基于稳定内容身份 (platform, platform_id) 的安全路径隔离与越界校验。"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

_SAFE_PLATFORM_RE = re.compile(r"[^A-Za-z0-9_-]+")
_PLAIN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SAFE_ID_CLEAN_RE = re.compile(r"[^A-Za-z0-9_-]+")
_WINDOWS_RESERVED = frozenset(
    {
        "con", "prn", "aux", "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)


def safe_platform_segment(platform: str) -> str:
    """将平台名规范为单个安全目录段，杜绝路径分隔符与越界段。"""
    raw = str(platform or "").strip().lower()
    cleaned = _SAFE_PLATFORM_RE.sub("_", raw).strip("._-")[:24]
    if not cleaned or cleaned in _WINDOWS_RESERVED:
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
        return f"p_{digest}"
    return cleaned


def safe_identity_stem(platform: str, platform_id: str) -> str:
    """为 (platform, platform_id) 生成防碰撞、防路径穿越的安全文件主名。

    - 常规合法 ID（1-64 位字母数字下划线连字符，非 Windows 保留名）保持可读原名；
    - 含中文、空格、斜杠、通配符、超长或保留名的异常 ID 自动清洗并附加 12 位稳定哈希后缀，
      确保不同异常 ID 不会因字符清洗而碰撞，且绝不包含路径分隔符。
    """
    pid = str(platform_id or "").strip()
    if _PLAIN_ID_RE.fullmatch(pid) and pid.lower() not in _WINDOWS_RESERVED:
        return pid

    prefix = _SAFE_ID_CLEAN_RE.sub("_", pid).strip("._-")[:24] or "id"
    if prefix.lower() in _WINDOWS_RESERVED:
        prefix = f"id_{prefix}"
    digest = hashlib.sha256(f"{platform}\0{platform_id}".encode("utf-8")).hexdigest()[:12]
    return f"{prefix}_{digest}"


def ensure_within_dir(base_dir: Path, target: Path) -> Path:
    """校验 target 解析后严格位于 base_dir 内，防止路径穿越。"""
    base_resolved = base_dir.resolve()
    target_resolved = target.resolve()
    if target_resolved == base_resolved or not target_resolved.is_relative_to(base_resolved):
        raise ValueError(f"路径越界被拒绝: {target} 不在允许目录 {base_dir} 内")
    return target


def platform_scoped_dir(base_dir: Path, platform: str) -> Path:
    """返回 base_dir/<safe_platform>，已做目录越界校验。"""
    seg = safe_platform_segment(platform)
    return ensure_within_dir(base_dir, base_dir / seg)


def safe_legacy_flat_path(base_dir: Path, filename: str) -> Path | None:
    """仅当历史平铺文件名不含路径分隔符且严格位于 base_dir 内时返回路径，否则返回 None。"""
    if not filename or "/" in filename or "\\" in filename or filename in (".", ".."):
        return None
    candidate = base_dir / filename
    try:
        return ensure_within_dir(base_dir, candidate)
    except ValueError:
        return None
