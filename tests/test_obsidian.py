from videokb.knowledge import has_manual_lock, sanitize_filename, write_note_safely

FM = {
    "platform": "youtube",
    "platform_id": "abc",
    "title": "测试标题",
    "author": "作者",
    "source_type": "favorite",
    "collection": "收藏",
    "source_url": "https://example.com",
    "publish_time": "2026-01-01",
    "category": "AI与大模型",
    "needs_visual": False,
    "tags": ["RAG", "Agent"],
}


def test_sanitize_filename():
    assert sanitize_filename('a/b\\c:d*e"f<g>h|i') == "a b c d e f g h i"


def test_has_manual_lock():
    assert has_manual_lock("---\nmanual_lock: true\n---\n") is True
    assert has_manual_lock("---\nmanual_lock: false\n---\n") is False
    assert has_manual_lock("no frontmatter") is False


def test_write_created_then_lock(tmp_path):
    p = tmp_path / "note.md"
    assert write_note_safely(p, FM, "AI 正文") == "created"
    text = p.read_text(encoding="utf-8")
    assert 'platform: "youtube"' in text
    assert 'platform_id: "abc"' in text
    assert "AI 正文" in text
    assert "manual_lock: false" in text

    # 已存在，未开 update → 跳过
    assert write_note_safely(p, FM, "新版 AI") == "skipped_exists"

    # 开 update → 仅替换 AI 区块，人工批注保留
    p.write_text(text + "\n我的手工笔记\n", encoding="utf-8")
    assert write_note_safely(p, FM, "新版 AI", allow_update_ai_zone=True) == "updated_ai_zone"
    updated = p.read_text(encoding="utf-8")
    assert "新版 AI" in updated
    assert "我的手工笔记" in updated

    # 加锁 → 绝对跳过
    locked = updated.replace("manual_lock: false", "manual_lock: true")
    p.write_text(locked, encoding="utf-8")
    assert write_note_safely(p, FM, "试图覆盖", allow_update_ai_zone=True) == "skipped_locked"
