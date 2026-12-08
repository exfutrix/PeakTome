"""Obsidian Markdown 笔记安全写入（YAML manual_lock 锁 + AI-SYNC 区块隔离）。

从 scripts/pipeline.py 原样移植，仅把 frontmatter 的 douyin_id 泛化为 platform + platform_id。
"""
from __future__ import annotations

import datetime as dt
import os
import re
import tempfile
from pathlib import Path
from typing import Any

import yaml

from videokb.utils.paths import is_windows_reserved_name

from .vault_scan import (
    iter_vault_markdown_files,
    validate_vault_note_target,
)

AI_START = "<!-- AI-SYNC-START -->"
AI_END = "<!-- AI-SYNC-END -->"
_FRONTMATTER_RE = re.compile(r"^\ufeff?---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n|$)", flags=re.DOTALL)
_AI_SYNC_TOKEN_RE = re.compile(r"<!--\s*AI-SYNC-(?:START|END)\b")


def sanitize_filename(text: str, max_len: int = 55) -> str:
    """清理 Windows 非法文件名字符并防护 Windows 保留设备名。"""
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t\x00]+', " ", text).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    result = (cleaned[:max_len].rstrip(" .")) or "未命名视频笔记"
    if is_windows_reserved_name(result):
        result = f"_{result}"[:max_len].rstrip(" .") or "未命名视频笔记"
    return result


def parse_frontmatter(md_text: str) -> dict[str, Any]:
    """解析 frontmatter 为 dict（yaml.safe_load，兼容 UTF-8 BOM）。解析失败或非 dict 返回 {}。"""
    m = _FRONTMATTER_RE.match(md_text)
    if not m:
        return {}
    try:
        data = yaml.safe_load(m.group(1))
    except yaml.YAMLError:
        return {}
    return data if isinstance(data, dict) else {}


def has_manual_lock(md_text: str) -> bool:
    """检测 YAML Frontmatter 中是否存在 manual_lock: true（兼容 UTF-8 BOM，优先 yaml 解析，正则兜底）。"""
    fm = parse_frontmatter(md_text)
    if "manual_lock" in fm:
        v = fm["manual_lock"]
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            return v.strip().lower() == "true"
        return bool(v)
    fm_match = _FRONTMATTER_RE.match(md_text)
    if not fm_match:
        return False
    return bool(re.search(r"^\s*manual_lock\s*:\s*true\s*$", fm_match.group(1), flags=re.MULTILINE | re.IGNORECASE))


def _identity_from_regex(md_text: str) -> tuple[str, str]:
    """正则兜底提取 (platform, platform_id)（兼容 UTF-8 BOM，应对 yaml 解析失败的旧笔记）。"""
    fm_match = _FRONTMATTER_RE.match(md_text)
    if not fm_match:
        return "", ""
    fm = fm_match.group(1)
    platform = ""
    platform_id = ""
    m = re.search(r"^\s*platform\s*:\s*['\"]?([^'\"\r\n]+)['\"]?\s*$", fm, flags=re.MULTILINE)
    if m:
        platform = m.group(1).strip()
    m = re.search(r"^\s*platform_id\s*:\s*['\"]?([^'\"\r\n]+)['\"]?\s*$", fm, flags=re.MULTILINE)
    if m:
        platform_id = m.group(1).strip()
    if not platform and not platform_id:
        m = re.search(r"^\s*douyin_id\s*:\s*['\"]?([^'\"\r\n]+)['\"]?\s*$", fm, flags=re.MULTILINE)
        if m:
            return "douyin", m.group(1).strip()
    return platform, platform_id


def parse_frontmatter_identity(md_text: str) -> tuple[str, str]:
    """从 frontmatter 提取 (platform, platform_id)；兼容 UTF-8 BOM 与旧 douyin_id 格式。缺失则为空字符串。"""
    fm = parse_frontmatter(md_text)
    platform = str(fm.get("platform") or "").strip()
    platform_id = str(fm.get("platform_id") or "").strip()
    if not platform and not platform_id:
        douyin_id = str(fm.get("douyin_id") or "").strip()
        if douyin_id:
            return "douyin", douyin_id
    if platform and platform_id:
        return platform, platform_id
    return _identity_from_regex(md_text)


def build_identity_map(vault_dir: Path) -> dict[tuple[str, str], list[Path]]:
    """扫描 vault，返回 (platform, platform_id) → 笔记路径列表 的映射。

    使用共享 Vault 安全遍历工具：自动排除隐藏目录（如 .trash/.obsidian/.git）、
    跳过符号链接/Junction 并拒绝越出 Vault 根目录的路径，结果按相对路径稳定排序。
    """
    result: dict[tuple[str, str], list[Path]] = {}
    for md in iter_vault_markdown_files(vault_dir):
        platform, platform_id = parse_frontmatter_identity(
            md.read_text(encoding="utf-8", errors="ignore")
        )
        if platform and platform_id:
            result.setdefault((platform, platform_id), []).append(md)
    return result


def _fsync_dir(dir_path: Path) -> None:
    """POSIX 下同步父目录项落盘；Windows 不支持目录句柄 fsync，安全跳过。"""
    if os.name == "nt":
        return
    flags = getattr(os, "O_RDONLY", 0) | getattr(os, "O_DIRECTORY", 0)
    dir_fd = os.open(str(dir_path), flags)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _atomic_write(path: Path, text: str) -> None:
    """同目录写临时文件 -> flush + fsync -> os.replace 原子替换 -> POSIX 目录 fsync。

    故障语义：
    - 替换前失败（mkstemp / write / flush / 文件 fsync / os.replace）：清理临时文件与句柄，
      原目标文件完整保留，异常向上抛出。
    - 替换后失败（os.replace 已成功，仅后续 POSIX 父目录 _fsync_dir 失败）：
      新内容已原子替换成为目标文件，但目录项断电持久化未获确认，异常仍向上抛出通知调用方。
    """
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".videokb_tmp_", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = -1
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        tmp = ""
        _fsync_dir(path.parent)
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        raise


