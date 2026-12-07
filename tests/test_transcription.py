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
