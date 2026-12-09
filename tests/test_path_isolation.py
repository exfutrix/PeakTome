"""Batch 0-C：媒体/字幕/逐字稿路径隔离、防碰撞、防穿越与历史兼容测试。"""
from __future__ import annotations

from pathlib import Path

import pytest

from peaktome.media import ytdlp
from peaktome.models import Platform, VideoRecord
from peaktome.transcription.strategy import obtain_transcript
from peaktome.utils.paths import (
    ensure_within_dir,
    platform_scoped_dir,
    safe_identity_stem,
    safe_legacy_flat_path,
)


class _NoopAdapter:
    def fetch_subtitles(self, item, dest_dir):
        return None


class _RecordingTranscriber:
    def __init__(self):
        self.calls: list[Path] = []

    def transcribe(self, media_path: Path, *, language: str, out_dir: Path) -> Path:
        self.calls.append(media_path)
        target = out_dir / f"{media_path.stem}.srt"
        target.write_text(f"1\n00:00:01,000 --> 00:00:02,000\nfrom:{media_path.parent.name}/{media_path.name}", encoding="utf-8")
        return target


def test_cross_platform_same_id_transcript_isolated(tmp_path):
    """不同平台相同 platform_id 的转写产物写入各自平台子目录，互不覆盖。"""
    vid_yt = tmp_path / "src_yt" / "clip.mp4"
    vid_bl = tmp_path / "src_bl" / "clip.mp4"
    vid_yt.parent.mkdir()
    vid_bl.parent.mkdir()
    vid_yt.write_bytes(b"yt")
    vid_bl.write_bytes(b"bl")

    tr = _RecordingTranscriber()
    out_dir = tmp_path / "transcripts"

    yt_item = VideoRecord(platform=Platform.YOUTUBE, platform_id="same123", video_path=str(vid_yt))
    bl_item = VideoRecord(platform=Platform.BILIBILI, platform_id="same123", video_path=str(vid_bl))

    p_yt = obtain_transcript(yt_item, adapter=_NoopAdapter(), transcriber=tr, out_dir=out_dir)
    p_bl = obtain_transcript(bl_item, adapter=_NoopAdapter(), transcriber=tr, out_dir=out_dir)

    assert p_yt != p_bl
    assert p_yt.parent.name == "youtube"
    assert p_bl.parent.name == "bilibili"
    assert "src_yt/clip.mp4" in p_yt.read_text(encoding="utf-8")
    assert "src_bl/clip.mp4" in p_bl.read_text(encoding="utf-8")

    # 重复执行直接复用隔离产物，不二次触发 ASR
    p_yt_again = obtain_transcript(yt_item, adapter=_NoopAdapter(), transcriber=tr, out_dir=out_dir)
    assert p_yt_again == p_yt
    assert len(tr.calls) == 2


def test_same_filename_different_videos_no_overwrite_during_asr(tmp_path):
    """同平台两个不同视频具有相同源文件名 clip.mp4，ASR 临时隔离保证互不覆盖。"""
    v1 = tmp_path / "d1" / "clip.mp4"
    v2 = tmp_path / "d2" / "clip.mp4"
    v1.parent.mkdir()
    v2.parent.mkdir()
    v1.write_bytes(b"1")
    v2.write_bytes(b"2")

    tr = _RecordingTranscriber()
    out_dir = tmp_path / "transcripts"

    p1 = obtain_transcript(VideoRecord(platform=Platform.DOUYIN, platform_id="1001", video_path=str(v1)), adapter=_NoopAdapter(), transcriber=tr, out_dir=out_dir)
    p2 = obtain_transcript(VideoRecord(platform=Platform.DOUYIN, platform_id="1002", video_path=str(v2)), adapter=_NoopAdapter(), transcriber=tr, out_dir=out_dir)

    assert p1 != p2
    assert "d1/clip.mp4" in p1.read_text(encoding="utf-8")
    assert "d2/clip.mp4" in p2.read_text(encoding="utf-8")


