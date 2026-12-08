"""长视频字幕解析、启发式 Token 估算与块边界切分。

注意：本模块中的 Token 估算为无第三方依赖的保守启发式预算，不宣称与任意模型的真实
tokenizer 精确一致；原始字幕文件仅只读加载并在内存中规范化，绝不写回磁盘。
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any

CHUNKING_ALGO_VERSION = "v1"
MESSAGE_FRAMING_TOKENS = 64
MIN_VIABLE_PAYLOAD_TOKENS = 256

_TS_RE = re.compile(
    r"^((?:\d{1,2}:)?\d{2}:\d{2}[,.]\d{3})\s*-->\s*((?:\d{1,2}:)?\d{2}:\d{2}[,.]\d{3})(?:\s+.*)?$"
)
_VTT_HEADER_RE = re.compile(r"^WEBVTT(?:\s+.*)?$", re.IGNORECASE)
_VTT_META_BLOCK_RE = re.compile(r"^(?:NOTE(?:\s+.*)?|STYLE|REGION)$")
_VTT_INLINE_TS_RE = re.compile(r"<(?:\d{1,2}:)?\d{2}:\d{2}[,.]\d{3}>")
_VTT_CUE_TAG_RE = re.compile(r"</?(?:c|v|b|i|u|lang|ruby|rt)(?:[\s.][^>]*)?>", re.IGNORECASE)
_SENTENCE_RE = re.compile(r"[^。！？.!?;；\n]+[。！？.!?;；\n]*")
_WORD_RE = re.compile(r"\S+\s*")


def estimate_tokens(text: str) -> int:
    """保守启发式 Token 估算（非 ASCII 按 1.0 token/char，ASCII 按 0.35 token/char）。"""
    if not text:
        return 0
    non_ascii = sum(1 for ch in text if ord(ch) > 127)
    ascii_cnt = len(text) - non_ascii
    return math.ceil(non_ascii * 1.0 + ascii_cnt * 0.35)


def estimate_messages_tokens(
    messages: list[dict[str, Any]],
    *,
    response_format: Any = None,
) -> int:
    """估算完整可见请求（System + User + Message Framing + response_format）的输入 Token。"""
    total = MESSAGE_FRAMING_TOKENS
    for m in messages:
        total += estimate_tokens(str(m.get("content") or ""))
    if response_format is not None:
        rf_str = json.dumps(response_format, ensure_ascii=False, sort_keys=True)
        total += estimate_tokens(rf_str)
    return total


@dataclass(frozen=True)
class SrtBlock:
    source_index: str
    part_index: int = 1
    part_total: int = 1
    start_time: str = ""
    end_time: str = ""
    text: str = ""
    raw: str = ""


@dataclass(frozen=True)
class TranscriptChunk:
    chunk_index: int
    total_chunks: int
    overlap_blocks: tuple[SrtBlock, ...]
    body_blocks: tuple[SrtBlock, ...]
    body_start_index: str
    body_end_index: str
    body_start_time: str
    body_end_time: str
    overlap_text: str
    body_text: str
    char_count: int


def _normalize_text(text: str) -> str:
    return text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")


def _clean_vtt_cue_lines(lines: list[str]) -> str:
    cleaned_lines: list[str] = []
    for ln in lines:
        s = _VTT_INLINE_TS_RE.sub("", ln)
        s = _VTT_CUE_TAG_RE.sub("", s).strip()
        if s:
            cleaned_lines.append(s)
    return "\n".join(cleaned_lines)


def parse_srt_blocks(transcript_text: str) -> list[SrtBlock]:
    """解析 SRT/VTT 字幕块；无时间戳的纯文本自动降级为段落/行分块，绝不丢弃内容。"""
    norm = _normalize_text(transcript_text).strip()
    if not norm:
        return []

    raw_chunks = re.split(r"\n{2,}", norm)
    parsed: list[SrtBlock] = []
    has_timestamp = False
    is_vtt = False
    checked_first_chunk = False

    for chunk in raw_chunks:
        lines = [ln for ln in chunk.split("\n") if ln.strip() != ""]
        if not lines:
            continue

        if not checked_first_chunk:
            checked_first_chunk = True
            if _VTT_HEADER_RE.match(lines[0].strip()):
                is_vtt = True
                # 跳过首块 WEBVTT 元数据头（含 Kind:/Language:/X-TIMESTAMP-MAP 等多行头）
                continue

        if is_vtt and _VTT_META_BLOCK_RE.match(lines[0].strip()):
            # 跳过 VTT 注释、样式与区域定义块（NOTE / STYLE / REGION）
            continue

        # 标准 SRT 或带序号的 VTT：第 1 行序号 + 第 2 行时间戳 + 正文
        if len(lines) >= 2 and lines[0].strip().isdigit():
            m = _TS_RE.match(lines[1].strip())
            if m:
                has_timestamp = True
                idx = lines[0].strip()
                st, et = m.group(1), m.group(2)
                body = _clean_vtt_cue_lines(lines[2:]) if is_vtt else "\n".join(lines[2:])
                if is_vtt and not body:
                    continue
                raw = "\n".join([idx, f"{st} --> {et}"] + ([body] if body else []))
                parsed.append(SrtBlock(source_index=idx, start_time=st, end_time=et, text=body, raw=raw))
                continue

        # 无序号的时间戳块（常见 VTT）
        m0 = _TS_RE.match(lines[0].strip())
        if m0:
            has_timestamp = True
            st, et = m0.group(1), m0.group(2)
            body = _clean_vtt_cue_lines(lines[1:]) if is_vtt else "\n".join(lines[1:])
            if is_vtt and not body:
                continue
            raw = "\n".join([f"{st} --> {et}"] + ([body] if body else []))
            parsed.append(SrtBlock(source_index="", start_time=st, end_time=et, text=body, raw=raw))
            continue

        # 带非数字 cue 标识符的 VTT 块（第 1 行为标识符，第 2 行为时间戳）
        if is_vtt and len(lines) >= 2:
            m1 = _TS_RE.match(lines[1].strip())
            if m1:
                has_timestamp = True
                st, et = m1.group(1), m1.group(2)
                body = _clean_vtt_cue_lines(lines[2:])
                if not body:
                    continue
                raw = "\n".join([f"{st} --> {et}", body])
                parsed.append(SrtBlock(source_index="", start_time=st, end_time=et, text=body, raw=raw))
                continue

        # 保留非标准块以免静默丢失
        joined = "\n".join(lines)
        parsed.append(SrtBlock(source_index="", text=joined, raw=joined))

    if has_timestamp:
        return parsed

    if is_vtt:
        return parsed

    # 纯文本降级：按段落（或多行时按行）分块并赋虚拟序号
    if len(raw_chunks) > 1:
        segments = [c.strip() for c in raw_chunks if c.strip()]
    else:
        segments = [ln for ln in norm.split("\n") if ln.strip()]
    return [
        SrtBlock(source_index=str(i), text=seg, raw=seg)
        for i, seg in enumerate(segments, start=1)
    ]


def _slice_hard_to_budget(text: str, max_chars: int, max_tokens: int) -> list[str]:
    """对无标点超长片段按严格字符与 Token 预算切片，保证单调前进。"""
    parts: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        # 二分求当前起始位置可容纳的最大长度
        lo = 1
        hi = min(n - pos, max_chars)
        best = 1
        while lo <= hi:
            mid = (lo + hi) // 2
            cand = text[pos : pos + mid]
            if len(cand) <= max_chars and estimate_tokens(cand) <= max_tokens:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1
        parts.append(text[pos : pos + best])
        pos += best
    return parts


def _split_text_to_pieces(text: str, max_chars: int, max_tokens: int) -> list[str]:
    """优先按句边界、次按词边界、最后硬切分，保证每片严格满足预算。"""
    if not text:
        return [""]
    if len(text) <= max_chars and estimate_tokens(text) <= max_tokens:
        return [text]

    units = _SENTENCE_RE.findall(text) or [text]
    pieces: list[str] = []
    buf = ""

    def _flush() -> None:
        nonlocal buf
        if buf:
            pieces.append(buf)
            buf = ""

    for unit in units:
        if len(unit) <= max_chars and estimate_tokens(unit) <= max_tokens:
            cand = buf + unit
            if buf and (len(cand) > max_chars or estimate_tokens(cand) > max_tokens):
                _flush()
            buf += unit
            continue

        # 单句本身超限：先冲刷缓冲，再尝试按词拆
        _flush()
        words = _WORD_RE.findall(unit)
        if len(words) > 1:
            for w in words:
                if len(w) <= max_chars and estimate_tokens(w) <= max_tokens:
                    cand = buf + w
                    if buf and (len(cand) > max_chars or estimate_tokens(cand) > max_tokens):
                        _flush()
                    buf += w
                else:
                    _flush()
                    pieces.extend(_slice_hard_to_budget(w, max_chars, max_tokens))
            _flush()
        else:
            pieces.extend(_slice_hard_to_budget(unit, max_chars, max_tokens))

    _flush()
    return pieces


def _render_sub_block(block: SrtBlock, piece: str, part_index: int, part_total: int) -> str:
    if block.start_time and block.end_time:
        idx_hdr = f"{block.source_index} (part {part_index}/{part_total})" if block.source_index else f"(part {part_index}/{part_total})"
        return f"{idx_hdr}\n{block.start_time} --> {block.end_time}\n{piece}"
    if block.source_index:
        return f"[#{block.source_index} part {part_index}/{part_total}]\n{piece}"
    return piece


def split_oversized_block(block: SrtBlock, max_chars: int, max_tokens: int) -> list[SrtBlock]:
    """拆分单条超长字幕块：完整保留原序号、分段标记与原时间区间，绝不伪造插值时间戳。"""
    if len(block.raw) <= max_chars and estimate_tokens(block.raw) <= max_tokens:
        return [block]

    # 按最多 4 位分片号保守预留头部开销，确保渲染后严格满足预算
    sample_hdr = _render_sub_block(block, "", 9999, 9999)
    avail_chars = max_chars - len(sample_hdr)
    avail_tokens = max_tokens - estimate_tokens(sample_hdr)
    if avail_chars < 16 or avail_tokens < 16:
        raise ValueError(
            f"单条字幕块切分预算不足：max_chars={max_chars}, max_tokens={max_tokens}, header_chars={len(sample_hdr)}"
        )

    pieces = _split_text_to_pieces(block.text, avail_chars, avail_tokens)
    total = len(pieces)
    result: list[SrtBlock] = []
    for k, piece in enumerate(pieces, start=1):
        raw = _render_sub_block(block, piece, k, total)
        result.append(
            SrtBlock(
                source_index=block.source_index,
                part_index=k,
                part_total=total,
                start_time=block.start_time,
                end_time=block.end_time,
                text=piece,
                raw=raw,
            )
        )
    return result


def _join_blocks(blocks: list[SrtBlock] | tuple[SrtBlock, ...]) -> str:
    return "\n\n".join(b.raw for b in blocks if b.raw)


def chunk_transcript(
    transcript_text: str,
    *,
    max_chars: int,
    max_tokens: int,
    overlap_blocks: int = 1,
) -> list[TranscriptChunk]:
    """按字幕块边界装箱切分，硬隔离前文衔接与主体字幕，时间与空间复杂度 O(L)。"""
    if max_chars < 32 or max_tokens < 32:
        raise ValueError(f"分段预算过小：max_chars={max_chars}, max_tokens={max_tokens}")

    blocks = parse_srt_blocks(transcript_text)
    if not blocks:
        return []

    safe_blocks: list[SrtBlock] = []
    for b in blocks:
        if len(b.raw) > max_chars or estimate_tokens(b.raw) > max_tokens:
            safe_blocks.extend(split_oversized_block(b, max_chars, max_tokens))
        else:
            safe_blocks.append(b)

    raw_chunks: list[tuple[tuple[SrtBlock, ...], tuple[SrtBlock, ...]]] = []
    n = len(safe_blocks)
    i = 0
    overlap_cap_chars = int(max_chars * 0.15)
    overlap_cap_tokens = int(max_tokens * 0.15)

    while i < n:
        # 构造受控前文衔接（仅取上一段 body 末尾，上限 <= 15% 预算且不得挤压当前首块）
        ov_blocks: list[SrtBlock] = []
        if overlap_blocks > 0 and raw_chunks:
            prev_body = raw_chunks[-1][1]
            candidates = list(prev_body[-overlap_blocks:])
            while candidates:
                ov_text_try = _join_blocks(candidates)
                ov_chars = len(ov_text_try)
                ov_tokens = estimate_tokens(ov_text_try)
                first_raw = safe_blocks[i].raw
                if (
                    ov_chars <= overlap_cap_chars
                    and ov_tokens <= overlap_cap_tokens
                    and ov_chars + len(first_raw) <= max_chars
                    and ov_tokens + estimate_tokens(first_raw) <= max_tokens
                ):
                    ov_blocks = candidates
                    break
                candidates.pop(0)

        ov_text = _join_blocks(ov_blocks)
        ov_chars = len(ov_text)
        ov_tokens = estimate_tokens(ov_text)

        cur_body: list[SrtBlock] = []
        j = i
        while j < n:
            cand_blocks = cur_body + [safe_blocks[j]]
            cand_body_text = _join_blocks(cand_blocks)
            if cur_body and (
                ov_chars + len(cand_body_text) > max_chars
                or ov_tokens + estimate_tokens(cand_body_text) > max_tokens
            ):
                break
            cur_body.append(safe_blocks[j])
            j += 1

        if j <= i:  # 防御性断言：游标必严格递增
            raise RuntimeError("chunk_transcript 游标未前进")
        raw_chunks.append((tuple(ov_blocks), tuple(cur_body)))
        i = j

    total = len(raw_chunks)
    chunks: list[TranscriptChunk] = []
    for idx, (ov_t, body_t) in enumerate(raw_chunks):
        ov_text = _join_blocks(ov_t)
        body_text = _join_blocks(body_t)
        first_b = body_t[0]
        last_b = body_t[-1]
        start_time = next((b.start_time for b in body_t if b.start_time), "")
        end_time = next((b.end_time for b in reversed(body_t) if b.end_time), "")
        chunks.append(
            TranscriptChunk(
                chunk_index=idx,
                total_chunks=total,
                overlap_blocks=ov_t,
                body_blocks=body_t,
                body_start_index=first_b.source_index,
                body_end_index=last_b.source_index,
                body_start_time=start_time,
                body_end_time=end_time,
                overlap_text=ov_text,
                body_text=body_text,
                char_count=len(body_text),
            )
        )
    return chunks
