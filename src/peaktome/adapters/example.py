"""最小可运行示例适配器：社区开发者照此模板添加新平台。"""
from pathlib import Path

from peaktome.adapters.base import PlatformAdapter, register_adapter
from peaktome.models import Platform, VideoRecord


@register_adapter
class ExampleAdapter(PlatformAdapter):
    platform = Platform.DOUYIN  # 示例借用枚举位；真实新平台需在 enums.py 增加成员
    display_name = "示例平台"

    def extract_id(self, url: str) -> str:
        raise NotImplementedError

    def fetch_metadata(self, platform_id: str) -> VideoRecord:
        raise NotImplementedError

    def collect(self, source: str, source_type: str) -> list[VideoRecord]:
        raise NotImplementedError

    def download(self, item: VideoRecord, dest_dir: Path) -> VideoRecord:
        raise NotImplementedError

    def fetch_subtitles(self, item: VideoRecord, dest_dir: Path) -> Path | None:
        raise NotImplementedError
