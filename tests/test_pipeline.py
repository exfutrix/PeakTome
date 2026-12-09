import json

import pytest

from peaktome.config import Config
from peaktome.pipeline import run_failures, run_search
from peaktome.storage import init_db, upsert_item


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
    from peaktome.pipeline import run_incremental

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

    from peaktome.pipeline import run_incremental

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

    from peaktome.pipeline import run_retry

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
    from peaktome.pipeline import detect_platform

    assert detect_platform("https://www.youtube.com/watch?v=abc") == "youtube"
    assert detect_platform("https://youtu.be/abc") == "youtube"
    assert detect_platform("https://www.bilibili.com/video/BV1xx") == "bilibili"
    assert detect_platform("https://www.douyin.com/video/123") == "douyin"


def test_run_topics_aggregates(tmp_path):
    from peaktome.pipeline import run_topics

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
    from peaktome.pipeline import run_incremental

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
    import peaktome.pipeline as pl
    from peaktome.pipeline import run_incremental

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
    from peaktome.pipeline import run_incremental, run_reanalyze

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
    from peaktome.knowledge import build_identity_map
    m = build_identity_map(cfg.vault_dir)
    assert len(m.get(("youtube", "v1"), [])) == 1


def test_note_identity_conflict(tmp_path):
    import sqlite3
    from peaktome.pipeline import run_incremental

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
    from peaktome.pipeline import run_incremental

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


# ---- Batch 2.2-B：F-02 reanalyze 范围控制与 Checkpoint 隔离 ----


def test_f02_reanalyze_batch_limit_only_touches_first_n_and_preserves_other_checkpoints(tmp_path):
    """F-02: 批量 reanalyze --limit N 仅重置并重跑前 N 条，绝不改动其余记录状态或清空其余 Checkpoint。"""
    import sqlite3
    from peaktome.ai.checkpoint import checkpoint_path
    from peaktome.pipeline import run_incremental, run_reanalyze

    cfg = _cfg(tmp_path)
    for i in range(1, 6):
        _seed_pending(cfg, f"v{i}", f"视频{i}")

    stats = run_incremental(cfg, platform="youtube", source=None, adapter=_noop_adapter(), provider=_mock_provider(), transcriber=None, limit=10)
    assert stats["notes"] == 5

    cache_dir = cfg.archive_dir / "analysis_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cp_files = {}
    for i in range(1, 6):
        cp = checkpoint_path(cache_dir, "youtube", f"v{i}")
        cp.write_text(json.dumps({"marker": f"cp_{i}"}), encoding="utf-8")
        cp_files[f"v{i}"] = cp

    seen_prompts: list[str] = []

    class _CountingProvider:
        name = "mock"

        def structured_json(self, messages, *, temperature=0.2):
            seen_prompts.append(messages[-1]["content"])
            return {
                "category": "AI与大模型",
                "tags": ["RAG"],
                "one_line_takeaway": "reanalyzed",
                "core_points": ["p2"],
                "actionable_steps_or_code": "c2",
                "structured_notes": "n2",
                "further_study": ["q2"],
            }

        def chat(self, messages, *, temperature=0.2, response_format=None, model=None):
            return "MOC"

    n = run_reanalyze(cfg, "youtube", platform_id=None, provider=_CountingProvider(), limit=2)
    assert n == 2
    assert len(seen_prompts) == 2

    conn = sqlite3.connect(str(cfg.db_path))
    rows = {r[0]: r[1] for r in conn.execute("SELECT platform_id, note_status FROM items ORDER BY rowid").fetchall()}
    conn.close()
    assert rows == {"v1": "done", "v2": "done", "v3": "done", "v4": "done", "v5": "done"}

    # 仅 v1/v2 的 Checkpoint 被清理，v3/v4/v5 的 Checkpoint 完整保留
    assert not cp_files["v1"].exists()
    assert not cp_files["v2"].exists()
    assert cp_files["v3"].exists() and "cp_3" in cp_files["v3"].read_text(encoding="utf-8")
    assert cp_files["v4"].exists() and "cp_4" in cp_files["v4"].read_text(encoding="utf-8")
    assert cp_files["v5"].exists() and "cp_5" in cp_files["v5"].read_text(encoding="utf-8")


