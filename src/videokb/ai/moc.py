"""跨视频专题 MOC 汇总。"""
from __future__ import annotations

import re
from pathlib import Path

from .chunking import estimate_tokens
from .prompts import MOC_SYNTHESIS_SYSTEM_PROMPT

DEFAULT_MOC_MAX_INPUT_TOKENS = 48000
_FRONTMATTER_RE = re.compile(r"^\ufeff?---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n|$)", re.DOTALL)
_AI_SYNC_MARKER_RE = re.compile(r"<!--\s*AI-SYNC-(?:START|END)\s*-->")


def _clean_tag_token(raw: object) -> str:
    if raw is None:
        return ""
    s = str(raw).strip().strip("'\"").strip().lstrip("#").strip().lower()
    return s


def _note_tags(text: str) -> set[str]:
    """提取 frontmatter 的 tags（优先 yaml 解析，正则兜底）。"""
    from videokb.knowledge import parse_frontmatter

    clean_text = text.lstrip("\ufeff")
    fm = parse_frontmatter(clean_text)
    if fm:
        tags = fm.get("tags")
        if isinstance(tags, list):
            return {t for raw in tags if (t := _clean_tag_token(raw))}
        if isinstance(tags, str):
            parts = re.split(r"[,，]+", tags)
            return {t for raw in parts if (t := _clean_tag_token(raw))}
        return set()

    # 正则兜底（应对 yaml 解析失败的旧笔记）
    m = _FRONTMATTER_RE.match(clean_text)
    result: set[str] = set()
    if not m:
        return result
    in_tags = False
    for line in m.group(1).splitlines():
        s = line.strip()
        if s.startswith("tags:"):
            rest = s[len("tags:"):].strip()
            if rest.startswith("[") and rest.endswith("]"):
                for part in rest[1:-1].split(","):
                    t = _clean_tag_token(part)
                    if t:
                        result.add(t)
                break
            if rest and not rest.startswith("#"):
                for part in re.split(r"[,，]+", rest):
                    t = _clean_tag_token(part)
                    if t:
                        result.add(t)
                break
            in_tags = True
            continue
        if in_tags:
            if s.startswith("- "):
                t = _clean_tag_token(s[2:])
                if t:
                    result.add(t)
            elif s and not s.startswith("-"):
                break
    return result


def _extract_note_body(text: str) -> str:
    """去除 YAML frontmatter 与 AI-SYNC 标记，保留完整笔记正文与人工批注。"""
    clean_text = text.lstrip("\ufeff")
    m = _FRONTMATTER_RE.match(clean_text)
    body = clean_text[m.end():] if m else clean_text
    body = _AI_SYNC_MARKER_RE.sub("", body)
    return body.strip()


def collect_topic_notes(
    vault_dir: Path,
    topic: str,
    *,
    min_notes: int = 3,
    max_notes: int = 35,
) -> list[tuple[str, str]]:
    """扫描 vault 内命中主题的笔记（优先 frontmatter 标签，再标题，再完整正文），返回 [(stem, full_body)]。"""
    tl = topic.strip().lower()
    if not tl or not vault_dir.exists():
        return []

    tag_matched: list[tuple[str, str]] = []
    stem_matched: list[tuple[str, str]] = []
    body_matched: list[tuple[str, str]] = []

    md_files = sorted(
        vault_dir.rglob("*.md"),
        key=lambda p: p.relative_to(vault_dir).as_posix(),
    )
    for md in md_files:
        if "99-专题汇总-MOC" in md.parts:
            continue
        text = md.read_text(encoding="utf-8", errors="ignore")
        if not text.strip():
            continue
        body = _extract_note_body(text)
        payload = body or text.strip()
        if tl in _note_tags(text):
            tag_matched.append((md.stem, payload))
            continue
        if tl in md.stem.lower():
            stem_matched.append((md.stem, payload))
            continue
        if tl in body.lower():
            body_matched.append((md.stem, payload))

    matched = tag_matched + stem_matched + body_matched
    if len(matched) < min_notes:
        return []
    return matched[:max_notes]


