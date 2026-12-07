"""跨视频专题 MOC 汇总。"""
from __future__ import annotations

import re
from pathlib import Path

from .prompts import MOC_SYNTHESIS_SYSTEM_PROMPT


def _note_tags(text: str) -> set[str]:
    """提取 frontmatter 的 tags（优先 yaml 解析，正则兜底）。"""
    from videokb.knowledge import parse_frontmatter

    fm = parse_frontmatter(text)
    if fm:
        tags = fm.get("tags")
        if isinstance(tags, list):
            return {str(t).strip().lstrip("#").lower() for t in tags}
        return set()
    # 正则兜底（应对 yaml 解析失败的旧笔记）
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.DOTALL)
    result: set[str] = set()
    if not m:
        return result
    in_tags = False
    for line in m.group(1).splitlines():
        s = line.strip()
        if s.startswith("tags:"):
            in_tags = True
            continue
        if in_tags:
            if s.startswith("- "):
                result.add(s[2:].strip().lstrip("#").lower())
            elif s and not s.startswith("-"):
                break
    return result


def collect_topic_notes(vault_dir: Path, topic: str, *, min_notes: int = 3, max_notes: int = 35) -> list[tuple[str, str]]:
    """扫描 vault 内命中主题的笔记（优先 frontmatter 标签，再标题/正文），返回 [(stem, snippet)]。"""
    matched: list[tuple[str, str]] = []
    tl = topic.lower()
    for md in vault_dir.rglob("*.md"):
        if "99-专题汇总-MOC" in md.parts:
            continue
        text = md.read_text(encoding="utf-8", errors="ignore")
        if tl in _note_tags(text):
            matched.append((md.stem, text[:3200]))
            continue
        if tl in md.stem.lower() or tl in text[:2500].lower():
            matched.append((md.stem, text[:3200]))
    if len(matched) < min_notes:
        return []
    return matched[:max_notes]


def synthesize_moc(topic: str, notes: list[tuple[str, str]], provider) -> str:
    """把多篇同主题笔记整合为系统化学习指南（严格溯源）。"""
    corpus = "\n\n---\n\n".join(f"### 来源笔记：[[{stem}]]\n{snippet}" for stem, snippet in notes)
    return provider.chat(
        [
            {"role": "system", "content": MOC_SYNTHESIS_SYSTEM_PROMPT},
            {"role": "user", "content": f"请将以下 {len(notes)} 篇关于【{topic}】的视频学习笔记整合成一份系统化学习指南：\n\n{corpus}"},
        ],
        temperature=0.25,
        model=getattr(provider, "moc_model", None),
    )
