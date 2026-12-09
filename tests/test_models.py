from peaktome.models import Platform, ItemStatus, SourceType, VideoRecord


def test_platform_values():
    assert Platform.DOUYIN.value == "douyin"
    assert Platform.YOUTUBE.value == "youtube"
    assert Platform.BILIBILI.value == "bilibili"


def test_video_record_defaults():
    r = VideoRecord(platform=Platform.YOUTUBE, platform_id="abc")
    assert r.status is ItemStatus.PENDING
    assert r.language == "auto"
    assert r.source_type is SourceType.FAVORITE


def test_video_record_to_dict():
    r = VideoRecord(platform=Platform.YOUTUBE, platform_id="abc", title="t")
    d = r.to_dict()
    assert d["platform"] == "youtube"
    assert d["platform_id"] == "abc"
    assert d["title"] == "t"
