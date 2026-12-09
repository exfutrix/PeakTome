from .base import PlatformAdapter, register_adapter, get_adapter
from . import douyin
from . import youtube
from . import bilibili
from . import tiktok

__all__ = ["PlatformAdapter", "register_adapter", "get_adapter", "douyin", "youtube", "bilibili", "tiktok"]
