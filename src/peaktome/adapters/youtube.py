"""YouTube 适配器：基于 yt-dlp。"""
from __future__ import annotations

import re
from pathlib import Path

from peaktome.adapters._ytdlp import YtDlpAdapterBase, _coerce_source_type
from peaktome.adapters.base import register_adapter
from peaktome.media import ytdlp
from peaktome.models import Platform, SourceType, VideoRecord


@register_adapter
class YouTubeAdapter(YtDlpAdapterBase):
    platform = Platform.YOUTUBE
    display_name = "YouTube"

    _ID_RE = re.compile(r"(?:youtu\.be/|v=|/shorts/|/embed/|/live/)([0-9A-Za-z_-]{11})")

    def extract_id(self, url: str) -> str:
        m = self._ID_RE.search(url)
        if m:
            return m.group(1)
        if re.fullmatch(r"[0-9A-Za-z_-]{11}", url.strip()):
            return url.strip()
        raise ValueError(f"无法从链接提取 YouTube 视频 ID: {url}")

    def _video_url(self, platform_id: str) -> str:
        return f"https://www.youtube.com/watch?v={platform_id}"

    def fetch_metadata(self, platform_id: str) -> VideoRecord:
        return self._info_to_record(self._extract_info(self._video_url(platform_id)))

    def collect(self, source: str, source_type: str = "manual") -> list[VideoRecord]:
        if not source:
            return []
        st = _coerce_source_type(source_type, SourceType.CHANNEL)
        info = self._extract_info(source, flat=True)
        if not isinstance(info, dict):
            return []
        entries = info.get("entries")
        if entries is not None:
            records: list[VideoRecord] = []
            for e in entries:
                if not isinstance(e, dict):
                    continue
                rec = self._info_to_record(e, st)
                if rec.platform_id:
                    records.append(rec)
            return records
        # 单条视频链接
        rec = self._info_to_record(info, SourceType.MANUAL)
        return [rec] if rec.platform_id else []

    def download(self, item: VideoRecord, dest_dir: Path, *, audio_only: bool = True) -> VideoRecord:
        return super().download(item, dest_dir, audio_only=audio_only)
