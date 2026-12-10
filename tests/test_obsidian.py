from peaktome.knowledge import has_manual_lock, sanitize_filename, write_note_safely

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
    assert write_note_safely(p, FM, "AI 正文", vault_dir=tmp_path) == "created"
    text = p.read_text(encoding="utf-8")
    assert "platform: youtube" in text
    assert "platform_id: abc" in text
    assert "AI 正文" in text
    assert "manual_lock: false" in text

    # 已存在，未开 update → 跳过
    assert write_note_safely(p, FM, "新版 AI", vault_dir=tmp_path) == "skipped_exists"

    # 开 update → 仅替换 AI 区块，人工批注保留
    p.write_text(text + "\n我的手工笔记\n", encoding="utf-8")
    assert write_note_safely(p, FM, "新版 AI", allow_update_ai_zone=True, vault_dir=tmp_path) == "updated_ai_zone"
    updated = p.read_text(encoding="utf-8")
    assert "新版 AI" in updated
    assert "我的手工笔记" in updated

    # 加锁 → 绝对跳过
    locked = updated.replace("manual_lock: false", "manual_lock: true")
    p.write_text(locked, encoding="utf-8")
    assert write_note_safely(p, FM, "试图覆盖", allow_update_ai_zone=True, vault_dir=tmp_path) == "skipped_locked"


def test_ai_zone_preserves_special_chars(tmp_path):
    import re
    win_path = "D:" + "\\" + "Projects" + "\\" + "PeakTome"  # 构造 Windows 路径，避免源码字面量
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
    assert write_note_safely(p, fm, "初始", vault_dir=tmp_path) == "created"
    assert write_note_safely(p, fm, content, allow_update_ai_zone=True, vault_dir=tmp_path) == "updated_ai_zone"
    text = p.read_text(encoding="utf-8")
    m = re.search(r"<!-- AI-SYNC-START -->(.*?)<!-- AI-SYNC-END -->", text, re.DOTALL)
    zone = m.group(1).strip()
    assert "专题：[[99-专题汇总-MOC]]" in zone
    assert zone.endswith(content.strip())


def test_ai_zone_empty_content(tmp_path):
    import re
    p = tmp_path / "n.md"
    fm = {"platform": "youtube", "platform_id": "abc", "title": "T", "tags": []}
    assert write_note_safely(p, fm, "初始", vault_dir=tmp_path) == "created"
    assert write_note_safely(p, fm, "", allow_update_ai_zone=True, vault_dir=tmp_path) == "updated_ai_zone"
    text = p.read_text(encoding="utf-8")
    m = re.search(r"<!-- AI-SYNC-START -->(.*?)<!-- AI-SYNC-END -->", text, re.DOTALL)
    assert m.group(1).strip() == "专题：[[99-专题汇总-MOC]]"


def test_parse_frontmatter_identity():
    from peaktome.knowledge import parse_frontmatter_identity
    assert parse_frontmatter_identity("---\nplatform: youtube\nplatform_id: abc\n---\n") == ("youtube", "abc")
    assert parse_frontmatter_identity('---\ndouyin_id: "123"\n---\n') == ("douyin", "123")
    assert parse_frontmatter_identity("---\ntitle: x\n---\n") == ("", "")
    assert parse_frontmatter_identity("无 frontmatter") == ("", "")


def test_build_identity_map(tmp_path):
    from peaktome.knowledge import build_identity_map
    (tmp_path / "a.md").write_text("---\nplatform: youtube\nplatform_id: v1\n---\n", encoding="utf-8")
    (tmp_path / "b.md").write_text("---\nplatform: youtube\nplatform_id: v2\n---\n", encoding="utf-8")
    (tmp_path / "c.md").write_text("无 frontmatter", encoding="utf-8")
    m = build_identity_map(tmp_path)
    assert len(m) == 2
    assert len(m[("youtube", "v1")]) == 1
    assert ("youtube", "v2") in m


# ---- Batch 3-B：YAML 安全序列化（写入—读取闭环）----

def _write_note(tmp_path, title, tags, **extra):
    from peaktome.knowledge import write_note_safely
    p = tmp_path / "n.md"
    fm = {"platform": "youtube", "platform_id": "abc", "title": title, "tags": tags}
    fm.update(extra)
    write_note_safely(p, fm, "AI 内容", vault_dir=tmp_path)
    return p


def test_fm_chinese_title_roundtrip(tmp_path):
    from peaktome.knowledge import parse_frontmatter
    p = _write_note(tmp_path, "学习笔记", ["RAG"])
    fm = parse_frontmatter(p.read_text(encoding="utf-8"))
    assert fm["title"] == "学习笔记"
    assert "学习笔记" in p.read_text(encoding="utf-8")  # allow_unicode，中文未转义


