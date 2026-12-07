"""基于 yt-dlp 的适配器公共基类（YouTube / Bilibili 复用）。"""
from __future__ import annotations

from pathlib import Path

from videokb.adapters.base import PlatformAdapter
from videokb.media import ytdlp
from videokb.models import SourceType, VideoRecord


def _coerce_source_type(value: str, default: SourceType) -> SourceType:
    try:
        return SourceType(value)
    except ValueError:
        return default


class YtDlpAdapterBase(PlatformAdapter):
    """子类需实现 extract_id / _video_url / collect；其余已通用。"""

    def _info_to_record(self, info: dict, source_type: SourceType = SourceType.MANUAL) -> VideoRecord:
        ud = info.get("upload_date") or ""
        publish = f"{ud[0:4]}-{ud[4:6]}-{ud[6:8]}" if isinstance(ud, str) and len(ud) == 8 else ""
        return VideoRecord(
            platform=self.platform,
            platform_id=str(info.get("id") or ""),
            title=info.get("title") or "",
            author=info.get("uploader") or info.get("uploader_id") or "",
            channel=info.get("channel") or info.get("channel_id") or "",
            description=info.get("description") or "",
            url=info.get("webpage_url") or info.get("original_url") or "",
            publish_time=publish,
            duration=int(info.get("duration") or 0),
            source_type=source_type,
        )

    def download(self, item: VideoRecord, dest_dir: Path, *, audio_only: bool = True) -> VideoRecord:
        url = item.url or self._video_url(item.platform_id)
        downloaded = str(
            ytdlp.download_media(
                url,
                dest_dir,
                audio_only=audio_only,
                platform=self.platform.value,
                platform_id=item.platform_id,
            )
        )
        if audio_only:
            item.audio_path = downloaded
        else:
            item.video_path = downloaded
        return item

    def fetch_subtitles(self, item: VideoRecord, dest_dir: Path) -> Path | None:
        url = item.url or self._video_url(item.platform_id)
        return ytdlp.download_subtitles(
            url,
            dest_dir,
            platform=self.platform.value,
            platform_id=item.platform_id,
        )

    def _video_url(self, platform_id: str) -> str:
        raise NotImplementedError
