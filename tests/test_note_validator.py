"""Stage 1 Early B：确定性、只读 Markdown Note Validator 单元测试。"""
from __future__ import annotations

from pathlib import Path

import pytest

from videokb.knowledge import (
    AI_END,
    AI_START,
    validate_note_file,
    validate_note_text,
    validate_vault,
    write_note_safely,
)


def _valid_note_md(
    *,
    platform: str = "youtube",
    platform_id: str = "vid_001",
    extra_fm: str = "",
    body: str | None = None,
) -> str:
    if body is None:
        body = f"# 标题\n\n{AI_START}\nAI 摘要内容\n{AI_END}\n\n## 我的批注\n"
    return f"---\nplatform: {platform}\nplatform_id: {platform_id}\n{extra_fm}---\n\n{body}"


# ---- 1. 正常笔记、历史笔记、MOC 笔记、UTF-8 BOM + CRLF ----

def test_valid_generated_note_and_moc_note(tmp_path):
    note_path = tmp_path / "note.md"
    fm = {
        "platform": "youtube",
        "platform_id": "abc_123",
        "title": "标题: 含冒号与\"引号\"\n第二行",
        "author": "作者A",
        "source_type": "favorite",
        "collection": "收藏夹",
        "source_url": "https://www.youtube.com/watch?v=abc_123",
        "publish_time": "2026-12-08",
        "category": "AI与大模型",
        "needs_visual": False,
        "tags": ["视频知识库", "youtube", "AI与大模型", "RAG"],
    }
    assert write_note_safely(note_path, fm, "## 一句话结论\n测试") == "created"

    res = validate_note_file(note_path)
    assert res.ok is True
    assert res.errors == ()
    assert res.identity == ("youtube", "abc_123")
    assert res.is_legacy_format is False

    # MOC 笔记（platform: moc）同样合法
    moc_path = tmp_path / "99-专题汇总-MOC" / "MOC-RAG系统化学习指南.md"
    moc_fm = {
        "platform": "moc",
        "platform_id": "moc_rag",
        "title": "RAG 系统化学习指南",
        "author": "AI 专题整合",
        "source_type": "moc_synthesis",
        "collection": "RAG",
        "source_url": "",
        "publish_time": "2026-12-08",
        "category": "专题汇总",
        "needs_visual": False,
        "tags": ["MOC", "专题汇总", "RAG"],
    }
    assert write_note_safely(moc_path, moc_fm, "## 专题框架\n内容") == "created"
    moc_res = validate_note_file(moc_path)
    assert moc_res.ok is True
    assert moc_res.identity == ("moc", "moc_rag")


def test_legacy_notes_and_bom_crlf_compatibility(tmp_path):
    # 1. 旧 douyin_id 字符串格式 + 未加引号日期 + 空 tags + 字符串 manual_lock
    legacy_str = (
        "---\n"
        'douyin_id: "7714466815681875241"\n'
        "title: 历史抖音笔记\n"
        "publish_time: 2026-01-15\n"
        "synced_at: 2026-01-16\n"
        'manual_lock: "false"\n'
        "tags: \n"
        "---\n\n"
        f"{AI_START}\n旧摘要\n{AI_END}\n"
    )
    res1 = validate_note_text(legacy_str)
    assert res1.ok is True
    assert res1.identity == ("douyin", "7714466815681875241")
    assert res1.is_legacy_format is True

    # 2. 旧 douyin_id 未加引号整数格式 + 逗号分隔 tags 字符串
    legacy_int = (
        "---\n"
        "douyin_id: 7714466815681875242\n"
        "tags: RAG, Agent\n"
        "---\n\n"
        f"{AI_START}\n旧摘要\n{AI_END}\n"
    )
    res2 = validate_note_text(legacy_int)
    assert res2.ok is True
    assert res2.identity == ("douyin", "7714466815681875242")
    assert res2.is_legacy_format is True

    # 3. UTF-8 BOM + CRLF 笔记文件
    bom_file = tmp_path / "bom.md"
    raw = (
        "\ufeff---\r\n"
        "platform: bilibili\r\n"
        "platform_id: BV1xx411c7mD\r\n"
        "manual_lock: true\r\n"
        "---\r\n\r\n"
        f"{AI_START}\r\n正文\r\n{AI_END}\r\n"
    ).encode("utf-8")
    bom_file.write_bytes(raw)
    res3 = validate_note_file(bom_file)
    assert res3.ok is True
    assert res3.identity == ("bilibili", "BV1xx411c7mD")
    assert bom_file.read_bytes() == raw


# ---- 2. Frontmatter 缺失与损坏 ----

