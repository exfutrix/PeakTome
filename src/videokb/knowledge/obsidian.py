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

AI_START = "<!-- AI-SYNC-START -->"
AI_END = "<!-- AI-SYNC-END -->"


def sanitize_filename(text: str, max_len: int = 55) -> str:
    """清理 Windows 非法文件名字符。"""
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", text).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return (cleaned[:max_len].rstrip(" .")) or "未命名视频笔记"


def has_manual_lock(md_text: str) -> bool:
    """检测 YAML Frontmatter 中是否存在 manual_lock: true。"""
    fm_match = re.match(r"^---\s*\n(.*?)\n---\s*\n", md_text, flags=re.DOTALL)
    if not fm_match:
        return False
    return bool(re.search(r"^\s*manual_lock\s*:\s*true\s*$", fm_match.group(1), flags=re.MULTILINE | re.IGNORECASE))


def parse_frontmatter_identity(md_text: str) -> tuple[str, str]:
    """从 frontmatter 提取 (platform, platform_id)；兼容旧 douyin_id 格式。缺失则为空字符串。"""
    fm_match = re.match(r"^---\s*\n(.*?)\n---\s*\n", md_text, flags=re.DOTALL)
    if not fm_match:
        return "", ""
    fm = fm_match.group(1)
    platform = ""
    platform_id = ""
    m = re.search(r"^\s*platform\s*:\s*['\"]?([^'\"\n]+)['\"]?\s*$", fm, flags=re.MULTILINE)
    if m:
        platform = m.group(1).strip()
    m = re.search(r"^\s*platform_id\s*:\s*['\"]?([^'\"\n]+)['\"]?\s*$", fm, flags=re.MULTILINE)
    if m:
        platform_id = m.group(1).strip()
    if not platform and not platform_id:
        # 兼容旧格式 douyin_id
        m = re.search(r"^\s*douyin_id\s*:\s*['\"]?([^'\"\n]+)['\"]?\s*$", fm, flags=re.MULTILINE)
        if m:
            platform = "douyin"
            platform_id = m.group(1).strip()
    return platform, platform_id


def build_identity_map(vault_dir: Path) -> dict[tuple[str, str], list[Path]]:
    """扫描 vault，返回 (platform, platform_id) → 笔记路径列表 的映射。"""
    result: dict[tuple[str, str], list[Path]] = {}
    if not vault_dir.exists():
        return result
    for md in vault_dir.rglob("*.md"):
        platform, platform_id = parse_frontmatter_identity(
            md.read_text(encoding="utf-8", errors="ignore")
        )
        if platform and platform_id:
            result.setdefault((platform, platform_id), []).append(md)
    return result


def _atomic_write(path: Path, text: str) -> None:
    """同目录写临时文件后 os.replace 原子替换，防止写入中途断电截断原文件。"""
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".videokb_tmp_", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_note_safely(
    note_path: Path,
    frontmatter: dict[str, Any],
    ai_block_markdown: str,
    allow_update_ai_zone: bool = False,
) -> str:
    """安全写入 Obsidian Markdown 笔记。

    - 文件不存在：创建完整文档（YAML + AI-SYNC 区块 + 独立人工批注区）。
    - 存在且 manual_lock: true：绝对跳过，返回 'skipped_locked'。
    - 存在且未开 allow_update_ai_zone：跳过，返回 'skipped_exists'。
    - 开 allow_update_ai_zone 且未加锁：仅替换 AI-SYNC 区块，返回 'updated_ai_zone'。
    """
    note_path.parent.mkdir(parents=True, exist_ok=True)

    if note_path.exists():
        existing = note_path.read_text(encoding="utf-8")
        if has_manual_lock(existing):
            return "skipped_locked"
        if not allow_update_ai_zone:
            return "skipped_exists"
        if AI_START in existing and AI_END in existing:
            pattern = re.compile(re.escape(AI_START) + r".*?" + re.escape(AI_END), flags=re.DOTALL)
            replaced = pattern.sub(lambda m: f"{AI_START}\n{ai_block_markdown.strip()}\n{AI_END}", existing, count=1)
            _atomic_write(note_path, replaced)
            return "updated_ai_zone"
        return "skipped_no_markers"

    tags_yaml = "\n".join(f"  - {t}" for t in frontmatter.get("tags", []))
    fm_lines = [
        "---",
        f'platform: "{frontmatter["platform"]}"',
        f'platform_id: "{frontmatter["platform_id"]}"',
        f'title: "{frontmatter["title"].replace(chr(34), chr(39))}"',
        f'author: "{frontmatter.get("author", "")}"',
        f'source_type: "{frontmatter.get("source_type", "favorite")}"',
        f'collection: "{frontmatter.get("collection", "")}"',
        f'source_url: "{frontmatter.get("source_url", "")}"',
        f'publish_time: "{frontmatter.get("publish_time", "")}"',
        f'category: "{frontmatter.get("category", "其他学习资料")}"',
        f'needs_visual: {"true" if frontmatter.get("needs_visual") else "false"}',
        "manual_lock: false",
        "tags:",
        tags_yaml if tags_yaml else "  - 视频知识库",
        f'synced_at: "{dt.date.today().isoformat()}"',
        "---",
    ]
    full_content = (
        "\n".join(fm_lines)
        + "\n\n"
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
