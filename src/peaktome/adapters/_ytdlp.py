"""基于 yt-dlp 的适配器公共基类（YouTube / Bilibili 复用）。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from peaktome.adapters.base import PlatformAdapter
from peaktome.media import ytdlp
from peaktome.models import SourceType, VideoRecord


def _coerce_source_type(value: str, default: SourceType) -> SourceType:
    try:
        return SourceType(value)
    except ValueError:
        return default


def _safe_duration(value: object) -> int:
    """安全解析视频时长为非负整数秒；空值、布尔、非法字符串或负值统一归零。"""
    if value is None or isinstance(value, bool):
        return 0
    try:
        secs = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0
    return secs if secs >= 0 else 0


class YtDlpAdapterBase(PlatformAdapter):
    """子类需实现 extract_id / _video_url / collect；其余已通用。"""

    def __init__(
        self,
        *,
        cookies_from_browser: str | None = None,
        cookiefile: str | None = None,
        no_check_certificate: bool = False,
        sleep_interval: float = 0.0,
        max_sleep_interval: float = 0.0,
        sleep_interval_subtitles: float = 0.0,
    ) -> None:
        self.cookies_from_browser = cookies_from_browser
        self.cookiefile = cookiefile
        self.no_check_certificate = no_check_certificate
        self.sleep_interval = sleep_interval
        self.max_sleep_interval = max_sleep_interval
        self.sleep_interval_subtitles = sleep_interval_subtitles

    def _cookie_kwargs(self) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        if self.cookies_from_browser:
            kwargs["cookies_from_browser"] = self.cookies_from_browser
        if self.cookiefile:
            kwargs["cookiefile"] = self.cookiefile
        if self.no_check_certificate:
            kwargs["no_check_certificate"] = True
        if self.sleep_interval > 0:
            kwargs["sleep_interval"] = self.sleep_interval
        if self.max_sleep_interval > 0:
            kwargs["max_sleep_interval"] = self.max_sleep_interval
        return kwargs

    def _extract_info(self, url: str, *, flat: bool = False) -> dict:
        return ytdlp.extract_info(url, flat=flat, **self._cookie_kwargs())

    def _info_to_record(self, info: dict, source_type: SourceType = SourceType.MANUAL) -> VideoRecord:
        pid = str(info.get("id") or "").strip()
        ud = info.get("upload_date") or ""
        publish = f"{ud[0:4]}-{ud[4:6]}-{ud[6:8]}" if isinstance(ud, str) and len(ud) == 8 else ""
        raw_url = info.get("webpage_url") or info.get("original_url") or info.get("url") or ""
        raw_url = raw_url.strip() if isinstance(raw_url, str) else ""
        if raw_url and raw_url.lower().startswith(("http://", "https://")):
            resolved_url = raw_url
        else:
            resolved_url = self._video_url(pid) if pid else ""
        return VideoRecord(
            platform=self.platform,
            platform_id=pid,
            title=str(info.get("title") or ""),
            author=str(info.get("uploader") or info.get("uploader_id") or ""),
            channel=str(info.get("channel") or info.get("channel_id") or ""),
            description=str(info.get("description") or ""),
            url=resolved_url,
            publish_time=publish,
            duration=_safe_duration(info.get("duration")),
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
                **self._cookie_kwargs(),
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
            sleep_interval_subtitles=self.sleep_interval_subtitles,
            **self._cookie_kwargs(),
        )

    def _video_url(self, platform_id: str) -> str:
        raise NotImplementedError
