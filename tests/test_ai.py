from peaktome.ai.moc import collect_topic_notes, synthesize_moc
from peaktome.ai.notes import generate_note
from peaktome.models import Platform, VideoRecord


class MockProvider:
    name = "mock"
    def structured_json(self, messages, *, temperature=0.2):
        return {
            "category": "AI与大模型",
            "tags": ["RAG", "检索", "Super Agent"],
            "core_conclusion": "核心结论：用分段检索替代全量上下文。",
            "structured_notes": "## 核心做法\n\n**分段检索**显著降低成本。",
            "timeline": ["[00:10] 背景与问题"],
            "uncertainties": [],
            "further_study": ["问题1"],
        }
    def chat(self, messages, *, temperature=0.2, response_format=None, model=None):
        return "MOC 正文"


def _item():
    return VideoRecord(platform=Platform.YOUTUBE, platform_id="abc", title="RAG 教程", author="作者")


def test_generate_note_structure():
    data = generate_note(_item(), "这是逐字稿", MockProvider())
    assert data["category"] == "AI与大模型"
    assert data["folder"] == "01-AI与大模型"
    assert data["tags"][0] == "视频知识库"
    assert "youtube" in data["tags"]
    assert "Super-Agent" in data["tags"]
    assert "> [!abstract] 核心结论" in data["ai_block"]
    assert "> [!info]- 展开时间线与证据溯源" in data["ai_block"]
    assert "## 核心观点与知识点" not in data["ai_block"]
    assert "## 工具、代码与实操参数" not in data["ai_block"]


def test_collect_topic_notes(tmp_path):
    (tmp_path / "a.md").write_text("关于 RAG 的笔记", encoding="utf-8")
    (tmp_path / "b.md").write_text("关于 RAG 的另一篇", encoding="utf-8")
    (tmp_path / "c.md").write_text("无关内容", encoding="utf-8")
    notes = collect_topic_notes(tmp_path, "RAG", min_notes=2)
    assert len(notes) == 2


def test_synthesize_moc():
    out = synthesize_moc("RAG", [("a", "内容A"), ("b", "内容B")], MockProvider())
    assert out == "MOC 正文"


def test_collect_topic_notes_matches_tags(tmp_path):
    from peaktome.ai.moc import collect_topic_notes

    # 仅标签含 RAG，标题与正文都不含"RAG"
    content = """---
tags:
  - RAG
---
# 知识管理
一些无关正文
"""
    (tmp_path / "a.md").write_text(content, encoding="utf-8")
    notes = collect_topic_notes(tmp_path, "rag", min_notes=1)
    assert len(notes) == 1


def test_note_tags_valid_yaml():
    from peaktome.ai.moc import _note_tags

    block_yaml = """---
title: 正常笔记
tags:
  - RAG
  - "#Agent"
  - Python
---
正文
"""
    assert _note_tags(block_yaml) == {"rag", "agent", "python"}

    flow_yaml = """---
title: 行内列表
tags: [LLM, '#VectorDB']
---
正文
"""
    assert _note_tags(flow_yaml) == {"llm", "vectordb"}

    empty_tags = """---
title: 空标签
tags: []
---
正文
"""
    assert _note_tags(empty_tags) == set()

    no_tags_with_multiline_title = """---
title: |
  tags:
  - fake
---
正文
"""
    assert _note_tags(no_tags_with_multiline_title) == set()


def test_note_tags_broken_yaml_fallback():
    from peaktome.ai.moc import _note_tags
    from peaktome.knowledge import parse_frontmatter

    # 旧笔记因手工拼接含未转义引号导致 YAML 解析失败，应走正则兜底
    broken_quotes = """---
title: "他说"你好""
tags:
  - RAG
  - #Agent
manual_lock: false
---
正文
"""
    assert parse_frontmatter(broken_quotes) == {}
    assert _note_tags(broken_quotes) == {"rag", "agent"}

    broken_colon = """---
title: bad: colon: unquoted
tags:
  - DeepSeek
---
正文
"""
    assert parse_frontmatter(broken_colon) == {}
    assert _note_tags(broken_colon) == {"deepseek"}


