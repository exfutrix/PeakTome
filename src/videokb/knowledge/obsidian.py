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

AI_START = "<!-- AI-SYNC-START -->"
AI_END = "<!-- AI-SYNC-END -->"


def sanitize_filename(text: str, max_len: int = 55) -> str:
    """清理 Windows 非法文件名字符。"""
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", text).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return (cleaned[:max_len].rstrip(" .")) or "未命名视频笔记"


def parse_frontmatter(md_text: str) -> dict[str, Any]:
    """解析 frontmatter 为 dict（yaml.safe_load）。解析失败或非 dict 返回 {}。"""
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n", md_text, flags=re.DOTALL)
    if not m:
        return {}
    try:
        data = yaml.safe_load(m.group(1))
    except yaml.YAMLError:
        return {}
    return data if isinstance(data, dict) else {}


def has_manual_lock(md_text: str) -> bool:
    """检测 YAML Frontmatter 中是否存在 manual_lock: true（优先 yaml 解析，正则兜底）。"""
    fm = parse_frontmatter(md_text)
    if "manual_lock" in fm:
        v = fm["manual_lock"]
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            return v.strip().lower() == "true"
        return bool(v)
    fm_match = re.match(r"^---\s*\n(.*?)\n---\s*\n", md_text, flags=re.DOTALL)
    if not fm_match:
        return False
    return bool(re.search(r"^\s*manual_lock\s*:\s*true\s*$", fm_match.group(1), flags=re.MULTILINE | re.IGNORECASE))


def _identity_from_regex(md_text: str) -> tuple[str, str]:
    """正则兜底提取 (platform, platform_id)（应对 yaml 解析失败的旧笔记）。"""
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
        m = re.search(r"^\s*douyin_id\s*:\s*['\"]?([^'\"\n]+)['\"]?\s*$", fm, flags=re.MULTILINE)
        if m:
            return "douyin", m.group(1).strip()
    return platform, platform_id


def parse_frontmatter_identity(md_text: str) -> tuple[str, str]:
    """从 frontmatter 提取 (platform, platform_id)；兼容旧 douyin_id 格式。缺失则为空字符串。"""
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
