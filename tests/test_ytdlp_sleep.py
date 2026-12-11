"""yt-dlp 随机请求间隔（sleep_interval）注入与关闭的单元测试。"""
from __future__ import annotations

import pytest


def _capture(monkeypatch, captured):
    import peaktome.media.ytdlp as m

    class FakeYDL:
        def __init__(self, opts):
            captured["opts"] = dict(opts)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=False):
            return {"id": "x", "title": "t"}

    class FakeMod:
        YoutubeDL = FakeYDL

    monkeypatch.setattr(m, "_ytdlp", lambda: FakeMod)
    monkeypatch.setattr(m, "_ytdlp_error_types", lambda mod: ())
    return m


def test_extract_info_injects_sleep_by_default(tmp_path, monkeypatch):
    captured = {}
    m = _capture(monkeypatch, captured)
    m.extract_info("https://www.youtube.com/watch?v=x", sleep_interval=2.0, max_sleep_interval=5.0)
    assert captured["opts"]["sleep_interval"] == 2.0
    assert captured["opts"]["max_sleep_interval"] == 5.0


def test_extract_info_disables_sleep_when_zero(tmp_path, monkeypatch):
    captured = {}
    m = _capture(monkeypatch, captured)
    m.extract_info("https://www.youtube.com/watch?v=x", sleep_interval=0.0, max_sleep_interval=0.0)
    assert "sleep_interval" not in captured["opts"]
    assert "max_sleep_interval" not in captured["opts"]


def test_download_subtitles_injects_subtitle_sleep(tmp_path, monkeypatch):
    captured = {}
    m = _capture(monkeypatch, captured)
    m.download_subtitles(
        "https://www.youtube.com/watch?v=x",
        tmp_path,
        platform_id="x",
        sleep_interval=2.0,
        max_sleep_interval=5.0,
        sleep_interval_subtitles=1.0,
    )
    assert captured["opts"]["sleep_interval"] == 2.0
    assert captured["opts"]["max_sleep_interval"] == 5.0
    assert captured["opts"]["sleep_interval_subtitles"] == 1.0


def test_config_default_sleep_values(tmp_path):
    from peaktome.config import Config

    cfg = Config(
        data_dir=tmp_path,
        archive_dir=tmp_path / "archive",
        vault_dir=tmp_path / "vault",
        db_path=tmp_path / "d.db",
    )
    assert cfg.ytdlp_sleep_interval == 2.0
    assert cfg.ytdlp_max_sleep_interval == 5.0
    assert cfg.ytdlp_sleep_subtitles == 1.0