def test_collect_topic_notes_matches_tags_with_broken_yaml(tmp_path):
    from peaktome.knowledge import parse_frontmatter

    # YAML 损坏且标题/正文均不含主题词，仅靠正则兜底命中 tags
    content = """---
title: "未闭合引号
tags:
  - RAG
---
# 知识管理
一些无关正文
"""
    assert parse_frontmatter(content) == {}
    (tmp_path / "broken.md").write_text(content, encoding="utf-8")
    notes = collect_topic_notes(tmp_path, "rag", min_notes=1)
    assert len(notes) == 1
    assert notes[0][0] == "broken"


def test_collect_topic_notes_no_2500_or_3200_truncation(tmp_path):
    """长笔记在 2500 字之后出现关键词仍应命中，且 3200 字之后的完整正文不得被截断。"""
    prefix = "背景铺垫段落。\n" * 400  # > 3200 chars
    tail_marker = "TAIL_KNOWLEDGE_POINT_UNIQUE_9981"
    content = (
        "---\n"
        "title: 长视频深度笔记\n"
        "tags: \n"
        "  - 深度架构\n"
        "---\n"
        "<!-- AI-SYNC-START -->\n"
        f"{prefix}\n"
        "## 后半段核心主题\n"
        "这里才首次提到 LangGraph 编排实践。\n"
        f"关键结论：{tail_marker}\n"
        "<!-- AI-SYNC-END -->\n"
        "## 我的手工批注\n"
        "USER_MANUAL_INSIGHT_7712\n"
    )
    (tmp_path / "long_note.md").write_text(content, encoding="utf-8")

    notes = collect_topic_notes(tmp_path, "LangGraph", min_notes=1)
    assert len(notes) == 1
    stem, body = notes[0]
    assert stem == "long_note"
    assert tail_marker in body
    assert "USER_MANUAL_INSIGHT_7712" in body
    assert "AI-SYNC-START" not in body
    assert "title: 长视频深度笔记" not in body


def test_collect_topic_notes_many_tags_special_chars_and_bom(tmp_path):
    """支持大量标签、特殊字符标签、字符串标量标签、空值过滤及 UTF-8 BOM。"""
    from peaktome.ai.moc import _note_tags

    many_tags = [f"tag-{i}" for i in range(60)] + ["C++", "AI/ML", "#中文标签", "", None]
    tags_yaml = "\n".join(f"  - {repr(t) if t is not None else 'null'}" for t in many_tags)
    content = (
        "\ufeff---\n"
        "title: 多标签测试\n"
        "tags: \n"
        f"{tags_yaml}\n"
        "---\n"
        "正文内容\n"
    )
    tags = _note_tags(content)
    assert "tag-59" in tags
    assert "c++" in tags
    assert "ai/ml" in tags
    assert "中文标签" in tags
    assert "none" not in tags
    assert "" not in tags

    (tmp_path / "special.md").write_text(content, encoding="utf-8")
    assert len(collect_topic_notes(tmp_path, "C++", min_notes=1)) == 1
    assert len(collect_topic_notes(tmp_path, "中文标签", min_notes=1)) == 1

    # 损坏 YAML 中的行内流式 tags 也能由正则兜底提取
    broken_flow = '---\ntitle: "坏引号\ntags: [Rust, \'#Async\']\n---\n无关正文\n'
    assert _note_tags(broken_flow) == {"rust", "async"}


def test_collect_topic_notes_edge_cases_empty_and_priority(tmp_path):
    """空文件、空主题、不存在目录、MOC 自身目录跳过，以及标签命中优先于正文命中。"""
    assert collect_topic_notes(tmp_path / "nonexistent", "RAG", min_notes=1) == []
    (tmp_path / "empty.md").write_text("", encoding="utf-8")
    (tmp_path / "blank.md").write_text("   \n\t\n", encoding="utf-8")
    (tmp_path / "unclosed_fm.md").write_text("---\ntitle: 未闭合\n正文含 RAG\n", encoding="utf-8")
    moc_dir = tmp_path / "99-专题汇总-MOC"
    moc_dir.mkdir()
    (moc_dir / "MOC-RAG.md").write_text("RAG MOC 不应被二次采集", encoding="utf-8")

    assert collect_topic_notes(tmp_path, "   ", min_notes=1) == []

    # 制造 1 篇标签命中、1 篇标题命中、1 篇仅正文命中，验证 max_notes=2 优先保留标签与标题命中
    (tmp_path / "z_tag_hit.md").write_text("---\ntags: [RAG]\n---\n普通内容\n", encoding="utf-8")
    (tmp_path / "m_RAG_title.md").write_text("普通内容\n", encoding="utf-8")
    (tmp_path / "a_body_only.md").write_text("正文提到 RAG\n", encoding="utf-8")

    notes = collect_topic_notes(tmp_path, "RAG", min_notes=1, max_notes=2)
    stems = [s for s, _ in notes]
    assert stems == ["z_tag_hit", "m_RAG_title"]


