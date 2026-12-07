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


def test_ai_zone_preserves_special_chars(tmp_path):
    import re
    win_path = "D:" + "\\" + "Projects" + "\\" + "VideoKB"  # 构造 Windows 路径，避免源码字面量
    content = (
        r"反斜杠 \1 反向引用" + "\n"
        r"命名组 \g<1>" + "\n"
        r"双反斜杠 \\" + "\n"
        "Windows 路径 " + win_path + "\n"
        r"Python 代码 print('\n')" + "\n"
        r"多行第二行" + "\n"
        r"中文内容 🎉"
    )
    p = tmp_path / "n.md"
    fm = {"platform": "youtube", "platform_id": "abc", "title": "T", "tags": ["RAG"]}
    assert write_note_safely(p, fm, "初始") == "created"
    assert write_note_safely(p, fm, content, allow_update_ai_zone=True) == "updated_ai_zone"
    text = p.read_text(encoding="utf-8")
    m = re.search(r"<!-- AI-SYNC-START -->(.*?)<!-- AI-SYNC-END -->", text, re.DOTALL)
    assert m.group(1).strip() == content.strip()


def test_ai_zone_empty_content(tmp_path):
    import re
    p = tmp_path / "n.md"
    fm = {"platform": "youtube", "platform_id": "abc", "title": "T", "tags": []}
    assert write_note_safely(p, fm, "初始") == "created"
    assert write_note_safely(p, fm, "", allow_update_ai_zone=True) == "updated_ai_zone"
    text = p.read_text(encoding="utf-8")
    m = re.search(r"<!-- AI-SYNC-START -->(.*?)<!-- AI-SYNC-END -->", text, re.DOTALL)
    assert m.group(1).strip() == ""


def test_parse_frontmatter_identity():
    from videokb.knowledge import parse_frontmatter_identity
    assert parse_frontmatter_identity("---\nplatform: youtube\nplatform_id: abc\n---\n") == ("youtube", "abc")
    assert parse_frontmatter_identity('---\ndouyin_id: "123"\n---\n') == ("douyin", "123")
    assert parse_frontmatter_identity("---\ntitle: x\n---\n") == ("", "")
    assert parse_frontmatter_identity("无 frontmatter") == ("", "")


def test_build_identity_map(tmp_path):
    from videokb.knowledge import build_identity_map
    (tmp_path / "a.md").write_text("---\nplatform: youtube\nplatform_id: v1\n---\n", encoding="utf-8")
    (tmp_path / "b.md").write_text("---\nplatform: youtube\nplatform_id: v2\n---\n", encoding="utf-8")
    (tmp_path / "c.md").write_text("无 frontmatter", encoding="utf-8")
    m = build_identity_map(tmp_path)
    assert len(m) == 2
    assert len(m[("youtube", "v1")]) == 1
    assert ("youtube", "v2") in m