def _validate_ai_sync_markers(existing: str) -> tuple[str, int, int]:
    """严格校验 AI-SYNC 区块标记：仅允许恰好 1 对合法且顺序正确的标记，其余一律 fail-safe 拒绝。"""
    start_count = existing.count(AI_START)
    end_count = existing.count(AI_END)
    token_count = len(_AI_SYNC_TOKEN_RE.findall(existing))

    if start_count == 0 and end_count == 0 and token_count == 0:
        return "skipped_no_markers", -1, -1
    if start_count != 1 or end_count != 1 or token_count != 2:
        return "skipped_invalid_markers", -1, -1

    start_idx = existing.find(AI_START)
    end_idx = existing.find(AI_END)
    if end_idx <= start_idx:
        return "skipped_invalid_markers", -1, -1
    return "ok", start_idx, end_idx


def write_note_safely(
    note_path: Path,
    frontmatter: dict[str, Any],
    ai_block_markdown: str,
    allow_update_ai_zone: bool = False,
    *,
    vault_dir: Path,
) -> str:
    """安全写入 Obsidian Markdown 笔记。

    调用方必须通过 keyword-only 参数 `vault_dir` 显式提供 Vault 根目录，所有写入均以该目录为安全边界：
    - 若省略 `vault_dir` 或传入 `None`/空字符串，将在任何目录创建或文件写入前抛出 `TypeError`/`ValueError`。
    - 若目标越出 Vault 安全边界（含 Vault 外部路径、隐藏目录/受排除目录、文件或祖先目录符号链接/Windows NTFS Junction）：
      拒绝写入并返回 'skipped_unsafe_path'，且不创建目录或临时文件。
    - 文件不存在：创建完整文档（YAML + AI-SYNC 区块 + 独立人工批注区）。
    - 存在且 manual_lock: true：绝对跳过，返回 'skipped_locked'。
    - 存在且未开 allow_update_ai_zone：跳过，返回 'skipped_exists'。
    - 开 allow_update_ai_zone 且未加锁：仅在恰好存在 1 对顺序合法的 AI-SYNC 标记时替换该区块，
      返回 'updated_ai_zone'；缺失标记返回 'skipped_no_markers'，重复/倒序/畸形标记返回 'skipped_invalid_markers'。
    """
    if vault_dir is None:
        raise TypeError("write_note_safely() requires a non-None 'vault_dir' path")
    if isinstance(vault_dir, str) and not vault_dir.strip():
        raise ValueError("write_note_safely() requires a non-empty 'vault_dir' path")
    vault_root = Path(vault_dir)

    ok, _ = validate_vault_note_target(vault_root, note_path)
    if not ok:
        return "skipped_unsafe_path"

    note_path = Path(note_path)
    note_path.parent.mkdir(parents=True, exist_ok=True)

    if note_path.exists():
        existing = note_path.read_text(encoding="utf-8")
        if has_manual_lock(existing):
            return "skipped_locked"
        if not allow_update_ai_zone:
            return "skipped_exists"
        status, start_idx, end_idx = _validate_ai_sync_markers(existing)
        if status != "ok":
            return status
        replaced = (
            existing[:start_idx]
            + f"{AI_START}\n{ai_block_markdown.strip()}\n{AI_END}"
            + existing[end_idx + len(AI_END):]
        )
        _atomic_write(note_path, replaced)
        return "updated_ai_zone"

    frontmatter_dict = {
        "platform": frontmatter["platform"],
        "platform_id": frontmatter["platform_id"],
        "title": frontmatter["title"],
        "author": frontmatter.get("author", ""),
        "source_type": frontmatter.get("source_type", "favorite"),
        "collection": frontmatter.get("collection", ""),
        "source_url": frontmatter.get("source_url", ""),
        "publish_time": frontmatter.get("publish_time", ""),
        "category": frontmatter.get("category", "其他学习资料"),
        "needs_visual": bool(frontmatter.get("needs_visual")),
        "manual_lock": False,
        "tags": list(frontmatter.get("tags", []) or ["视频知识库"]),
        "synced_at": dt.date.today().isoformat(),
    }
    fm_yaml = yaml.safe_dump(
        frontmatter_dict, allow_unicode=True, sort_keys=False, default_flow_style=False
    )
    full_content = (
        "---\n"
        + fm_yaml
        + "---\n\n"
        + f"# {frontmatter['title']}\n\n"
        + f"> 原视频链接：{frontmatter.get('source_url', '无')}  \n"
        + f"> 作者：{frontmatter.get('author', '未知')} | 来源：{frontmatter.get('source_type', 'favorite')} | "
        + f"提示：手工修改本笔记后可将顶部 `manual_lock` 改为 `true` 永久锁定。\n\n"
        + f"{AI_START}\n"
        + ai_block_markdown.strip()
        + f"\n{AI_END}\n\n"
        + "## 我的批注与实践记录\n\n"
        + "<!-- 在此区域自由补充你的思考、实验结果或双链，自动同步永不覆盖此区域 -->\n"
    )
    _atomic_write(note_path, full_content)
    return "created"