def test_synthesize_moc_hierarchical_batching_preserves_all_content():
    """总语料超过 max_input_tokens 时分批汇总再合并，不截断任何笔记尾端内容。"""
    calls: list[str] = []

    class RecordingProvider:
        moc_model = "moc-test-model"

        def chat(self, messages, *, temperature=0.2, response_format=None, model=None):
            assert model == "moc-test-model"
            user_text = messages[-1]["content"]
            calls.append(user_text)
            return f"PARTIAL_SUMMARY_{len(calls)}"

    note_a = ("笔记A", "段落A " * 500 + "\nTAIL_A_MARKER")
    note_b = ("笔记B", "段落B " * 500 + "\nTAIL_B_MARKER")
    note_c = ("笔记C", "段落C " * 500 + "\nTAIL_C_MARKER")

    out = synthesize_moc("RAG", [note_a, note_b, note_c], RecordingProvider(), max_input_tokens=1500)
    # 至少经历分批汇总 + 最终合并（>= 3 次调用）
    assert len(calls) >= 3
    all_batch_inputs = "\n".join(calls[:-1])
    assert "TAIL_A_MARKER" in all_batch_inputs
    assert "TAIL_B_MARKER" in all_batch_inputs
    assert "TAIL_C_MARKER" in all_batch_inputs
    assert "PARTIAL_SUMMARY_1" in calls[-1]
    assert out == f"PARTIAL_SUMMARY_{len(calls)}"


def test_output_validator_final_note_rejects_empty_missing_and_wrong_types():
    import pytest
    from peaktome.ai import validate_final_note_payload
    from peaktome.providers.base import ProviderSchemaError

    valid_base = {
        "category": "AI与大模型",
        "tags": ["RAG", "#检索"],
        "core_conclusion": "核心结论",
        "structured_notes": "## 核心做法\n\n详细内容",
        "timeline": ["[00:10] 背景引入"],
        "uncertainties": [],
        "further_study": ["问题1"],
    }

    bad_payloads = [
        {},
        None,
        [],
        "not a dict",
        {**valid_base, "core_conclusion": ""},
        {**valid_base, "core_conclusion": "   "},
        {**valid_base, "core_conclusion": None},
        {**valid_base, "core_conclusion": 123},
        {k: v for k, v in valid_base.items() if k != "core_conclusion"},
        {**valid_base, "structured_notes": ""},
        {**valid_base, "structured_notes": "  \n "},
        {**valid_base, "structured_notes": ["list"]},
        {k: v for k, v in valid_base.items() if k != "structured_notes"},
        # core_points（v1 兼容字段）显式提供时仍拒绝字符串逐字拆分、None、空列表、非标量元素
        {**valid_base, "core_points": "一条字符串观点"},
        {**valid_base, "core_points": None},
        {**valid_base, "core_points": 42},
        {**valid_base, "core_points": []},
        {**valid_base, "core_points": ["   ", None]},
        {**valid_base, "core_points": [{"nested": "dict"}]},
        {**valid_base, "core_points": [True]},
        # timeline / uncertainties / further_study 防止字符串被逐字拆分及非法元素
        {**valid_base, "timeline": "[00:10] 字符串而非列表"},
        {**valid_base, "timeline": [{"t": "00:10"}]},
        {**valid_base, "uncertainties": "单个疑点字符串"},
        {**valid_base, "uncertainties": [True]},
        {**valid_base, "further_study": "延伸问题字符串"},
        {**valid_base, "further_study": 123},
        {**valid_base, "further_study": [["nested"]]},
        # tags 非 list 或非法元素
        {**valid_base, "tags": "RAG"},
        {**valid_base, "tags": [{"k": "v"}]},
        # category 非哈希 / 非 str
        {**valid_base, "category": ["AI与大模型"]},
        {**valid_base, "category": {"name": "AI"}},
        {**valid_base, "category": 99},
        # actionable_steps_or_code 非 str
        {**valid_base, "actionable_steps_or_code": ["step1"]},
        {**valid_base, "actionable_steps_or_code": 100},
    ]
    for payload in bad_payloads:
        with pytest.raises(ProviderSchemaError):
            validate_final_note_payload(payload)


