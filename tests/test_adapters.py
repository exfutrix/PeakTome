import pytest

from videokb.adapters import get_adapter
from videokb.adapters.douyin import DouyinAdapter, parse_douyin_filename
from videokb.adapters.youtube import YouTubeAdapter
from videokb.adapters.bilibili import BilibiliAdapter
from videokb.models import Platform


def test_youtube_extract_id():
    yt = YouTubeAdapter()
    assert yt.extract_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert yt.extract_id("https://youtu.be/dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert yt.extract_id("https://www.youtube.com/shorts/AbC_dEfGhIJ") == "AbC_dEfGhIJ"


def test_bilibili_extract_id():
    bl = BilibiliAdapter()
    assert bl.extract_id("https://www.bilibili.com/video/BV1xx411c7mD") == "BV1xx411c7mD"
    assert bl.extract_id("https://www.bilibili.com/video/av170001") == "av170001"


def test_douyin_extract_id():
    dy = DouyinAdapter()
    assert dy.extract_id("https://www.douyin.com/video/7704620780851563810") == "7704620780851563810"
    with pytest.raises(ValueError):
        dy.extract_id("https://v.douyin.com/abc/")


def test_parse_douyin_filename():
    stem = "2026-11-05 17.43.42-视频-阿泽学长高中逆袭版-Vibe知识大赏 学习开挂的7个方法，...中 #干货分享 #逆袭_7704620780851563810"
    d = parse_douyin_filename(stem)
    assert d["aweme_id"] == "7704620780851563810"
    assert d["publish_time"] == "2026-11-05 17:43:42"
    assert d["author"] == "阿泽学长高中逆袭版"
    assert d["title"] == "Vibe知识大赏 学习开挂的7个方法，...中"
    assert d["tags"] == ["干货分享", "逆袭"]


def test_adapters_registered():
    assert get_adapter("douyin").platform is Platform.DOUYIN
    assert get_adapter("youtube").platform is Platform.YOUTUBE
    assert get_adapter("bilibili").platform is Platform.BILIBILI


def test_ytdlp_info_to_record():
    yt = YouTubeAdapter()
    r = yt._info_to_record({
        "id": "abc12345678", "title": "T", "uploader": "U", "channel": "C",
        "description": "D", "webpage_url": "https://youtu.be/x", "upload_date": "20260101", "duration": 100,
    })
    assert r.platform is Platform.YOUTUBE
    assert r.platform_id == "abc12345678"
    assert r.author == "U"
    assert r.channel == "C"
    assert r.publish_time == "2026-01-01"
    assert r.duration == 100
