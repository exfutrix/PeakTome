"""Batch 0-D：audio_path 与 video_path 职责隔离、历史兼容与只读检测测试。"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from peaktome.adapters.douyin import DouyinAdapter
from peaktome.adapters.youtube import YouTubeAdapter
from peaktome.config import Config
from peaktome.media import ytdlp
from peaktome.models import Platform, VideoRecord
from peaktome.pipeline import run_incremental, run_retry
from peaktome.storage import (
    detect_misplaced_audio_paths,
    init_db,
    migrate_old_videos,
    upsert_item,
)


def test_ytdlp_download_assigns_audio_vs_video_path(tmp_path, monkeypatch):
    """audio_only=True 只写 audio_path；audio_only=False 只写 video_path。"""
    def _fake_download(url, dest_dir, *, audio_only=True, platform=None, platform_id=None):
        p = dest_dir / (platform or "x") / f"{platform_id}.{'audio.m4a' if audio_only else 'video.mp4'}"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"data")
        return p

    monkeypatch.setattr(ytdlp, "download_media", _fake_download)

    yt = YouTubeAdapter()
    rec_a = yt.download(VideoRecord(platform=Platform.YOUTUBE, platform_id="vidA"), tmp_path, audio_only=True)
    assert rec_a.audio_path.endswith("vidA.audio.m4a")
    assert rec_a.video_path == ""

    rec_v = yt.download(VideoRecord(platform=Platform.YOUTUBE, platform_id="vidV"), tmp_path, audio_only=False)
    assert rec_v.video_path.endswith("vidV.video.mp4")
    assert rec_v.audio_path == ""


def test_douyin_collect_separates_video_and_audio_files(tmp_path):
    """抖音目录扫描：.mp4 进入 video_path，.mp3/.m4a 进入 audio_path，互不串写。"""
    dl = tmp_path / "Volume"
    dl.mkdir()
    (dl / "2026-01-01 10.00.00-视频-作者A-视频标题_7000000000000000011.mp4").write_bytes(b"v")
    (dl / "2026-01-01 10.00.00-视频-作者B-音频标题_7000000000000000012.m4a").write_bytes(b"a")

    recs = {r.platform_id: r for r in DouyinAdapter().collect(str(dl))}
    assert recs["7000000000000000011"].video_path.endswith(".mp4")
    assert recs["7000000000000000011"].audio_path == ""
    assert recs["7000000000000000012"].audio_path.endswith(".m4a")
    assert recs["7000000000000000012"].video_path == ""


def test_pipeline_persists_audio_path_and_skips_redownload_on_retry(tmp_path):
    """流水线下载音频后正确写入 audio_path，失败重试时直接复用 audio_path 不重复下载。"""
    cfg = Config(
        data_dir=tmp_path,
        archive_dir=tmp_path / "archive",
        vault_dir=tmp_path / "vault",
        db_path=tmp_path / "state.db",
    )
    conn = init_db(cfg.db_path)
    upsert_item(conn, {"platform": "youtube", "platform_id": "yt1", "title": "音频测试"})
    conn.close()

    download_calls = 0

    class _AudioAdapter:
        def collect(self, source, source_type="manual"):
            return []

        def download(self, item, dest_dir):
            nonlocal download_calls
            download_calls += 1
            p = dest_dir / "youtube" / f"{item.platform_id}.audio.m4a"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"audio-bytes")
            item.audio_path = str(p)
            return item

        def fetch_subtitles(self, item, dest_dir):
            return None

    class _FlakyTranscriber:
        def __init__(self):
            self.attempts = 0
            self.seen_media: list[Path] = []

        def transcribe(self, media_path: Path, *, language: str, out_dir: Path) -> Path:
            self.attempts += 1
            self.seen_media.append(media_path)
            if self.attempts == 1:
                raise RuntimeError("模拟首次 ASR 失败")
            out = out_dir / f"{media_path.stem}.srt"
            out.write_text("1\n00:00:01,000 --> 00:00:02,000\n音频转写正文内容足够长以供后续分析。", encoding="utf-8")
            return out

    class _MockProvider:
        name = "mock"

        def structured_json(self, messages, *, temperature=0.2):
            return {
                "category": "AI与大模型",
                "tags": ["Audio"],
                "one_line_takeaway": "ok",
                "core_points": ["p1"],
                "actionable_steps_or_code": "s1",
                "structured_notes": "n1",
                "further_study": ["q1"],
            }

        def chat(self, messages, *, temperature=0.2, response_format=None, model=None):
            return "ok"

    tr = _FlakyTranscriber()
    adapter = _AudioAdapter()

    # 首次执行：下载音频写入 audio_path，ASR 失败
    s1 = run_incremental(cfg, platform="youtube", source=None, adapter=adapter, transcriber=tr, provider=_MockProvider())
    assert s1["transcribed"] == 0
    assert download_calls == 1

    conn = sqlite3.connect(str(cfg.db_path))
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT video_path, audio_path, asr_status FROM items WHERE platform_id='yt1'").fetchone()
    conn.close()
    assert row["video_path"] == ""
    assert row["audio_path"].endswith("yt1.audio.m4a")
    assert row["asr_status"] == "failed"

    # 重置失败后重试：复用已有 audio_path，不重复下载
    assert run_retry(cfg, platform="youtube", stage="asr") == 1
    s2 = run_incremental(cfg, platform="youtube", source=None, adapter=adapter, transcriber=tr, provider=_MockProvider())
    assert s2["transcribed"] == 1
    assert s2["notes"] == 1
    assert download_calls == 1
    assert tr.seen_media[-1].name == "yt1.audio.m4a"


def test_legacy_misplaced_audio_in_video_path_compatible_and_detectable_readonly(tmp_path):
    """历史库中误写入 video_path 的音频记录：只读检测可识别且不改库，流水线仍兼容转写。"""
    db_path = tmp_path / "legacy.db"
    conn = init_db(db_path)
    legacy_audio = tmp_path / "old_audio.m4a"
    legacy_audio.write_bytes(b"legacy-audio")
    real_video = tmp_path / "real_video.mp4"
    real_video.write_bytes(b"real-video")

    upsert_item(conn, {"platform": "youtube", "platform_id": "old1", "video_path": str(legacy_audio)})
    upsert_item(conn, {"platform": "douyin", "platform_id": "vid2", "video_path": str(real_video)})
    # 再次 upsert 补充 audio_path 时只填空字段
    upsert_item(conn, {"platform": "douyin", "platform_id": "vid2", "audio_path": str(tmp_path / "extra.mp3")})
    conn.close()

    before_bytes = db_path.read_bytes()
    findings = detect_misplaced_audio_paths(db_path)
    after_bytes = db_path.read_bytes()

    assert len(findings) == 1
    assert findings[0]["platform"] == "youtube"
    assert findings[0]["platform_id"] == "old1"
    assert findings[0]["video_path"].endswith("old_audio.m4a")
    assert before_bytes == after_bytes


def test_migrate_old_videos_routes_audio_to_audio_path(tmp_path):
    """旧 videos 表迁移时将音频文件归入 audio_path，真实视频归入 video_path。"""
    old_db = tmp_path / "old.db"
    new_db = tmp_path / "new.db"
    c = sqlite3.connect(str(old_db))
    c.execute(
        "CREATE TABLE videos (aweme_id TEXT PRIMARY KEY, title TEXT, author TEXT, share_url TEXT, "
        "publish_time TEXT, source_type TEXT, collection_name TEXT, video_path TEXT, "
        "transcript_path TEXT, note_path TEXT, asr_status TEXT, note_status TEXT, "
        "category TEXT, tags_json TEXT, needs_visual INTEGER)"
    )
    c.execute("INSERT INTO videos VALUES ('1', 'T1', 'A', '', '', 'favorite', '', 'a.m4a', '', '', 'pending', 'pending', '', '[]', 0)")
    c.execute("INSERT INTO videos VALUES ('2', 'T2', 'A', '', '', 'favorite', '', 'v.mp4', '', '', 'pending', 'pending', '', '[]', 0)")
    c.commit()
    c.close()

    assert migrate_old_videos(old_db, new_db) == 2
    conn = sqlite3.connect(str(new_db))
    conn.row_factory = sqlite3.Row
    rows = {r["platform_id"]: dict(r) for r in conn.execute("SELECT platform_id, video_path, audio_path FROM items")}
    conn.close()
    assert rows["1"]["audio_path"] == "a.m4a" and rows["1"]["video_path"] == ""
    assert rows["2"]["video_path"] == "v.mp4" and rows["2"]["audio_path"] == ""
