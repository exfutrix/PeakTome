"""单视频结构化笔记生成（短视频直通 + 长视频 SRT 分段 Map-Reduce 层级汇总）。"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from peaktome.knowledge.obsidian import sanitize_obsidian_tags
from peaktome.models import VideoRecord
from peaktome.transcription.glossary import SrtGlossary, apply_srt_glossary
from peaktome.providers.base import (
    ProviderAuthError,
    ProviderBadRequestError,
    ProviderRateLimitError,
    ProviderSchemaError,
    ProviderTimeoutError,
    ProviderTransientError,
)
from peaktome.utils import redact_secrets

from .checkpoint import (
    AnalysisCheckpoint,
    CheckpointIOError,
    compute_fingerprint,
    initialize_checkpoint,
    save_checkpoint_atomic,
)
from .chunking import (
    CHUNKING_ALGO_VERSION,
    MIN_VIABLE_PAYLOAD_TOKENS,
    TranscriptChunk,
    chunk_transcript,
    estimate_messages_tokens,
    estimate_tokens,
)
from .prompts import (
    CHUNK_EXTRACT_SYSTEM_PROMPT,
    NOTE_SCHEMA_VERSION,
    PROMPT_VERSION,
    REDUCE_FINAL_SYSTEM_PROMPT,
    REDUCE_INTERMEDIATE_SYSTEM_PROMPT,
    SINGLE_VIDEO_SYSTEM_PROMPT,
    compute_prompt_hash,
)
from .output_validator import (
    validate_final_note_payload,
    validate_intermediate_payload,
)
from .timestamps import (
    build_platform_timestamp_url,
    build_timestamp_source_index,
    linkify_verified_timestamps,
    normalize_timestamps,
)

CATEGORY_DIRS = {
    "AI与大模型": "01-AI与大模型",
    "AI工具与Agent": "02-AI工具与Agent",
    "Python与开发": "03-Python与开发",
    "职业与行业分析": "04-职业与行业分析",
    "其他学习资料": "00-Inbox-待复核",
}

DEFAULT_RESPONSE_FORMAT: dict[str, Any] = {"type": "json_object"}
_TRANSIENT_BACKOFF = (1.0, 3.0, 6.0)
_RATE_LIMIT_BACKOFF = (2.0, 6.0, 12.0)
_MAX_RETRY_AFTER_SECS = 30.0


class EmptyTranscriptError(ValueError):
    """逐字稿为空或仅包含时间轴/格式标记、无有效文本时抛出，阻断无根据的 AI 生成。"""


_VTT_HEADER_LINE_RE = re.compile(r"^\s*WEBVTT(?:\s+.*)?$", re.IGNORECASE)
_VTT_META_LINE_RE = re.compile(r"^\s*(?:Kind|Language|X-TIMESTAMP-MAP)\s*[:=].*$", re.IGNORECASE)
_SUBTITLE_TS_LINE_RE = re.compile(
    r"^\s*(?:\d{1,2}:)?\d{2}:\d{2}[,.]\d{3}\s*-->\s*(?:\d{1,2}:)?\d{2}:\d{2}[,.]\d{3}.*$"
)
_CUE_INDEX_LINE_RE = re.compile(r"^\s*\d+\s*$")
_VTT_BLOCK_START_RE = re.compile(r"^\s*(?:NOTE(?:\s+.*)?|STYLE|REGION)\s*$")
_CUE_HTML_TAG_RE = re.compile(r"</?[A-Za-z][^>]*>")
_VTT_INLINE_TS_RE = re.compile(r"<(?:\d{1,2}:)?\d{2}:\d{2}[,.]\d{3}>")
_MEANINGFUL_TEXT_RE = re.compile(r"[^\W_]")


def extract_plain_transcript_text(transcript_text: str | None) -> str:
    """剥离 SRT/VTT 时间轴、序号、WEBVTT 元数据块与行内标签，返回纯口播正文。"""
    if not transcript_text:
        return ""
    raw = transcript_text.lstrip("\ufeff")
    if not raw.strip():
        return ""

    kept_lines: list[str] = []
    seen_first_non_empty = False
    is_vtt = False
    in_vtt_header_block = False
    in_vtt_meta_block = False
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            in_vtt_header_block = False
            in_vtt_meta_block = False
            continue
        if not seen_first_non_empty:
            seen_first_non_empty = True
            if _VTT_HEADER_LINE_RE.match(stripped):
                is_vtt = True
                in_vtt_header_block = True
                continue
        if in_vtt_header_block or in_vtt_meta_block:
            continue
        if is_vtt:
            if _VTT_META_LINE_RE.match(stripped):
                continue
            if _VTT_BLOCK_START_RE.match(stripped):
                in_vtt_meta_block = True
                continue
        if _SUBTITLE_TS_LINE_RE.match(stripped) or _CUE_INDEX_LINE_RE.match(stripped):
            continue
        kept_lines.append(stripped)

    cleaned = _VTT_INLINE_TS_RE.sub("", " ".join(kept_lines))
    cleaned = _CUE_HTML_TAG_RE.sub("", cleaned)
    return cleaned


def validate_transcript_text(transcript_text: str | None) -> tuple[bool, str]:
    """校验逐字稿文本是否包含可分析的有效正文（确定性、纯内存、fail-closed）。

    拒绝 None、空串、纯空白/BOM、仅包含 SRT/VTT 时间轴与序号/元数据的字幕以及纯标点噪声。
    """
    if transcript_text is None:
        return False, "逐字稿内容为空"
    raw = transcript_text.lstrip("\ufeff")
    if not raw.strip():
        return False, "逐字稿内容为空"

    cleaned = extract_plain_transcript_text(raw)
    if not _MEANINGFUL_TEXT_RE.search(cleaned):
        return False, "逐字稿仅包含时间轴、格式标记或无有效文本内容"
    return True, ""


class LongTranscriptAnalysisError(RuntimeError):
    """长视频分段提取、层级汇总、预算或成本守卫未完成时抛出的结构化异常。"""

    def __init__(
        self,
        message: str,
        *,
        stage: str,
        total_chunks: int = 0,
        completed_chunks: int = 0,
        failed_chunks: list[int] | None = None,
    ):
        super().__init__(message)
        self.stage = stage
        self.total_chunks = total_chunks
        self.completed_chunks = completed_chunks
        self.failed_chunks = list(failed_chunks or [])


class BudgetConfigurationError(LongTranscriptAnalysisError):
    """配置或固定提示词开销导致可用输入预算低于安全下限（禁止强扩预算）。"""


class PromptBudgetExceededError(LongTranscriptAnalysisError):
    """单次请求的完整可见输入估算超出有效输入 Token 上限。"""


class CostLimitExceededError(LongTranscriptAnalysisError):
    """触发分段数、请求尝试次数或累计估算输入 Token 成本硬上限。"""


class SynthesisBudgetError(LongTranscriptAnalysisError):
    """层级汇总无法装入预算、无法缩减条目或超过最大深度。"""


@dataclass(frozen=True)
class LongVideoConfig:
    direct_max_chars: int = 12000
    chunk_max_chars: int = 8000
    reduce_max_chars: int = 12000
    max_input_tokens: int = 12000
    output_reserve_tokens: int = 4096
    model_context_window: int = 0
    overlap_blocks: int = 1
    chunk_retries: int = 2
    rate_limit_retries: int = 2
    max_reduce_fanin: int = 8
    max_reduce_depth: int = 6
    max_chunks: int = 60
    max_llm_calls: int = 120
    max_estimated_total_input_tokens: int = 500000
    response_format: dict[str, Any] | None = field(default_factory=lambda: dict(DEFAULT_RESPONSE_FORMAT))

    def resolve_effective_max_input_tokens(self) -> int:
        if self.model_context_window > 0:
            window_avail = self.model_context_window - self.output_reserve_tokens
            eff = min(self.max_input_tokens, window_avail)
        else:
            eff = self.max_input_tokens
        if eff < MIN_VIABLE_PAYLOAD_TOKENS:
            raise BudgetConfigurationError(
                f"有效输入 Token 上限({eff})低于最小安全下限({MIN_VIABLE_PAYLOAD_TOKENS})，"
                f"请检查 NOTE_MAX_INPUT_TOKENS / NOTE_MODEL_CONTEXT_WINDOW / NOTE_OUTPUT_RESERVE_TOKENS 配置",
                stage="config",
            )
        return eff

    def fingerprint_dict(self) -> dict[str, Any]:
        return {
            "direct_max_chars": self.direct_max_chars,
            "chunk_max_chars": self.chunk_max_chars,
            "reduce_max_chars": self.reduce_max_chars,
            "max_input_tokens": self.max_input_tokens,
            "output_reserve_tokens": self.output_reserve_tokens,
            "model_context_window": self.model_context_window,
            "overlap_blocks": self.overlap_blocks,
            "max_reduce_fanin": self.max_reduce_fanin,
            "response_format": self.response_format,
        }


class _CostTracker:
    """单条视频单次运行的受控请求尝试与累计启发式输入 Token 守卫。"""

    def __init__(self, *, max_llm_calls: int, max_estimated_total_input_tokens: int):
        self.max_llm_calls = max_llm_calls
        self.max_estimated_total_input_tokens = max_estimated_total_input_tokens
        self.attempts_used = 0
        self.estimated_input_tokens_used = 0

    def check_and_record(
        self,
        est_input_tokens: int,
        *,
        stage: str,
        total_chunks: int = 0,
        completed_chunks: int = 0,
    ) -> None:
        if self.max_llm_calls > 0 and self.attempts_used + 1 > self.max_llm_calls:
            raise CostLimitExceededError(
                f"{stage} 触发请求尝试次数上限({self.attempts_used}/{self.max_llm_calls})，已中止并保留缓存",
                stage=stage,
                total_chunks=total_chunks,
                completed_chunks=completed_chunks,
            )
        if (
            self.max_estimated_total_input_tokens > 0
            and self.estimated_input_tokens_used + est_input_tokens > self.max_estimated_total_input_tokens
        ):
            raise CostLimitExceededError(
                f"{stage} 触发累计估算输入 Token 上限("
                f"{self.estimated_input_tokens_used + est_input_tokens}/{self.max_estimated_total_input_tokens}"
                f")，已中止并保留缓存",
                stage=stage,
                total_chunks=total_chunks,
                completed_chunks=completed_chunks,
            )
        self.attempts_used += 1
        self.estimated_input_tokens_used += est_input_tokens


def _norm_meta(val: str) -> str:
    return (val or "").replace("\r\n", "\n").replace("\r", "\n").strip()


_MAX_PROMPT_DESCRIPTION_CHARS = 500


def build_prompt_metadata_header(item: VideoRecord) -> str:
    """构造唯一真相来源的规范 Prompt 元数据头（含可选截断简介用于辅助专有名词纠偏）。"""
    header = (
        f"视频标题：{_norm_meta(item.title)}\n"
        f"作者：{_norm_meta(item.author)}\n"
        f"来源平台：{_norm_meta(item.platform.value)}\n"
        f"来源类型：{_norm_meta(item.source_type.value)}（收藏夹：{_norm_meta(item.collection_name)}）\n"
        f"原链接：{_norm_meta(item.url)}"
    )
    desc = _norm_meta(item.description)
    if desc:
        if len(desc) > _MAX_PROMPT_DESCRIPTION_CHARS:
            desc = desc[:_MAX_PROMPT_DESCRIPTION_CHARS].rstrip() + "…"
        header += f"\n视频简介（仅供辅助纠偏专有名词与语境）：{desc}"
    return header


def compute_metadata_hash(item: VideoRecord) -> str:
    """对实际进入 Prompt 的规范元数据头计算 SHA-256（不含本地路径等无关字段）。"""
    return hashlib.sha256(build_prompt_metadata_header(item).encode("utf-8")).hexdigest()


def build_user_prompt(item: VideoRecord, transcript_text: str) -> str:
    return f"{build_prompt_metadata_header(item)}\n\n带时间戳逐字稿：\n{transcript_text}"


def _build_map_user_prompt(item: VideoRecord, chunk: TranscriptChunk) -> str:
    parts = [build_prompt_metadata_header(item), ""]
    if chunk.overlap_text:
        parts.append("=== 前文衔接上下文（仅供理解指代与语境，禁止作为本段知识重复提取）===")
        parts.append(chunk.overlap_text)
        parts.append("=== 前文衔接结束 ===")
        parts.append("")
    time_span = (
        f"{chunk.body_start_time} - {chunk.body_end_time}"
        if chunk.body_start_time or chunk.body_end_time
        else "无时间戳"
    )
    idx_span = (
        f"#{chunk.body_start_index}-#{chunk.body_end_index}"
        if chunk.body_start_index or chunk.body_end_index
        else "无序号"
    )
    parts.append(
        f"=== 本段主体字幕（唯一允许提取知识与归属证据的范围；第 {chunk.chunk_index + 1}/{chunk.total_chunks} 段；"
        f"时间 {time_span}；序号 {idx_span}）==="
    )
    parts.append(chunk.body_text)
    parts.append("=== 本段主体字幕结束 ===")
    return "\n".join(parts)


def _compact_intermediate(data: dict[str, Any]) -> dict[str, Any]:
    """裁剪空列表与空字符串，减少 Reduce 阶段输入膨胀。"""
    out: dict[str, Any] = {}
    for k, v in data.items():
        if v is None:
            continue
        if isinstance(v, str):
            s = v.strip()
            if s:
                out[k] = s
        elif isinstance(v, list):
            cleaned = [x for x in v if x is not None and str(x).strip()]
            if cleaned:
                out[k] = cleaned
        else:
            out[k] = v
    return out


def _normalize_intermediate_result(data: dict[str, Any], *, fallback_time_range: str = "", fallback_blocks: str = "") -> dict[str, Any]:
    return validate_intermediate_payload(
        data,
        fallback_time_range=fallback_time_range,
        fallback_blocks=fallback_blocks,
    )


def _serialize_reduce_items(items: list[dict[str, Any]]) -> str:
    compact = [_compact_intermediate(x) for x in items]
    return json.dumps(compact, ensure_ascii=False, separators=(",", ":"))


def _build_reduce_user_prompt(item: VideoRecord, items: list[dict[str, Any]], *, stage_label: str) -> str:
    payload = _serialize_reduce_items(items)
    return (
        f"{build_prompt_metadata_header(item)}\n\n"
        f"以下为 {len(items)} 个连续分段的结构化提取结果（{stage_label}），请完整保留核心细节与时间戳并去重整合：\n"
        f"{payload}"
    )


def _compute_payload_budget(
    *,
    effective_max_input_tokens: int,
    system_prompt: str,
    wrapper_user_prompt: str,
    response_format: Any,
    stage: str,
) -> int:
    """计算扣除固定可见开销后的有效载荷预算；低于安全下限时立即显式失败，绝不强扩。"""
    fixed_msgs = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": wrapper_user_prompt},
    ]
    fixed_tokens = estimate_messages_tokens(fixed_msgs, response_format=response_format)
    avail = effective_max_input_tokens - fixed_tokens
    if avail < MIN_VIABLE_PAYLOAD_TOKENS:
        raise BudgetConfigurationError(
            f"{stage} 固定提示词可见开销({fixed_tokens} tokens)导致剩余输入预算({avail} tokens)"
            f"低于最小安全下限({MIN_VIABLE_PAYLOAD_TOKENS} tokens)",
            stage=stage,
        )
    return avail


def _assert_request_budget(
    messages: list[dict[str, Any]],
    *,
    effective_max_input_tokens: int,
    response_format: Any,
    stage: str,
    cost_tracker: _CostTracker,
    total_chunks: int = 0,
    completed_chunks: int = 0,
) -> int:
    """每次 LLM 请求尝试（含重试）发起前的统一预算与成本硬守卫。"""
    est_tokens = estimate_messages_tokens(messages, response_format=response_format)
    if est_tokens > effective_max_input_tokens:
        raise PromptBudgetExceededError(
            f"{stage} 完整可见输入估算({est_tokens} tokens)超出有效上限({effective_max_input_tokens} tokens)",
            stage=stage,
            total_chunks=total_chunks,
            completed_chunks=completed_chunks,
        )
    cost_tracker.check_and_record(
        est_tokens,
        stage=stage,
        total_chunks=total_chunks,
        completed_chunks=completed_chunks,
    )
    return est_tokens


def _call_structured_json_with_retry(
    provider,
    messages: list[dict[str, Any]],
    *,
    effective_max_input_tokens: int,
    cfg: LongVideoConfig,
    stage: str,
    cost_tracker: _CostTracker,
    sleep_fn: Callable[[float], None],
    total_chunks: int = 0,
    completed_chunks: int = 0,
    temperature: float = 0.2,
    validator: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], int]:
    """应用层统一精确重试控制器：永久错误 0 重试，暂时错误与限流按分类有限退避重试。"""
    transient_retries_used = 0
    rate_limit_retries_used = 0
    attempts = 0

    while True:
        _assert_request_budget(
            messages,
            effective_max_input_tokens=effective_max_input_tokens,
            response_format=cfg.response_format,
            stage=stage,
            cost_tracker=cost_tracker,
            total_chunks=total_chunks,
            completed_chunks=completed_chunks,
        )
        attempts += 1
        try:
            data = provider.structured_json(messages, temperature=temperature)
            if not isinstance(data, dict):
                raise ProviderSchemaError(f"结构化输出期望 dict，实际为 {type(data).__name__}")
            if validator is not None:
                data = validator(data)
            return data, attempts
        except (
            ProviderAuthError,
            ProviderBadRequestError,
            LongTranscriptAnalysisError,
            CheckpointIOError,
        ):
            # 认证、余额、参数/4xx、预算/成本、缓存 IO 均为永久错误：严格 0 次重试
            raise
        except ProviderRateLimitError as e:
            if rate_limit_retries_used >= cfg.rate_limit_retries:
                raise
            delay = (
                min(e.retry_after, _MAX_RETRY_AFTER_SECS)
                if e.retry_after is not None
                else _RATE_LIMIT_BACKOFF[min(rate_limit_retries_used, len(_RATE_LIMIT_BACKOFF) - 1)]
            )
            rate_limit_retries_used += 1
            if delay > 0:
                sleep_fn(delay)
        except (ProviderTimeoutError, ProviderTransientError, ProviderSchemaError, json.JSONDecodeError):
            if transient_retries_used >= cfg.chunk_retries:
                raise
            delay = _TRANSIENT_BACKOFF[min(transient_retries_used, len(_TRANSIENT_BACKOFF) - 1)]
            transient_retries_used += 1
            if delay > 0:
                sleep_fn(delay)
        # 其他未分类异常（含兜底 ProviderRequestError / 未知 Exception）：保守 0 次重试，直接向上抛出


def _pack_reduce_batches(
    items: list[dict[str, Any]],
    *,
    max_chars: int,
    max_tokens: int,
    max_fanin: int,
    stage: str,
    total_chunks: int,
) -> list[list[dict[str, Any]]]:
    """顺序贪心装箱：单元素超限直接失败，尾单直通不浪费调用。"""
    batches: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []

    for idx, entry in enumerate(items):
        single_str = _serialize_reduce_items([entry])
        if len(single_str) > max_chars or estimate_tokens(single_str) > max_tokens:
            raise SynthesisBudgetError(
                f"{stage} 第 {idx + 1} 项中间摘要本身({len(single_str)} chars / {estimate_tokens(single_str)} tokens)"
                f"已超出单批汇总预算({max_chars} chars / {max_tokens} tokens)",
                stage=stage,
                total_chunks=total_chunks,
                completed_chunks=total_chunks,
            )

        if not current:
            current = [entry]
            continue

        cand = current + [entry]
        cand_str = _serialize_reduce_items(cand)
        if len(cand) > max_fanin or len(cand_str) > max_chars or estimate_tokens(cand_str) > max_tokens:
            batches.append(current)
            current = [entry]
        else:
            current = cand

    if current:
        batches.append(current)
    return batches


def _format_callout(header: str, body_lines: list[str]) -> str:
    """构造 Obsidian Callout 区块，保证所有内容行均带有 '> ' 前缀。"""
    quoted: list[str] = [header]
    for raw_line in body_lines:
        for sub in str(raw_line).splitlines():
            stripped = sub.rstrip()
            quoted.append(f"> {stripped}" if stripped else ">")
    return "\n".join(quoted)


def build_ai_block(
    data: dict,
    *,
    needs_visual: bool = False,
    analysis_meta: dict[str, Any] | None = None,
    item: VideoRecord | None = None,
    transcript_text: str | None = None,
) -> str:
    sections: list[str] = []

    if needs_visual:
        sections.append(
            "> [!warning] 低口播密度提示：本视频口播文字较少，可能包含代码/PPT 画面，建议补充关键帧截图。"
        )

    conclusion = str(data.get("core_conclusion") or data.get("one_line_takeaway") or "").strip()
    if conclusion:
        sections.append(_format_callout("> [!abstract] 核心结论", [conclusion]))

    structured_notes = str(data.get("structured_notes") or "").strip()
    if structured_notes:
        sections.append(structured_notes)

    further_study = [str(q).strip() for q in (data.get("further_study") or []) if str(q).strip()]
    if further_study:
        further_md = "\n".join(f"- [ ] {q}" for q in further_study)
        sections.append(f"## 延伸思考\n\n{further_md}")

    # Obsidian 默认折叠块：收纳时间线、长视频分段元信息与确有必要的待核实项
    evidence_lines: list[str] = []
    if analysis_meta and analysis_meta.get("mode") == "chunked":
        chunk_count = analysis_meta.get("chunk_count", 0)
        reduce_levels = analysis_meta.get("reduce_levels", 1)
        total_chars = analysis_meta.get("total_chars", 0)
        evidence_lines.append(
            f"长视频分段分析：本笔记基于完整逐字稿（{total_chars} 字符）拆分为 {chunk_count} 个字幕段提取"
            f"并经 {reduce_levels} 层汇总生成，原始字幕完整保留未截断。"
        )

    timeline = [str(t).strip() for t in (data.get("timeline") or []) if str(t).strip()]
    if timeline:
        if evidence_lines:
            evidence_lines.append("")
        evidence_lines.append("**简明时间线**")
        for entry in timeline:
            cleaned_entry = entry[2:].strip() if entry.startswith("- ") else entry
            evidence_lines.append(f"- {cleaned_entry}")

    uncertainties = [str(u).strip() for u in (data.get("uncertainties") or []) if str(u).strip()]
    if uncertainties:
        if evidence_lines:
            evidence_lines.append("")
        evidence_lines.append("**待核实与画面依赖**")
        for entry in uncertainties:
            cleaned_entry = entry[2:].strip() if entry.startswith("- ") else entry
            evidence_lines.append(f"- {cleaned_entry}")

    if evidence_lines:
        sections.append(_format_callout("> [!info]- 展开时间线与证据溯源", evidence_lines))

    rendered = "\n\n".join(sections) + ("\n" if sections else "")
    if item is not None and transcript_text:
        if build_platform_timestamp_url(item.platform, item.platform_id, 0, source_url=item.url) is not None:
            src_idx = build_timestamp_source_index(transcript_text)
            if src_idx.has_verified_cues:
                return linkify_verified_timestamps(
                    rendered,
                    platform=item.platform,
                    platform_id=item.platform_id,
                    source_index=src_idx,
                    source_url=item.url,
                    video_duration=item.duration,
                )
    return normalize_timestamps(rendered)


def _format_note_result(
    item: VideoRecord,
    data: dict[str, Any],
    category_dirs: dict[str, str] | None,
    *,
    analysis_meta: dict[str, Any],
    transcript_text: str | None = None,
) -> dict[str, Any]:
    dirs = category_dirs or CATEGORY_DIRS
    category = data.get("category", "其他学习资料")
    raw_tags = data.get("tags", [])
    if not isinstance(raw_tags, list):
        raw_tags = []
    tags = sanitize_obsidian_tags(
        ["视频知识库", item.platform.value, category] + list(raw_tags)
    ) or ["视频知识库"]
    return {
        "category": category,
        "folder": dirs.get(category, "00-Inbox-待复核"),
        "tags": tags,
        "ai_block": build_ai_block(
            data,
            needs_visual=item.needs_visual,
            analysis_meta=analysis_meta,
            item=item,
            transcript_text=transcript_text,
        ),
        "analysis_meta": analysis_meta,
    }


def _compute_analysis_fingerprint(
    item: VideoRecord,
    transcript_text: str,
    provider,
    cfg: LongVideoConfig,
    *,
    glossary_fingerprint: str | None = None,
    original_transcript_text: str | None = None,
) -> str:
    payload: dict[str, Any] = {
        "transcript_sha256": hashlib.sha256(transcript_text.encode("utf-8")).hexdigest(),
        "metadata_hash": compute_metadata_hash(item),
        "provider_name": str(getattr(provider, "name", type(provider).__name__)),
        "model_name": str(getattr(provider, "model", "")),
        "prompt_version": PROMPT_VERSION,
        "prompt_hash": compute_prompt_hash(),
        "schema_version": NOTE_SCHEMA_VERSION,
        "chunking_algo_version": CHUNKING_ALGO_VERSION,
        "chunk_config": cfg.fingerprint_dict(),
    }
    if glossary_fingerprint is not None:
        payload["glossary_fingerprint"] = glossary_fingerprint
    if original_transcript_text is not None:
        payload["original_transcript_sha256"] = hashlib.sha256(
            original_transcript_text.encode("utf-8")
        ).hexdigest()
    return compute_fingerprint(payload)


def _persist_if_needed(checkpoint_file: Path | None, cp: AnalysisCheckpoint) -> None:
    if checkpoint_file is not None:
        save_checkpoint_atomic(checkpoint_file, cp)


def generate_note(
    item: VideoRecord,
    transcript_text: str,
    provider,
    category_dirs: dict[str, str] | None = None,
    *,
    long_video_cfg: LongVideoConfig | None = None,
    checkpoint_file: Path | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    glossary: SrtGlossary | None = None,
) -> dict:
    """调用 LLM 生成结构化笔记（短视频直通；长视频 SRT 分段提取 + 层级汇总）。

    若提供内存 SrtGlossary，仅在内存中生成独立纠错文本供 AI 消费，绝不覆盖原始字幕，
    并将 Glossary 指纹纳入长视频 Checkpoint 指纹；C.2 时间戳验证继续基于原始字幕时间轴。
    返回 {category, folder, tags, ai_block, analysis_meta}。
    绝不静默截断，绝不把部分成功伪装为完整成功。
    """
    # -1) 逐字稿 fail-closed 校验：缺失/空白/仅含时间轴或无效文本时绝不产生付费 LLM 调用
    transcript_ok, transcript_reason = validate_transcript_text(transcript_text)
    if not transcript_ok:
        raise EmptyTranscriptError(f"{transcript_reason}，已拒绝调用 LLM 生成笔记")

    cfg = long_video_cfg or LongVideoConfig()
    eff_max_tokens = cfg.resolve_effective_max_input_tokens()
    cost_tracker = _CostTracker(
        max_llm_calls=cfg.max_llm_calls,
        max_estimated_total_input_tokens=cfg.max_estimated_total_input_tokens,
    )

    # 0) 原始字幕永久保留；仅在内存生成独立纠错产物供 AI 消费
    original_transcript = transcript_text
    effective_transcript = original_transcript
    glossary_fp: str | None = None
    glossary_meta: dict[str, Any] = {}
    if glossary is not None:
        gl = glossary if isinstance(glossary, SrtGlossary) else SrtGlossary(glossary)
        if gl.has_enabled_rules:
            correction = apply_srt_glossary(original_transcript, gl)
            effective_transcript = correction.corrected_text
            glossary_fp = correction.glossary_fingerprint
            glossary_meta = {
                "glossary_applied": correction.is_corrected,
                "glossary_replacement_count": correction.replacement_count,
                "glossary_fingerprint": glossary_fp,
            }

    dirs = category_dirs or CATEGORY_DIRS
    allowed_categories = tuple(dirs.keys())
    category_fallback_meta: dict[str, Any] = {}

    def _validate_final(raw_data: Any) -> dict[str, Any]:
        raw_cat = raw_data.get("category") if isinstance(raw_data, dict) else None
        validated = validate_final_note_payload(raw_data, allowed_categories=allowed_categories)
        category_fallback_meta.clear()
        if isinstance(raw_cat, str) and raw_cat.strip() and raw_cat.strip() not in dirs:
            category_fallback_meta["category_fallback"] = True
            category_fallback_meta["original_category"] = raw_cat.strip()
        return validated

    # 1) 短视频直通判断：字符数与完整可见 Prompt 估算 Token 双重满足
    direct_user = build_user_prompt(item, effective_transcript)
    direct_messages = [
        {"role": "system", "content": SINGLE_VIDEO_SYSTEM_PROMPT},
        {"role": "user", "content": direct_user},
    ]
    direct_est_tokens = estimate_messages_tokens(direct_messages, response_format=cfg.response_format)
    if len(effective_transcript) <= cfg.direct_max_chars and direct_est_tokens <= eff_max_tokens:
        data, _ = _call_structured_json_with_retry(
            provider,
            direct_messages,
            effective_max_input_tokens=eff_max_tokens,
            cfg=cfg,
            stage="direct",
            cost_tracker=cost_tracker,
            sleep_fn=sleep_fn,
            temperature=0.2,
            validator=_validate_final,
        )
        meta: dict[str, Any] = {
            "mode": "direct",
            "chunk_count": 1,
            "reduce_levels": 0,
            "total_chars": len(effective_transcript),
            "llm_attempts": cost_tracker.attempts_used,
            "estimated_input_tokens": cost_tracker.estimated_input_tokens_used,
            **glossary_meta,
            **category_fallback_meta,
        }
        return _format_note_result(
            item, data, category_dirs, analysis_meta=meta, transcript_text=original_transcript
        )

    # 2) 长视频：先按真实模板计算 Map 有效载荷预算（禁止强扩预算）
    sample_wrapper_chunk = TranscriptChunk(
        chunk_index=999,
        total_chunks=999,
        overlap_blocks=(),
        body_blocks=(),
        body_start_index="9999",
        body_end_index="9999",
        body_start_time="00:00:00,000",
        body_end_time="99:59:59,999",
        overlap_text=" ",
        body_text="",
        char_count=0,
    )
    map_wrapper_prompt = _build_map_user_prompt(item, sample_wrapper_chunk)
    eff_map_tokens = _compute_payload_budget(
        effective_max_input_tokens=eff_max_tokens,
        system_prompt=CHUNK_EXTRACT_SYSTEM_PROMPT,
        wrapper_user_prompt=map_wrapper_prompt,
        response_format=cfg.response_format,
        stage="map",
    )

    chunks = chunk_transcript(
        effective_transcript,
        max_chars=cfg.chunk_max_chars,
        max_tokens=eff_map_tokens,
        overlap_blocks=cfg.overlap_blocks,
    )
    if not chunks:
        # 极端仅空白长串兜底（不截断）
        raise BudgetConfigurationError("长视频逐字稿解析后无有效字幕内容", stage="map")

    if cfg.max_chunks > 0 and len(chunks) > cfg.max_chunks:
        raise CostLimitExceededError(
            f"长视频分段数({len(chunks)})超过上限({cfg.max_chunks})，已于 0 次调用前中止；可调大 NOTE_MAX_CHUNKS",
            stage="map",
            total_chunks=len(chunks),
            completed_chunks=0,
        )

    # 3) 计算全量强指纹并执行 Checkpoint 前置初始化（磁盘/权限异常在 0 次付费请求前终止）
    fp = _compute_analysis_fingerprint(
        item,
        effective_transcript,
        provider,
        cfg,
        glossary_fingerprint=glossary_fp,
        original_transcript_text=original_transcript if glossary_fp is not None else None,
    )
    if checkpoint_file is not None:
        cp = initialize_checkpoint(
            checkpoint_file,
            platform=item.platform.value,
            platform_id=item.platform_id,
            fingerprint=fp,
            total_chunks=len(chunks),
        )
    else:
        cp = AnalysisCheckpoint(
            platform=item.platform.value,
            platform_id=item.platform_id,
            fingerprint=fp,
            total_chunks=len(chunks),
        )

    # 恢复优化：若上次在 Markdown 写入或 SQLite commit 阶段中断，直接复用已缓存的 final_result（0 LLM 调用）
    if cp.final_result is not None:
        validated_cached_final = _validate_final(cp.final_result)
        meta = dict(
            cp.final_meta
            or {
                "mode": "chunked",
                "chunk_count": len(chunks),
                "reduce_levels": 1,
                "total_chars": len(effective_transcript),
            }
        )
        if glossary_meta:
            meta.update(glossary_meta)
        if category_fallback_meta:
            meta.update(category_fallback_meta)
        meta["resumed_from_final_cache"] = True
        meta["llm_attempts"] = 0
        return _format_note_result(
            item, validated_cached_final, category_dirs, analysis_meta=meta, transcript_text=original_transcript
        )

    # 4) Map 阶段：顺序执行 + 统一 Fail-fast + 每段原子落盘
    for ch in chunks:
        key = str(ch.chunk_index)
        time_span = f"{ch.body_start_time} - {ch.body_end_time}".strip(" -")
        idx_span = f"#{ch.body_start_index}-#{ch.body_end_index}" if ch.body_start_index else ""
        if cp.chunks.get(key, {}).get("status") == "done":
            cached_res = cp.chunks[key].get("result")
            cp.chunks[key]["result"] = validate_intermediate_payload(
                cached_res,
                fallback_time_range=time_span,
                fallback_blocks=idx_span,
            )
            continue

        map_messages = [
            {"role": "system", "content": CHUNK_EXTRACT_SYSTEM_PROMPT},
            {"role": "user", "content": _build_map_user_prompt(item, ch)},
        ]
        done_so_far = sum(1 for k in range(len(chunks)) if cp.chunks.get(str(k), {}).get("status") == "done")
        try:
            norm_res, attempts = _call_structured_json_with_retry(
                provider,
                map_messages,
                effective_max_input_tokens=eff_max_tokens,
                cfg=cfg,
                stage=f"map#{ch.chunk_index + 1}",
                cost_tracker=cost_tracker,
                sleep_fn=sleep_fn,
                total_chunks=len(chunks),
                completed_chunks=done_so_far,
                temperature=0.2,
                validator=lambda d, ts=time_span, ix=idx_span: validate_intermediate_payload(
                    d, fallback_time_range=ts, fallback_blocks=ix
                ),
            )
        except Exception as e:
            cp.chunks[key] = {
                "status": "failed",
                "attempts": int(cp.chunks.get(key, {}).get("attempts", 0)) + 1,
                "last_error": redact_secrets(str(e))[:200],
            }
            _persist_if_needed(checkpoint_file, cp)
            if isinstance(
                e,
                (
                    ProviderAuthError,
                    ProviderRateLimitError,
                    LongTranscriptAnalysisError,
                    CheckpointIOError,
                ),
            ):
                raise
            raise LongTranscriptAnalysisError(
                f"分段提取失败({done_so_far}/{len(chunks)}, 失败分段:#{ch.chunk_index + 1}): {redact_secrets(str(e))[:160]}",
                stage="map",
                total_chunks=len(chunks),
                completed_chunks=done_so_far,
                failed_chunks=[ch.chunk_index],
            ) from e

        cp.chunks[key] = {"status": "done", "result": norm_res, "attempts": attempts}
        _persist_if_needed(checkpoint_file, cp)

    # 防御性硬不变量：必须 100% 分段成功才允许进入 Reduce
    missing_chunks = [i for i in range(len(chunks)) if cp.chunks.get(str(i), {}).get("status") != "done"]
    if missing_chunks:
        completed = len(chunks) - len(missing_chunks)
        raise LongTranscriptAnalysisError(
            f"分段提取未全部完成({completed}/{len(chunks)}, 缺失分段:{[i + 1 for i in missing_chunks]})",
            stage="map",
            total_chunks=len(chunks),
            completed_chunks=completed,
            failed_chunks=missing_chunks,
        )

    # 5) Reduce 阶段：多级树状汇总（尾单直通 + 发前预算守卫 + 每批原子落盘）
    items_cur: list[dict[str, Any]] = [cp.chunks[str(i)]["result"] for i in range(len(chunks))]
    final_wrapper = _build_reduce_user_prompt(item, [], stage_label="最终汇总")
    inter_wrapper = _build_reduce_user_prompt(item, [], stage_label="中间汇总 L99")
    eff_final_tokens = _compute_payload_budget(
        effective_max_input_tokens=eff_max_tokens,
        system_prompt=REDUCE_FINAL_SYSTEM_PROMPT,
        wrapper_user_prompt=final_wrapper,
        response_format=cfg.response_format,
        stage="reduce_final",
    )
    eff_inter_tokens = _compute_payload_budget(
        effective_max_input_tokens=eff_max_tokens,
        system_prompt=REDUCE_INTERMEDIATE_SYSTEM_PROMPT,
        wrapper_user_prompt=inter_wrapper,
        response_format=cfg.response_format,
        stage="reduce_inter",
    )

    def _fits_final(cur_items: list[dict[str, Any]]) -> bool:
        ser = _serialize_reduce_items(cur_items)
        if len(ser) > cfg.reduce_max_chars:
            return False
        msgs = [
            {"role": "system", "content": REDUCE_FINAL_SYSTEM_PROMPT},
            {"role": "user", "content": _build_reduce_user_prompt(item, cur_items, stage_label="最终汇总")},
        ]
        return estimate_messages_tokens(msgs, response_format=cfg.response_format) <= eff_max_tokens

    level = 0
    while not _fits_final(items_cur):
        level += 1
        if level > cfg.max_reduce_depth:
            raise SynthesisBudgetError(
                f"中间层级汇总超过最大深度({cfg.max_reduce_depth})仍超出上下文预算",
                stage="reduce",
                total_chunks=len(chunks),
                completed_chunks=len(chunks),
            )

        batches = _pack_reduce_batches(
            items_cur,
            max_chars=cfg.reduce_max_chars,
            max_tokens=eff_inter_tokens,
            max_fanin=cfg.max_reduce_fanin,
            stage=f"reduce_L{level}",
            total_chunks=len(chunks),
        )
        if all(len(b) == 1 for b in batches):
            raise SynthesisBudgetError(
                f"reduce_L{level} 无法合并任何两项中间结果，已中止以避免死循环",
                stage=f"reduce_L{level}",
                total_chunks=len(chunks),
                completed_chunks=len(chunks),
            )

        next_items: list[dict[str, Any]] = []
        level_key = f"L{level}"
        for b_idx, batch in enumerate(batches):
            if len(batch) == 1:
                # 尾单直通，不浪费 LLM 调用
                next_items.append(batch[0])
                continue

            cached = cp.reduce_levels.get(level_key, {}).get(str(b_idx))
            if cached and cached.get("status") == "done":
                validated_cached_inter = validate_intermediate_payload(cached.get("result"))
                cached["result"] = validated_cached_inter
                next_items.append(validated_cached_inter)
                continue

            inter_messages = [
                {"role": "system", "content": REDUCE_INTERMEDIATE_SYSTEM_PROMPT},
                {"role": "user", "content": _build_reduce_user_prompt(item, batch, stage_label=f"中间汇总 {level_key} 批 {b_idx + 1}/{len(batches)}")},
            ]
            try:
                merged, attempts = _call_structured_json_with_retry(
                    provider,
                    inter_messages,
                    effective_max_input_tokens=eff_max_tokens,
                    cfg=cfg,
                    stage=f"reduce_{level_key}#{b_idx + 1}",
                    cost_tracker=cost_tracker,
                    sleep_fn=sleep_fn,
                    total_chunks=len(chunks),
                    completed_chunks=len(chunks),
                    temperature=0.2,
                    validator=validate_intermediate_payload,
                )
            except Exception as e:
                if isinstance(
                    e,
                    (
                        ProviderAuthError,
                        ProviderRateLimitError,
                        LongTranscriptAnalysisError,
                        CheckpointIOError,
                    ),
                ):
                    raise
                raise LongTranscriptAnalysisError(
                    f"分段汇总失败({level_key} 批{b_idx + 1}/{len(batches)}, 全部{len(chunks)}段已缓存): "
                    f"{redact_secrets(str(e))[:150]}",
                    stage="reduce",
                    total_chunks=len(chunks),
                    completed_chunks=len(chunks),
                ) from e

            cp.reduce_levels.setdefault(level_key, {})[str(b_idx)] = {
                "status": "done",
                "result": merged,
                "attempts": attempts,
            }
            _persist_if_needed(checkpoint_file, cp)
            next_items.append(merged)

        if len(next_items) >= len(items_cur):
            raise SynthesisBudgetError(
                f"reduce_{level_key} 未能缩减中间条目数量({len(items_cur)} -> {len(next_items)})",
                stage="reduce",
                total_chunks=len(chunks),
                completed_chunks=len(chunks),
            )
        items_cur = next_items

    # 6) 最终汇总 -> 原子落盘 final_result（支撑 Markdown 写入 / SQLite commit 异常后的 0 调用恢复）
    final_messages = [
        {"role": "system", "content": REDUCE_FINAL_SYSTEM_PROMPT},
        {"role": "user", "content": _build_reduce_user_prompt(item, items_cur, stage_label="最终汇总")},
    ]
    try:
        final_data, _ = _call_structured_json_with_retry(
            provider,
            final_messages,
            effective_max_input_tokens=eff_max_tokens,
            cfg=cfg,
            stage="reduce_final",
            cost_tracker=cost_tracker,
            sleep_fn=sleep_fn,
            total_chunks=len(chunks),
            completed_chunks=len(chunks),
            temperature=0.2,
            validator=_validate_final,
        )
    except Exception as e:
        if isinstance(
            e,
            (
                ProviderAuthError,
                ProviderRateLimitError,
                LongTranscriptAnalysisError,
                CheckpointIOError,
            ),
        ):
            raise
        raise LongTranscriptAnalysisError(
            f"分段最终汇总失败(全部{len(chunks)}段已缓存): {redact_secrets(str(e))[:150]}",
            stage="reduce",
            total_chunks=len(chunks),
            completed_chunks=len(chunks),
        ) from e

    meta = {
        "mode": "chunked",
        "chunk_count": len(chunks),
        "reduce_levels": level + 1,
        "total_chars": len(effective_transcript),
        "llm_attempts": cost_tracker.attempts_used,
        "estimated_input_tokens": cost_tracker.estimated_input_tokens_used,
        **glossary_meta,
        **category_fallback_meta,
    }
    cp.final_result = final_data
    cp.final_meta = meta
    _persist_if_needed(checkpoint_file, cp)
    return _format_note_result(
        item, final_data, category_dirs, analysis_meta=meta, transcript_text=original_transcript
    )
