"""Batch 3-A 专项测试矩阵（25 项隔离验收测试，均使用 tmp_path，不触碰个人数据）。"""
from __future__ import annotations

import errno
import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from peaktome.ai.checkpoint import (
    CheckpointIOError,
    checkpoint_path,
    load_checkpoint,
)
from peaktome.ai.chunking import (
    SrtBlock,
    chunk_transcript,
    estimate_tokens,
    parse_srt_blocks,
    split_oversized_block,
)
from peaktome.ai.notes import (
    BudgetConfigurationError,
    CostLimitExceededError,
    LongTranscriptAnalysisError,
    LongVideoConfig,
    PromptBudgetExceededError,
    compute_metadata_hash,
    generate_note,
)
from peaktome.ai.prompts import (
    CHUNK_EXTRACT_SYSTEM_PROMPT,
    REDUCE_FINAL_SYSTEM_PROMPT,
    REDUCE_INTERMEDIATE_SYSTEM_PROMPT,
    SINGLE_VIDEO_SYSTEM_PROMPT,
)
from peaktome.config import Config
from peaktome.models import Platform, VideoRecord
from peaktome.pipeline import run_incremental, run_retry
from peaktome.providers.base import (
    ProviderAuthError,
    ProviderBadRequestError,
    ProviderRateLimitError,
    ProviderSchemaError,
    ProviderTimeoutError,
    ProviderTransientError,
)
from peaktome.providers.openai_compat import OpenAICompatProvider
from peaktome.storage import init_db, upsert_item


def _make_srt_block(idx: int, sec_start: int, sec_end: int, text: str) -> str:
    def _fmt(s: int) -> str:
        h, rem = divmod(s, 3600)
        m, sec = divmod(rem, 60)
        return f"{h:02d}:{m:02d}:{sec:02d},000"

    return "\n".join([str(idx), f"{_fmt(sec_start)} --> {_fmt(sec_end)}", text])