def test_missing_and_corrupt_frontmatter(tmp_path):
    # 缺失 frontmatter
    p_missing = tmp_path / "no_fm.md"
    p_missing.write_text(f"# 只有正文\n\n{AI_START}\n内容\n{AI_END}\n", encoding="utf-8")
    r_missing = validate_note_file(p_missing)
    assert r_missing.ok is False
    assert [i.code for i in r_missing.errors] == ["frontmatter_missing"]
    assert r_missing.errors[0].path == p_missing
    assert r_missing.errors[0].message

    # 未闭合 frontmatter
    r_unclosed = validate_note_text(f"---\nplatform: youtube\nplatform_id: v1\n{AI_START}\n内容\n{AI_END}\n")
    assert r_unclosed.ok is False
    assert any(i.code == "frontmatter_missing" for i in r_unclosed.errors)

    # 语法损坏 YAML（仍可通过正则兜底提取身份以支持后续冲突检测）
    broken = (
        "---\n"
        'title: "未闭合引号\n'
        "platform: youtube\n"
        "platform_id: broken_01\n"
        "---\n\n"
        f"{AI_START}\n内容\n{AI_END}\n"
    )
    r_broken = validate_note_text(broken, path=tmp_path / "broken.md")
    assert r_broken.ok is False
    assert [i.code for i in r_broken.errors] == ["frontmatter_yaml_invalid"]
    assert r_broken.identity == ("youtube", "broken_01")

    # 非 mapping 的 YAML（如列表）
    list_fm = f"---\n- item1\n- item2\n---\n\n{AI_START}\n内容\n{AI_END}\n"
    r_list = validate_note_text(list_fm)
    assert r_list.ok is False
    assert [i.code for i in r_list.errors] == ["frontmatter_not_mapping"]


# ---- 3. 身份字段缺失与无效 ----

@pytest.mark.parametrize(
    "fm_block,expected_codes",
    [
        ("title: 无身份字段\n", {"identity_missing"}),
        ("platform: youtube\n", {"invalid_platform_id"}),
        ("platform_id: vid1\n", {"invalid_platform"}),
        ("platform: unknown_site\nplatform_id: vid1\n", {"invalid_platform"}),
        ("platform: YouTube\nplatform_id: vid1\n", {"invalid_platform"}),
        ("platform: 123\nplatform_id: vid1\n", {"invalid_platform"}),
        ('platform: youtube\nplatform_id: ""\n', {"invalid_platform_id"}),
        ("platform: youtube\nplatform_id: true\n", {"invalid_platform_id"}),
        ("platform: youtube\nplatform_id: ../escape\n", {"invalid_platform_id"}),
        ("platform: youtube\nplatform_id: a/b\n", {"invalid_platform_id"}),
        ('douyin_id: ""\n', {"invalid_platform_id"}),
        ("douyin_id: [1, 2]\n", {"invalid_platform_id"}),
    ],
)
def test_identity_validation_errors(fm_block, expected_codes):
    md = f"---\n{fm_block}---\n\n{AI_START}\n内容\n{AI_END}\n"
    res = validate_note_text(md)
    assert res.ok is False
    assert expected_codes.issubset({i.code for i in res.errors})
    assert res.identity is None


# ---- 4. YAML 字段类型结构校验 ----

@pytest.mark.parametrize(
    "extra_fm",
    [
        "tags: \n  key: value\n",
        "tags: \n  - key: value\n",
        "tags: \n  - null\n",
        "tags: 123\n",
        "manual_lock: maybe\n",
        "manual_lock: 1\n",
        "manual_lock: [true]\n",
        "needs_visual: yes_please\n",
        "title: [a, b]\n",
        "author: {name: x}\n",
        "source_url: 12345\n",
        "publish_time: [2026]\n",
        "synced_at: {date: 2026}\n",
    ],
)
def test_yaml_field_type_errors(extra_fm):
    res = validate_note_text(_valid_note_md(extra_fm=extra_fm))
    assert res.ok is False
    assert any(i.code == "invalid_field_type" for i in res.errors)


# ---- 5. AI-SYNC 标记缺失、倒序、单侧、重复、畸形 ----

@pytest.mark.parametrize(
    "body,expected_code",
    [
        ("只有普通正文，没有任何标记。\n", "ai_sync_markers_missing"),
        (f"前言\n{AI_END}\n正文\n{AI_START}\n后记\n", "ai_sync_markers_invalid"),
        (f"{AI_START}\n仅有开始标记\n", "ai_sync_markers_invalid"),
        (f"仅有结束标记\n{AI_END}\n", "ai_sync_markers_invalid"),
        (f"{AI_START}\nA\n{AI_START}\nB\n{AI_END}\n", "ai_sync_markers_invalid"),
        (f"{AI_START}\nA\n{AI_END}\nB\n{AI_END}\n", "ai_sync_markers_invalid"),
        (f"<!-- AI-SYNC-START 畸形\n内容\n{AI_END}\n", "ai_sync_markers_invalid"),
        (f"{AI_START}\n内容\n<!-- AI-SYNC-END -->\n<!-- AI-SYNC-START\n", "ai_sync_markers_invalid"),
    ],
)
def test_ai_sync_marker_validation(body, expected_code):
    res = validate_note_text(_valid_note_md(body=body))
    assert res.ok is False
    assert [i.code for i in res.errors] == [expected_code]
    assert res.errors[0].message


