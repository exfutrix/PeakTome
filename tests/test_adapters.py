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


def test_douyin_collect_default_dir(monkeypatch, tmp_path):
    from videokb.adapters.douyin import DouyinAdapter
    dl = tmp_path / "Volume"
    dl.mkdir()
    (dl / "2026-01-01 10.00.00-视频-作者-标题_7704620780851563810.mp4").write_bytes(b"x")
    monkeypatch.setenv("TIKTOK_DOWNLOAD_DIR", str(dl))
    recs = DouyinAdapter().collect(None)
    assert len(recs) == 1 and recs[0].platform_id == "7704620780851563810"


def test_douyin_collect_explicit_source(tmp_path):
    from videokb.adapters.douyin import DouyinAdapter
    dl = tmp_path / "custom"
    dl.mkdir()
    (dl / "2026-01-01 10.00.00-视频-作者-标题_7704620780851563810.mp4").write_bytes(b"x")
    recs = DouyinAdapter().collect(str(dl))
    assert len(recs) == 1


def test_youtube_bilibili_collect_none_safe():
    from videokb.adapters.bilibili import BilibiliAdapter
    from videokb.adapters.youtube import YouTubeAdapter
    assert YouTubeAdapter().collect(None) == []
    assert BilibiliAdapter().collect(None) == []


def test_douyin_collect_url_raises():
    import pytest
    from videokb.adapters.douyin import DouyinAdapter
    with pytest.raises(ValueError, match="暂不支持 URL"):
        DouyinAdapter().collect("https://www.douyin.com/video/7704620780851563810")


def test_douyin_collect_non_douyin_url_raises():
    import pytest
    from videokb.adapters.douyin import DouyinAdapter
    with pytest.raises(ValueError):
        DouyinAdapter().collect("https://www.youtube.com/watch?v=abc")


def test_douyin_collect_nonexistent_dir(tmp_path):
    from videokb.adapters.douyin import DouyinAdapter
    assert DouyinAdapter().collect(str(tmp_path / "nope")) == []


def test_douyin_collect_empty_input(monkeypatch, tmp_path):
    from videokb.adapters.douyin import DouyinAdapter
    monkeypatch.setenv("TIKTOK_DOWNLOAD_DIR", str(tmp_path / "empty"))
    assert DouyinAdapter().collect(None) == []
