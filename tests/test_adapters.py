import pytest

from peaktome.adapters import get_adapter
from peaktome.adapters.douyin import DouyinAdapter, parse_douyin_filename
from peaktome.adapters.youtube import YouTubeAdapter
from peaktome.adapters.bilibili import BilibiliAdapter
from peaktome.models import Platform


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
    assert dy.extract_id("https://www.douyin.com/video/7000000000000000001") == "7000000000000000001"
    with pytest.raises(ValueError):
        dy.extract_id("https://v.douyin.com/abc/")


def test_parse_douyin_filename():
    stem = "2026-11-05 17.43.42-视频-示例作者A-示例学习方法分享 笔记整理技巧，...中 #学习方法 #知识管理_7000000000000000001"
    d = parse_douyin_filename(stem)
    assert d["aweme_id"] == "7000000000000000001"
    assert d["publish_time"] == "2026-11-05 17:43:42"
    assert d["author"] == "示例作者A"
    assert d["title"] == "示例学习方法分享 笔记整理技巧，...中"
    assert d["tags"] == ["学习方法", "知识管理"]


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


def test_douyin_collect_default_dir(monkeypatch, tmp_path):
    from peaktome.adapters.douyin import DouyinAdapter
    dl = tmp_path / "Volume"
    dl.mkdir()
    (dl / "2026-01-01 10.00.00-视频-作者-标题_7000000000000000001.mp4").write_bytes(b"x")
    monkeypatch.setenv("TIKTOK_DOWNLOAD_DIR", str(dl))
    recs = DouyinAdapter().collect(None)
    assert len(recs) == 1 and recs[0].platform_id == "7000000000000000001"


def test_douyin_collect_explicit_source(tmp_path):
    from peaktome.adapters.douyin import DouyinAdapter
    dl = tmp_path / "custom"
    dl.mkdir()
    (dl / "2026-01-01 10.00.00-视频-作者-标题_7000000000000000001.mp4").write_bytes(b"x")
    recs = DouyinAdapter().collect(str(dl))
    assert len(recs) == 1


def test_youtube_bilibili_collect_none_safe():
    from peaktome.adapters.bilibili import BilibiliAdapter
    from peaktome.adapters.youtube import YouTubeAdapter
    assert YouTubeAdapter().collect(None) == []
    assert BilibiliAdapter().collect(None) == []


def test_douyin_collect_url_raises():
    import pytest
    from peaktome.adapters.douyin import DouyinAdapter
    with pytest.raises(ValueError, match="暂不支持 URL"):
        DouyinAdapter().collect("https://www.douyin.com/video/7000000000000000001")


def test_douyin_collect_non_douyin_url_raises():
    import pytest
    from peaktome.adapters.douyin import DouyinAdapter
    with pytest.raises(ValueError):
        DouyinAdapter().collect("https://www.youtube.com/watch?v=abc")


def test_douyin_collect_nonexistent_dir(tmp_path):
    from peaktome.adapters.douyin import DouyinAdapter
    assert DouyinAdapter().collect(str(tmp_path / "nope")) == []


def test_douyin_collect_empty_input(monkeypatch, tmp_path):
    from peaktome.adapters.douyin import DouyinAdapter
    monkeypatch.setenv("TIKTOK_DOWNLOAD_DIR", str(tmp_path / "empty"))
    assert DouyinAdapter().collect(None) == []


def test_wave0e_f21_playlist_flat_metadata_url_empty_id_and_duration(monkeypatch):
    """Wave 0-E (F-21): flat=True 播放列表 URL 兜底、空 ID 过滤及异常 duration 安全解析。"""
    from peaktome.media import ytdlp

    yt_payload = {
        "entries": [
            None,
            {"id": None, "title": "[Deleted video]"},
            {"id": "   ", "title": "[Private video]"},
            {"id": "dQw4w9WgXcQ", "title": "仅有 url 字段", "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "duration": "invalid"},
            {"id": "AbC_dEfGhIJ", "title": "裸 ID url 与浮点时长", "url": "AbC_dEfGhIJ", "duration": 12.7},
            {"id": "XyZ12345678", "title": "无 url 与负时长", "duration": -5},
            {"id": "BoolDur0001", "title": "布尔时长", "duration": True},
        ]
    }
    monkeypatch.setattr(ytdlp, "extract_info", lambda url, flat=False: yt_payload)
    yt_recs = YouTubeAdapter().collect("https://www.youtube.com/playlist?list=PL123")
    assert [r.platform_id for r in yt_recs] == ["dQw4w9WgXcQ", "AbC_dEfGhIJ", "XyZ12345678", "BoolDur0001"]
    assert yt_recs[0].url == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert yt_recs[0].duration == 0
    assert yt_recs[1].url == "https://www.youtube.com/watch?v=AbC_dEfGhIJ"
    assert yt_recs[1].duration == 12
    assert yt_recs[2].url == "https://www.youtube.com/watch?v=XyZ12345678"
    assert yt_recs[2].duration == 0
    assert yt_recs[3].duration == 0

    bl_payload = {
        "entries": [
            {"id": "", "title": "已失效视频"},
            {"id": "BV1xx411c7mD", "title": "B站列表视频", "duration": None},
        ]
    }
    monkeypatch.setattr(ytdlp, "extract_info", lambda url, flat=False: bl_payload)
    bl_recs = BilibiliAdapter().collect("https://space.bilibili.com/123/favlist")
    assert len(bl_recs) == 1
    assert bl_recs[0].platform_id == "BV1xx411c7mD"
    assert bl_recs[0].url == "https://www.bilibili.com/video/BV1xx411c7mD"
    assert bl_recs[0].duration == 0