def test_output_validator_final_note_soft_normalizes_optional_fields():
    from peaktome.ai import (
        DEFAULT_ACTIONABLE_PLACEHOLDER,
        DEFAULT_FALLBACK_CATEGORY,
        validate_final_note_payload,
    )
    from peaktome.ai.notes import LongVideoConfig, build_prompt_metadata_header

    # v2 最小合法载荷（无需 core_points / actionable_steps_or_code）
    minimal_v2 = {
        "category": "未知冷门分类",
        "core_conclusion": "  核心结论  ",
        "structured_notes": "## 核心做法\n\n细节",
    }
    norm_v2 = validate_final_note_payload(minimal_v2, allowed_categories=("AI与大模型", "其他学习资料"))
    assert norm_v2["category"] == DEFAULT_FALLBACK_CATEGORY
    assert norm_v2["core_conclusion"] == "核心结论"
    assert norm_v2["one_line_takeaway"] == "核心结论"
    assert "core_points" not in norm_v2
    assert norm_v2["timeline"] == []
    assert norm_v2["uncertainties"] == []
    assert norm_v2["further_study"] == []
    assert norm_v2["tags"] == []
    # 校验器对已规整结果保持严格幂等（支撑 Checkpoint 恢复二次校验）
    assert validate_final_note_payload(norm_v2, allowed_categories=("AI与大模型", "其他学习资料")) == norm_v2

    # v1 历史载荷（one_line_takeaway + core_points）向后兼容
    minimal_v1 = {
        "category": "未知冷门分类",
        "one_line_takeaway": "  旧版结论  ",
        "core_points": [" 观点1 ", 2026],
        "structured_notes": "### 笔记正文\n细节",
    }
    norm_v1 = validate_final_note_payload(minimal_v1, allowed_categories=("AI与大模型", "其他学习资料"))
    assert norm_v1["core_conclusion"] == "旧版结论"
    assert norm_v1["one_line_takeaway"] == "旧版结论"
    assert norm_v1["core_points"] == ["观点1", "2026"]
    assert norm_v1["actionable_steps_or_code"] == DEFAULT_ACTIONABLE_PLACEHOLDER

    # 视频简介自动注入元数据头（辅助纠偏专有名词）且超长时确定性截断
    item_with_desc = VideoRecord(
        platform=Platform.BILIBILI,
        platform_id="BV1kr4h6fExw",
        title="Super Agent",
        description="DeepSeek Harness 团队开源说明 " + ("字" * 600),
    )
    header = build_prompt_metadata_header(item_with_desc)
    assert "DeepSeek Harness 团队开源说明" in header
    assert header.endswith("…")

    class _UnknownCatProvider:
        name = "mock"
        model = "m"

        def structured_json(self, messages, *, temperature=0.2):
            return {
                "category": "未定义分类",
                "tags": ["#RAG", " Agent "],
                "one_line_takeaway": "结论",
                "core_points": ["要点A"],
                "structured_notes": "详细笔记",
            }

    res = generate_note(
        _item(),
        "这是有效逐字稿内容",
        _UnknownCatProvider(),
        long_video_cfg=LongVideoConfig(chunk_retries=0),
        sleep_fn=lambda _: None,
    )
    assert res["category"] == DEFAULT_FALLBACK_CATEGORY
    assert res["folder"] == "00-Inbox-待复核"
    assert res["analysis_meta"]["category_fallback"] is True
    assert res["analysis_meta"]["original_category"] == "未定义分类"
    assert "RAG" in res["tags"]
    assert "Agent" in res["tags"]


