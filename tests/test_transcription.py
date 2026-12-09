from pathlib import Path

from peaktome.models import Platform, VideoRecord
from peaktome.transcription.strategy import obtain_transcript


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
    from peaktome.media import ytdlp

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
    from peaktome.media import ytdlp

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
    from peaktome.ai.notes import EmptyTranscriptError
    from peaktome.utils.paths import platform_scoped_dir, safe_identity_stem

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


def test_wave0d_f11_subtitles_and_existing_vtt_skip_audio_download(tmp_path):
    """Wave 0-D (F-11): 命中官方字幕或已有有效 .srt/.vtt 时绝不触发音频下载与 ASR。"""
    import sqlite3
    from peaktome.config import Config
    from peaktome.pipeline import run_incremental
    from peaktome.storage import init_db, upsert_item

    cfg = Config(
        data_dir=tmp_path,
        archive_dir=tmp_path / "archive",
        vault_dir=tmp_path / "vault",
        db_path=tmp_path / "t.db",
    )

    # 1) 官方字幕命中（VTT）-> adapter.download 绝不被调用，audio_path 保持为空
    sub_vtt = tmp_path / "official.zh-CN.vtt"
    sub_vtt.write_text(
        "WEBVTT\nKind: captions\nLanguage: zh-CN\n\n"
        "NOTE 注释信息不应进入正文\n\n"
        "00:00:01.000 --> 00:00:05.000\n<00:00:01.200><c>这是一段官方中文字幕正文，讲解知识图谱与检索增强生成的核心工程实践。</c>\n",
        encoding="utf-8",
    )

    class _OfficialSubOnlyAdapter:
        def collect(self, source, source_type="favorite"):
            return []

        def fetch_subtitles(self, item, dest_dir):
            return sub_vtt if item.platform_id == "yt_sub_ok" else None

        def download(self, item, dest_dir):
            raise AssertionError(f"命中官方字幕/已有字幕时不应下载音频: {item.platform_id}")

    class _MockProvider:
        name = "mock"

        def structured_json(self, messages, *, temperature=0.2):
            return {
                "category": "AI与大模型",
                "tags": ["RAG"],
                "one_line_takeaway": "官方字幕直通",
                "core_points": ["要点1"],
                "actionable_steps_or_code": "步骤",
                "structured_notes": "正文 [00:02]",
                "further_study": ["问题1"],
            }

        def chat(self, messages, *, temperature=0.2, response_format=None, model=None):
            return "MOC"

    # 2) 已有隔离 .vtt 文件（无官方字幕）-> 同样 0 下载、0 ASR
    scoped_vtt = cfg.archive_dir / "transcripts" / "youtube" / "yt_existing_vtt.vtt"
    scoped_vtt.parent.mkdir(parents=True, exist_ok=True)
    scoped_vtt.write_text(
        "WEBVTT\n\n00:00:00.500 --> 00:00:04.000\n已有本地 VTT 逐字稿内容，直接复用跳过音频下载。\n",
        encoding="utf-8",
    )

    conn = init_db(cfg.db_path)
    upsert_item(conn, {"platform": "youtube", "platform_id": "yt_sub_ok", "title": "官方VTT字幕", "asr_status": "pending", "note_status": "pending"})
    upsert_item(conn, {"platform": "youtube", "platform_id": "yt_existing_vtt", "title": "已有VTT字幕", "asr_status": "pending", "note_status": "pending"})
    conn.close()

    stats = run_incremental(
        cfg,
        platform="youtube",
        source=None,
        adapter=_OfficialSubOnlyAdapter(),
        transcriber=_NoopTranscriber(),
        provider=_MockProvider(),
        limit=10,
    )
    assert stats["transcribed"] == 2
    assert stats["notes"] == 2

    c = sqlite3.connect(str(cfg.db_path))
    rows = {r[0]: r[1:] for r in c.execute("SELECT platform_id, audio_path, transcript_path, asr_status FROM items").fetchall()}
    c.close()
    assert rows["yt_sub_ok"][0] == ""
    assert rows["yt_sub_ok"][1] == str(sub_vtt)
    assert rows["yt_sub_ok"][2] == "done"
    assert rows["yt_existing_vtt"][0] == ""
    assert rows["yt_existing_vtt"][1] == str(scoped_vtt)
    assert rows["yt_existing_vtt"][2] == "done"


