"""抖音适配器：扫描 TikTokDownloader 本地下载产物，解析富文件名。

抖音的实际网络采集由第三方 TikTokDownloader（GUI/终端）完成，
本适配器只做"本地扫描 + 元数据标准化"，与公共处理流水线解耦。
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from peaktome.adapters.base import register_adapter
from peaktome.adapters.base import PlatformAdapter
from peaktome.models import Platform, SourceType, VideoRecord

_AWEME_RE = re.compile(r"_(\d{18,20})$")
_DATETIME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[ _](\d{2})[.](\d{2})[.](\d{2})")
_VIDEO_SUFFIXES = {".mp4", ".mov", ".mkv"}
_AUDIO_SUFFIXES = {".mp3", ".m4a"}
_MEDIA_SUFFIXES = _VIDEO_SUFFIXES | _AUDIO_SUFFIXES


def parse_douyin_filename(stem: str) -> dict:
    """解析 TikTokDownloader 文件名，提取作品 ID / 发布时间 / 作者 / 标题 / 话题标签。

    文件名格式：<YYYY-MM-DD HH.MM.SS>-视频-<作者>-<标题> #<话题>_<19位ID>
    """
    aweme = _AWEME_RE.search(stem)
    aweme_id = aweme.group(1) if aweme else ""
    body = _AWEME_RE.sub("", stem).strip(" _-")

    publish_time = ""
    dm = _DATETIME_RE.match(body)
    if dm:
        publish_time = f"{dm.group(1)} {dm.group(2)}:{dm.group(3)}:{dm.group(4)}"
        body = body[dm.end():].strip(" -")

    body = re.sub(r"^视频\s*-\s*", "", body)
    author, title = "", body
    if "-" in body:
        author, title = body.split("-", 1)
    hashtags = re.findall(r"#([^#\s]+)", title)
    title = re.sub(r"#\S+", "", title).strip()
    return {
        "aweme_id": aweme_id,
        "publish_time": publish_time,
        "author": author.strip(),
        "title": title or stem,
        "tags": hashtags,
    }


def _collection_from_parent(parent_name: str) -> str:
    # 形如 "CID7000000000000000001_示例收藏夹_收藏夹作品"
    parts = parent_name.split("_")
    if len(parts) >= 2 and parts[0].upper().startswith("CID"):
        return parts[1]
    return parent_name


def _looks_like_url(value: str) -> bool:
    """判断传入值是否为 URL（http/https 或常见抖音域名）。"""
    s = str(value).strip().lower()
    return s.startswith(("http://", "https://")) or "douyin.com" in s or "iesdouyin.com" in s


@register_adapter
class DouyinAdapter(PlatformAdapter):
    platform = Platform.DOUYIN
    display_name = "抖音"

    def _default_download_dir(self) -> Path:
        env = os.environ.get("TIKTOK_DOWNLOAD_DIR", "")
        if env:
            return Path(env)
        return Path.cwd() / "tools" / "TikTokDownloader" / "Volume"

    def extract_id(self, url: str) -> str:
        m = re.search(r"(\d{18,20})", url)
        if m:
            return m.group(1)
        raise ValueError(f"无法从链接提取抖音作品 ID: {url}")

    def fetch_metadata(self, platform_id: str) -> VideoRecord:
        # 抖音元数据需走 TikTokDownloader 的在线接口；此处返回最小记录，富元数据靠本地文件名。
        return VideoRecord(
            platform=self.platform,
            platform_id=platform_id,
            url=f"https://www.douyin.com/video/{platform_id}",
        )

    def collect(self, source: str | None = None, source_type: str = "favorite") -> list[VideoRecord]:
        if source and _looks_like_url(source):
            raise ValueError(
                "抖音适配器暂不支持 URL 直接导入。请先用 TikTokDownloader 将视频下载到本地目录"
                "（TIKTOK_DOWNLOAD_DIR），再运行 incremental --platform douyin 扫描该目录。"
            )
        root = Path(source) if source else self._default_download_dir()
        if not root.exists():
            return []

        records: list[VideoRecord] = []
        for media_file in sorted(root.rglob("*")):
            if media_file.suffix.lower() not in _MEDIA_SUFFIXES:
                continue
            parsed = parse_douyin_filename(media_file.stem)
            if not parsed["aweme_id"]:
                continue
            parent_name = media_file.parent.name
            is_like = "喜欢" in str(media_file) or "like" in str(media_file).lower()
            suffix = media_file.suffix.lower()
            resolved_path = str(media_file.resolve())
            records.append(VideoRecord(
                platform=self.platform,
                platform_id=parsed["aweme_id"],
                title=parsed["title"],
                author=parsed["author"],
                publish_time=parsed["publish_time"],
                source_type=SourceType.LIKE if is_like else SourceType.FAVORITE,
                collection_name=_collection_from_parent(parent_name),
                tags=parsed["tags"],
                url=f"https://www.douyin.com/video/{parsed['aweme_id']}",
                video_path=resolved_path if suffix in _VIDEO_SUFFIXES else "",
                audio_path=resolved_path if suffix in _AUDIO_SUFFIXES else "",
            ))
        return records

    def download(self, item: VideoRecord, dest_dir: Path) -> VideoRecord:
        # 抖音下载由 TikTokDownloader 完成，本地已有 video_path，无需再下载。
        return item

    def fetch_subtitles(self, item: VideoRecord, dest_dir: Path) -> Path | None:
        # 抖音无官方字幕，转写走 ASR 引擎。
        return None