def test_f02_reanalyze_single_id_isolated_from_other_pending_done_and_failed(tmp_path):
    """F-02: 指定单 ID 重跑时，即使库内存在其他 pending/done/failed 记录，仅处理目标 ID 且不触碰任何其他记录与缓存。"""
    import sqlite3
    from peaktome.ai.checkpoint import checkpoint_path
    from peaktome.pipeline import run_incremental, run_reanalyze

    cfg = _cfg(tmp_path)
    # 前 3 条保持 pending，第 4 条为 failed，第 5 条为目标 done，第 6 条为未完成 ASR
    for pid, title in (("p1", "待处理1"), ("p2", "待处理2"), ("p3", "待处理3"), ("f1", "失败项"), ("target", "目标视频")):
        _seed_pending(cfg, pid, title)

    conn = init_db(cfg.db_path)
    conn.execute("UPDATE items SET note_status='failed', error='旧错' WHERE platform_id='f1'")
    upsert_item(conn, {"platform": "youtube", "platform_id": "asr_pending", "title": "未转写", "asr_status": "pending", "note_status": "pending"})
    conn.commit()
    conn.close()

    # 先只把 target 跑成 done
    conn = init_db(cfg.db_path)
    conn.execute("UPDATE items SET note_status='done' WHERE platform_id='target'")
    conn.commit()
    conn.close()

    cache_dir = cfg.archive_dir / "analysis_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    for pid in ("p1", "p2", "p3", "f1", "target"):
        checkpoint_path(cache_dir, "youtube", pid).write_text(f'{{"id":"{pid}"}}', encoding="utf-8")

    called: list[str] = []

    class _TargetCheckProvider:
        name = "mock"

        def structured_json(self, messages, *, temperature=0.2):
            called.append(messages[-1]["content"])
            return {
                "category": "AI与大模型",
                "tags": ["RAG"],
                "one_line_takeaway": "target_only",
                "core_points": ["p"],
                "actionable_steps_or_code": "c",
                "structured_notes": "n",
                "further_study": ["q"],
            }

        def chat(self, messages, *, temperature=0.2, response_format=None, model=None):
            return "MOC"

    # 即使 limit=1 且 target 排在 3 条 pending 之后，也必须精准只处理 target
    n = run_reanalyze(cfg, "youtube", platform_id="target", provider=_TargetCheckProvider(), limit=1)
    assert n == 1
    assert len(called) == 1
    assert "目标视频" in called[0]

    conn = sqlite3.connect(str(cfg.db_path))
    rows = {r[0]: (r[1], r[2], r[3]) for r in conn.execute("SELECT platform_id, asr_status, note_status, error FROM items").fetchall()}
    conn.close()
    assert rows["p1"] == ("done", "pending", "")
    assert rows["p2"] == ("done", "pending", "")
    assert rows["p3"] == ("done", "pending", "")
    assert rows["f1"] == ("done", "failed", "旧错")
    assert rows["target"] == ("done", "done", "")
    assert rows["asr_pending"] == ("pending", "pending", "")

    # 仅 target 的 Checkpoint 被清理，其余全部保留
    assert not checkpoint_path(cache_dir, "youtube", "target").exists()
    for pid in ("p1", "p2", "p3", "f1"):
        assert checkpoint_path(cache_dir, "youtube", pid).exists()

    # 不存在的 ID、asr 未完成的 ID、limit<=0 均应 0 调用且无副作用
    assert run_reanalyze(cfg, "youtube", platform_id="missing_id", provider=_TargetCheckProvider(), limit=5) == 0
    assert run_reanalyze(cfg, "youtube", platform_id="asr_pending", provider=_TargetCheckProvider(), limit=5) == 0
    assert run_reanalyze(cfg, "youtube", platform_id=None, provider=_TargetCheckProvider(), limit=0) == 0
    assert len(called) == 1


def test_f02_reanalyze_mixed_statuses_respects_limit(tmp_path):
    """F-02: pending / done / failed 混合状态下批量 reanalyze --limit 2 只影响前 2 条符合条件记录。"""
    import sqlite3
    from peaktome.pipeline import run_reanalyze

    cfg = _cfg(tmp_path)
    for pid in ("m_pending", "m_failed", "m_done", "m_tail_failed"):
        _seed_pending(cfg, pid, f"标题_{pid}")

    conn = init_db(cfg.db_path)
    conn.execute("UPDATE items SET note_status='failed', error='e1' WHERE platform_id='m_failed'")
    conn.execute("UPDATE items SET note_status='done' WHERE platform_id='m_done'")
    conn.execute("UPDATE items SET note_status='failed', error='e2' WHERE platform_id='m_tail_failed'")
    conn.commit()
    conn.close()

    n = run_reanalyze(cfg, "youtube", platform_id=None, provider=_mock_provider(), limit=2)
    assert n == 2

    conn = sqlite3.connect(str(cfg.db_path))
    rows = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT platform_id, note_status, error FROM items").fetchall()}
    conn.close()
    assert rows["m_pending"] == ("done", "")
    assert rows["m_failed"] == ("done", "")
    # 后两条未被触碰
    assert rows["m_done"] == ("done", "")
    assert rows["m_tail_failed"] == ("failed", "e2")


