"""Stage 1 Early C.3：纯内存确定性 SRT Glossary 单元测试与 Pipeline 集成测试。"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from videokb.ai.checkpoint import checkpoint_path, load_checkpoint
from videokb.ai.notes import LongVideoConfig, generate_note
from videokb.ai.prompts import CHUNK_EXTRACT_SYSTEM_PROMPT, SINGLE_VIDEO_SYSTEM_PROMPT
from videokb.ai.timestamps import build_timestamp_source_index
from videokb.config import Config
from videokb.models import Platform, VideoRecord
from videokb.pipeline import run_incremental, run_retry
from videokb.providers.base import ProviderTransientError
from videokb.transcription import (
    GlossaryRule,
    SrtGlossary,
    apply_srt_glossary,
)

YT_ID = "dQw4w9WgXcQ"


# ---- 1. 基础功能：中文专有名词、英文技术术语、人名/产品名、缩写、大小写、标点与空格 ----

def test_basic_chinese_english_names_abbreviations_and_punctuation():
    srt = (
        "1\n"
        "00:00:01,000 --> 00:00:05,000\n"
        "今天安德烈卡帕西演示了 lang chain 和 Fast API，还有 Chroma DB。\n\n"
        "2\n"
        "00:00:06,000 --> 00:00:10,000\n"
        "在扣子平台上结合rag、llm与Node JS（支持C++接口）部署。\n"
    )
    glossary = SrtGlossary(
        [
            GlossaryRule("安德烈卡帕西", "Andrej Karpathy", match_mode="literal", rule_id="person_ak"),
            GlossaryRule("扣子", "Coze", match_mode="literal", rule_id="prod_coze"),
            GlossaryRule("Lang Chain", "LangChain", case_sensitive=False, match_mode="word", rule_id="tech_lc"),
            GlossaryRule("Fast API", "FastAPI", case_sensitive=False, match_mode="word", rule_id="tech_fa"),
            GlossaryRule("Chroma DB", "ChromaDB", case_sensitive=False, match_mode="word", rule_id="tech_cdb"),
            GlossaryRule("rag", "RAG", case_sensitive=False, match_mode="word", rule_id="abbr_rag"),
            GlossaryRule("llm", "LLM", case_sensitive=False, match_mode="word", rule_id="abbr_llm"),
            GlossaryRule("Node JS", "Node.js", case_sensitive=False, match_mode="word", rule_id="tech_node"),
        ]
    )

    res = apply_srt_glossary(srt, glossary)
    assert res.is_corrected is True
    assert res.original_text == srt
    assert res.corrected_text != srt
    assert "今天Andrej Karpathy演示了 LangChain 和 FastAPI，还有 ChromaDB。" in res.corrected_text
    assert "在Coze平台上结合RAG、LLM与Node.js（支持C++接口）部署。" in res.corrected_text

    # 验证每条替换记录均包含 subtitle_index / source / target / rule_id
    rec_tuples = [(r.subtitle_index, r.source, r.target, r.rule_id) for r in res.replacements]
    assert ("1", "安德烈卡帕西", "Andrej Karpathy", "person_ak") in rec_tuples
    assert ("1", "lang chain", "LangChain", "tech_lc") in rec_tuples
    assert ("1", "Fast API", "FastAPI", "tech_fa") in rec_tuples
    assert ("1", "Chroma DB", "ChromaDB", "tech_cdb") in rec_tuples
    assert ("2", "扣子", "Coze", "prod_coze") in rec_tuples
    assert ("2", "rag", "RAG", "abbr_rag") in rec_tuples
    assert ("2", "llm", "LLM", "abbr_llm") in rec_tuples
    assert ("2", "Node JS", "Node.js", "tech_node") in rec_tuples


def test_case_sensitivity_and_exact_mode():
    srt = (
        "1\n"
        "00:00:01,000 --> 00:00:03,000\n"
        "fast api\n\n"
        "2\n"
        "00:00:04,000 --> 00:00:06,000\n"
        "学习 fast api 与 ai 和 AI\n"
    )
    glossary = SrtGlossary(
        [
            GlossaryRule("Fast API", "FastAPI (Exact)", case_sensitive=False, match_mode="exact", rule_id="ex_fa"),
            GlossaryRule("AI", "人工智能", case_sensitive=True, match_mode="word", rule_id="cs_ai"),
        ]
    )
    res = apply_srt_glossary(srt, glossary)
    lines = res.corrected_text.splitlines()
    # exact 模式命中整行 "fast api"（字幕 #1），不命中包含前后文字的字幕 #2
    assert lines[2] == "FastAPI (Exact)"
    # case_sensitive=True 仅替换大写 "AI"，保留小写 "ai"
    assert lines[6] == "学习 fast api 与 ai 和 人工智能"
    assert [(r.subtitle_index, r.source, r.target, r.rule_id) for r in res.replacements] == [
        ("1", "fast api", "FastAPI (Exact)", "ex_fa"),
        ("2", "AI", "人工智能", "cs_ai"),
    ]


# ---- 2. 匹配安全：英文单词边界、长短词冲突、重叠、禁用、无匹配、非法规则 ----

def test_word_boundaries_prevent_substring_corruption():
    srt = (
        "1\n"
        "00:00:01,000 --> 00:00:05,000\n"
        "CHAIN, AIOps, email, dragon, FastAPI, MyLang ChainX 均不可误改；"
        "但独立 AI、使用AI工具、以及 rag 必须正确替换。\n"
    )
    glossary = SrtGlossary(
        [
            GlossaryRule("AI", "人工智能", case_sensitive=True, match_mode="word", rule_id="r_ai"),
            GlossaryRule("rag", "RAG", case_sensitive=False, match_mode="word", rule_id="r_rag"),
            GlossaryRule("Lang Chain", "LangChain", case_sensitive=False, match_mode="word", rule_id="r_lc"),
        ]
    )
    res = apply_srt_glossary(srt, glossary)
    body = res.corrected_text.splitlines()[2]
    assert "CHAIN" in body
    assert "AIOps" in body
    assert "email" in body
    assert "dragon" in body
    assert "FastAPI" in body
    assert "MyLang ChainX" in body
    assert "独立 人工智能、使用人工智能工具、以及 RAG 必须正确替换。" in body


def test_longest_match_first_and_overlapping_rules():
    srt = (
        "1\n"
        "00:00:01,000 --> 00:00:05,000\n"
        "Lang Chain Studio 和 Chroma DB 以及 Open AI Studio 演示。\n"
    )
    # 故意把短规则放在前面，验证最长匹配优先不依赖声明顺序
    glossary = SrtGlossary(
        [
            GlossaryRule("Lang Chain", "LangChain", match_mode="word", rule_id="short_lc"),
            GlossaryRule("Lang Chain Studio", "LangChain Studio", match_mode="word", rule_id="long_lcs"),
            GlossaryRule("Chroma", "ChromaDB", match_mode="word", rule_id="short_ch"),
            GlossaryRule("Chroma DB", "ChromaDB", match_mode="word", rule_id="long_cdb"),
            GlossaryRule("Open AI", "OpenAI", match_mode="word", rule_id="ov_left"),
            GlossaryRule("AI Studio", "Google AI Studio", match_mode="word", rule_id="ov_right"),
        ]
    )
    res = apply_srt_glossary(srt, glossary)
    body = res.corrected_text.splitlines()[2]
    # 长词覆盖短词，重叠区间全局最长优先（"AI Studio" 长度 9 > "Open AI" 长度 7）
    assert body == "LangChain Studio 和 ChromaDB 以及 Open Google AI Studio 演示。"
    assert [r.rule_id for r in res.replacements] == ["long_lcs", "long_cdb", "ov_right"]


def test_disabled_rules_no_match_and_invalid_rules():
    srt = "1\n00:00:01,000 --> 00:00:03,000\n使用 Lang Chain。\n"

    # 禁用规则不生效，输出与原文完全一致
    gl_disabled = SrtGlossary(
        [GlossaryRule("Lang Chain", "LangChain", enabled=False, match_mode="word")]
    )
    assert gl_disabled.has_enabled_rules is False
    res_dis = apply_srt_glossary(srt, gl_disabled)
    assert res_dis.is_corrected is False
    assert res_dis.corrected_text == srt
    assert res_dis.replacements == ()

    # 无匹配时输出逐字节等于原文
    gl_nomatch = SrtGlossary.from_mapping({"Fast API": "FastAPI"})
    res_no = apply_srt_glossary(srt, gl_nomatch)
    assert res_no.is_corrected is False
    assert res_no.corrected_text == srt
    assert res_no.replacements == ()

    # 非法或空规则显式拒绝
    with pytest.raises(ValueError):
        GlossaryRule("", "X")
    with pytest.raises(ValueError):
        GlossaryRule("   ", "X")
    with pytest.raises(ValueError):
        GlossaryRule("a\nb", "X")
    with pytest.raises(ValueError):
        GlossaryRule("a", "x\ny")
    with pytest.raises(ValueError):
        GlossaryRule("a", "b", match_mode="fuzzy")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        SrtGlossary([GlossaryRule("a", "b", rule_id="dup"), GlossaryRule("c", "d", rule_id="dup")])
    with pytest.raises(TypeError):
        SrtGlossary(["not_a_rule"])  # type: ignore[list-item]


# ---- 3. 数据完整性：SRT/VTT 结构、BOM/CRLF、时间轴索引、幂等性与原始文件零改动 ----

def test_srt_numbers_timestamps_bom_crlf_and_vtt_metadata_preserved(tmp_path):
    # (a) 带 UTF-8 BOM + CRLF 的 SRT，并故意配置命中编号/时间数字的极端规则，验证绝不污染编号与时间戳
    raw_srt = (
        "\ufeff1\r\n"
        "00:00:10,000 --> 00:00:15,500\r\n"
        "第 1 节讲 Lang Chain。\r\n\r\n"
        "2\r\n"
        "00:01:25,200 --> 00:01:30,800\r\n"
        "使用 Chroma DB 存储向量。\r\n"
    )
    srt_file = tmp_path / "orig.srt"
    srt_file.write_bytes(raw_srt.encode("utf-8"))
    before_bytes = srt_file.read_bytes()
    before_mtime = srt_file.stat().st_mtime_ns
    time.sleep(0.03)

    glossary = SrtGlossary(
        [
            GlossaryRule("1", "ONE", match_mode="word", rule_id="num_1"),
            GlossaryRule("00", "ZERO", match_mode="word", rule_id="num_00"),
            GlossaryRule("Lang Chain", "LangChain", match_mode="word", rule_id="lc"),
            GlossaryRule("Chroma DB", "ChromaDB", match_mode="word", rule_id="cdb"),
        ]
    )

    text_loaded = srt_file.read_bytes().decode("utf-8")
    res = apply_srt_glossary(text_loaded, glossary)

    # 原始文件磁盘字节与 mtime 100% 不变
    assert srt_file.read_bytes() == before_bytes
    assert srt_file.stat().st_mtime_ns == before_mtime

    # UTF-8 BOM、CRLF、编号（1 / 2）、时间戳完整保留
    assert res.corrected_text.startswith("\ufeff1\r\n00:00:10,000 --> 00:00:15,500\r\n")
    assert "\r\n2\r\n00:01:25,200 --> 00:01:30,800\r\n" in res.corrected_text
    assert "第 ONE 节讲 LangChain。\r\n" in res.corrected_text
    assert "使用 ChromaDB 存储向量。\r\n" in res.corrected_text

    # 纠错前后 C.2 时间轴索引 100% 一致
    assert build_timestamp_source_index(text_loaded) == build_timestamp_source_index(res.corrected_text)

    # (b) VTT 结构（WEBVTT 头、NOTE、STYLE、定位参数）绝不被破坏
    raw_vtt = (
        "WEBVTT\n"
        "Kind: captions\n"
        "Language: zh\n\n"
        "NOTE Lang Chain in comment must stay untouched\n\n"
        "STYLE\n"
        "::cue { color: white; }\n\n"
        "cue-1\n"
        "00:00:10.000 --> 00:00:15.000 align:start position:10%\n"
        "这里介绍 Lang Chain 框架。\n"
    )
    vtt_res = apply_srt_glossary(raw_vtt, SrtGlossary.from_mapping({"Lang Chain": "LangChain"}))
    assert vtt_res.is_corrected is True
    assert "NOTE Lang Chain in comment must stay untouched" in vtt_res.corrected_text
    assert "::cue { color: white; }" in vtt_res.corrected_text
    assert "00:00:10.000 --> 00:00:15.000 align:start position:10%" in vtt_res.corrected_text
    assert "这里介绍 LangChain 框架。" in vtt_res.corrected_text
    assert vtt_res.replacements[0].subtitle_index == "cue-1"
    assert build_timestamp_source_index(raw_vtt) == build_timestamp_source_index(vtt_res.corrected_text)


def test_deterministic_and_idempotent_no_double_correction():
    srt = (
        "1\n"
        "00:00:01,000 --> 00:00:04,000\n"
        "用 Chroma 和 rag 搭建 Fast API。\n"
    )
    glossary = SrtGlossary(
        [
            GlossaryRule("Chroma", "ChromaDB", match_mode="word", rule_id="r1"),
            GlossaryRule("rag", "RAG", case_sensitive=False, match_mode="word", rule_id="r2"),
            GlossaryRule("Fast API", "FastAPI", case_sensitive=False, match_mode="word", rule_id="r3"),
        ]
    )
    first = apply_srt_glossary(srt, glossary)
    assert first.is_corrected is True
    assert "用 ChromaDB 和 RAG 搭建 FastAPI。" in first.corrected_text

    # 重复执行：确定性且零重复替换（绝不产生 ChromaDBDB）
    second = apply_srt_glossary(first.corrected_text, glossary)
    assert second.is_corrected is False
    assert second.replacements == ()
    assert second.corrected_text == first.corrected_text
    assert "ChromaDBDB" not in second.corrected_text

    # 同一原始输入多次运行结果完全一致
    again = apply_srt_glossary(srt, glossary)
    assert again == first


# ---- 4. Pipeline 集成：短视频、长视频分段、Checkpoint 恢复、缓存恢复、失败重试、无 Glossary 旧行为 ----

def _make_long_srt(num_blocks: int = 12) -> str:
    blocks: list[str] = []
    for i in range(1, num_blocks + 1):
        start_s = (i - 1) * 10
        end_s = start_s + 8
        sm, ss = divmod(start_s, 60)
        em, es = divmod(end_s, 60)
        blocks.append(
            f"{i}\n"
            f"00:{sm:02d}:{ss:02d},000 --> 00:{em:02d}:{es:02d},000\n"
            f"第{i}段讲解 Lang Chain 与 Chroma DB 在生产环境的应用细节 " + ("内容" * 18)
        )
    return "\n\n".join(blocks) + "\n"


def test_generate_note_short_video_with_glossary_and_timestamp_links():
    srt = (
        "1\n"
        "00:00:10,000 --> 00:00:15,000\n"
        "今天介绍 Lang Chain 和 Fast API 的集成方式。\n"
    )
    seen_prompts: list[str] = []

    class _ShortProvider:
        name = "mock_short"
        model = "m1"

        def structured_json(self, messages, *, temperature=0.2):
            seen_prompts.append(messages[1]["content"])
            return {
                "category": "AI与大模型",
                "tags": ["LangChain"],
                "one_line_takeaway": "LangChain 与 FastAPI 集成 [00:10 #1]",
                "core_points": ["要点 [00:12]"],
                "actionable_steps_or_code": "pip install fastapi",
                "structured_notes": "详见 [00:10 #1]",
                "further_study": ["进阶"],
            }

    item = VideoRecord(
        platform=Platform.YOUTUBE,
        platform_id=YT_ID,
        title="集成实战",
        url=f"https://www.youtube.com/watch?v={YT_ID}",
        duration=120,
    )
    glossary = SrtGlossary.from_mapping({"Lang Chain": "LangChain", "Fast API": "FastAPI"})

    # 启用 Glossary
    res = generate_note(item, srt, _ShortProvider(), glossary=glossary)
    assert "LangChain" in seen_prompts[0]
    assert "FastAPI" in seen_prompts[0]
    assert "Lang Chain" not in seen_prompts[0]
    assert res["analysis_meta"]["glossary_applied"] is True
    assert res["analysis_meta"]["glossary_replacement_count"] == 2
    assert res["analysis_meta"]["glossary_fingerprint"] == glossary.fingerprint()
    # C.2 Timestamp Deep Links 正常工作（统一为 [MM:SS] 格式）
    assert f"[00:10](https://www.youtube.com/watch?v={YT_ID}&t=10s)" in res["ai_block"]
    assert f"[00:12](https://www.youtube.com/watch?v={YT_ID}&t=12s)" in res["ai_block"]

    # 无 Glossary 时保持完全旧行为
    seen_prompts.clear()
    res_plain = generate_note(item, srt, _ShortProvider())
    assert "Lang Chain" in seen_prompts[0]
    assert "glossary_applied" not in res_plain["analysis_meta"]


def test_long_video_chunked_checkpoint_resume_invalidation_and_final_cache(tmp_path):
    long_srt = _make_long_srt(10)
    glossary_v1 = SrtGlossary.from_mapping({"Lang Chain": "LangChain", "Chroma DB": "ChromaDB"})
    glossary_v2 = SrtGlossary.from_mapping({"Lang Chain": "LangChain-v2", "Chroma DB": "ChromaDB"})
    item = VideoRecord(
        platform=Platform.YOUTUBE,
        platform_id=YT_ID,
        title="长视频测试",
        url=f"https://www.youtube.com/watch?v={YT_ID}",
        duration=600,
    )
    cfg = LongVideoConfig(
        direct_max_chars=200,
        chunk_max_chars=380,
        reduce_max_chars=4000,
        max_input_tokens=4000,
        chunk_retries=0,
    )
    cp_file = checkpoint_path(tmp_path / "cache", item.platform.value, item.platform_id)

    calls: list[str] = []
    fail_on_second_map = {"active": True}

    class _LongProvider:
        name = "mock_long"
        model = "m-long"

        def structured_json(self, messages, *, temperature=0.2):
            sys_p = messages[0]["content"]
            usr_p = messages[1]["content"]
            if sys_p == CHUNK_EXTRACT_SYSTEM_PROMPT:
                calls.append("map")
                # 确认进入 AI 分段的文本已被纠错，未泄露原始误识词
                assert "LangChain" in usr_p and "ChromaDB" in usr_p
                assert "Lang Chain" not in usr_p
                if fail_on_second_map["active"] and len(calls) == 2:
                    raise ProviderTransientError("simulated map#2 failure")
                return {
                    "chunk_summary": "段摘要",
                    "time_range": "00:00:00 - 00:00:20",
                    "source_blocks": "#1-#2",
                    "key_concepts": ["LangChain [00:00 #1]"],
                    "core_points": ["ChromaDB 检索引擎 [00:10 #2]"],
                    "key_facts": [],
                    "actionable_steps_or_code": [],
                    "examples": [],
                    "uncertainties": [],
                    "candidate_tags": ["LangChain"],
                }
            calls.append("reduce_final")
            return {
                "category": "AI与大模型",
                "tags": ["LangChain", "ChromaDB"],
                "one_line_takeaway": "完整汇总 [00:00 #1]",
                "core_points": ["向量检索 [00:10 #2]"],
                "actionable_steps_or_code": "python app.py",
                "structured_notes": "长视频深度笔记 [00:00 #1]",
                "further_study": ["扩展问题"],
            }

    # 1) 首次运行在 map#2 失败，map#1 已写入 Checkpoint
    with pytest.raises(Exception):
        generate_note(item, long_srt, _LongProvider(), long_video_cfg=cfg, checkpoint_file=cp_file, glossary=glossary_v1)
    assert cp_file.exists()
    first_calls = len(calls)
    assert first_calls == 2

    # 2) 使用相同 Glossary 恢复：复用 map#1 缓存，不重复调用已成功分段，并持久化 final_result
    fail_on_second_map["active"] = False
    calls.clear()
    res = generate_note(item, long_srt, _LongProvider(), long_video_cfg=cfg, checkpoint_file=cp_file, glossary=glossary_v1)
    assert res["analysis_meta"]["mode"] == "chunked"
    assert res["analysis_meta"]["glossary_applied"] is True
    assert f"[00:00](https://www.youtube.com/watch?v={YT_ID}&t=0s)" in res["ai_block"]
    assert f"[00:10](https://www.youtube.com/watch?v={YT_ID}&t=10s)" in res["ai_block"]
    resumed_map_calls = calls.count("map")
    total_chunks = res["analysis_meta"]["chunk_count"]
    assert resumed_map_calls == total_chunks - 1  # map#1 被精确复用

    # 3) 缓存恢复：同一 Glossary 再次调用直接命中 final_result（0 次 LLM 调用）
    calls.clear()
    res_cached = generate_note(item, long_srt, _LongProvider(), long_video_cfg=cfg, checkpoint_file=cp_file, glossary=glossary_v1)
    assert calls == []
    assert res_cached["analysis_meta"]["resumed_from_final_cache"] is True
    assert res_cached["analysis_meta"]["glossary_fingerprint"] == glossary_v1.fingerprint()

    # 4) 更改 Glossary 规则：Checkpoint 指纹变化自动作废旧缓存并重新执行
    calls.clear()
    res_v2 = generate_note(item, long_srt, _LongProvider(), long_video_cfg=cfg, checkpoint_file=cp_file, glossary=glossary_v2)
    assert calls.count("map") == total_chunks
    assert calls.count("reduce_final") == 1
    assert res_v2["analysis_meta"]["glossary_fingerprint"] == glossary_v2.fingerprint()
    assert cp_file.exists()


def test_pipeline_end_to_end_retry_with_glossary_preserves_original_srt(tmp_path):
    cfg = Config(
        data_dir=tmp_path,
        archive_dir=tmp_path / "archive",
        vault_dir=tmp_path / "vault",
        db_path=tmp_path / "archive" / "sync_state.db",
        llm_api_key="test-key",
        note_chunk_retries=0,
    )
    orig_srt = (
        "1\n"
        "00:00:10,000 --> 00:00:14,000\n"
        "端到端测试 Lang Chain 与 Fast API。\n"
    )
    glossary = SrtGlossary.from_mapping({"Lang Chain": "LangChain", "Fast API": "FastAPI"})

    class _FakeAdapter:
        def collect(self, source):
            return [
                VideoRecord(
                    platform=Platform.YOUTUBE,
                    platform_id=YT_ID,
                    title="端到端测试",
                    url=f"https://www.youtube.com/watch?v={YT_ID}",
                    duration=120,
                )
            ]

        def download(self, item, dest_dir):
            p = dest_dir / "youtube" / f"{YT_ID}.audio.m4a"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"FAKE_AUDIO")
            item.audio_path = str(p)
            return item

        def fetch_subtitles(self, item, dest_dir):
            return None

    class _FakeTranscriber:
        def transcribe(self, media_path, *, language="auto", out_dir=None):
            out = Path(out_dir) / "out.srt"
            out.write_bytes(orig_srt.encode("utf-8"))
            return out

    should_fail = {"flag": True}
    seen_user_prompts: list[str] = []

    class _FlakyProvider:
        name = "flaky"
        model = "m1"

        def structured_json(self, messages, *, temperature=0.2):
            seen_user_prompts.append(messages[1]["content"])
            if should_fail["flag"]:
                raise ProviderTransientError("temporary failure")
            return {
                "category": "AI与大模型",
                "tags": ["LangChain"],
                "one_line_takeaway": "重试成功 [00:10 #1]",
                "core_points": ["FastAPI 部署 [00:12]"],
                "actionable_steps_or_code": "uvicorn app:app",
                "structured_notes": "详见 [00:10 #1]",
                "further_study": ["验证"],
            }

    # 1) 首次运行：采集+转写成功，AI 笔记失败
    stats1 = run_incremental(
        cfg,
        platform="youtube",
        adapter=_FakeAdapter(),
        transcriber=_FakeTranscriber(),
        provider=_FlakyProvider(),
        glossary=glossary,
    )
    assert stats1 == {"collected": 1, "transcribed": 1, "notes": 0}
    srt_files = list((cfg.archive_dir / "transcripts").rglob("*.srt"))
    assert len(srt_files) == 1
    orig_srt_file = srt_files[0]
    before_bytes = orig_srt_file.read_bytes()
    assert before_bytes == orig_srt.encode("utf-8")

    # 2) 重置失败条目并重试成功
    assert run_retry(cfg, platform="youtube", stage="note") == 1
    should_fail["flag"] = False
    stats2 = run_incremental(
        cfg,
        platform="youtube",
        adapter=_FakeAdapter(),
        transcriber=_FakeTranscriber(),
        provider=_FlakyProvider(),
        glossary=glossary,
    )
    assert stats2["notes"] == 1
    assert all("LangChain" in p and "FastAPI" in p and "Lang Chain" not in p for p in seen_user_prompts)

    # 原始 SRT 文件全程字节零变动，绝未被纠错文本覆盖
    assert orig_srt_file.read_bytes() == before_bytes
    # 生成的 Obsidian 笔记包含经过验证的 C.2 时间戳跳转链接
    md_files = list(cfg.vault_dir.rglob("*.md"))
    assert len(md_files) == 1
    md_text = md_files[0].read_text(encoding="utf-8")
    assert f"[00:10](https://www.youtube.com/watch?v={YT_ID}&t=10s)" in md_text