def test_fm_title_with_quotes(tmp_path):
    from peaktome.knowledge import parse_frontmatter
    title = "他说\"你好\"和'世界'"
    p = _write_note(tmp_path, title, [])
    assert parse_frontmatter(p.read_text(encoding="utf-8"))["title"] == title


def test_fm_title_with_backslash_and_path(tmp_path):
    from peaktome.knowledge import parse_frontmatter
    BS = chr(92)  # 反斜杠
    title = f"路径 D:{BS}Projects{BS}PeakTome"
    p = _write_note(tmp_path, title, [])
    assert parse_frontmatter(p.read_text(encoding="utf-8"))["title"] == title


def test_fm_title_with_newline(tmp_path):
    from peaktome.knowledge import parse_frontmatter
    title = "第一行\n第二行"
    p = _write_note(tmp_path, title, [])
    text = p.read_text(encoding="utf-8")
    assert parse_frontmatter(text)["title"] == title
    # Frontmatter 边界完整：只有一个开头的 --- 和一个结尾的 ---
    assert text.startswith("---\n")
    body = text.split("---\n", 1)[1]
    assert "\n---\n\n" in body


def test_fm_title_with_special_chars(tmp_path):
    from peaktome.knowledge import parse_frontmatter
    title = "标题: 含冒号 #含井号 &含and *星号 @at"
    p = _write_note(tmp_path, title, [])
    assert parse_frontmatter(p.read_text(encoding="utf-8"))["title"] == title


def test_fm_tags_numeric_strings(tmp_path):
    from peaktome.knowledge import parse_frontmatter
    p = _write_note(tmp_path, "T", ["123", "456"])
    tags = parse_frontmatter(p.read_text(encoding="utf-8"))["tags"]
    assert tags == ["123", "456"]
    assert all(isinstance(x, str) for x in tags)


def test_fm_tags_bool_null_strings(tmp_path):
    from peaktome.knowledge import parse_frontmatter
    p = _write_note(tmp_path, "T", ["true", "false", "null"])
    tags = parse_frontmatter(p.read_text(encoding="utf-8"))["tags"]
    assert tags == ["true", "false", "null"]
    assert all(isinstance(x, str) for x in tags)


def test_fm_platform_identity_new_format(tmp_path):
    from peaktome.knowledge import parse_frontmatter_identity
    p = _write_note(tmp_path, "T", [])
    assert parse_frontmatter_identity(p.read_text(encoding="utf-8")) == ("youtube", "abc")


def test_fm_manual_lock_new_format(tmp_path):
    from peaktome.knowledge import has_manual_lock
    p = _write_note(tmp_path, "T", [])
    text = p.read_text(encoding="utf-8")
    assert has_manual_lock(text) is False
    locked = text.replace("manual_lock: false", "manual_lock: true")
    assert has_manual_lock(locked) is True


def test_fm_legacy_douyin_id(tmp_path):
    from peaktome.knowledge import parse_frontmatter_identity
    text = '---\ndouyin_id: "7000000000000000002"\ntitle: "T"\nmanual_lock: false\n---\n'
    assert parse_frontmatter_identity(text) == ("douyin", "7000000000000000002")


def test_fm_ai_zone_update_preserves_frontmatter(tmp_path):
    from peaktome.knowledge import parse_frontmatter, write_note_safely
    p = tmp_path / "n.md"
    fm = {"platform": "youtube", "platform_id": "abc", "title": "原始标题", "tags": ["RAG"]}
    assert write_note_safely(p, fm, "第一版", vault_dir=tmp_path) == "created"
    assert write_note_safely(p, fm, "第二版", allow_update_ai_zone=True, vault_dir=tmp_path) == "updated_ai_zone"
    fm2 = parse_frontmatter(p.read_text(encoding="utf-8"))
    assert fm2["title"] == "原始标题"
    assert fm2["platform"] == "youtube"
    assert fm2["platform_id"] == "abc"


def test_fm_user_content_not_overwritten(tmp_path):
    from peaktome.knowledge import write_note_safely
    p = tmp_path / "n.md"
    fm = {"platform": "youtube", "platform_id": "abc", "title": "T", "tags": []}
    write_note_safely(p, fm, "第一版", vault_dir=tmp_path)
    text = p.read_text(encoding="utf-8")
    text = text.replace("## 我的批注与实践记录", "## 我的批注与实践记录\n\n用户自己的笔记内容")
    p.write_text(text, encoding="utf-8")
    write_note_safely(p, fm, "第二版", allow_update_ai_zone=True, vault_dir=tmp_path)
    assert "用户自己的笔记内容" in p.read_text(encoding="utf-8")


