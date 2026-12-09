"""Platform Adapter 抽象基类与注册机制。"""
from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path

from peaktome.models import Platform, VideoRecord


class PlatformAdapter(ABC):
    platform: Platform
    display_name: str = ""

    @abstractmethod
    def extract_id(self, url: str) -> str:
        """从分享链接提取平台唯一 ID。"""

    @abstractmethod
    def fetch_metadata(self, platform_id: str) -> VideoRecord:
        """拉取单条视频元数据。"""

    @abstractmethod
    def collect(self, source: str, source_type: str = "favorite") -> list[VideoRecord]:
        """批量采集：收藏夹/播放列表/频道/点赞/搜索。返回标准化 VideoRecord 列表。"""

    @abstractmethod
    def download(self, item: VideoRecord, dest_dir: Path) -> VideoRecord:
        """下载视频或音频到 dest_dir，回填 item.video_path / audio_path。"""

    @abstractmethod
    def fetch_subtitles(self, item: VideoRecord, dest_dir: Path) -> Path | None:
        """获取官方字幕（若存在），返回字幕文件路径或 None。"""


_ADAPTERS: dict[str, type[PlatformAdapter]] = {}


def register_adapter(cls):
    _ADAPTERS[cls.platform.value] = cls
    return cls


def get_adapter(platform: str) -> PlatformAdapter:
    cls = _ADAPTERS.get(platform)
    if cls is None:
        raise ValueError(f"未注册的平台适配器: {platform}")
    return cls()
