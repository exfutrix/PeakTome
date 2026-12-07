"""转写策略：官方字幕优先 → 已有 .srt → ASR。"""
from __future__ import annotations

from pathlib import Path

from videokb.models import VideoRecord


def obtain_transcript(item: VideoRecord, *, adapter, transcriber, out_dir: Path) -> Path:
    """返回逐字稿路径，优先级：官方字幕 → 已有 .srt → ASR。"""
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. 官方字幕（平台支持时）
    if not item.subtitle_path:
        try:
            p = adapter.fetch_subtitles(item, out_dir)
            if p:
                item.subtitle_path = str(p)
        except Exception:
            pass

    # 2. 已有字幕/逐字稿
    if item.subtitle_path and Path(item.subtitle_path).exists():
        return Path(item.subtitle_path)
    if item.transcript_path and Path(item.transcript_path).exists():
        return Path(item.transcript_path)
    target = out_dir / f"{item.platform_id}.srt"
    if target.exists():
        return target

    # 3. ASR
    if item.video_path and Path(item.video_path).exists():
        result = transcriber.transcribe(Path(item.video_path), language=item.language, out_dir=out_dir)
        if result.name != target.name:
            result.replace(target)
            result = target
        return result

    raise RuntimeError(f"无可用媒体进行转写: {item.platform} / {item.platform_id}")