# ---- Batch 2.2-C：F-04 逐字稿 Fail-Closed 与 F-06 LLM 付费前资格预检 ----


@pytest.mark.parametrize(
    "case_name,setup_mode,raw_text",
    [
        ("missing_path_empty_str", "empty_path", ""),
        ("missing_file_on_disk", "missing_file", ""),
        ("empty_file", "write", ""),
        ("whitespace_and_bom_only", "write", "\ufeff   \r\n\t  \n"),
        ("srt_timestamps_only", "write", "1\n00:00:01,000 --> 00:00:03,000\n\n2\n00:00:04,000 --> 00:00:06,000\n   \n"),
        ("vtt_header_and_empty_cues", "write", "WEBVTT\nKind: captions\nLanguage: zh-CN\n\nNOTE 注释块\n说明文字\n\n00:00:01.000 --> 00:00:02.000\n<b>   </b>\n"),
        ("punctuation_only", "write", "1\n00:00:01,000 --> 00:00:02,000\n... --- !!!\n"),
    ],
)
def test_f04_missing_or_invalid_transcript_fails_closed_without_llm(tmp_path, case_name, setup_mode, raw_text):
    """F-04: 逐字稿缺失、为空或仅含无效时间轴/标记时，0 次 LLM 调用、不写空笔记、不标 done 并记录清晰失败原因。"""
    import sqlite3
    from peaktome.pipeline import run_incremental

    cfg = _cfg(tmp_path)
    if setup_mode == "empty_path":
        t_path = ""
    elif setup_mode == "missing_file":
        t_path = str(cfg.archive_dir / "transcripts" / f"{case_name}_missing.srt")
    else:
        p = cfg.archive_dir / "transcripts" / f"{case_name}.srt"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(raw_text, encoding="utf-8")
        t_path = str(p)

    conn = init_db(cfg.db_path)
    upsert_item(
        conn,
        {
            "platform": "youtube",
            "platform_id": f"bad_{case_name[:12]}",
            "title": f"测试_{case_name}",
            "asr_status": "done",
            "note_status": "pending",
            "transcript_path": t_path,
        },
    )
    conn.close()

    calls = 0

    class _MustNotCallProvider:
        name = "mock"

        def structured_json(self, messages, *, temperature=0.2):
            nonlocal calls
            calls += 1
            raise AssertionError("逐字稿无效时绝不应调用 LLM")

        def chat(self, messages, *, temperature=0.2, response_format=None, model=None):
            nonlocal calls
            calls += 1
            raise AssertionError("绝不应调用 LLM")

    stats = run_incremental(cfg, platform="youtube", source=None, adapter=_noop_adapter(), provider=_MustNotCallProvider(), transcriber=None, limit=5)
    assert stats["notes"] == 0
    assert calls == 0
    assert list(cfg.vault_dir.rglob("*.md")) == []

    conn = sqlite3.connect(str(cfg.db_path))
    row = conn.execute("SELECT note_status, note_path, error FROM items").fetchone()
    conn.close()
    assert row[0] == "failed"
    assert row[1] == ""
    assert "逐字稿" in row[2]


