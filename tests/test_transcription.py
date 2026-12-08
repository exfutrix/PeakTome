from pathlib import Path

from videokb.models import Platform, VideoRecord
from videokb.transcription.strategy import obtain_transcript


class _NoopAdapter:
    def fetch_subtitles(self, item, dest_dir):
        return None


class _NoopTranscriber:
    def transcribe(self, media_path, *, language, out_dir):
        raise AssertionError("已有逐字稿时不应调用 ASR")


def test_obtain_transcript_reuses_existing(tmp_path):
    srt = tmp_path / "vid1.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:02,000\n你好", encoding="utf-8")
    item = VideoRecord(platform=Platform.YOUTUBE, platform_id="vid1")
    result = obtain_transcript(item, adapter=_NoopAdapter(), transcriber=_NoopTranscriber(), out_dir=tmp_path)
    assert result == srt


def test_download_subtitles_no_cross_talk(tmp_path, monkeypatch):
    from videokb.media import ytdlp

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
    (tmp_path / "aaa_old.srt").write_text("1", encoding="utf-8")
    result = ytdlp.download_subtitles("https://youtu.be/vid2", tmp_path, platform_id="vid2")
    assert result is None


def test_download_subtitles_scoped(tmp_path, monkeypatch):
    from videokb.media import ytdlp

    class _FakeYDL:
        def __init__(self, opts):
            self.opts = opts
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def extract_info(self, url, download=False):
            outtmpl = self.opts.get("outtmpl", "")
            if outtmpl:
                Path(outtmpl.replace("%(ext)s", "srt")).write_text(
                    "1\n00:00:01,000 --> 00:00:02,000\nhi", encoding="utf-8")
            return {}

    class _FakeYtdlp:
        YoutubeDL = _FakeYDL

    monkeypatch.setattr(ytdlp, "_ytdlp", lambda: _FakeYtdlp)
    result = ytdlp.download_subtitles("https://youtu.be/vid2", tmp_path, platform_id="vid2")
    assert result is not None and result.name.startswith("vid2")


def test_wave0c_invalid_existing_or_official_srt_does_not_block_asr_recovery(tmp_path):
    """Wave 0-C (NEW-P1-02): 0 字节/纯时间轴既有 SRT 或官方字幕不得阻断 ASR 重试与原子替换。"""
    import pytest
    from videokb.ai.notes import EmptyTranscriptError
    from videokb.utils.paths import platform_scoped_dir, safe_identity_stem

    media = tmp_path / "audio.m4a"
    media.write_bytes(b"fake-audio")
    out_dir = tmp_path / "transcripts"
    scoped = platform_scoped_dir(out_dir, "youtube")
    scoped.mkdir(parents=True, exist_ok=True)
    stem = safe_identity_stem("youtube", "vid_bad")
    target = scoped / f"{stem}.srt"

    # 预置 0 字节坏文件 + 返回纯时间轴官方字幕的适配器
    target.write_bytes(b"")
    bad_official = tmp_path / "bad_official.srt"
    bad_official.write_text("1\n00:00:00,000 --> 00:00:02,000\n   \n", encoding="utf-8")

    class _BadOfficialAdapter:
        def fetch_subtitles(self, item, dest_dir):
            return bad_official

    # 1) ASR 产出空文件 -> 抛出 EmptyTranscriptError，绝不覆写 target，临时目录自动清理
    class _EmptyAsr:
        def transcribe(self, media_path, *, language, out_dir):
            p = out_dir / "empty.srt"
            p.write_bytes(b"")
            return p

    item1 = VideoRecord(platform=Platform.YOUTUBE, platform_id="vid_bad", audio_path=str(media))
    with pytest.raises(EmptyTranscriptError):
        obtain_transcript(item1, adapter=_BadOfficialAdapter(), transcriber=_EmptyAsr(), out_dir=out_dir)
    assert item1.subtitle_path == ""
    assert [p for p in scoped.iterdir() if p.name.startswith(".asr_")] == []

    # 2) ASR 重试产出有效字幕 -> 跳过坏 target，原子替换为有效字幕
    class _GoodAsr:
        def __init__(self):
            self.called = 0

        def transcribe(self, media_path, *, language, out_dir):
            self.called += 1
            p = out_dir / "good.srt"
            p.write_text("1\n00:00:00,000 --> 00:00:03,000\n恢复后的有效转写内容\n", encoding="utf-8")
            return p

    good_asr = _GoodAsr()
    item2 = VideoRecord(platform=Platform.YOUTUBE, platform_id="vid_bad", audio_path=str(media))
    recovered = obtain_transcript(item2, adapter=_BadOfficialAdapter(), transcriber=good_asr, out_dir=out_dir)
    assert good_asr.called == 1
    assert recovered == target
    assert "恢复后的有效转写内容" in target.read_text(encoding="utf-8")

