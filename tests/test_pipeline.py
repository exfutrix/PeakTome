import json

from videokb.config import Config
from videokb.pipeline import run_failures, run_search
from videokb.storage import init_db, upsert_item


def _cfg(tmp_path):
    return Config(data_dir=tmp_path, archive_dir=tmp_path / "archive", vault_dir=tmp_path / "vault", db_path=tmp_path / "t.db")


def _seed(conn):
    upsert_item(conn, {"platform": "douyin", "platform_id": "1", "title": "RAG 实战", "author": "示例作者", "category": "AI与大模型", "tags_json": json.dumps(["RAG", "检索"])})
    upsert_item(conn, {"platform": "youtube", "platform_id": "2", "title": "Agent 入门", "author": "博主", "category": "AI工具与Agent", "tags_json": json.dumps(["Agent"])})
    upsert_item(conn, {"platform": "youtube", "platform_id": "3", "title": "RAG 进阶", "author": "示例作者", "category": "AI与大模型", "asr_status": "failed", "error": "下载失败"})


def test_run_search_keyword(tmp_path):
    cfg = _cfg(tmp_path)
    conn = init_db(cfg.db_path)
    _seed(conn)
    conn.close()
    assert len(run_search(cfg, "RAG")) == 2


def test_run_search_filter_platform_category(tmp_path):
    cfg = _cfg(tmp_path)
    conn = init_db(cfg.db_path)
    _seed(conn)
    conn.close()
    rows = run_search(cfg, None, platform="youtube", category="AI工具与Agent")
    assert len(rows) == 1 and rows[0]["platform_id"] == "2"


def test_run_search_tag(tmp_path):
    cfg = _cfg(tmp_path)
    conn = init_db(cfg.db_path)
    _seed(conn)
    conn.close()
    assert len(run_search(cfg, None, tag="Agent")) == 1


def test_run_failures(tmp_path):
    cfg = _cfg(tmp_path)
    conn = init_db(cfg.db_path)
    _seed(conn)
    conn.close()
    rows = run_failures(cfg)
    assert len(rows) == 1 and rows[0]["platform_id"] == "3"


def test_incremental_no_source_does_not_crash(tmp_path):
    from videokb.pipeline import run_incremental

    cfg = Config(data_dir=tmp_path, archive_dir=tmp_path / "archive", vault_dir=tmp_path / "vault", db_path=tmp_path / "t.db")
    conn = init_db(cfg.db_path)
    srt = tmp_path / "archive" / "transcripts" / "vid1.srt"
    srt.parent.mkdir(parents=True, exist_ok=True)
    srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nhello", encoding="utf-8")
    upsert_item(conn, {"platform": "youtube", "platform_id": "vid1", "title": "T", "asr_status": "done", "note_status": "pending", "transcript_path": str(srt)})
    conn.close()

    class _NoopAdapter:
        def collect(self, source, source_type="manual"):
            return []  # YouTube/Bilibili 无 source 时安全返回空
        def download(self, item, dest_dir):
            raise AssertionError("不应下载")
        def fetch_subtitles(self, item, dest_dir):
            raise AssertionError("不应取字幕")

    class _MockProvider:
        name = "mock"
        def structured_json(self, messages, *, temperature=0.2):
            return {"category": "AI与大模型", "tags": ["RAG"], "one_line_takeaway": "s", "core_points": ["p"], "actionable_steps_or_code": "c", "structured_notes": "n", "further_study": ["q"]}
        def chat(self, messages, *, temperature=0.2, response_format=None):
            return "MOC"

    stats = run_incremental(cfg, platform="youtube", source=None, adapter=_NoopAdapter(), provider=_MockProvider(), transcriber=None, limit=5)
    assert stats["notes"] == 1


def test_analyze_partial_failure_and_redaction(tmp_path):
    import sqlite3

    from videokb.pipeline import run_incremental

    cfg = Config(data_dir=tmp_path, archive_dir=tmp_path / "archive", vault_dir=tmp_path / "vault", db_path=tmp_path / "t.db")
    conn = init_db(cfg.db_path)
    srt_dir = tmp_path / "archive" / "transcripts"
    srt_dir.mkdir(parents=True, exist_ok=True)
    for i in ("1", "2", "3"):
        srt = srt_dir / f"v{i}.srt"
        srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nhello", encoding="utf-8")
        upsert_item(conn, {"platform": "youtube", "platform_id": f"v{i}", "title": f"T{i}", "asr_status": "done", "note_status": "pending", "transcript_path": str(srt)})
    conn.close()

    class _MockProvider:
        name = "mock"
        def __init__(self):
            self.calls = 0
        def structured_json(self, messages, *, temperature=0.2):
            self.calls += 1
            if self.calls == 2:
                raise RuntimeError("sk-" + "test1234567890abcdef" + " cookie=" + "secret123")
            return {"category": "AI与大模型", "tags": ["RAG"], "one_line_takeaway": "s", "core_points": ["p"], "actionable_steps_or_code": "c", "structured_notes": "n", "further_study": ["q"]}
        def chat(self, messages, *, temperature=0.2, response_format=None):
            return "MOC"

    class _NoopAdapter:
        def collect(self, source, source_type="manual"):
            return []
        def download(self, item, dest_dir):
            return item
        def fetch_subtitles(self, item, dest_dir):
            return None

    stats = run_incremental(cfg, platform="youtube", source=None, adapter=_NoopAdapter(), provider=_MockProvider(), transcriber=None, limit=10)
    assert stats["notes"] == 2

    conn = sqlite3.connect(str(cfg.db_path))
    rows = {r[1]: r for r in conn.execute("SELECT platform, platform_id, note_status, error FROM items").fetchall()}
    assert rows["v1"][2] == "done"
    assert rows["v2"][2] == "failed"
    assert rows["v3"][2] == "done"
    err = rows["v2"][3] or ""
    assert "***" in err
    assert "test1234567890abcdef" not in err
    assert "secret123" not in err
    conn.close()


