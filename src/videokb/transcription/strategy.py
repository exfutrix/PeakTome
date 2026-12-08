"""转写策略：官方字幕优先 → 已有 .srt（隔离目录与历史平铺兼容） → ASR。"""
from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path

from videokb.models import VideoRecord
from videokb.utils.log import redact_secrets
from videokb.utils.paths import (
    ensure_within_dir,
    platform_scoped_dir,
    safe_identity_stem,
    safe_legacy_flat_path,
)

log = logging.getLogger(__name__)


def is_valid_transcript_file(path: Path) -> bool:
    """校验磁盘字幕/逐字稿文件非空且包含可分析的有效正文（只读、fail-closed）。"""
    from videokb.ai.notes import validate_transcript_text

    try:
        if not path.is_file() or path.stat().st_size <= 0:
            return False
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    ok, _ = validate_transcript_text(text)
    return ok


def obtain_transcript(item: VideoRecord, *, adapter, transcriber, out_dir: Path) -> Path:
    """返回逐字稿路径，优先级：官方字幕 → 已有有效 .srt → ASR。

    新生成的逐字稿统一写入 `out_dir/<platform>/<safe_id>.srt` 实现跨平台隔离；
    同时只读兼容历史平铺文件 `out_dir/<platform_id>.srt`（不批量迁移旧文件）。
    无效或 0 字节的既有文件绝不被复用，也不阻止后续 ASR 重试与原子替换。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    scoped_dir = platform_scoped_dir(out_dir, item.platform.value)
    scoped_dir.mkdir(parents=True, exist_ok=True)
    stem = safe_identity_stem(item.platform.value, item.platform_id)
    target = ensure_within_dir(scoped_dir, scoped_dir / f"{stem}.srt")

    # 1. 官方字幕（平台支持时）
    if not item.subtitle_path:
        try:
            p = adapter.fetch_subtitles(item, out_dir)
            if p:
                sub_path = Path(p)
                if is_valid_transcript_file(sub_path):
                    item.subtitle_path = str(sub_path)
                else:
                    log.warning("忽略无效官方字幕文件 %s（将回退后续策略）", sub_path)
                    item.subtitle_path = ""
        except Exception as e:
            log.warning("获取官方字幕失败 %s/%s: %s", item.platform.value, item.platform_id, redact_secrets(str(e)))

    # 2. 已有有效字幕/逐字稿（显式路径 -> 平台隔离路径 -> 安全历史平铺路径）
    if item.subtitle_path:
        sub_cand = Path(item.subtitle_path)
        if is_valid_transcript_file(sub_cand):
            return sub_cand
        log.warning("已有官方字幕无效或为空，将忽略并尝试重跑转写: %s", sub_cand)
        item.subtitle_path = ""
    if item.transcript_path:
        tr_cand = Path(item.transcript_path)
        if is_valid_transcript_file(tr_cand):
            return tr_cand
        log.warning("已有逐字稿路径无效或为空，将忽略并尝试重跑转写: %s", tr_cand)
    if target.exists():
        if is_valid_transcript_file(target):
            return target
        log.warning("已有隔离逐字稿无效或为空，将跳过复用并尝试 ASR 原子修复: %s", target)
    legacy_flat = safe_legacy_flat_path(out_dir, f"{item.platform_id}.srt")
    if legacy_flat is not None and legacy_flat.exists():
        if is_valid_transcript_file(legacy_flat):
            return legacy_flat
        log.warning("已有历史平铺逐字稿无效或为空，将跳过复用并尝试 ASR: %s", legacy_flat)

    # 3. ASR（在独立临时子目录生成，校验有效后再原子替换至目标路径，防止坏产物污染磁盘）
    media_source = None
    if item.audio_path and Path(item.audio_path).exists():
        media_source = Path(item.audio_path)
    elif item.video_path and Path(item.video_path).exists():
        media_source = Path(item.video_path)

    if media_source is not None:
        with tempfile.TemporaryDirectory(dir=str(scoped_dir), prefix=".asr_") as asr_tmp:
            result = Path(transcriber.transcribe(media_source, language=item.language, out_dir=Path(asr_tmp)))
            if not is_valid_transcript_file(result):
                from videokb.ai.notes import EmptyTranscriptError

                raise EmptyTranscriptError(
                    f"ASR 转写产物为空或无有效正文，已拒绝落盘: {item.platform.value}/{item.platform_id}"
                )
            os.replace(result, target)
        return target

    raise RuntimeError(f"无可用媒体进行转写: {item.platform} / {item.platform_id}")
