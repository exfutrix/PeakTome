"""Bilibili 适配器：基于 yt-dlp。"""
from __future__ import annotations

import re
from pathlib import Path

from peaktome.adapters._ytdlp import YtDlpAdapterBase, _coerce_source_type
from peaktome.adapters.base import register_adapter
from peaktome.media import ytdlp
from peaktome.models import Platform, SourceType, VideoRecord


@register_adapter
class BilibiliAdapter(YtDlpAdapterBase):
    platform = Platform.BILIBILI
    display_name = "Bilibili"

    _BV_RE = re.compile(r"(BV[0-9A-Za-z]{10})")
    _AV_RE = re.compile(r"av(\d+)", re.IGNORECASE)

    def extract_id(self, url: str) -> str:
        m = self._BV_RE.search(url)
        if m:
            return m.group(1)
        m = self._AV_RE.search(url)
        if m:
            return "av" + m.group(1)
        raise ValueError(f"无法从链接提取 Bilibili 视频 ID: {url}")

    def _video_url(self, platform_id: str) -> str:
        return f"https://www.bilibili.com/video/{platform_id}"

    def fetch_metadata(self, platform_id: str) -> VideoRecord:
        return self._info_to_record(self._extract_info(self._video_url(platform_id)))

    def collect(self, source: str, source_type: str = "favorite") -> list[VideoRecord]:
        if not source:
            return []
        st = _coerce_source_type(source_type, SourceType.FAVORITE)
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