def test_f04_generate_note_api_rejects_empty_and_timestamp_only_transcript():
    """F-04: 直接调用 generate_note() API 遇到空或仅含时间轴的逐字稿时，立即抛出 EmptyTranscriptError 且 0 次 LLM 调用。"""
    from peaktome.ai.notes import EmptyTranscriptError, generate_note
    from peaktome.models import Platform, VideoRecord

    item = VideoRecord(platform=Platform.YOUTUBE, platform_id="api_empty", title="空逐字稿API测试")
    calls = 0

    class _SpyProvider:
        name = "mock"

        def structured_json(self, messages, *, temperature=0.2):
            nonlocal calls
            calls += 1
            return {}

    for bad in (
        "",
        "   \n",
        "1\n00:00:01,000 --> 00:00:02,000\n\n",
        "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n   ",
        "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n<00:00:01.200><c> </c><00:00:01.500>\n",
        "1\n00:00:01,000 --> 00:00:02,000\n___\n",
    ):
        with pytest.raises(EmptyTranscriptError):
            generate_note(item, bad, _SpyProvider())
    assert calls == 0

    # 非 VTT 的普通文本或 SRT 字幕若以 "Note ..." / "Style" / "Language: ..." 开头，不得误判为空
    from peaktome.ai.notes import validate_transcript_text

    assert validate_transcript_text("Note that Python 3.12 improves performance significantly.")[0] is True
    assert validate_transcript_text("1\n00:00:00,000 --> 00:00:03,000\nNote how fast this runs\n")[0] is True
    assert validate_transcript_text("Language: English is widely used in papers.")[0] is True


def test_f06_pre_llm_eligibility_skips_paid_calls_for_locked_exists_conflict_and_unindexed_target(tmp_path):
    """F-06: manual_lock / skipped_exists / identity_conflict / 无身份碰撞文件均在 LLM 前被拦，0 次调用且保留 Checkpoint。"""
    import sqlite3
    from peaktome.ai.checkpoint import checkpoint_path
    from peaktome.pipeline import run_incremental

    cfg = _cfg(tmp_path)
    cache_dir = cfg.archive_dir / "analysis_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    # 1. manual_lock（identity_map 命中）
    _seed_pending(cfg, "v_lock", "锁定视频")
    p_lock = cfg.vault_dir / "01-AI与大模型" / "任意名字.md"
    p_lock.parent.mkdir(parents=True, exist_ok=True)
    p_lock.write_text('---\nplatform: youtube\nplatform_id: v_lock\nmanual_lock: true\n---\n<!-- AI-SYNC-START -->\n旧\n<!-- AI-SYNC-END -->\n', encoding="utf-8")
    cp_lock = checkpoint_path(cache_dir, "youtube", "v_lock")
    cp_lock.write_text('{"keep": true}', encoding="utf-8")

    # 2. 已存在且 allow_update=False（identity_map 命中）
    _seed_pending(cfg, "v_exists", "已存在视频")
    p_ex = cfg.vault_dir / "01-AI与大模型" / "已存在.md"
    p_ex.write_text('---\nplatform: youtube\nplatform_id: v_exists\nmanual_lock: false\n---\n<!-- AI-SYNC-START -->\n旧\n<!-- AI-SYNC-END -->\n', encoding="utf-8")

    # 3. 身份冲突（2 份同身份）
    _seed_pending(cfg, "v_dup", "冲突视频")
    for idx in (1, 2):
        (cfg.vault_dir / "01-AI与大模型" / f"dup_{idx}.md").write_text(
            '---\nplatform: youtube\nplatform_id: v_dup\nmanual_lock: false\n---\n<!-- AI-SYNC-START -->\n旧\n<!-- AI-SYNC-END -->\n',
            encoding="utf-8",
        )

    # 4. identity_map 无命中，但精确默认目标路径上已存在无身份（或不同身份）的锁定/碰撞笔记
    _seed_pending(cfg, "v_col1", "撞名视频")
    p_col = cfg.vault_dir / "01-AI与大模型" / "撞名视频_v_col1.md"
    p_col.write_text("# 纯手工笔记无 Frontmatter\n<!-- AI-SYNC-START -->\n手工\n<!-- AI-SYNC-END -->\n", encoding="utf-8")

    calls = 0

    class _ZeroCallProvider:
        name = "mock"

        def structured_json(self, messages, *, temperature=0.2):
            nonlocal calls
            calls += 1
            raise AssertionError("预检拦截后绝不应产生 LLM 调用")

        def chat(self, messages, *, temperature=0.2, response_format=None, model=None):
            nonlocal calls
            calls += 1
            raise AssertionError("绝不应产生 LLM 调用")

    stats = run_incremental(cfg, platform="youtube", source=None, adapter=_noop_adapter(), provider=_ZeroCallProvider(), transcriber=None, allow_update=False, limit=10)
    assert stats["notes"] == 0
    assert calls == 0
    assert cp_lock.exists()  # 跳过写入必须保留 Checkpoint

    # 即使开启 allow_update=True，manual_lock / 身份冲突 / 无身份目标仍必须 0 次调用拦截
    conn = init_db(cfg.db_path)
    conn.execute("UPDATE items SET note_status='pending', error='' WHERE platform_id IN ('v_lock', 'v_dup', 'v_col1')")
    conn.commit()
    conn.close()
    stats2 = run_incremental(cfg, platform="youtube", source=None, adapter=_noop_adapter(), provider=_ZeroCallProvider(), transcriber=None, allow_update=True, limit=10)
    assert stats2["notes"] == 0
    assert calls == 0
    assert cp_lock.exists()

    conn = sqlite3.connect(str(cfg.db_path))
    errs = {r[0]: r[1] for r in conn.execute("SELECT platform_id, error FROM items").fetchall()}
    conn.close()
    assert "skipped_locked" in errs["v_lock"]
    assert "冲突" in errs["v_dup"]
    assert "skipped_invalid_identity" in errs["v_col1"]


