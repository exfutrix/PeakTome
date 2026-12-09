"""统一枚举：平台、条目状态、来源类型。"""
from enum import Enum


class Platform(str, Enum):
    DOUYIN = "douyin"
    YOUTUBE = "youtube"
    BILIBILI = "bilibili"
    TIKTOK = "tiktok"


class ItemStatus(str, Enum):
    PENDING = "pending"
    DOWNLOADED = "downloaded"
    TRANSCRIBED = "transcribed"
    ANALYZED = "analyzed"
    FAILED = "failed"


class SourceType(str, Enum):
    FAVORITE = "favorite"
    LIKE = "like"
    SUBSCRIPTION = "subscription"
    CHANNEL = "channel"
    SEARCH = "search"
    MANUAL = "manual"