# ---- Goal 2 子批次 A：Obsidian YAML 标签确定性清洗 ----

def test_sanitize_obsidian_tags_rules():
    from peaktome.knowledge import sanitize_obsidian_tag, sanitize_obsidian_tags

    assert sanitize_obsidian_tag("Super Agent") == "Super-Agent"
    assert sanitize_obsidian_tag("  ##AI  编程  ") == "AI-编程"
    assert sanitize_obsidian_tag("AI/Agent 架构") == "AI/Agent-架构"
    assert sanitize_obsidian_tag("C++ & Rust!") == "C-Rust"
    assert sanitize_obsidian_tag("///---###") == ""
    assert sanitize_obsidian_tag(None) == ""
    assert sanitize_obsidian_tag(True) == ""

    cleaned = sanitize_obsidian_tags(
        [
            "Super Agent",
            "#Super Agent",
            "  Router-Worker  ",
            "AI: 工具?",
            "AI/ML",
            "   ",
            "###",
            None,
            "MCP",
        ]
    )
    assert cleaned == ["Super-Agent", "Router-Worker", "AI-工具", "AI/ML", "MCP"]


def test_write_note_safely_sanitizes_frontmatter_tags(tmp_path):
    from peaktome.knowledge import parse_frontmatter, write_note_safely

    p = tmp_path / "tags_clean.md"
    fm = {
        "platform": "bilibili",
        "platform_id": "BV1kr4h6fExw",
        "title": "标签清洗测试",
        "tags": ["视频知识库", "Super Agent", "#AI 工具", "Super Agent", "###", ""],
    }
    assert write_note_safely(p, fm, "AI 正文", vault_dir=tmp_path) == "created"
    parsed = parse_frontmatter(p.read_text(encoding="utf-8"))
    assert parsed["tags"] == ["视频知识库", "Super-Agent", "AI-工具"]
    assert all(" " not in t and not t.startswith("#") for t in parsed["tags"])


def test_fm_skips_empty_optional_fields(tmp_path):
    """空字符串的可选字段（author/collection/source_url/publish_time）应被跳过，减少 frontmatter 噪音。"""
    p = tmp_path / "note.md"
    fm = {**FM, "author": "", "collection": "", "source_url": "", "publish_time": ""}
    assert write_note_safely(p, fm, "AI 正文", vault_dir=tmp_path) == "created"
    text = p.read_text(encoding="utf-8")
    assert "collection:" not in text
    assert "author:" not in text
    assert "source_url:" not in text
    assert "publish_time:" not in text
    # 核心字段保留
    assert "platform:" in text
    assert "platform_id:" in text
    assert "title:" in text
    assert "manual_lock:" in text



def test_write_created_has_moc_and_next_review(tmp_path):
    import datetime as dt

    from peaktome.knowledge import parse_frontmatter

    p = tmp_path / "note.md"
    assert write_note_safely(p, FM, "AI 正文", vault_dir=tmp_path) == "created"
    text = p.read_text(encoding="utf-8")
    fm = parse_frontmatter(text)
    assert fm.get("moc") == "[[MOC-AI与大模型]]"
    expected = (dt.date.today() + dt.timedelta(days=7)).isoformat()
    assert fm.get("next_review") == expected
    assert "专题：[[MOC-AI与大模型]]" in text


def test_moc_fallback_to_index_for_unknown_category(tmp_path):
    from peaktome.knowledge import parse_frontmatter

    p = tmp_path / "note.md"
    fm = dict(FM)
    fm["category"] = "其他学习资料"
    assert write_note_safely(p, fm, "AI 正文", vault_dir=tmp_path) == "created"
    text = p.read_text(encoding="utf-8")
    assert parse_frontmatter(text).get("moc") == "[[99-专题汇总-MOC]]"
    assert "专题：[[99-专题汇总-MOC]]" in text


def test_manual_lock_preserves_moc_and_next_review(tmp_path):
    from peaktome.knowledge import parse_frontmatter

    p = tmp_path / "note.md"
    assert write_note_safely(p, FM, "AI 正文", vault_dir=tmp_path) == "created"
    text = p.read_text(encoding="utf-8")
    fm_before = parse_frontmatter(text)
    locked = text.replace("manual_lock: false", "manual_lock: true")
    p.write_text(locked + "\n我的人工批注\n", encoding="utf-8")
    assert write_note_safely(p, FM, "试图覆盖", allow_update_ai_zone=True, vault_dir=tmp_path) == "skipped_locked"
    after = p.read_text(encoding="utf-8")
    assert parse_frontmatter(after).get("moc") == fm_before.get("moc")
    assert parse_frontmatter(after).get("next_review") == fm_before.get("next_review")
    assert "我的人工批注" in after
    assert "试图覆盖" not in after