def test_f06_final_write_still_protects_against_toctou_lock_during_llm(tmp_path):
    """F-06: 即使预检时笔记未锁定，在 LLM 执行中途被用户改为 manual_lock: true，最终写入仍必须 fail-closed 拦截。"""
    import sqlite3
    from peaktome.pipeline import run_incremental

    cfg = _cfg(tmp_path)
    _seed_pending(cfg, "v_toctou", "并发改锁测试")
    note = cfg.vault_dir / "01-AI与大模型" / "并发改锁测试_v_toctou.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    initial_md = (
        "---\nplatform: youtube\nplatform_id: v_toctou\nmanual_lock: false\n---\n"
        "<!-- AI-SYNC-START -->\n旧AI\n<!-- AI-SYNC-END -->\n用户批注\n"
    )
    note.write_text(initial_md, encoding="utf-8")

    class _ToctouProvider:
        name = "mock"

        def structured_json(self, messages, *, temperature=0.2):
            # 模拟 LLM 执行期间用户给笔记加上了 manual_lock: true
            note.write_text(initial_md.replace("manual_lock: false", "manual_lock: true"), encoding="utf-8")
            return {
                "category": "AI与大模型",
                "tags": ["RAG"],
                "one_line_takeaway": "新AI",
                "core_points": ["p"],
                "actionable_steps_or_code": "c",
                "structured_notes": "n",
                "further_study": ["q"],
            }

        def chat(self, messages, *, temperature=0.2, response_format=None, model=None):
            return "MOC"

    stats = run_incremental(cfg, platform="youtube", source=None, adapter=_noop_adapter(), provider=_ToctouProvider(), transcriber=None, allow_update=True, limit=5)
    assert stats["notes"] == 0
    assert "旧AI" in note.read_text(encoding="utf-8")
    assert "新AI" not in note.read_text(encoding="utf-8")

    conn = sqlite3.connect(str(cfg.db_path))
    row = conn.execute("SELECT note_status, error FROM items WHERE platform_id='v_toctou'").fetchone()
    conn.close()
    assert row[0] == "failed"
    assert "skipped_locked" in row[1]


# ---- Batch 2.2-D：F-03 ASR 期间不持 SQLite 写锁 & F-19 游标物化 ----


def test_f03_sqlite_write_lock_released_before_asr_allows_concurrent_writer(tmp_path):
    """F-03: adapter.download() 更新路径后必须立即 commit，确保长时间 ASR 期间其他连接可立即写入 SQLite。"""
    import sqlite3
    from pathlib import Path
    from peaktome.pipeline import run_incremental

    cfg = _cfg(tmp_path)
    conn = init_db(cfg.db_path)
    upsert_item(conn, {"platform": "youtube", "platform_id": "yt_lock_test", "title": "并发写锁测试", "asr_status": "pending", "note_status": "pending"})
    conn.close()

    concurrent_write_ok = {"ok": False}

    class _DownloadAdapter:
        def collect(self, source, source_type="favorite"):
            return []

        def download(self, item, dest_dir: Path):
            dest_dir.mkdir(parents=True, exist_ok=True)
            audio = dest_dir / f"{item.platform_id}.audio.m4a"
            audio.write_bytes(b"fake-audio")
            item.audio_path = str(audio)
            return item

        def fetch_subtitles(self, item, dest_dir):
            return None

    class _AsrConcurrencyCheckTranscriber:
        def transcribe(self, media_path: Path, *, language: str = "auto", out_dir: Path) -> Path:
            # 在 ASR 执行期间，使用独立连接 + 短超时执行 BEGIN IMMEDIATE 写事务；
            # 若主流程仍持有未提交写事务，此处必然抛 OperationalError: database is locked。
            other = sqlite3.connect(str(cfg.db_path), timeout=0.3)
            try:
                other.execute("PRAGMA busy_timeout=300;")
                other.execute("BEGIN IMMEDIATE")
                other.execute(
                    "INSERT INTO items (platform, platform_id, title) VALUES (?, ?, ?)",
                    ("bilibili", "concurrent_peer", "并发入库"),
                )
                other.commit()
                # 同时确认主流程下载写入的 audio_path 已经对外可见（已提交）
                ap = other.execute("SELECT audio_path FROM items WHERE platform_id='yt_lock_test'").fetchone()[0]
                assert ap.endswith("yt_lock_test.audio.m4a")
                concurrent_write_ok["ok"] = True
            finally:
                other.close()

            srt = out_dir / "yt_lock_test.srt"
            srt.write_text("1\n00:00:01,000 --> 00:00:02,000\n正常转写文本\n", encoding="utf-8")
            return srt

    stats = run_incremental(
        cfg,
        platform="youtube",
        source=None,
        adapter=_DownloadAdapter(),
        transcriber=_AsrConcurrencyCheckTranscriber(),
        provider=_mock_provider(),
        limit=5,
    )
    assert concurrent_write_ok["ok"] is True
    assert stats["transcribed"] == 1
    assert stats["notes"] == 1