def test_wave0d_f12_subtitle_language_and_format_priority(tmp_path, monkeypatch):
    """Wave 0-D (F-12): 语言优先级高于格式（中文 VTT > 英文 SRT），同语言 SRT > VTT，跳过空文件，不按字母序误选。"""
    from peaktome.media import ytdlp

    seen_opts: list[dict] = []

    class _FakeYDL:
        def __init__(self, opts):
            self.opts = opts
            seen_opts.append(dict(opts))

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

    # 1) 同时存在 en.srt 与 zh-CN.vtt -> 中文优先，选中 zh-CN.vtt（而非按字母序选 en.srt）
    en_srt = yt_dir / "vidA.en.srt"
    en_srt.write_text("1\n00:00:01,000 --> 00:00:03,000\nEnglish subtitle text\n", encoding="utf-8")
    zh_vtt = yt_dir / "vidA.zh-CN.vtt"
    zh_vtt.write_text("WEBVTT\n\n00:00:01.000 --> 00:00:03.000\n中文字幕内容\n", encoding="utf-8")

    got1 = ytdlp.download_subtitles("https://youtu.be/vidA", tmp_path, platform="youtube", platform_id="vidA")
    assert got1 == zh_vtt
    assert seen_opts[-1]["subtitlesformat"] == "srt/vtt/best"

    # 2) 同语言同时存在 zh-CN.srt 与 zh-CN.vtt -> SRT 优先于 VTT
    zh_srt = yt_dir / "vidA.zh-CN.srt"
    zh_srt.write_text("1\n00:00:01,000 --> 00:00:03,000\n中文 SRT 内容\n", encoding="utf-8")
    got2 = ytdlp.download_subtitles("https://youtu.be/vidA", tmp_path, platform="youtube", platform_id="vidA")
    assert got2 == zh_srt

    # 3) 高优先级 zh-CN.srt 为 0 字节/无效 -> 自动跳过，回退选中有效的 zh-CN.vtt
    zh_srt.write_bytes(b"")
    got3 = ytdlp.download_subtitles("https://youtu.be/vidA", tmp_path, platform="youtube", platform_id="vidA")
    assert got3 == zh_vtt

    # 4) 仅存在 en.vtt -> 正常选中
    only_vtt = yt_dir / "vidB.en.vtt"
    only_vtt.write_text("WEBVTT\nKind: captions\nLanguage: en\n\n00:00:01.000 --> 00:00:02.000\nHello VTT\n", encoding="utf-8")
    got4 = ytdlp.download_subtitles("https://youtu.be/vidB", tmp_path, platform="youtube", platform_id="vidB")
    assert got4 == only_vtt

    # 5) 繁体中文 zh-TW 优先于 zh-Hant，两者均优先于英文（无 zh 前缀平局字母序误选）
    tw_vtt = yt_dir / "vidC.zh-TW.vtt"
    hant_vtt = yt_dir / "vidC.zh-Hant.vtt"
    en_c_srt = yt_dir / "vidC.en.srt"
    tw_vtt.write_text("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n繁體中文字幕\n", encoding="utf-8")
    hant_vtt.write_text("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n繁体中文字幕Hant\n", encoding="utf-8")
    en_c_srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nEnglish\n", encoding="utf-8")
    assert ytdlp.download_subtitles("https://youtu.be/vidC", tmp_path, platform="youtube", platform_id="vidC") == tw_vtt


def test_wave0d_pipeline_final_guard_rejects_empty_transcript_from_obtain_transcript(tmp_path, monkeypatch):
    """确认 pipeline 落库 asr_status='done' 前的终道校验直接阻断异常空文件。"""
    import sqlite3
    import peaktome.pipeline as pl
    from peaktome.config import Config
    from peaktome.storage import init_db, upsert_item

    cfg = Config(
        data_dir=tmp_path,
        archive_dir=tmp_path / "archive",
        vault_dir=tmp_path / "vault",
        db_path=tmp_path / "t.db",
    )
    empty_file = tmp_path / "forced_empty.vtt"
    empty_file.write_text("WEBVTT\nKind: captions\n\n00:00:01.000 --> 00:00:02.000\n   \n", encoding="utf-8")

    conn = init_db(cfg.db_path)
    upsert_item(conn, {"platform": "youtube", "platform_id": "guard1", "title": "终道门禁", "asr_status": "pending", "note_status": "pending"})
    conn.close()

    monkeypatch.setattr(pl, "obtain_transcript", lambda *a, **k: empty_file)

    class _Adapter:
        def collect(self, source, source_type="favorite"):
            return []

    class _Provider:
        name = "mock"

    stats = pl.run_incremental(cfg, platform="youtube", source=None, adapter=_Adapter(), provider=_Provider(), limit=5)
    assert stats["transcribed"] == 0
    c = sqlite3.connect(str(cfg.db_path))
    row = c.execute("SELECT asr_status, error FROM items WHERE platform_id='guard1'").fetchone()
    c.close()
    assert row[0] == "failed"
    assert "校验失败" in row[1]
