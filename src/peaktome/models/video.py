"""统一数据模型：跨平台的 VideoRecord。"""
from dataclasses import dataclass, field, asdict

from .enums import Platform, ItemStatus, SourceType


@dataclass
class VideoRecord:
    platform: Platform
    platform_id: str
    title: str = ""
    author: str = ""
    channel: str = ""
    description: str = ""
    url: str = ""
    publish_time: str = ""
    duration: int = 0
    language: str = "auto"
    source_type: SourceType = SourceType.FAVORITE
    collection_name: str = ""
    video_path: str = ""
    subtitle_path: str = ""
    audio_path: str = ""
    transcript_path: str = ""
    note_path: str = ""
    status: ItemStatus = ItemStatus.PENDING
    category: str = ""
    tags: list[str] = field(default_factory=list)
    needs_visual: bool = False
    error: str = ""
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict:
        d = asdict(self)
        d["platform"] = self.platform.value
        d["source_type"] = self.source_type.value
        d["status"] = self.status.value
        return d
