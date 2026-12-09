"""转写策略：官方字幕优先 → 已有有效 .srt/.vtt（隔离目录与历史平铺兼容） → 按需下载音频并执行 ASR。"""
from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path
from typing import Callable

from peaktome.media.ytdlp import DEFAULT_SUBTITLE_LANGS, select_best_subtitle
from peaktome.models import VideoRecord
from peaktome.utils.log import redact_secrets
from peaktome.utils.paths import (
    ensure_within_dir,
    platform_scoped_dir,
    safe_identity_stem,
    safe_legacy_flat_path,
)

log = logging.getLogger(__name__)


def is_valid_transcript_file(path: Path) -> bool:
    """校验磁盘字幕/逐字稿文件非空且包含可分析的有效正文（只读、fail-closed）。"""
    from peaktome.ai.notes import validate_transcript_text

    try:
        if not path.is_file() or path.stat().st_size <= 0:
            return False
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    ok, _ = validate_transcript_text(text)
    return ok


def obtain_transcript(
    item: VideoRecord,
    *,
    adapter,
    transcriber,
    out_dir: Path,
    media_fetcher: Callable[[], VideoRecord] | None = None,
) -> Path:
    """返回逐字稿路径，优先级：官方字幕 → 已有有效 .srt/.vtt → 按需下载音频 + ASR。

    新生成的 ASR 逐字稿统一写入 `out_dir/<platform>/<safe_id>.srt` 实现跨平台隔离；
    同时只读兼容平台隔离字幕（`.srt`/`.vtt` 及带语言后缀）与历史平铺文件 `out_dir/<platform_id>.{srt,vtt}`。
    无效或 0 字节的既有文件绝不被复用，也不阻止后续按需下载与 ASR 重试原子替换。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    scoped_dir = platform_scoped_dir(out_dir, item.platform.value)
    scoped_dir.mkdir(parents=True, exist_ok=True)
    stem = safe_identity_stem(item.platform.value, item.platform_id)
    target = ensure_within_dir(scoped_dir, scoped_dir / f"{stem}.srt")

    # 0. 先校验已记录的 item.subtitle_path；若失效则清空，确保 Step 1 可重新尝试拉取官方字幕
    if item.subtitle_path:
        existing_sub = Path(item.subtitle_path)
        if is_valid_transcript_file(existing_sub):
            return existing_sub
        log.warning("已有官方字幕无效或为空，将清空并重新尝试获取官方字幕/转写: %s", existing_sub)
        item.subtitle_path = ""

    # 1. 官方字幕（最高优先级；命中即返回，0 音频下载、0 ASR）
    try:
        p = adapter.fetch_subtitles(item, out_dir)
        if p:
            sub_path = Path(p)
            if is_valid_transcript_file(sub_path):
                item.subtitle_path = str(sub_path)
                return sub_path
            log.warning("忽略无效官方字幕文件 %s（将回退后续策略）", sub_path)
            item.subtitle_path = ""
    except Exception as e:
        log.warning("获取官方字幕失败 %s/%s: %s", item.platform.value, item.platform_id, redact_secrets(str(e)))

    # 2. 已有有效逐字稿（显式路径 -> 平台隔离 .srt/.vtt 择优 -> 安全历史平铺 .srt/.vtt）
    if item.transcript_path:
        tr_cand = Path(item.transcript_path)
        if is_valid_transcript_file(tr_cand):
            return tr_cand
        log.warning("已有逐字稿路径无效或为空，将忽略并尝试重跑转写: %s", tr_cand)

    best_scoped = select_best_subtitle(scoped_dir, stem, DEFAULT_SUBTITLE_LANGS)
    if best_scoped is not None:
        return best_scoped
    if target.exists():
        log.warning("已有隔离逐字稿无效或为空，将跳过复用并尝试 ASR 原子修复: %s", target)

    for ext in (".srt", ".vtt"):
        legacy_flat = safe_legacy_flat_path(out_dir, f"{item.platform_id}{ext}")
        if legacy_flat is not None and legacy_flat.exists():
            if is_valid_transcript_file(legacy_flat):
                return legacy_flat
            log.warning("已有历史平铺逐字稿无效或为空，将跳过复用并尝试 ASR: %s", legacy_flat)

    # 3. 仅在确认无可用官方字幕与已有有效逐字稿时，按需下载音频并执行 ASR
    def _find_local_media(rec: VideoRecord) -> Path | None:
        if rec.audio_path and Path(rec.audio_path).exists():
            return Path(rec.audio_path)
        if rec.video_path and Path(rec.video_path).exists():
            return Path(rec.video_path)
        return None

    media_source = _find_local_media(item)
    if media_source is None and media_fetcher is not None:
        fetched = media_fetcher()
        if fetched is not None:
            item = fetched
        media_source = _find_local_media(item)

    if media_source is not None:
        with tempfile.TemporaryDirectory(dir=str(scoped_dir), prefix=".asr_") as asr_tmp:
            result = Path(transcriber.transcribe(media_source, language=item.language, out_dir=Path(asr_tmp)))
            if not is_valid_transcript_file(result):
                from peaktome.ai.notes import EmptyTranscriptError

                raise EmptyTranscriptError(
                    f"ASR 转写产物为空或无有效正文，已拒绝落盘: {item.platform.value}/{item.platform_id}"
                )
            os.replace(result, target)
        return target

    raise RuntimeError(f"无可用媒体进行转写: {item.platform} / {item.platform_id}")