def _make_srt(num_blocks: int, *, chars_per_block: int = 120, crlf: bool = False, bom: bool = False) -> str:
    blocks = []
    for i in range(1, num_blocks + 1):
        prefix = f"第{i}段知识点标记MK{i:03d}："
        pad = "说明内容" * max(1, (chars_per_block - len(prefix)) // 4)
        body = (prefix + pad)[:chars_per_block]
        blocks.append(_make_srt_block(i, (i - 1) * 10, i * 10, body))
    joined = "\n\n".join(blocks)
    if crlf:
        joined = joined.replace("\n", "\r\n")
    if bom:
        joined = "\ufeff" + joined
    return joined


def _item(platform_id: str = "vid_long_1", title: str = "长视频测试标题") -> VideoRecord:
    return VideoRecord(
        platform=Platform.YOUTUBE,
        platform_id=platform_id,
        title=title,
        author="测试作者",
        collection_name="AI学习",
        url="https://example.com/watch?v=test",
    )


def _noop_adapter():
    class _A:
        def collect(self, source, source_type="favorite"):
            return []

        def download(self, item, dest_dir):
            return item

        def fetch_subtitles(self, item, dest_dir):
            return None

    return _A()


def _final_note_json(tag: str = "长视频", notes: str = "汇总后的完整结构化笔记") -> dict[str, Any]:
    return {
        "category": "AI与大模型",
        "tags": ["RAG", tag],
        "one_line_takeaway": "完整覆盖全片的结论",
        "core_points": ["观点1 [00:10 #1]", "观点2 [10:00 #60]"],
        "actionable_steps_or_code": "python -m peaktome selftest",
        "structured_notes": notes,
        "further_study": ["深入研究问题1"],
    }


def _chunk_json(idx: int, extra: str = "") -> dict[str, Any]:
    return {
        "chunk_summary": f"段{idx}概述{extra}",
        "time_range": f"00:{idx:02d}:00 - 00:{idx + 1:02d}:00",
        "source_blocks": f"#{idx}-#{idx + 1}",
        "key_concepts": [f"概念{idx} [00:{idx:02d} #{idx}]"],
        "core_points": [f"观点{idx} [00:{idx:02d} #{idx}]"],
        "key_facts": [f"事实{idx}"],
        "actionable_steps_or_code": [f"步骤{idx}"],
        "examples": [f"示例{idx}"],
        "uncertainties": [],
        "candidate_tags": ["RAG"],
    }


class _RecordingProvider:
    name = "mock_long"
    model = "mock-model-v1"

    def __init__(self, handler=None, *, model: str = "mock-model-v1"):
        self.model = model
        self.calls: list[dict[str, Any]] = []
        self._handler = handler

    def structured_json(self, messages, *, temperature=0.2) -> dict[str, Any]:
        sys_prompt = messages[0]["content"]
        user_prompt = messages[1]["content"]
        if sys_prompt == SINGLE_VIDEO_SYSTEM_PROMPT:
            kind = "direct"
        elif sys_prompt == CHUNK_EXTRACT_SYSTEM_PROMPT:
            kind = "map"
        elif sys_prompt == REDUCE_INTERMEDIATE_SYSTEM_PROMPT:
            kind = "reduce_inter"
        elif sys_prompt == REDUCE_FINAL_SYSTEM_PROMPT:
            kind = "reduce_final"
        else:
            kind = "other"

        rec = {"index": len(self.calls), "kind": kind, "system": sys_prompt, "user": user_prompt}
        self.calls.append(rec)

        if self._handler is not None:
            return self._handler(rec)
        if kind == "map":
            return _chunk_json(len(self.calls))
        if kind == "reduce_inter":
            return _chunk_json(len(self.calls), extra="_merged")
        return _final_note_json()

    def chat(self, messages, *, temperature=0.2, response_format=None, model=None) -> str:
        return "MOC"


def _cfg(tmp_path: Path, **overrides) -> Config:
    return Config(
        data_dir=tmp_path,
        archive_dir=tmp_path / "archive",
        vault_dir=tmp_path / "vault",
        db_path=tmp_path / "t.db",
        **overrides,
    )


# 1. 短视频正常直通
def test_01_short_video_direct_passthrough(tmp_path):
    srt = _make_srt(3, chars_per_block=60)
    provider = _RecordingProvider()
    cp_file = tmp_path / "cache" / "cp.json"
    res = generate_note(_item(), srt, provider, checkpoint_file=cp_file, sleep_fn=lambda _: None)

    assert len(provider.calls) == 1
    assert provider.calls[0]["kind"] == "direct"
    assert res["analysis_meta"]["mode"] == "direct"
    assert not cp_file.exists()
    assert "长视频分段分析" not in res["ai_block"]


# 2. 恰好达到分段阈值
def test_02_exact_threshold_direct_passthrough():
    srt = _make_srt(4, chars_per_block=80)
    cfg = LongVideoConfig(direct_max_chars=len(srt), chunk_max_chars=200, max_input_tokens=12000)
    provider = _RecordingProvider()
    res = generate_note(_item(), srt, provider, long_video_cfg=cfg, sleep_fn=lambda _: None)

    assert len(provider.calls) == 1
    assert provider.calls[0]["kind"] == "direct"
    assert res["analysis_meta"]["mode"] == "direct"


# 3. 超过阈值一个字幕块
def test_03_exceeds_threshold_by_one_block():
    # 8 块作为阈值，使单块占 chunk_max_chars <= 15%，正常携带 1 块前文衔接上下文
    srt_8 = _make_srt(8, chars_per_block=80)
    srt_9 = _make_srt(9, chars_per_block=80)
    cfg = LongVideoConfig(
        direct_max_chars=len(srt_8),
        chunk_max_chars=len(srt_8),
        max_input_tokens=12000,
        overlap_blocks=1,
    )
    provider = _RecordingProvider()
    res = generate_note(_item(), srt_9, provider, long_video_cfg=cfg, sleep_fn=lambda _: None)

    map_calls = [c for c in provider.calls if c["kind"] == "map"]
    reduce_calls = [c for c in provider.calls if c["kind"] == "reduce_final"]
    assert len(map_calls) == 2
    assert len(reduce_calls) == 1
    assert res["analysis_meta"]["mode"] == "chunked"
    assert res["analysis_meta"]["chunk_count"] == 2
    # 确认第 9 块完整落在第 2 段主体，且第 2 段有显式隔离的前文衔接区（第 8 块仅在衔接区）
    assert "MK009" in map_calls[1]["user"]
    assert "前文衔接上下文" in map_calls[1]["user"]
    assert "本段主体字幕" in map_calls[1]["user"]
    # 验证未劈断任意块
    chunks = chunk_transcript(srt_9, max_chars=len(srt_8), max_tokens=10000, overlap_blocks=1)
    assert len(chunks) == 2
    assert sum(len(ch.body_blocks) for ch in chunks) == 9
    assert len(chunks[1].overlap_blocks) == 1
    assert chunks[1].overlap_blocks[0].source_index == "8"


# 4. 超长单条字幕（保留原序号与时间区间，绝不伪造时间戳）
def test_04_oversized_single_subtitle_block_preserves_provenance():
    long_sentence = "这是第一句重要说明。" * 80 + "这是第二句关键参数。" * 80
    block = SrtBlock(
        source_index="42",
        start_time="00:12:00,000",
        end_time="00:14:30,000",
        text=long_sentence,
        raw="\n".join(["42", "00:12:00,000 --> 00:14:30,000", long_sentence]),
    )
    parts = split_oversized_block(block, max_chars=500, max_tokens=500)
    assert len(parts) >= 3
    reconstructed = "".join(p.text for p in parts)
    assert reconstructed == long_sentence
    for idx, p in enumerate(parts, start=1):
        assert p.source_index == "42"
        assert p.part_index == idx
        assert p.part_total == len(parts)
        assert p.start_time == "00:12:00,000"
        assert p.end_time == "00:14:30,000"
        assert f"42 (part {idx}/{len(parts)})" in p.raw
        assert "00:12:00,000 --> 00:14:30,000" in p.raw
        assert len(p.raw) <= 500
        assert estimate_tokens(p.raw) <= 500


# 5. 多段正常处理（>24,000 字符，零截断）
def test_05_multi_chunk_full_processing_beyond_24000(tmp_path):
    srt = _make_srt(220, chars_per_block=130)  # > 30,000 字符
    assert len(srt) > 30000
    seen_markers: list[str] = []

    def _handler(rec):
        if rec["kind"] == "map":
            if "MK220" in rec["user"]:
                seen_markers.append("MK220")
            return _chunk_json(rec["index"] + 1)
        if rec["kind"] == "reduce_inter":
            return _chunk_json(rec["index"] + 1, extra="_merged")
        assert "段" in rec["user"]
        return _final_note_json(notes="包含第220段结尾内容的完整笔记")

    provider = _RecordingProvider(_handler)
    res = generate_note(_item(), srt, provider, sleep_fn=lambda _: None)

    assert "MK220" in seen_markers  # 远超旧 24,000 字符限制的末尾字幕被完整提取
    assert res["analysis_meta"]["mode"] == "chunked"
    assert res["analysis_meta"]["chunk_count"] >= 4
    assert "长视频分段分析" in res["ai_block"]
    assert "包含第220段结尾内容的完整笔记" in res["ai_block"]


# 6. 某一段失败（统一 Fail-fast：不执行第 3 段，不进入汇总）
def test_06_chunk_failure_fail_fast(tmp_path):
    srt = _make_srt(9, chars_per_block=120)
    cfg = LongVideoConfig(direct_max_chars=300, chunk_max_chars=480, max_input_tokens=12000, overlap_blocks=0, chunk_retries=1)
    cp_file = tmp_path / "cp.json"

    def _handler(rec):
        if rec["kind"] == "map" and "MK004" in rec["user"]:
            raise ProviderTimeoutError("timeout on chunk 2")
        return _chunk_json(rec["index"] + 1)

    provider = _RecordingProvider(_handler)
    with pytest.raises(LongTranscriptAnalysisError) as exc:
        generate_note(_item(), srt, provider, long_video_cfg=cfg, checkpoint_file=cp_file, sleep_fn=lambda _: None)

    assert exc.value.stage == "map"
    # 第 1 段成功(1次) + 第 2 段首次+1次重试(2次)，第 3 段与 Reduce 绝不执行
    assert len(provider.calls) == 3
    assert all(c["kind"] == "map" for c in provider.calls)
    assert not any("MK008" in c["user"] for c in provider.calls)
    raw_cp = json.loads(cp_file.read_text(encoding="utf-8"))
    assert raw_cp["chunks"]["0"]["status"] == "done"
    assert raw_cp["chunks"]["1"]["status"] == "failed"
    assert "2" not in raw_cp["chunks"]


# 7. 某一段重试成功（同轮重试 + 跨轮断点续跑）
def test_07_chunk_retry_in_run_and_cross_run_resume(tmp_path):
    srt = _make_srt(9, chars_per_block=120)
    cfg = LongVideoConfig(direct_max_chars=300, chunk_max_chars=480, max_input_tokens=12000, overlap_blocks=0, chunk_retries=2)

    # (a) 同轮重试成功
    flaky_count = {"n": 0}

    def _flaky_handler(rec):
        if rec["kind"] == "map" and "MK004" in rec["user"] and flaky_count["n"] == 0:
            flaky_count["n"] += 1
            raise ProviderTransientError("503 temporary")
        if rec["kind"] == "map":
            return _chunk_json(rec["index"] + 1)
        return _final_note_json()

    p1 = _RecordingProvider(_flaky_handler)
    res1 = generate_note(_item(), srt, p1, long_video_cfg=cfg, sleep_fn=lambda _: None)
    assert res1["analysis_meta"]["mode"] == "chunked"
    assert flaky_count["n"] == 1

    # (b) 跨轮断点续跑：第 1 轮第 2 段耗尽失败；第 2 轮跳过第 1 段，仅补跑剩余段与汇总
    cp_file = tmp_path / "resume_cp.json"
    cfg_r0 = LongVideoConfig(direct_max_chars=300, chunk_max_chars=480, max_input_tokens=12000, overlap_blocks=0, chunk_retries=0)

    def _fail_c2(rec):
        if rec["kind"] == "map" and "MK004" in rec["user"]:
            raise ProviderTimeoutError("down")
        return _chunk_json(rec["index"] + 1)

    p_fail = _RecordingProvider(_fail_c2)
    with pytest.raises(LongTranscriptAnalysisError):
        generate_note(_item(), srt, p_fail, long_video_cfg=cfg_r0, checkpoint_file=cp_file, sleep_fn=lambda _: None)

    p_resume = _RecordingProvider()
    res2 = generate_note(_item(), srt, p_resume, long_video_cfg=cfg_r0, checkpoint_file=cp_file, sleep_fn=lambda _: None)
    assert res2["analysis_meta"]["mode"] == "chunked"
    # 第 1 段(MK001)已被缓存跳过，不应再次出现在第 2 轮 Map 调用中
    map_users = [c["user"] for c in p_resume.calls if c["kind"] == "map"]
    assert not any("MK001" in u for u in map_users)
    assert any("MK004" in u for u in map_users)


# 8. 某一段最终失败 & 认证错误 0 次重试
def test_08_chunk_exhausts_retries_and_auth_zero_retry(tmp_path):
    srt = _make_srt(6, chars_per_block=120)
    cfg = LongVideoConfig(direct_max_chars=300, chunk_max_chars=480, max_input_tokens=12000, overlap_blocks=0, chunk_retries=2)

    # 暂时错误重试 2 次后最终失败（共 3 次尝试），脱敏错误保留
    def _always_timeout(rec):
        raise ProviderTimeoutError("timeout sk-" + "abcdef1234567890abcd")

    p_to = _RecordingProvider(_always_timeout)
    with pytest.raises(LongTranscriptAnalysisError) as exc:
        generate_note(_item(), srt, p_to, long_video_cfg=cfg, sleep_fn=lambda _: None)
    assert len(p_to.calls) == 3
    assert "abcdef1234567890abcd" not in str(exc.value)
    assert "***" in str(exc.value)

    # 认证错误严格 0 次重试（共 1 次尝试）
    def _auth_fail(rec):
        raise ProviderAuthError("401 invalid key")

    p_auth = _RecordingProvider(_auth_fail)
    with pytest.raises(ProviderAuthError):
        generate_note(_item(), srt, p_auth, long_video_cfg=cfg, sleep_fn=lambda _: None)
    assert len(p_auth.calls) == 1


# 9. 汇总阶段失败 & 断点恢复 0 次 Map 调用
def test_09_reduce_failure_and_resume_zero_map_calls(tmp_path):
    srt = _make_srt(9, chars_per_block=120)
    cfg = LongVideoConfig(direct_max_chars=300, chunk_max_chars=480, max_input_tokens=12000, overlap_blocks=0, chunk_retries=0)
    cp_file = tmp_path / "reduce_cp.json"

    def _fail_reduce(rec):
        if rec["kind"] == "map":
            return _chunk_json(rec["index"] + 1)
        raise ProviderTransientError("502 on reduce")

    p1 = _RecordingProvider(_fail_reduce)
    with pytest.raises(LongTranscriptAnalysisError) as exc:
        generate_note(_item(), srt, p1, long_video_cfg=cfg, checkpoint_file=cp_file, sleep_fn=lambda _: None)
    assert exc.value.stage == "reduce"

    p2 = _RecordingProvider()
    res = generate_note(_item(), srt, p2, long_video_cfg=cfg, checkpoint_file=cp_file, sleep_fn=lambda _: None)
    assert res["analysis_meta"]["mode"] == "chunked"
    assert [c["kind"] for c in p2.calls] == ["reduce_final"]  # 0 次 Map 调用


# 10. 汇总输入再次超过上下文限制（多级树状汇总 + 尾单直通）
def test_10_reduce_exceeds_context_multi_level_and_singleton_passthrough(tmp_path):
    srt = _make_srt(18, chars_per_block=100)
    cfg = LongVideoConfig(
        direct_max_chars=300,
        chunk_max_chars=420,
        reduce_max_chars=520,  # 迫使中间汇总触发多级树状合并
        max_input_tokens=12000,
        overlap_blocks=0,
        max_reduce_fanin=3,
    )

    def _handler(rec):
        if rec["kind"] == "map":
            return {"chunk_summary": f"概要{rec['index']}_" + ("字" * 90), "core_points": [f"要点{rec['index']}"]}
        if rec["kind"] == "reduce_inter":
            return {"chunk_summary": f"合{rec['index']}", "core_points": [f"合点{rec['index']}"]}
        return _final_note_json()

    provider = _RecordingProvider(_handler)
    res = generate_note(_item(), srt, provider, long_video_cfg=cfg, sleep_fn=lambda _: None)
    inter_calls = [c for c in provider.calls if c["kind"] == "reduce_inter"]
    final_calls = [c for c in provider.calls if c["kind"] == "reduce_final"]
    assert len(inter_calls) >= 2
    assert len(final_calls) == 1
    assert res["analysis_meta"]["reduce_levels"] >= 2


# 11. 原始 SRT 完整性保持（含 CRLF 与 BOM）
def test_11_original_srt_integrity_preserved(tmp_path):
    cfg = _cfg(tmp_path, note_direct_max_chars=300, note_chunk_max_chars=480)
    srt_path = cfg.archive_dir / "transcripts" / "orig.srt"
    srt_path.parent.mkdir(parents=True, exist_ok=True)
    raw_content = _make_srt(9, chars_per_block=120, crlf=True, bom=True)
    srt_path.write_bytes(raw_content.encode("utf-8"))
    before_bytes = srt_path.read_bytes()
    before_sha = hashlib.sha256(before_bytes).hexdigest()

    conn = init_db(cfg.db_path)
    upsert_item(conn, {
        "platform": "youtube", "platform_id": "orig", "title": "原字幕保护测试",
        "asr_status": "done", "note_status": "pending", "transcript_path": str(srt_path),
    })
    conn.close()

    stats = run_incremental(cfg, platform="youtube", source=None, adapter=_noop_adapter(), provider=_RecordingProvider(), limit=5)
    assert stats["notes"] == 1
    after_bytes = srt_path.read_bytes()
    assert after_bytes == before_bytes
    assert hashlib.sha256(after_bytes).hexdigest() == before_sha


# 12. 部分成功不能标记为完整 done（Pipeline 集成）
def test_12_partial_success_never_marked_done(tmp_path):
    cfg = _cfg(tmp_path, note_direct_max_chars=300, note_chunk_max_chars=480, note_chunk_retries=0)
    srt_path = cfg.archive_dir / "transcripts" / "partial1.srt"
    srt_path.parent.mkdir(parents=True, exist_ok=True)
    srt_path.write_text(_make_srt(9, chars_per_block=120), encoding="utf-8")

    conn = init_db(cfg.db_path)
    upsert_item(conn, {
        "platform": "youtube", "platform_id": "partial1", "title": "部分失败测试",
        "asr_status": "done", "note_status": "pending", "transcript_path": str(srt_path),
    })
    conn.close()

    def _fail_second(rec):
        if rec["kind"] == "map" and rec["index"] == 1:
            raise ProviderTimeoutError("chunk 2 timeout")
        return _chunk_json(rec["index"] + 1)

    stats = run_incremental(cfg, platform="youtube", source=None, adapter=_noop_adapter(), provider=_RecordingProvider(_fail_second), limit=5)
    assert stats["notes"] == 0
    assert list(cfg.vault_dir.rglob("*.md")) == []

    c = sqlite3.connect(str(cfg.db_path))
    row = c.execute("SELECT note_status, error FROM items WHERE platform='youtube' AND platform_id='partial1'").fetchone()
    c.close()
    assert row[0] == "failed"
    assert "分段提取失败" in row[1]


# 13. 完整成功正常生成 Markdown 笔记并自动清理 Checkpoint
def test_13_long_video_full_success_markdown_and_cleanup(tmp_path):
    cfg = _cfg(tmp_path, note_direct_max_chars=300, note_chunk_max_chars=480)
    srt_path = cfg.archive_dir / "transcripts" / "oklong.srt"
    srt_path.parent.mkdir(parents=True, exist_ok=True)
    srt_path.write_text(_make_srt(9, chars_per_block=120), encoding="utf-8")

    conn = init_db(cfg.db_path)
    upsert_item(conn, {
        "platform": "youtube", "platform_id": "oklong", "title": "长视频完整成功",
        "asr_status": "done", "note_status": "pending", "transcript_path": str(srt_path),
    })
    conn.close()

    stats = run_incremental(cfg, platform="youtube", source=None, adapter=_noop_adapter(), provider=_RecordingProvider(), limit=5)
    assert stats["notes"] == 1

    mds = list(cfg.vault_dir.rglob("*.md"))
    assert len(mds) == 1
    note_text = mds[0].read_text(encoding="utf-8")
    assert "> [!info]- 展开时间线与证据溯源" in note_text
    assert "> 长视频分段分析：" in note_text
    assert "<!-- AI-SYNC-START -->" in note_text
    assert "## 我的批注与实践记录" in note_text

    c = sqlite3.connect(str(cfg.db_path))
    status = c.execute("SELECT note_status FROM items WHERE platform='youtube' AND platform_id='oklong'").fetchone()[0]
    c.close()
    assert status == "done"

    cp_file = checkpoint_path(cfg.archive_dir / "analysis_cache", "youtube", "oklong")
    assert not cp_file.exists()


# 14. 现有短视频处理行为不回归
def test_14_short_video_no_regression(tmp_path):
    cfg = _cfg(tmp_path)
    srt_path = cfg.archive_dir / "transcripts" / "short1.srt"
    srt_path.parent.mkdir(parents=True, exist_ok=True)
    srt_path.write_text(_make_srt(2, chars_per_block=50), encoding="utf-8")

    conn = init_db(cfg.db_path)
    upsert_item(conn, {
        "platform": "youtube", "platform_id": "short1", "title": "短视频回归",
        "asr_status": "done", "note_status": "pending", "transcript_path": str(srt_path),
    })
    conn.close()

    provider = _RecordingProvider()
    stats = run_incremental(cfg, platform="youtube", source=None, adapter=_noop_adapter(), provider=provider, limit=5)
    assert stats["notes"] == 1
    assert [c["kind"] for c in provider.calls] == ["direct"]
    mds = list(cfg.vault_dir.rglob("*.md"))
    assert len(mds) == 1
    assert "长视频分段分析" not in mds[0].read_text(encoding="utf-8")


# 15. Token 预算不足明确失败（禁止 max(512, ...) 强扩）
def test_15_token_budget_insufficient_fails_explicitly():
    srt = _make_srt(10, chars_per_block=120)
    # 固定 System Prompt 约 400+ tokens，设 max_input_tokens=450 使剩余有效载荷 < 256
    cfg = LongVideoConfig(direct_max_chars=200, chunk_max_chars=500, max_input_tokens=450)
    provider = _RecordingProvider()
    with pytest.raises(BudgetConfigurationError):
        generate_note(_item(), srt, provider, long_video_cfg=cfg, sleep_fn=lambda _: None)
    assert len(provider.calls) == 0

    # model_context_window - output_reserve_tokens 不足同样明确失败
    cfg_win = LongVideoConfig(model_context_window=4096, output_reserve_tokens=4000, max_input_tokens=12000)
    with pytest.raises(BudgetConfigurationError):
        generate_note(_item(), srt, provider, long_video_cfg=cfg_win, sleep_fn=lambda _: None)
    assert len(provider.calls) == 0


# 16. Checkpoint 强指纹失效与身份防碰撞
def test_16_checkpoint_fingerprint_invalidation_and_identity_collision_safety(tmp_path):
    # 清洗后可能碰撞的身份必须生成不同文件名
    p_slash = checkpoint_path(tmp_path, "youtube", "a/b")
    p_colon = checkpoint_path(tmp_path, "youtube", "a:b")
    p_sep1 = checkpoint_path(tmp_path, "a_b", "c")
    p_sep2 = checkpoint_path(tmp_path, "a", "b_c")
    assert len({p_slash, p_colon, p_sep1, p_sep2}) == 4

    # 切换模型必须使旧缓存失效（绝不混用不同模型的分段结果）
    srt = _make_srt(6, chars_per_block=120)
    cfg = LongVideoConfig(direct_max_chars=250, chunk_max_chars=420, max_input_tokens=12000, overlap_blocks=0, chunk_retries=0)
    cp_file = tmp_path / "fp_cp.json"

    def _fail_c2(rec):
        if rec["kind"] == "map" and rec["index"] == 1:
            raise ProviderTimeoutError("stop at c2")
        return _chunk_json(rec["index"] + 1)

    p_m1 = _RecordingProvider(_fail_c2, model="model-v1")
    with pytest.raises(LongTranscriptAnalysisError):
        generate_note(_item(), srt, p_m1, long_video_cfg=cfg, checkpoint_file=cp_file, sleep_fn=lambda _: None)

    p_m2 = _RecordingProvider(model="model-v2")
    generate_note(_item(), srt, p_m2, long_video_cfg=cfg, checkpoint_file=cp_file, sleep_fn=lambda _: None)
    # 切换模型后必须从第 1 段(MK001)重新全量执行，不能复用 model-v1 的第 1 段缓存
    map_users = [c["user"] for c in p_m2.calls if c["kind"] == "map"]
    assert any("MK001" in u for u in map_users)

    # 篡改文件内部 platform_id 必须被 load_checkpoint 拒绝
    tampered = json.loads(cp_file.read_text(encoding="utf-8"))
    orig_fp = tampered["fingerprint"]
    orig_total = tampered["total_chunks"]
    tampered["platform_id"] = "other_video"
    cp_file.write_text(json.dumps(tampered), encoding="utf-8")
    assert load_checkpoint(cp_file, platform="youtube", platform_id="vid_long_1", fingerprint=orig_fp, total_chunks=orig_total) is None


# 17. Checkpoint 损坏 JSON 自愈 + SQLite commit 后清理失败不影响 done
def test_17_checkpoint_corrupt_json_and_cleanup_failure(tmp_path, monkeypatch):
    import peaktome.pipeline as pl

    # (a) 损坏 JSON 自动重建不崩溃
    srt = _make_srt(6, chars_per_block=120)
    cfg_lv = LongVideoConfig(direct_max_chars=250, chunk_max_chars=420, max_input_tokens=12000, overlap_blocks=0)
    cp_file = tmp_path / "corrupt.json"
    cp_file.write_text("{not valid json!!!", encoding="utf-8")
    res = generate_note(_item(), srt, _RecordingProvider(), long_video_cfg=cfg_lv, checkpoint_file=cp_file, sleep_fn=lambda _: None)
    assert res["analysis_meta"]["mode"] == "chunked"

    # (b) SQLite commit 成功后 clear_checkpoint 抛 OSError，不影响已提交的 done 状态
    cfg = _cfg(tmp_path, note_direct_max_chars=250, note_chunk_max_chars=420)
    srt_path = cfg.archive_dir / "transcripts" / "cleanfail.srt"
    srt_path.parent.mkdir(parents=True, exist_ok=True)
    srt_path.write_text(srt, encoding="utf-8")

    conn = init_db(cfg.db_path)
    upsert_item(conn, {
        "platform": "youtube", "platform_id": "cleanfail", "title": "清理失败隔离",
        "asr_status": "done", "note_status": "pending", "transcript_path": str(srt_path),
    })
    conn.close()

    def _boom_clear(path):
        raise PermissionError("file locked by antivirus")

    monkeypatch.setattr(pl, "clear_checkpoint", _boom_clear)
    stats = run_incremental(cfg, platform="youtube", source=None, adapter=_noop_adapter(), provider=_RecordingProvider(), limit=5)
    assert stats["notes"] == 1

    c = sqlite3.connect(str(cfg.db_path))
    status = c.execute("SELECT note_status FROM items WHERE platform='youtube' AND platform_id='cleanfail'").fetchone()[0]
    c.close()
    assert status == "done"


# 18. 成本硬上限拦截（max_chunks / max_llm_calls / max_estimated_total_input_tokens）
def test_18_cost_hard_limits_chunks_calls_and_input_tokens(tmp_path):
    srt = _make_srt(12, chars_per_block=120)

    # (a) 分段数超 max_chunks -> 0 次 LLM 调用拦截
    cfg_chunks = LongVideoConfig(direct_max_chars=250, chunk_max_chars=420, max_chunks=2)
    p1 = _RecordingProvider()
    with pytest.raises(CostLimitExceededError):
        generate_note(_item(), srt, p1, long_video_cfg=cfg_chunks, sleep_fn=lambda _: None)
    assert len(p1.calls) == 0

    # (b) 请求尝试次数超 max_llm_calls -> 中止并保留已完成缓存
    cp_file = tmp_path / "cost_cp.json"
    cfg_calls = LongVideoConfig(direct_max_chars=250, chunk_max_chars=420, max_llm_calls=2, overlap_blocks=0)
    p2 = _RecordingProvider()
    with pytest.raises(CostLimitExceededError):
        generate_note(_item(), srt, p2, long_video_cfg=cfg_calls, checkpoint_file=cp_file, sleep_fn=lambda _: None)
    assert len(p2.calls) == 2
    saved = json.loads(cp_file.read_text(encoding="utf-8"))
    assert saved["chunks"]["0"]["status"] == "done"
    assert saved["chunks"]["1"]["status"] == "done"

    # (c) 累计估算输入 Token 超 max_estimated_total_input_tokens -> 拦截
    cfg_tok = LongVideoConfig(
        direct_max_chars=250,
        chunk_max_chars=420,
        max_input_tokens=12000,
        max_estimated_total_input_tokens=1500,
        overlap_blocks=0,
    )
    p3 = _RecordingProvider()
    with pytest.raises(CostLimitExceededError):
        generate_note(_item(), srt, p3, long_video_cfg=cfg_tok, sleep_fn=lambda _: None)
    assert len(p3.calls) <= 2


# 19. SDK 固定 max_retries=0 + 单层调用计数（重试也计入 max_llm_calls）
def test_19_sdk_zero_retries_and_single_layer_attempt_counting():
    p = OpenAICompatProvider(base_url="https://example.com/v1", api_key="fake-test-key", model="test-model")
    assert p.sdk_max_retries == 0
    assert p._client.max_retries == 0

    # 重试尝试同样受 max_llm_calls 严格约束（max_llm_calls=2 时，即使 chunk_retries=5 也只能发 2 次）
    srt = _make_srt(6, chars_per_block=120)
    cfg = LongVideoConfig(direct_max_chars=250, chunk_max_chars=420, chunk_retries=5, max_llm_calls=2, overlap_blocks=0)
    p_retry = _RecordingProvider(lambda rec: (_ for _ in ()).throw(ProviderTimeoutError("slow")))
    with pytest.raises(CostLimitExceededError):
        generate_note(_item(), srt, p_retry, long_video_cfg=cfg, sleep_fn=lambda _: None)
    assert len(p_retry.calls) == 2


# 20. response_format（含大型 json_schema）计入可见输入预算
def test_20_response_format_included_in_visible_budget():
    srt = _make_srt(3, chars_per_block=60)
    huge_schema = {
        "type": "json_schema",
        "json_schema": {
            "name": "huge",
            "schema": {"description": "详细字段约束说明" * 300},
        },
    }
    cfg = LongVideoConfig(
        direct_max_chars=5000,
        chunk_max_chars=500,
        max_input_tokens=1000,
        response_format=huge_schema,
    )
    p = _RecordingProvider()
    with pytest.raises((BudgetConfigurationError, PromptBudgetExceededError)):
        generate_note(_item(), srt, p, long_video_cfg=cfg, sleep_fn=lambda _: None)
    assert len(p.calls) == 0


# 21. Checkpoint 前置初始化失败（磁盘满/无权限）严格 0 次 LLM 调用
def test_21_checkpoint_preflight_init_failure_zero_llm_calls(tmp_path, monkeypatch):
    import peaktome.ai.checkpoint as cp_mod

    srt = _make_srt(6, chars_per_block=120)
    cfg = LongVideoConfig(direct_max_chars=250, chunk_max_chars=420, overlap_blocks=0)
    cp_file = tmp_path / "readonly_dir" / "cp.json"

    def _enospc(*a, **k):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(cp_mod.tempfile, "mkstemp", _enospc)
    provider = _RecordingProvider()
    with pytest.raises(CheckpointIOError):
        generate_note(_item(), srt, provider, long_video_cfg=cfg, checkpoint_file=cp_file, sleep_fn=lambda _: None)
    assert len(provider.calls) == 0


# 22. metadata_hash 精确灵敏度：Prompt 元数据变化失效，无关字段变化不失效
def test_22_metadata_hash_sensitivity_and_exclusion(tmp_path):
    base = _item(title="原标题")
    same_prompt_diff_local = VideoRecord(
        platform=base.platform,
        platform_id=base.platform_id,
        title=base.title,
        author=base.author,
        collection_name=base.collection_name,
        url=base.url,
        video_path="/tmp/other_video.mp4",
        needs_visual=True,
        error="old error",
        updated_at="2026-12-07T12:00:00",
    )
    diff_title = _item(title="修改后的标题")
    assert compute_metadata_hash(base) == compute_metadata_hash(same_prompt_diff_local)
    assert compute_metadata_hash(base) != compute_metadata_hash(diff_title)

    # 实际缓存验证：仅改 video_path/needs_visual 时复用第 1 段缓存；改 title 后缓存失效重跑第 1 段
    srt = _make_srt(6, chars_per_block=120)
    cfg = LongVideoConfig(direct_max_chars=250, chunk_max_chars=420, overlap_blocks=0, chunk_retries=0)
    cp_file = tmp_path / "meta_cp.json"

    def _fail_c2(rec):
        if rec["kind"] == "map" and rec["index"] == 1:
            raise ProviderTimeoutError("stop")
        return _chunk_json(rec["index"] + 1)

    with pytest.raises(LongTranscriptAnalysisError):
        generate_note(base, srt, _RecordingProvider(_fail_c2), long_video_cfg=cfg, checkpoint_file=cp_file, sleep_fn=lambda _: None)

    # 无关字段变化仍命中第 1 段缓存（跳过 MK001）
    p_reuse = _RecordingProvider()
    generate_note(same_prompt_diff_local, srt, p_reuse, long_video_cfg=cfg, checkpoint_file=cp_file, sleep_fn=lambda _: None)
    assert not any("MK001" in c["user"] for c in p_reuse.calls if c["kind"] == "map")

    # 改 title 后缓存失效，必须重新处理 MK001
    p_rebuilt = _RecordingProvider()
    generate_note(diff_title, srt, p_rebuilt, long_video_cfg=cfg, checkpoint_file=cp_file, sleep_fn=lambda _: None)
    assert any("MK001" in c["user"] for c in p_rebuilt.calls if c["kind"] == "map")


# 23. 精确重试错误分类（永久错误 0 重试，限流遵循 Retry-After，暂时/Schema 有限重试）
def test_23_precise_retry_error_classification():
    srt = _make_srt(2, chars_per_block=40)
    cfg = LongVideoConfig(chunk_retries=2, rate_limit_retries=2)

    # 400 BadRequest -> 0 次重试
    p_bad = _RecordingProvider(lambda r: (_ for _ in ()).throw(ProviderBadRequestError("400 bad param")))
    with pytest.raises(ProviderBadRequestError):
        generate_note(_item(), srt, p_bad, long_video_cfg=cfg, sleep_fn=lambda _: None)
    assert len(p_bad.calls) == 1

    # 401 AuthError -> 0 次重试
    p_auth = _RecordingProvider(lambda r: (_ for _ in ()).throw(ProviderAuthError("401 unauthorized")))
    with pytest.raises(ProviderAuthError):
        generate_note(_item(), srt, p_auth, long_video_cfg=cfg, sleep_fn=lambda _: None)
    assert len(p_auth.calls) == 1

    # 429 RateLimitError -> 重试 rate_limit_retries 次，遵循 Retry-After 且上限 30s
    sleeps: list[float] = []
    rl_state = {"n": 0}

    def _rl_handler(r):
        rl_state["n"] += 1
        if rl_state["n"] == 1:
            raise ProviderRateLimitError("429", retry_after=5.0)
        if rl_state["n"] == 2:
            raise ProviderRateLimitError("429", retry_after=99.0)  # 应截顶至 30.0s
        return _final_note_json()

    p_rl = _RecordingProvider(_rl_handler)
    generate_note(_item(), srt, p_rl, long_video_cfg=cfg, sleep_fn=sleeps.append)
    assert len(p_rl.calls) == 3
    assert sleeps == [5.0, 30.0]

    # SchemaError（非 dict / 坏 JSON）-> 允许有限重试并恢复
    sc_state = {"n": 0}

    def _schema_handler(r):
        sc_state["n"] += 1
        if sc_state["n"] == 1:
            raise ProviderSchemaError("bad json")
        return _final_note_json()

    p_sc = _RecordingProvider(_schema_handler)
    generate_note(_item(), srt, p_sc, long_video_cfg=cfg, sleep_fn=lambda _: None)
    assert len(p_sc.calls) == 2


# 24. Reduce 精确调用次数核算（15 段 B=5 -> 15+3+1=19；16 段尾单直通 -> 16+3+1=20）
def test_24_reduce_cost_math_15_and_16_chunks():
    def _run_k(k: int) -> tuple[int, int, int]:
        # 精确构造 k 个等长 SRT 块，令每段恰好 1 块
        srt = _make_srt(k, chars_per_block=120)
        blocks = parse_srt_blocks(srt)
        block_len = max(len(b.raw) for b in blocks)
        # 每条规范化中间摘要（含 time_range/source_blocks）约 115 字符 -> 5 条约 580 字符装得下，6 条超 640 触发 L1
        cfg = LongVideoConfig(
            direct_max_chars=block_len,
            chunk_max_chars=block_len + 10,
            reduce_max_chars=640,
            max_input_tokens=12000,
            overlap_blocks=0,
            max_reduce_fanin=5,
        )

        def _h(rec):
            if rec["kind"] == "map":
                return {"chunk_summary": f"段{rec['index']:02d}的精炼摘要内容文本" + ("甲" * 20)}
            if rec["kind"] == "reduce_inter":
                return {"chunk_summary": f"合{rec['index']:02d}的精炼摘要内容文本" + ("乙" * 20)}
            return _final_note_json()

        p = _RecordingProvider(_h)
        generate_note(_item(), srt, p, long_video_cfg=cfg, sleep_fn=lambda _: None)
        n_map = sum(1 for c in p.calls if c["kind"] == "map")
        n_inter = sum(1 for c in p.calls if c["kind"] == "reduce_inter")
        n_final = sum(1 for c in p.calls if c["kind"] == "reduce_final")
        return n_map, n_inter, n_final

    assert _run_k(15) == (15, 3, 1)  # 总计 19 次
    assert _run_k(16) == (16, 3, 1)  # 16 -> [5,5,5,1透传] -> 4项进Final，总计 20 次（尾单不浪费调用）


# 25. SQLite commit 失败 + 故障间隙人工编辑 + 默认 incremental 保护 + --update-ai-zone 0调用恢复 & manual_lock 保护
def test_25_sqlite_commit_failure_human_edit_protection_and_recovery_e2e(tmp_path, monkeypatch):
    import peaktome.pipeline as pl

    cfg = _cfg(tmp_path, note_direct_max_chars=250, note_chunk_max_chars=420)
    srt_path = cfg.archive_dir / "transcripts" / "commitfail.srt"
    srt_path.parent.mkdir(parents=True, exist_ok=True)
    srt_path.write_text(_make_srt(6, chars_per_block=120), encoding="utf-8")

    conn = init_db(cfg.db_path)
    upsert_item(conn, {
        "platform": "youtube", "platform_id": "commitfail", "title": "提交失败恢复测试",
        "asr_status": "done", "note_status": "pending", "transcript_path": str(srt_path),
    })
    conn.close()

    # 1) 真实拦截 SQLite 连接：在 note_status='done' 的 UPDATE 后，commit() 抛 sqlite3.OperationalError
    real_init_db = pl.init_db
    fail_once = {"armed": True, "saw_done_update": False}

    class _FlakyConnWrapper:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, params=()):
            if "note_status='done'" in sql:
                fail_once["saw_done_update"] = True
            return self._inner.execute(sql, params)

        def commit(self):
            if fail_once["armed"] and fail_once["saw_done_update"]:
                fail_once["armed"] = False
                raise sqlite3.OperationalError("database is locked during commit")
            return self._inner.commit()

        def rollback(self):
            return self._inner.rollback()

        def close(self):
            return self._inner.close()

    monkeypatch.setattr(pl, "init_db", lambda db_path: _FlakyConnWrapper(real_init_db(db_path)))

    p_first = _RecordingProvider()
    stats1 = run_incremental(cfg, platform="youtube", source=None, adapter=_noop_adapter(), provider=p_first, limit=5)
    assert stats1["notes"] == 0
    assert len(p_first.calls) >= 3  # 首次跑完 Map + Reduce

    # 确认 Markdown 已落盘，Checkpoint 仍保留（含 final_result），SQLite 绝未标 done
    mds = list(cfg.vault_dir.rglob("*.md"))
    assert len(mds) == 1
    note_file = mds[0]
    cp_file = checkpoint_path(cfg.archive_dir / "analysis_cache", "youtube", "commitfail")
    assert cp_file.exists()
    assert json.loads(cp_file.read_text(encoding="utf-8"))["final_result"] is not None

    monkeypatch.setattr(pl, "init_db", real_init_db)
    c = sqlite3.connect(str(cfg.db_path))
    row1 = c.execute("SELECT note_status, error FROM items WHERE platform='youtube' AND platform_id='commitfail'").fetchone()
    c.close()
    assert row1[0] == "failed"
    assert "locked" in row1[1]

    # 2) 用户在故障间隙手工编辑了该 Markdown 笔记
    original_note = note_file.read_text(encoding="utf-8")
    user_edited_note = original_note.replace(
        "## 我的批注与实践记录",
        "## 我的批注与实践记录\n\n用户在故障间隙补充的珍贵思考与实验记录。",
    )
    note_file.write_text(user_edited_note, encoding="utf-8")

    # 3) 用户执行 retry + 默认 incremental（allow_update=False）：必须保护原文件、0 次 LLM 调用、标 failed 且给恢复提示
    assert run_retry(cfg, platform="youtube", stage="note") == 1
    p_default = _RecordingProvider()
    stats2 = run_incremental(cfg, platform="youtube", source=None, adapter=_noop_adapter(), provider=p_default, allow_update=False, limit=5)
    assert stats2["notes"] == 0
    assert len(p_default.calls) == 0  # 命中 final_result 缓存，0 LLM 调用
    assert note_file.read_text(encoding="utf-8") == user_edited_note  # 一字节未改
    assert cp_file.exists()  # 跳过写入时不删缓存

    c = sqlite3.connect(str(cfg.db_path))
    row2 = c.execute("SELECT note_status, error FROM items WHERE platform='youtube' AND platform_id='commitfail'").fetchone()
    c.close()
    assert row2[0] == "failed"
    assert "skipped_exists" in row2[1]
    assert "--update-ai-zone" in row2[1]

    # 4) 验证 manual_lock 保护：若用户先加锁，即使运行 --update-ai-zone 也绝不覆盖
    locked_text = user_edited_note.replace("manual_lock: false", "manual_lock: true")
    note_file.write_text(locked_text, encoding="utf-8")
    assert run_retry(cfg, platform="youtube", stage="note") == 1
    p_locked = _RecordingProvider()
    stats_lock = run_incremental(cfg, platform="youtube", source=None, adapter=_noop_adapter(), provider=p_locked, allow_update=True, limit=5)
    assert stats_lock["notes"] == 0
    assert len(p_locked.calls) == 0
    assert note_file.read_text(encoding="utf-8") == locked_text
    c = sqlite3.connect(str(cfg.db_path))
    row_lock = c.execute("SELECT note_status, error FROM items WHERE platform='youtube' AND platform_id='commitfail'").fetchone()
    c.close()
    assert row_lock[0] == "failed"
    assert "skipped_locked" in row_lock[1]

    # 5) 用户解锁后执行 --update-ai-zone：0 次 LLM 调用刷新 AI 区、完整保留人工编辑、SQLite 标 done、自动清理 Checkpoint
    note_file.write_text(user_edited_note, encoding="utf-8")
    assert run_retry(cfg, platform="youtube", stage="note") == 1
    p_recover = _RecordingProvider()
    stats3 = run_incremental(cfg, platform="youtube", source=None, adapter=_noop_adapter(), provider=p_recover, allow_update=True, limit=5)
    assert stats3["notes"] == 1
    assert len(p_recover.calls) == 0  # 依然 0 LLM 调用
    final_text = note_file.read_text(encoding="utf-8")
    assert "用户在故障间隙补充的珍贵思考与实验记录。" in final_text
    assert "> [!info]- 展开时间线与证据溯源" in final_text
    assert "> 长视频分段分析：" in final_text

    c = sqlite3.connect(str(cfg.db_path))
    row3 = c.execute("SELECT note_status, error FROM items WHERE platform='youtube' AND platform_id='commitfail'").fetchone()
    c.close()
    assert row3[0] == "done"
    assert row3[1] == ""
    assert not cp_file.exists()  # commit 成功后自动清理 Checkpoint