def _split_long_note(stem: str, content: str, max_tokens: int) -> list[tuple[str, str]]:
    """将单篇超出预算的笔记按段落/行边界无损切分为多个带溯源标题的片段。"""
    header_tokens = estimate_tokens(f"### 来源笔记：[[{stem}]]\n")
    budget = max(256, max_tokens - header_tokens)
    if estimate_tokens(content) <= budget:
        return [(stem, content)]

    pieces: list[tuple[str, str]] = []
    current_lines: list[str] = []
    current_tokens = 0

    for line in content.splitlines(keepends=True):
        line_tokens = estimate_tokens(line)
        if line_tokens > budget:
            if current_lines:
                pieces.append((stem, "".join(current_lines).strip()))
                current_lines = []
                current_tokens = 0
            # 单行超长时按字符步长切分，不丢弃任何内容
            approx_chars = max(200, int(len(line) * (budget / max(line_tokens, 1))))
            for start in range(0, len(line), approx_chars):
                seg = line[start:start + approx_chars].strip()
                if seg:
                    pieces.append((stem, seg))
            continue

        if current_lines and current_tokens + line_tokens > budget:
            pieces.append((stem, "".join(current_lines).strip()))
            current_lines = [line]
            current_tokens = line_tokens
        else:
            current_lines.append(line)
            current_tokens += line_tokens

    if current_lines:
        tail = "".join(current_lines).strip()
        if tail:
            pieces.append((stem, tail))
    return pieces or [(stem, content)]


def _batch_notes(notes: list[tuple[str, str]], max_corpus_tokens: int) -> list[list[tuple[str, str]]]:
    """按估算 token 预算将笔记无损分批，确保不静默截断任何一篇内容。"""
    expanded: list[tuple[str, str]] = []
    for stem, content in notes:
        expanded.extend(_split_long_note(stem, content, max_corpus_tokens))

    batches: list[list[tuple[str, str]]] = []
    current: list[tuple[str, str]] = []
    current_tokens = 0
    sep_tokens = estimate_tokens("\n\n---\n\n")

    for stem, content in expanded:
        entry_tokens = estimate_tokens(f"### 来源笔记：[[{stem}]]\n{content}")
        if current and current_tokens + sep_tokens + entry_tokens > max_corpus_tokens:
            batches.append(current)
            current = [(stem, content)]
            current_tokens = entry_tokens
        else:
            current.append((stem, content))
            current_tokens += (sep_tokens if len(current) > 1 else 0) + entry_tokens

    if current:
        batches.append(current)
    return batches


def synthesize_moc(
    topic: str,
    notes: list[tuple[str, str]],
    provider,
    *,
    max_input_tokens: int = DEFAULT_MOC_MAX_INPUT_TOKENS,
) -> str:
    """把多篇同主题笔记整合为系统化学习指南（严格溯源，不静默截断）。"""
    if not notes:
        return ""

    moc_model = getattr(provider, "moc_model", None)
    system_overhead = estimate_tokens(MOC_SYNTHESIS_SYSTEM_PROMPT) + 512
    corpus_budget = max(512, max_input_tokens - system_overhead)

    corpus = "\n\n---\n\n".join(f"### 来源笔记：[[{stem}]]\n{snippet}" for stem, snippet in notes)
    if estimate_tokens(corpus) <= corpus_budget:
        return provider.chat(
            [
                {"role": "system", "content": MOC_SYNTHESIS_SYSTEM_PROMPT},
                {"role": "user", "content": f"请将以下 {len(notes)} 篇关于【{topic}】的视频学习笔记整合成一份系统化学习指南：\n\n{corpus}"},
            ],
            temperature=0.25,
            model=moc_model,
        )

    # 总语料超出单次上下文预算时，按预算无损分批汇总再做层级整合，避免截断遗漏
    batches = _batch_notes(notes, corpus_budget)
    partials: list[str] = []
    for idx, batch in enumerate(batches, start=1):
        batch_corpus = "\n\n---\n\n".join(
            f"### 来源笔记：[[{stem}]]\n{snippet}" for stem, snippet in batch
        )
        partials.append(
            provider.chat(
                [
                    {"role": "system", "content": MOC_SYNTHESIS_SYSTEM_PROMPT},
                    {
                        "role": "user",
                        "content": (
                            f"这是关于【{topic}】的第 {idx}/{len(batches)} 批视频学习笔记（共 {len(batch)} 条片段）。"
                            f"请提取本批所有核心知识点、方法步骤与原笔记 [[双链]] 溯源，不要遗漏任何来源：\n\n{batch_corpus}"
                        ),
                    },
                ],
                temperature=0.25,
                model=moc_model,
            )
        )

    merged_input = "\n\n---\n\n".join(
        f"### 第 {idx} 批阶段汇总\n{part}" for idx, part in enumerate(partials, start=1)
    )
    return provider.chat(
        [
            {"role": "system", "content": MOC_SYNTHESIS_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    f"以下是关于【{topic}】的 {len(partials)} 份分批汇总结果（原始来源共 {len(notes)} 篇视频笔记）。"
                    f"请将其去重、整合为一份完整的系统化学习指南，并完整保留所有 [[双链]] 来源溯源：\n\n{merged_input}"
                ),
            },
        ],
        temperature=0.25,
        model=moc_model,
    )
