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