def test_path_traversal_and_special_chars_rejected_or_hashed(tmp_path):
    """含 ../、分隔符、中文、Windows 保留名的异常 ID 均被安全隔离在目录内且不碰撞。"""
    evil_srt = tmp_path / "outside.srt"
    evil_srt.write_text("SECRET", encoding="utf-8")
    out_dir = tmp_path / "transcripts"
    out_dir.mkdir()

    # 历史平铺兼容绝不允许路径穿越读取目录外文件
    assert safe_legacy_flat_path(out_dir, "../outside.srt") is None
    assert safe_legacy_flat_path(out_dir, "..\\outside.srt") is None
    assert safe_legacy_flat_path(out_dir, "sub/file.srt") is None

    # 相似异常 ID 不碰撞且均严格位于平台目录内
    s1 = safe_identity_stem("youtube", "../outside")
    s2 = safe_identity_stem("youtube", ".._outside")
    s3 = safe_identity_stem("youtube", "CON")
    s4 = safe_identity_stem("youtube", "中文/视频:测试?*")
    assert len({s1, s2, s3, s4}) == 4
    for s in (s1, s2, s3, s4):
        assert "/" not in s and "\\" not in s and ".." not in s
        scoped = platform_scoped_dir(out_dir, "youtube")
        ensure_within_dir(scoped, scoped / f"{s}.srt")

    with pytest.raises(ValueError):
        ensure_within_dir(out_dir, tmp_path / "outside.srt")


def test_download_media_platform_and_media_type_isolation(tmp_path, monkeypatch):
    """download_media 按平台子目录 + .audio/.video 后缀隔离，跨平台与音视频互不覆盖。"""
    class _FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=True):
            ext = "m4a" if "bestaudio" in self.opts["format"] else "mp4"
            return {"id": "vid1", "ext": ext}

        def prepare_filename(self, info):
            p = Path(self.opts["outtmpl"].replace("%(id)s", info["id"]).replace("%(ext)s", info["ext"]))
            p.write_bytes(b"media")
            return str(p)

    class _FakeYtdlp:
        YoutubeDL = _FakeYDL

    monkeypatch.setattr(ytdlp, "_ytdlp", lambda: _FakeYtdlp)

    p_yt_audio = ytdlp.download_media("https://youtu.be/vid1", tmp_path, audio_only=True, platform="youtube", platform_id="vid1")
    p_yt_video = ytdlp.download_media("https://youtu.be/vid1", tmp_path, audio_only=False, platform="youtube", platform_id="vid1")
    p_bl_audio = ytdlp.download_media("https://bilibili.com/video/vid1", tmp_path, audio_only=True, platform="bilibili", platform_id="vid1")

    assert len({p_yt_audio, p_yt_video, p_bl_audio}) == 3
    assert p_yt_audio.parent.name == "youtube" and ".audio." in p_yt_audio.name
    assert p_yt_video.parent.name == "youtube" and ".video." in p_yt_video.name
    assert p_bl_audio.parent.name == "bilibili" and ".audio." in p_bl_audio.name


def test_download_subtitles_exact_stem_no_prefix_collision(tmp_path, monkeypatch):
    """字幕匹配仅命中 <stem>.srt 或 <stem>.<lang>.srt，不被 vid20.srt 或通配符串台。"""
    class _FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=False):
            return {}

    class _FakeYtdlp:
        YoutubeDL = _FakeYDL

    monkeypatch.setattr(ytdlp, "_ytdlp", lambda: _FakeYtdlp)

    yt_dir = tmp_path / "youtube"
    yt_dir.mkdir()
    (yt_dir / "vid20.srt").write_text("other video", encoding="utf-8")
    (yt_dir / "vid2_extra.srt").write_text("another video", encoding="utf-8")

    # 不应误匹配 vid20.srt 或 vid2_extra.srt
    assert ytdlp.download_subtitles("https://youtu.be/vid2", tmp_path, platform="youtube", platform_id="vid2") is None

    # 匹配标准语言后缀 vid2.zh-CN.srt
    expected = yt_dir / "vid2.zh-CN.srt"
    expected.write_text("1\n00:00:01,000 --> 00:00:02,000\n正确字幕", encoding="utf-8")
    got = ytdlp.download_subtitles("https://youtu.be/vid2", tmp_path, platform="youtube", platform_id="vid2")
    assert got == expected