def test_f19_materialized_cursors_clean_across_commits_rollbacks_and_wal_checkpoint(tmp_path):
    """F-19: 物化游标后跨 commit/rollback 多条批量处理保持一致，且完成后 WAL 可顺利 TRUNCATE checkpoint。"""
    import sqlite3
    from peaktome.pipeline import run_incremental

    cfg = _cfg(tmp_path)
    for pid in ("c1", "c2", "c3"):
        _seed_pending(cfg, pid, f"物化游标_{pid}")

    class _FailMiddleProvider:
        name = "mock"

        def __init__(self):
            self.n = 0

        def structured_json(self, messages, *, temperature=0.2):
            self.n += 1
            if self.n == 2:
                raise RuntimeError("模拟中间项失败触发 rollback")
            return {
                "category": "AI与大模型",
                "tags": ["RAG"],
                "one_line_takeaway": "ok",
                "core_points": ["p"],
                "actionable_steps_or_code": "c",
                "structured_notes": "n",
                "further_study": ["q"],
            }

        def chat(self, messages, *, temperature=0.2, response_format=None, model=None):
            return "MOC"

    stats = run_incremental(
        cfg,
        platform="youtube",
        source=None,
        adapter=_noop_adapter(),
        provider=_FailMiddleProvider(),
        transcriber=None,
        limit=10,
    )
    assert stats["notes"] == 2

    conn = sqlite3.connect(str(cfg.db_path))
    rows = {r[0]: r[1] for r in conn.execute("SELECT platform_id, note_status FROM items").fetchall()}
    busy, _log_frames, _ckpt_frames = conn.execute("PRAGMA wal_checkpoint(TRUNCATE);").fetchone()
    conn.close()
    assert rows == {"c1": "done", "c2": "failed", "c3": "done"}
    assert busy == 0