# 26. Wave 0-A：Map / Reduce 中间结果、最终结果及 Checkpoint 恢复校验
def test_26_wave0a_map_reduce_and_checkpoint_validation(tmp_path):
    srt = _make_srt(9, chars_per_block=120)
    cfg = LongVideoConfig(
        direct_max_chars=300,
        chunk_max_chars=480,
        max_input_tokens=12000,
        overlap_blocks=0,
        chunk_retries=1,
    )

    # (a) Map 返回空壳 {} 或仅含元数据无内容 -> 触发重试并最终 fail-closed
    def _empty_map(rec):
        if rec["kind"] == "map":
            return {"time_range": "00:00 - 00:30", "core_points": []}
        return _final_note_json()

    p_map_empty = _RecordingProvider(_empty_map)
    with pytest.raises(LongTranscriptAnalysisError) as exc_map:
        generate_note(_item(), srt, p_map_empty, long_video_cfg=cfg, sleep_fn=lambda _: None)
    assert exc_map.value.stage == "map"
    assert len(p_map_empty.calls) == 2  # 首次 + 1 次 chunk_retries

    # (b) Reduce-Intermediate 返回 {} -> 触发重试并 fail-closed
    srt_multi = _make_srt(18, chars_per_block=100)
    cfg_multi = LongVideoConfig(
        direct_max_chars=300,
        chunk_max_chars=420,
        reduce_max_chars=520,
        max_input_tokens=12000,
        overlap_blocks=0,
        max_reduce_fanin=3,
        chunk_retries=1,
    )

    def _empty_reduce_inter(rec):
        if rec["kind"] == "map":
            return {"chunk_summary": f"概要{rec['index']}_" + ("字" * 90), "core_points": [f"要点{rec['index']}"]}
        if rec["kind"] == "reduce_inter":
            return {}
        return _final_note_json()

    p_inter_empty = _RecordingProvider(_empty_reduce_inter)
    with pytest.raises(LongTranscriptAnalysisError) as exc_inter:
        generate_note(_item(), srt_multi, p_inter_empty, long_video_cfg=cfg_multi, sleep_fn=lambda _: None)
    assert exc_inter.value.stage == "reduce"
    assert len([c for c in p_inter_empty.calls if c["kind"] == "reduce_inter"]) == 2

    # (c) Reduce-Final 返回非法 core_points（字符串）-> 重试后 fail-closed
    def _bad_reduce_final(rec):
        if rec["kind"] == "map":
            return _chunk_json(rec["index"] + 1)
        return {**_final_note_json(), "core_points": "不应被逐字符拆分的字符串"}

    p_final_bad = _RecordingProvider(_bad_reduce_final)
    with pytest.raises(LongTranscriptAnalysisError) as exc_final:
        generate_note(_item(), srt, p_final_bad, long_video_cfg=cfg, sleep_fn=lambda _: None)
    assert exc_final.value.stage == "reduce"
    assert len([c for c in p_final_bad.calls if c["kind"] == "reduce_final"]) == 2

    # (d) Checkpoint 恢复：篡改已缓存的 final_result / chunk result 为空壳 -> 恢复时 fail-closed 拦截
    cp_file = tmp_path / "tampered_final_cp.json"
    cfg_r0 = LongVideoConfig(
        direct_max_chars=300,
        chunk_max_chars=480,
        max_input_tokens=12000,
        overlap_blocks=0,
        chunk_retries=0,
    )
    generate_note(_item(), srt, _RecordingProvider(), long_video_cfg=cfg_r0, checkpoint_file=cp_file, sleep_fn=lambda _: None)
    assert cp_file.exists()

    cp_raw = json.loads(cp_file.read_text(encoding="utf-8"))
    cp_raw["final_result"] = {}
    cp_file.write_text(json.dumps(cp_raw, ensure_ascii=False), encoding="utf-8")
    p_resume_bad_final = _RecordingProvider()
    with pytest.raises(ProviderSchemaError):
        generate_note(_item(), srt, p_resume_bad_final, long_video_cfg=cfg_r0, checkpoint_file=cp_file, sleep_fn=lambda _: None)
    assert len(p_resume_bad_final.calls) == 0

    cp_raw["final_result"] = None
    cp_raw["chunks"]["0"]["result"] = {}
    cp_file.write_text(json.dumps(cp_raw, ensure_ascii=False), encoding="utf-8")
    p_resume_bad_chunk = _RecordingProvider()
    with pytest.raises(ProviderSchemaError):
        generate_note(_item(), srt, p_resume_bad_chunk, long_video_cfg=cfg_r0, checkpoint_file=cp_file, sleep_fn=lambda _: None)
    assert len(p_resume_bad_chunk.calls) == 0