def test_run_retry_resets_failed(tmp_path):
    import sqlite3

    from videokb.pipeline import run_retry

    cfg = Config(data_dir=tmp_path, archive_dir=tmp_path / "archive", vault_dir=tmp_path / "vault", db_path=tmp_path / "t.db")
    conn = init_db(cfg.db_path)
    upsert_item(conn, {"platform": "youtube", "platform_id": "v1", "asr_status": "failed", "note_status": "pending", "error": "boom"})
    upsert_item(conn, {"platform": "youtube", "platform_id": "v2", "asr_status": "done", "note_status": "failed", "error": "x"})
    conn.close()

    n = run_retry(cfg, platform="youtube", stage="all")
    assert n == 2

    conn = sqlite3.connect(str(cfg.db_path))
    rows = {r[1]: r for r in conn.execute("SELECT platform, platform_id, asr_status, note_status, error FROM items").fetchall()}
    assert rows["v1"][2] == "pending" and rows["v1"][4] == ""
    assert rows["v2"][3] == "pending" and rows["v2"][4] == ""
    conn.close()


def test_detect_platform():
    from videokb.pipeline import detect_platform

    assert detect_platform("https://www.youtube.com/watch?v=abc") == "youtube"
    assert detect_platform("https://youtu.be/abc") == "youtube"
    assert detect_platform("https://www.bilibili.com/video/BV1xx") == "bilibili"
    assert detect_platform("https://www.douyin.com/video/123") == "douyin"


def test_run_topics_aggregates(tmp_path):
    from videokb.pipeline import run_topics

    cfg = Config(data_dir=tmp_path, archive_dir=tmp_path / "archive", vault_dir=tmp_path / "vault", db_path=tmp_path / "t.db")
    conn = init_db(cfg.db_path)
    upsert_item(conn, {"platform": "youtube", "platform_id": "1", "tags_json": json.dumps(["视频知识库", "youtube", "RAG", "检索"])})
    upsert_item(conn, {"platform": "youtube", "platform_id": "2", "tags_json": json.dumps(["视频知识库", "youtube", "RAG"])})
    upsert_item(conn, {"platform": "youtube", "platform_id": "3", "tags_json": json.dumps(["视频知识库", "youtube", "Agent"])})
    conn.close()

    topics = run_topics(cfg, min_notes=2)
    assert ("RAG", 2) in topics
    assert ("Agent", 1) not in topics


def _mock_provider(category="AI与大模型"):
    class _P:
        name = "mock"
        def structured_json(self, messages, *, temperature=0.2):
            return {"category": category, "tags": ["RAG"], "one_line_takeaway": "s", "core_points": ["p"], "actionable_steps_or_code": "c", "structured_notes": "n", "further_study": ["q"]}
        def chat(self, messages, *, temperature=0.2, response_format=None, model=None):
            return "MOC"
    return _P()


def _noop_adapter():
    class _A:
        def collect(self, source, source_type="favorite"):
            return []
        def download(self, item, dest_dir):
            return item
        def fetch_subtitles(self, item, dest_dir):
            return None
    return _A()


def _seed_pending(cfg, platform_id, title):
    srt = cfg.archive_dir / "transcripts" / f"{platform_id}.srt"
    srt.parent.mkdir(parents=True, exist_ok=True)
    srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nhi", encoding="utf-8")
    conn = init_db(cfg.db_path)
    upsert_item(conn, {"platform": "youtube", "platform_id": platform_id, "title": title, "asr_status": "done", "note_status": "pending", "transcript_path": str(srt)})
    conn.close()