def test_optional_disable_ai_sync_requirement():
    md = _valid_note_md(body="# 纯手工笔记，无 AI-SYNC 标记\n")
    res = validate_note_text(md, require_ai_sync_markers=False)
    assert res.ok is True


# ---- 6. Vault 级校验、重复身份冲突、文件异常与严格只读保证 ----

def test_vault_validation_detects_duplicate_identities_and_is_strictly_readonly(tmp_path):
    vault = tmp_path / "vault"
    sub_a = vault / "01-AI与大模型"
    sub_b = vault / "00-Inbox-待复核"
    sub_a.mkdir(parents=True)
    sub_b.mkdir(parents=True)

    # 正常唯一笔记
    ok_note = sub_a / "ok.md"
    ok_note.write_text(_valid_note_md(platform="youtube", platform_id="unique_1"), encoding="utf-8")

    # 跨目录重复身份（标准格式 + 旧 douyin_id 格式映射到同一 ("douyin", "771")）
    dup_a = sub_a / "dup_new.md"
    dup_b = sub_b / "dup_legacy.md"
    dup_a.write_text(_valid_note_md(platform="douyin", platform_id="771"), encoding="utf-8")
    dup_b.write_text(
        f'---\ndouyin_id: "771"\n---\n\n{AI_START}\n旧版\n{AI_END}\n',
        encoding="utf-8",
    )

    # 损坏 YAML 笔记也共享另一身份，验证正则兜底仍能发现冲突
    broken_dup_1 = sub_a / "b1.md"
    broken_dup_2 = sub_b / "b2.md"
    broken_dup_1.write_text(_valid_note_md(platform="bilibili", platform_id="BV999"), encoding="utf-8")
    broken_dup_2.write_text(
        f'---\ntitle: "未闭合\nplatform: bilibili\nplatform_id: BV999\n---\n\n{AI_START}\n内容\n{AI_END}\n',
        encoding="utf-8",
    )

    # 非 UTF-8 损坏编码文件
    bad_enc = sub_b / "bad_encoding.md"
    bad_enc.write_bytes(b"\xff\xfe\x00\x00invalid-utf8")

    # 记录校验前完整文件快照（验证严格只读：不修改、不新增、不删除）
    before_snapshot = {
        p.relative_to(vault).as_posix(): p.read_bytes()
        for p in sorted(vault.rglob("*"))
        if p.is_file()
    }

    report = validate_vault(vault)
    assert report.checked_files == 6
    assert report.ok is False

    # 精确捕获 2 组身份冲突（douyin/771 与 bilibili/BV999）
    assert len(report.identity_conflicts) == 2
    conflict_msgs = [c.message for c in report.identity_conflicts]
    assert any("douyin/771" in m for m in conflict_msgs)
    assert any("bilibili/BV999" in m for m in conflict_msgs)
    for c in report.identity_conflicts:
        assert c.code == "identity_conflict"
        assert c.path is not None
        assert len(c.related_paths) == 2

    # 编码错误与 YAML 损坏错误均有明确路径与类别
    all_codes = {(i.path, i.code) for i in report.errors}
    assert (bad_enc, "invalid_encoding") in all_codes
    assert (broken_dup_2, "frontmatter_yaml_invalid") in all_codes

    # 严格只读验证：校验后目录内文件集合与原始字节 100% 不变
    after_snapshot = {
        p.relative_to(vault).as_posix(): p.read_bytes()
        for p in sorted(vault.rglob("*"))
        if p.is_file()
    }
    assert after_snapshot == before_snapshot


def test_missing_file_and_missing_vault(tmp_path):
    missing_file = tmp_path / "does_not_exist.md"
    res = validate_note_file(missing_file)
    assert res.ok is False
    assert [i.code for i in res.errors] == ["file_not_found"]
    assert res.errors[0].path == missing_file

    missing_vault = tmp_path / "no_such_vault"
    report = validate_vault(missing_vault)
    assert report.ok is False
    assert report.checked_files == 0
    assert [i.code for i in report.errors] == ["vault_not_found"]
    assert report.errors[0].path == missing_vault


def test_clean_vault_with_modern_legacy_and_moc_notes_passes(tmp_path):
    vault = tmp_path / "clean_vault"
    (vault / "01-AI与大模型").mkdir(parents=True)
    (vault / "99-专题汇总-MOC").mkdir(parents=True)

    (vault / "01-AI与大模型" / "yt.md").write_text(
        _valid_note_md(platform="youtube", platform_id="yt_ok"), encoding="utf-8"
    )
    (vault / "01-AI与大模型" / "legacy.md").write_text(
        f'---\ndouyin_id: "7700000000000000001"\ntitle: 旧抖音\n---\n\n{AI_START}\n内容\n{AI_END}\n',
        encoding="utf-8",
    )
    (vault / "99-专题汇总-MOC" / "MOC-RAG.md").write_text(
        _valid_note_md(platform="moc", platform_id="moc_rag"), encoding="utf-8"
    )

    report = validate_vault(vault)
    assert report.ok is True
    assert report.checked_files == 3
    assert report.errors == ()
    assert report.identity_conflicts == ()