# 27. Wave 0-D (F-12)：VTT 元数据过滤、密度判断、长视频分块与可验证时间戳深链接
def test_27_wave0d_vtt_metadata_filtering_density_chunking_and_deeplinks():
    from peaktome.pipeline import _check_transcript_density

    # 1) 含多行 WEBVTT 头、NOTE、STYLE、REGION、行内时间戳与 <c> 标签的短 VTT：
    #    元数据绝不能拉高口播字数导致误判为高密度（needs_visual 必须为 True）
    short_vtt = (
        "\ufeffWEBVTT\n"
        "Kind: captions\n"
        "Language: zh-CN\n"
        "X-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:0\n\n"
        "NOTE 这是一段很长的 VTT 注释元数据，重复很多字不应该被算作口播正文。" * 4 + "\n\n"
        "STYLE\n::cue { color: yellow; background: black; font-size: 16px; }\n\n"
        "REGION\nid:top\nwidth:80%\n\n"
        "cue-1\n"
        "00:00:01.000 --> 00:00:04.000 align:start position:0%\n"
        "<00:00:01.200><c>简短演示</c>\n"
    )
    assert _check_transcript_density(short_vtt) is True
    blocks_short = parse_srt_blocks(short_vtt)
    assert len(blocks_short) == 1
    assert blocks_short[0].start_time == "00:00:01.000"
    assert blocks_short[0].end_time == "00:00:04.000"
    assert blocks_short[0].text == "简短演示"
    assert "WEBVTT" not in blocks_short[0].raw
    assert "NOTE" not in blocks_short[0].raw
    assert "STYLE" not in blocks_short[0].raw
    assert "REGION" not in blocks_short[0].raw
    assert "<c>" not in blocks_short[0].raw

    # 非 VTT 纯文本以 NOTE 开头时绝不被误删
    plain_note = "NOTE: 这是普通纯文本的第一段。\n\n第二段正文内容。"
    plain_blocks = parse_srt_blocks(plain_note)
    assert any("NOTE:" in b.text for b in plain_blocks)

    # 2) 长 VTT 走完整 Map-Reduce 分块 + 可验证 YouTube 时间戳深链接
    vtt_cues = [
        "WEBVTT\nKind: captions\nLanguage: zh-CN",
        "NOTE 头部注释块\n第二行注释",
    ]
    for i in range(1, 13):
        vtt_cues.append(
            f"00:{i:02d}:00.000 --> 00:{i:02d}:30.000\n"
            f"<00:{i:02d}:01.000><c>第{i}段 VTT 知识点标记VM{i:02d}：详细讲解向量检索与重排参数配置工程实践。</c>"
        )
    long_vtt = "\n\n".join(vtt_cues)
    assert _check_transcript_density(long_vtt) is False

    cfg = LongVideoConfig(direct_max_chars=300, chunk_max_chars=480, max_input_tokens=12000, overlap_blocks=1)
    yt_item = VideoRecord(
        platform=Platform.YOUTUBE,
        platform_id="dQw4w9WgXcQ",
        title="VTT 长视频测试",
        author="Author",
        url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        duration=1200,
    )

    def _vtt_handler(rec):
        if rec["kind"] == "map":
            assert "WEBVTT" not in rec["user"]
            assert "头部注释块" not in rec["user"]
            assert "<c>" not in rec["user"]
            return _chunk_json(rec["index"] + 1)
        return _final_note_json(notes="详见 [02:10] 的检索参数讲解")

    provider = _RecordingProvider(_vtt_handler)
    res = generate_note(yt_item, long_vtt, provider, long_video_cfg=cfg, sleep_fn=lambda _: None)
    assert res["analysis_meta"]["mode"] == "chunked"
    assert "[02:10](https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=130s)" in res["ai_block"]