def test_wave0c_empty_asr_never_marked_done_and_retry_asr_recovers(tmp_path):
    """Wave 0-C (NEW-P1-02): 空/无效 SRT 绝不标 asr_status='done'，且 retry --stage asr 可恢复。"""
    import sqlite3
    from pathlib import Path
    from peaktome.pipeline import run_incremental, run_retry

    cfg = _cfg(tmp_path)
    media = cfg.archive_dir / "media" / "sticky1.m4a"
    media.parent.mkdir(parents=True, exist_ok=True)
    media.write_bytes(b"fake-audio")

    # 预置磁盘 0 字节坏 .srt
    bad_srt = cfg.archive_dir / "transcripts" / "sticky1.srt"
    bad_srt.parent.mkdir(parents=True, exist_ok=True)
    bad_srt.write_bytes(b"")

    conn = init_db(cfg.db_path)
    upsert_item(conn, {
        "platform": "youtube",
        "platform_id": "sticky1",
        "title": "粘性死锁防御测试",
        "audio_path": str(media),
        "transcript_path": str(bad_srt),
        "asr_status": "pending",
        "note_status": "pending",
    })
    conn.close()

    class _FlakyTranscriber:
        def __init__(self):
            self.calls = 0

        def transcribe(self, media_path: Path, *, language: str = "auto", out_dir: Path) -> Path:
            self.calls += 1
            p = out_dir / "sticky1.srt"
            if self.calls == 1:
                # 首次模拟产出纯时间轴无效字幕
                p.write_text("1\n00:00:00,000 --> 00:00:02,000\n   \n", encoding="utf-8")
            else:
                p.write_text("1\n00:00:00,000 --> 00:00:05,000\n重试后正常转写文本\n", encoding="utf-8")
            return p

    tr = _FlakyTranscriber()
    stats1 = run_incremental(
        cfg, platform="youtube", source=None,
        adapter=_noop_adapter(), transcriber=tr, provider=_mock_provider(), limit=5,
    )
    assert stats1["transcribed"] == 0
    assert stats1["notes"] == 0
    conn = sqlite3.connect(str(cfg.db_path))
    row1 = conn.execute("SELECT asr_status, note_status, error FROM items WHERE platform_id='sticky1'").fetchone()
    conn.close()
    assert row1[0] == "failed"
    assert row1[1] == "pending"
    assert row1[2]

    # retry --stage asr 必须能命中并重置为 pending（无死锁）
    assert run_retry(cfg, platform="youtube", stage="asr") == 1
    stats2 = run_incremental(
        cfg, platform="youtube", source=None,
        adapter=_noop_adapter(), transcriber=tr, provider=_mock_provider(), limit=5,
    )
    assert tr.calls == 2
    assert stats2["transcribed"] == 1
    assert stats2["notes"] == 1
    conn = sqlite3.connect(str(cfg.db_path))
    row2 = conn.execute("SELECT asr_status, note_status, error FROM items WHERE platform_id='sticky1'").fetchone()
    conn.close()
    assert row2 == ("done", "done", "")