def test_analyze_marks_done_only_on_success(tmp_path):
    import sqlite3
    from videokb.pipeline import run_incremental

    cfg = _cfg(tmp_path)
    _seed_pending(cfg, "v1", "标题A")
    _seed_pending(cfg, "v2", "标题B")

    # 预置 v2 的锁定笔记（manual_lock: true）
    lock_note = cfg.vault_dir / "00-Inbox-待复核" / "锁定的笔记_v2.md"
    lock_note.parent.mkdir(parents=True, exist_ok=True)
    lock_note.write_text('---\nplatform: "youtube"\nplatform_id: "v2"\ntitle: "标题B"\nmanual_lock: true\n---\n', encoding="utf-8")
    lock_before = lock_note.read_text(encoding="utf-8")

    stats = run_incremental(cfg, platform="youtube", source=None, adapter=_noop_adapter(), provider=_mock_provider(), transcriber=None, limit=10)
    assert stats["notes"] == 1  # 只有 v1 成功

    conn = sqlite3.connect(str(cfg.db_path))
    rows = {r[1]: r for r in conn.execute("SELECT platform, platform_id, note_status, error FROM items").fetchall()}
    assert rows["v1"][2] == "done"
    assert rows["v2"][2] == "failed"  # 被锁跳过 → 不 done
    assert "跳过写入" in (rows["v2"][3] or "")
    conn.close()

    # 锁定笔记内容未被覆盖
    assert lock_note.read_text(encoding="utf-8") == lock_before


def test_analyze_write_exception_marks_failed(tmp_path, monkeypatch):
    import sqlite3
    import videokb.pipeline as pl
    from videokb.pipeline import run_incremental

    cfg = _cfg(tmp_path)
    _seed_pending(cfg, "v1", "标题")

    def _boom(*a, **k):
        raise RuntimeError("磁盘写入失败")

    monkeypatch.setattr(pl, "write_note_safely", _boom)

    stats = run_incremental(cfg, platform="youtube", source=None, adapter=_noop_adapter(), provider=_mock_provider(), transcriber=None, limit=10)
    assert stats["notes"] == 0

    conn = sqlite3.connect(str(cfg.db_path))
    row = conn.execute("SELECT note_status, error FROM items WHERE platform='youtube' AND platform_id='v1'").fetchone()
    assert row[0] == "failed"
    assert "磁盘写入失败" in row[1]
    conn.close()


def test_note_relocated_by_identity(tmp_path):
    from videokb.pipeline import run_incremental, run_reanalyze

    cfg = _cfg(tmp_path)
    _seed_pending(cfg, "v1", "原始标题")
    run_incremental(cfg, platform="youtube", source=None, adapter=_noop_adapter(), provider=_mock_provider(), transcriber=None, limit=10)

    original = cfg.vault_dir / "01-AI与大模型" / "原始标题_v1.md"
    moved = cfg.vault_dir / "03-Python与开发" / "改名后_v1.md"
    moved.parent.mkdir(parents=True, exist_ok=True)
    original.rename(moved)  # 模拟用户移动 + 重命名

    # 重新生成：应更新 moved 笔记，而非在旧目录新建
    run_reanalyze(cfg, "youtube", platform_id="v1", provider=_mock_provider("AI工具与Agent"), limit=10)

    assert not original.exists()  # 旧路径没有重复文件
    assert moved.exists()  # 移动后的笔记仍在
    # 只有一份同身份笔记
    from videokb.knowledge import build_identity_map
    m = build_identity_map(cfg.vault_dir)
    assert len(m.get(("youtube", "v1"), [])) == 1


def test_note_identity_conflict(tmp_path):
    import sqlite3
    from videokb.pipeline import run_incremental

    cfg = _cfg(tmp_path)
    _seed_pending(cfg, "v1", "标题")

    # 手动造两个同身份笔记
    for i, folder in enumerate(("01-AI与大模型", "02-AI工具与Agent")):
        p = cfg.vault_dir / folder / f"笔记{i}_v1.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f'---\nplatform: "youtube"\nplatform_id: "v1"\ntitle: "标题"\n---\n', encoding="utf-8")

    stats = run_incremental(cfg, platform="youtube", source=None, adapter=_noop_adapter(), provider=_mock_provider(), transcriber=None, limit=10)
    assert stats["notes"] == 0

    conn = sqlite3.connect(str(cfg.db_path))
    row = conn.execute("SELECT note_status, error FROM items WHERE platform='youtube' AND platform_id='v1'").fetchone()
    assert row[0] == "failed"
    assert "冲突" in row[1]
    conn.close()


def test_run_incremental_passes_none_to_collect(tmp_path):
    from videokb.pipeline import run_incremental

    calls = []

    class _RecAdapter:
        def collect(self, source, source_type="favorite"):
            calls.append(source)
            return []
        def download(self, item, dest_dir):
            return item
        def fetch_subtitles(self, item, dest_dir):
            return None

    class _MockProvider:
        name = "mock"
        def structured_json(self, messages, *, temperature=0.2):
            return {}
        def chat(self, messages, *, temperature=0.2, response_format=None, model=None):
            return ""

    cfg = Config(data_dir=tmp_path, archive_dir=tmp_path / "archive", vault_dir=tmp_path / "vault", db_path=tmp_path / "t.db")
    run_incremental(cfg, platform="douyin", source=None, adapter=_RecAdapter(), provider=_MockProvider(), transcriber=None)
    assert calls == [None]
