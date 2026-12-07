from videokb.ai.moc import collect_topic_notes, synthesize_moc
from videokb.ai.notes import generate_note
from videokb.models import Platform, VideoRecord


class MockProvider:
    name = "mock"
    def structured_json(self, messages, *, temperature=0.2):
        return {
            "category": "AI与大模型",
            "tags": ["RAG", "检索"],
            "one_line_takeaway": "一句话",
            "core_points": ["观点1"],
            "actionable_steps_or_code": "步骤",
            "structured_notes": "正文",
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
    assert "一句话结论" in data["ai_block"]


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
    from videokb.ai.moc import collect_topic_notes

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
    from videokb.ai.moc import _note_tags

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
    from videokb.ai.moc import _note_tags
    from videokb.knowledge import parse_frontmatter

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
    from videokb.knowledge import parse_frontmatter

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
    from videokb.ai.moc import _note_tags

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