def test_wave0e_only_ids_empty_and_single_add_strict_isolation(tmp_path, monkeypatch):
    """Wave 0-E (NEW-P1-04): only_ids=[] 严格 0 处理；run_add 严格隔离历史队列；重复 URL 不误计导入数；iesdouyin 识别。"""
    import sqlite3
    from pathlib import Path
    import peaktome.pipeline as pl
    from peaktome.models import Platform, VideoRecord
    from peaktome.pipeline import detect_platform, run_add, run_incremental

    # 1) iesdouyin.com 识别为 douyin，并在 run_add 中拒绝 URL 导入
    assert detect_platform("https://www.iesdouyin.com/share/video/7000000000000000001/") == "douyin"
    cfg = _cfg(tmp_path)
    with pytest.raises(ValueError, match="抖音|URL"):
        run_add(cfg, "https://www.iesdouyin.com/share/video/7000000000000000001/")

    # 2) 预置 5 条历史 pending（3 条待 ASR + 2 条待 Note）
    conn = init_db(cfg.db_path)
    for idx in range(1, 4):
        upsert_item(conn, {
            "platform": "youtube",
            "platform_id": f"old_asr_{idx}",
            "title": f"历史待转写_{idx}",
            "asr_status": "pending",
            "note_status": "pending",
        })
    for idx in range(1, 3):
        srt_old = cfg.archive_dir / "transcripts" / f"old_note_{idx}.srt"
        srt_old.parent.mkdir(parents=True, exist_ok=True)
        srt_old.write_text("1\n00:00:00,000 --> 00:00:02,000\n历史待分析字幕内容\n", encoding="utf-8")
        upsert_item(conn, {
            "platform": "youtube",
            "platform_id": f"old_note_{idx}",
            "title": f"历史待笔记_{idx}",
            "asr_status": "done",
            "note_status": "pending",
            "transcript_path": str(srt_old),
        })
    conn.close()

    # 3) only_ids=[] 必须处理 0 条，绝不退化为全队列，也不需要 LLM_API_KEY
    class _ForbiddenAdapter:
        def collect(self, source, source_type="favorite"):
            raise AssertionError("only_ids=[] 时不应调用 collect")

        def download(self, item, dest_dir):
            raise AssertionError("only_ids=[] 时不应调用 download")

        def fetch_subtitles(self, item, dest_dir):
            raise AssertionError("only_ids=[] 时不应调用 fetch_subtitles")

    class _ForbiddenProvider:
        name = "forbidden"

        def structured_json(self, messages, *, temperature=0.2):
            raise AssertionError("only_ids=[] 时不应调用 LLM")

    zero_stats = run_incremental(
        cfg,
        platform="youtube",
        source=None,
        limit=10,
        only_ids=[],
        adapter=_ForbiddenAdapter(),
        provider=_ForbiddenProvider(),
    )
    assert zero_stats == {"collected": 0, "transcribed": 0, "notes": 0}

    # 4) 单条 run_add(limit=10) 仅处理新导入的 1 条，历史 5 条 100% 不被触碰
    downloaded_ids: list[str] = []
    llm_titles: list[str] = []

    class _ScopedYTAdapter:
        def collect(self, source, source_type="manual"):
            if not source:
                return []
            if "playlist" in source:
                return [
                    VideoRecord(platform=Platform.YOUTUBE, platform_id=f"pl_vid_{i}", title=f"列表视频{i}", url=f"https://www.youtube.com/watch?v=pl_vid_{i}")
                    for i in range(1, 6)
                ]
            return [
                VideoRecord(platform=Platform.YOUTUBE, platform_id="single_new_1", title="单条新视频", url=source)
            ]

        def fetch_subtitles(self, item, dest_dir: Path):
            p = dest_dir / "youtube" / f"{item.platform_id}.zh-CN.srt"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(f"1\n00:00:01,000 --> 00:00:03,000\n视频 {item.platform_id} 的官方字幕正文内容\n", encoding="utf-8")
            return p

        def download(self, item, dest_dir: Path):
            downloaded_ids.append(item.platform_id)
            return item

    class _TrackingProvider:
        name = "mock"

        def structured_json(self, messages, *, temperature=0.2):
            llm_titles.append(messages[-1]["content"])
            return {
                "category": "AI与大模型",
                "tags": ["RAG"],
                "one_line_takeaway": "ok",
                "core_points": ["p1"],
                "actionable_steps_or_code": "steps",
                "structured_notes": "notes",
                "further_study": ["q1"],
            }

        def chat(self, messages, *, temperature=0.2, response_format=None, model=None):
            return "MOC"

    monkeypatch.setattr(pl, "get_adapter", lambda _p: _ScopedYTAdapter())
    res_single = run_add(
        cfg,
        "https://www.youtube.com/watch?v=single_new_1",
        limit=10,
        provider=_TrackingProvider(),
    )
    assert res_single["platform"] == "youtube"
    assert res_single["imported"] == 1
    assert res_single["matched"] == 1
    assert res_single["transcribed"] == 1
    assert res_single["notes"] == 1
    assert downloaded_ids == []
    assert len(llm_titles) == 1 and "单条新视频" in llm_titles[0]

    # 验证历史 5 条状态 100% 保持 pending
    c = sqlite3.connect(str(cfg.db_path))
    hist_rows = {
        r[0]: (r[1], r[2])
        for r in c.execute("SELECT platform_id, asr_status, note_status FROM items WHERE platform_id LIKE 'old_%'").fetchall()
    }
    c.close()
    assert hist_rows == {
        "old_asr_1": ("pending", "pending"),
        "old_asr_2": ("pending", "pending"),
        "old_asr_3": ("pending", "pending"),
        "old_note_1": ("done", "pending"),
        "old_note_2": ("done", "pending"),
    }

    # 5) 重复 URL run_add：imported 必须为 0，matched 为 1，且 0 次触碰其他历史队列项
    res_dup = run_add(
        cfg,
        "https://www.youtube.com/watch?v=single_new_1",
        limit=10,
        provider=_TrackingProvider(),
    )
    assert res_dup["imported"] == 0
    assert res_dup["matched"] == 1
    assert res_dup["transcribed"] == 0
    assert res_dup["notes"] == 0
    assert len(llm_titles) == 1  # 未增加任何 LLM 调用

    # 6) 播放列表 run_add(limit=2)：仅处理列表内 2 条，历史 5 条仍 0 触碰
    res_pl = run_add(
        cfg,
        "https://www.youtube.com/playlist?list=PL_TEST_123",
        limit=2,
        provider=_TrackingProvider(),
    )
    assert res_pl["imported"] == 5
    assert res_pl["matched"] == 5
    assert res_pl["transcribed"] == 2
    assert res_pl["notes"] == 2
    assert len(llm_titles) == 3  # 原 1 + 新 2

    c = sqlite3.connect(str(cfg.db_path))
    hist_after_pl = {
        r[0]: (r[1], r[2])
        for r in c.execute("SELECT platform_id, asr_status, note_status FROM items WHERE platform_id LIKE 'old_%'").fetchall()
    }
    c.close()
    assert hist_after_pl == hist_rows
