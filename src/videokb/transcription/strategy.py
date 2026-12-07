"""转写策略：官方字幕优先 → 已有 .srt（隔离目录与历史平铺兼容） → ASR。"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

from videokb.models import VideoRecord
from videokb.utils.paths import (
    ensure_within_dir,
    platform_scoped_dir,
    safe_identity_stem,
    safe_legacy_flat_path,
)


def obtain_transcript(item: VideoRecord, *, adapter, transcriber, out_dir: Path) -> Path:
    """返回逐字稿路径，优先级：官方字幕 → 已有 .srt → ASR。

    新生成的逐字稿统一写入 `out_dir/<platform>/<safe_id>.srt` 实现跨平台隔离；
    同时只读兼容历史平铺文件 `out_dir/<platform_id>.srt`（不批量迁移旧文件）。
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
                item.subtitle_path = str(p)
        except Exception:
            pass

    # 2. 已有字幕/逐字稿（显式路径 -> 平台隔离路径 -> 安全历史平铺路径）
    if item.subtitle_path and Path(item.subtitle_path).exists():
        return Path(item.subtitle_path)
    if item.transcript_path and Path(item.transcript_path).exists():
        return Path(item.transcript_path)
    if target.exists():
        return target
    legacy_flat = safe_legacy_flat_path(out_dir, f"{item.platform_id}.srt")
    if legacy_flat is not None and legacy_flat.exists():
        return legacy_flat

    # 3. ASR（在独立临时子目录生成，再原子替换至目标路径，防止同名源文件互覆）
    media_source = None
    if item.audio_path and Path(item.audio_path).exists():
        media_source = Path(item.audio_path)
    elif item.video_path and Path(item.video_path).exists():
        media_source = Path(item.video_path)

    if media_source is not None:
        with tempfile.TemporaryDirectory(dir=str(scoped_dir), prefix=".asr_") as asr_tmp:
            result = transcriber.transcribe(media_source, language=item.language, out_dir=Path(asr_tmp))
            os.replace(result, target)
        return target

    raise RuntimeError(f"无可用媒体进行转写: {item.platform} / {item.platform_id}")