def test_generate_note_retries_on_schema_violation_and_fails_closed(tmp_path):
    import sqlite3
    import pytest
    from peaktome.ai.notes import LongVideoConfig
    from peaktome.config import Config
    from peaktome.pipeline import run_incremental
    from peaktome.providers.base import ProviderSchemaError
    from peaktome.storage import init_db, upsert_item

    # 1) 首次返回空壳 {}，第 2 次重试返回合法结构 -> 自动恢复成功
    class _FlakySchemaProvider:
        name = "mock"
        model = "m"

        def __init__(self):
            self.calls = 0

        def structured_json(self, messages, *, temperature=0.2):
            self.calls += 1
            if self.calls == 1:
                return {}
            return {
                "category": "AI与大模型",
                "tags": ["RAG"],
                "one_line_takeaway": "重试后成功",
                "core_points": ["核心观点"],
                "actionable_steps_or_code": "实操步骤",
                "structured_notes": "结构化正文",
                "further_study": ["问题"],
            }

    p_recover = _FlakySchemaProvider()
    res = generate_note(
        _item(),
        "有效逐字稿内容",
        p_recover,
        long_video_cfg=LongVideoConfig(chunk_retries=2),
        sleep_fn=lambda _: None,
    )
    assert p_recover.calls == 2
    assert res["analysis_meta"]["llm_attempts"] == 2
    assert "重试后成功" in res["ai_block"]

    # 2) 重试耗尽仍返回空壳/非法类型 -> Pipeline 必须标记 failed，绝不写入空壳笔记
    class _AlwaysEmptyProvider:
        name = "mock"
        model = "m"

        def structured_json(self, messages, *, temperature=0.2):
            return {"core_points": "会被逐字符拆分的错误类型"}

    with pytest.raises(ProviderSchemaError):
        generate_note(
            _item(),
            "有效逐字稿内容",
            _AlwaysEmptyProvider(),
            long_video_cfg=LongVideoConfig(chunk_retries=1),
            sleep_fn=lambda _: None,
        )

    cfg = Config(
        data_dir=tmp_path,
        archive_dir=tmp_path / "archive",
        vault_dir=tmp_path / "vault",
        db_path=tmp_path / "t.db",
        note_chunk_retries=0,
    )
    srt = cfg.archive_dir / "transcripts" / "bad_json.srt"
    srt.parent.mkdir(parents=True, exist_ok=True)
    srt.write_text("1\n00:00:00,000 --> 00:00:05,000\n正常讲解内容\n", encoding="utf-8")
    conn = init_db(cfg.db_path)
    upsert_item(conn, {
        "platform": "youtube",
        "platform_id": "bad_json",
        "title": "空壳防御测试",
        "asr_status": "done",
        "note_status": "pending",
        "transcript_path": str(srt),
    })
    conn.close()

    class _NoopAdapter:
        def collect(self, source, source_type="favorite"):
            return []

        def download(self, item, dest_dir):
            return item

        def fetch_subtitles(self, item, dest_dir):
            return None

    stats = run_incremental(
        cfg,
        platform="youtube",
        source=None,
        adapter=_NoopAdapter(),
        provider=_AlwaysEmptyProvider(),
        limit=5,
    )
    assert stats["notes"] == 0
    assert list(cfg.vault_dir.rglob("*.md")) == []
    c = sqlite3.connect(str(cfg.db_path))
    row = c.execute(
        "SELECT note_status, error FROM items WHERE platform='youtube' AND platform_id='bad_json'"
    ).fetchone()
    c.close()
    assert row[0] == "failed"
    assert row[1]



def test_prompts_contain_review_self_test_rule():
    from peaktome.ai.prompts import REDUCE_FINAL_SYSTEM_PROMPT, SINGLE_VIDEO_SYSTEM_PROMPT

    for prompt in (SINGLE_VIDEO_SYSTEM_PROMPT, REDUCE_FINAL_SYSTEM_PROMPT):
        assert "## 复习自测" in prompt
        assert "> [!faq]-" in prompt
        assert "低密度豁免" in prompt
