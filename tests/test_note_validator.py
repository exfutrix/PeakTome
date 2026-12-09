"""Stage 1 Early B：确定性、只读 Markdown Note Validator 单元测试。"""
from __future__ import annotations

from pathlib import Path

import pytest

from peaktome.knowledge import (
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
    assert write_note_safely(note_path, fm, "## 一句话结论\n测试", vault_dir=tmp_path) == "created"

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
    assert write_note_safely(moc_path, moc_fm, "## 专题框架\n内容", vault_dir=tmp_path) == "created"
    moc_res = validate_note_file(moc_path)
    assert moc_res.ok is True
    assert moc_res.identity == ("moc", "moc_rag")


def test_legacy_notes_and_bom_crlf_compatibility(tmp_path):
    # 1. 旧 douyin_id 字符串格式 + 未加引号日期 + 空 tags + 字符串 manual_lock
    legacy_str = (
        "---\n"
        'douyin_id: "7000000000000000002"\n'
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
    assert res1.identity == ("douyin", "7000000000000000002")
    assert res1.is_legacy_format is True

    # 2. 旧 douyin_id 未加引号整数格式 + 逗号分隔 tags 字符串
    legacy_int = (
        "---\n"
        "douyin_id: 7000000000000000003\n"
        "tags: RAG, Agent\n"
        "---\n\n"
        f"{AI_START}\n旧摘要\n{AI_END}\n"
    )
    res2 = validate_note_text(legacy_int)
    assert res2.ok is True
    assert res2.identity == ("douyin", "7000000000000000003")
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
    assert report.validated_files == 3
    assert report.skipped_files == 0
    assert report.errors == ()
    assert report.identity_conflicts == ()


# ---- 7. Stage 1 Early B.1：Vault 扫描边界、隐藏目录与 exclude_dirs ----

def test_vault_excludes_hidden_dirs_and_custom_exclude_dirs(tmp_path):
    # 即使 Vault 本身位于隐藏父目录 (.cache) 下，也只按 Vault 内相对路径判断排除
    vault = tmp_path / ".cache_parent" / "vault"
    (vault / "01.AI-notes").mkdir(parents=True)       # 目录名中间含点号，绝不能误排除
    (vault / "v1.0" / "sub").mkdir(parents=True)      # 含点号的普通嵌套目录
    (vault / ".obsidian" / "plugins" / "p").mkdir(parents=True)
    (vault / ".trash").mkdir(parents=True)
    (vault / ".git").mkdir(parents=True)
    (vault / ".hidden_custom").mkdir(parents=True)
    (vault / "Templates").mkdir(parents=True)
    (vault / "Archive" / "Old").mkdir(parents=True)
    (vault / "Archive" / "Keep").mkdir(parents=True)

    # 正常托管笔记（含目录名中间带点号的路径）
    good_a = vault / "01.AI-notes" / "note.v1.md"
    good_b = vault / "v1.0" / "sub" / "bili.md"
    good_c = vault / "Archive" / "Keep" / "kept.md"
    good_a.write_text(_valid_note_md(platform="youtube", platform_id="yt_1"), encoding="utf-8")
    good_b.write_text(_valid_note_md(platform="bilibili", platform_id="BV123"), encoding="utf-8")
    good_c.write_text(_valid_note_md(platform="douyin", platform_id="7701"), encoding="utf-8")

    # 回收站中留有同身份旧副本：默认排除 .trash，绝不能误报 identity_conflict
    (vault / ".trash" / "note.v1.md").write_text(
        _valid_note_md(platform="youtube", platform_id="yt_1"), encoding="utf-8"
    )
    # .obsidian / .git / 其他隐藏目录中的无 frontmatter Markdown：默认排除
    (vault / ".obsidian" / "plugins" / "p" / "readme.md").write_text("# 插件说明\n", encoding="utf-8")
    (vault / ".git" / "COMMIT_EDITMSG.md").write_text("commit msg\n", encoding="utf-8")
    (vault / ".hidden_custom" / "secret.md").write_text("hidden\n", encoding="utf-8")

    # 自定义排除目录中的无效笔记（含同身份副本）
    (vault / "Templates" / "tpl.md").write_text(
        _valid_note_md(platform="youtube", platform_id="yt_1", body="无标记"), encoding="utf-8"
    )
    (vault / "Archive" / "Old" / "old_dup.md").write_text(
        _valid_note_md(platform="douyin", platform_id="7701"), encoding="utf-8"
    )

    report = validate_vault(
        vault,
        mode="strict_all",
        exclude_dirs=["Templates", "Archive/Old"],
    )
    assert report.ok is True
    assert report.checked_files == 3
    assert report.validated_files == 3
    assert report.skipped_files == 0
    assert report.identity_conflicts == ()
    scanned = [r.path.relative_to(vault).as_posix() for r in report.results]
    assert scanned == [
        "01.AI-notes/note.v1.md",
        "Archive/Keep/kept.md",
        "v1.0/sub/bili.md",
    ]


# ---- 8. Stage 1 Early B.1：符号链接与越界路径防护 ----

def test_symlink_file_and_dir_blocked_unit_mock(tmp_path, monkeypatch):
    """无符号链接权限环境下用 mock 验证文件符号链接、目录符号链接与 resolve 越界均不读取外部内容。"""
    vault = tmp_path / "vault"
    outside = tmp_path / "outside"
    vault.mkdir()
    outside.mkdir()

    outside_secret = outside / "secret.md"
    outside_secret.write_text("EXTERNAL_SECRET_DATA", encoding="utf-8")

    normal = vault / "normal.md"
    normal.write_text(_valid_note_md(platform="youtube", platform_id="ok1"), encoding="utf-8")

    fake_sym_file = vault / "sym_outside.md"
    fake_sym_file.write_text("SHOULD_NOT_BE_READ", encoding="utf-8")

    fake_escape_file = vault / "junction_escape.md"
    fake_escape_file.write_text("SHOULD_NOT_BE_READ", encoding="utf-8")

    fake_sym_dir = vault / "sym_dir"
    fake_sym_dir.mkdir()
    (fake_sym_dir / "nested.md").write_text("SHOULD_NOT_BE_READ", encoding="utf-8")

    orig_is_symlink = Path.is_symlink
    orig_resolve = Path.resolve
    orig_read_bytes = Path.read_bytes
    read_paths: list[Path] = []

    def _fake_is_symlink(self: Path) -> bool:
        if self == fake_sym_file or self == fake_sym_dir:
            return True
        return orig_is_symlink(self)

    def _fake_resolve(self: Path, strict: bool = False) -> Path:
        if self == fake_sym_file or self == fake_escape_file:
            return orig_resolve(outside_secret, strict=False)
        return orig_resolve(self, strict=strict)

    def _spy_read_bytes(self: Path) -> bytes:
        read_paths.append(self)
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "is_symlink", _fake_is_symlink)
    monkeypatch.setattr(Path, "resolve", _fake_resolve)
    monkeypatch.setattr(Path, "read_bytes", _spy_read_bytes)

    report = validate_vault(vault)

    # 绝不读取任何符号链接文件、越界文件或符号链接目录下的文件
    assert fake_sym_file not in read_paths
    assert fake_escape_file not in read_paths
    assert outside_secret not in read_paths
    assert (fake_sym_dir / "nested.md") not in read_paths
    assert normal in read_paths

    by_path = {r.path: r for r in report.results}
    # 符号链接文件：明确 skipped 状态 + symlink_skipped warning
    sym_res = by_path[fake_sym_file]
    assert sym_res.status == "skipped"
    assert sym_res.skipped is True
    assert sym_res.ok is False
    assert sym_res.skipped_reason == "symlink"
    assert [i.code for i in sym_res.warnings] == ["symlink_skipped"]
    assert "Vault 根目录之外" in sym_res.warnings[0].message

    # resolve 越出 Vault 根目录的非符号链接路径：明确拒绝并报 path_outside_vault error
    esc_res = by_path[fake_escape_file]
    assert esc_res.status == "error"
    assert esc_res.ok is False
    assert [i.code for i in esc_res.errors] == ["path_outside_vault"]

    # 目录符号链接：不递归跟随并记录 symlink_dir_skipped warning
    assert any(w.code == "symlink_dir_skipped" and w.path == fake_sym_dir for w in report.vault_warnings)
    assert (fake_sym_dir / "nested.md") not in by_path

    # 直接调用 validate_note_file 传入越出 vault_root 的路径同样拒绝且不读取
    read_paths.clear()
    direct_esc = validate_note_file(outside_secret, vault_root=vault)
    assert direct_esc.ok is False
    assert [i.code for i in direct_esc.errors] == ["path_outside_vault"]
    assert outside_secret not in read_paths


def test_real_os_symlink_file_and_dir_skipped_without_reading(tmp_path, monkeypatch):
    """在支持真实 OS 符号链接的环境（Ubuntu / 有权限 Windows）验证不跟随文件与目录符号链接。"""
    import os

    vault = tmp_path / "vault"
    outside = tmp_path / "outside"
    vault.mkdir()
    outside.mkdir()

    outside_md = outside / "outside_note.md"
    outside_md.write_text(_valid_note_md(platform="youtube", platform_id="ext_1"), encoding="utf-8")
    outside_dir = outside / "ext_dir"
    outside_dir.mkdir()
    (outside_dir / "hidden_inside.md").write_text(
        _valid_note_md(platform="youtube", platform_id="ext_2"), encoding="utf-8"
    )

    sym_md = vault / "link_outside.md"
    sym_dir = vault / "link_dir"
    try:
        os.symlink(outside_md, sym_md)
        os.symlink(outside_dir, sym_dir, target_is_directory=True)
    except OSError as e:
        pytest.skip(f"当前平台/权限不支持创建 OS 符号链接（{e}），已由单元测试覆盖")

    orig_read_bytes = Path.read_bytes
    read_paths: list[Path] = []

    def _spy_read_bytes(self: Path) -> bytes:
        read_paths.append(self)
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _spy_read_bytes)

    report = validate_vault(vault)
    assert sym_md not in read_paths
    assert outside_md not in read_paths
    assert (outside_dir / "hidden_inside.md") not in read_paths
    assert report.ok is True
    assert report.skipped_files == 1
    assert report.results[0].status == "skipped"
    assert report.results[0].skipped_reason == "symlink"
    assert any(w.code == "symlink_skipped" for w in report.warnings)
    assert any(w.code == "symlink_dir_skipped" for w in report.vault_warnings)


# ---- 9. Stage 1 Early B.1：managed_only vs strict_all 与 manual_lock 语义 ----

def test_managed_only_vs_strict_all_on_mixed_vault(tmp_path):
    vault = tmp_path / "mixed_vault"
    vault.mkdir()

    # 1) 正常 PeakTome 托管笔记
    managed_ok = vault / "managed_ok.md"
    managed_ok.write_text(_valid_note_md(platform="youtube", platform_id="yt_1"), encoding="utf-8")

    # 2) 普通手工笔记（无 frontmatter）
    manual_plain = vault / "manual_plain.md"
    manual_plain.write_text("# 个人读书笔记\n\n纯手工记录，不含任何同步标记。\n", encoding="utf-8")

    # 3) 普通手工笔记（含普通 frontmatter 与 manual_lock: true，但无 PeakTome 身份）
    manual_with_lock = vault / "manual_with_lock.md"
    manual_with_lock.write_text(
        "---\ntitle: 日记\ntags: [日常]\nmanual_lock: true\n---\n\n# 今天复盘\n",
        encoding="utf-8",
    )

    # 4) 普通技术笔记（仅含非 PeakTome 的 platform: linux，不含 platform_id）
    manual_tech = vault / "manual_tech.md"
    manual_tech.write_text("---\ntitle: Linux\nplatform: linux\n---\n\n笔记正文\n", encoding="utf-8")

    # 5) 普通模板（损坏 YAML 但不含任何 PeakTome 身份）
    manual_tpl = vault / "manual_tpl.md"
    manual_tpl.write_text('---\ntitle: "模板草稿\n---\n\n内容\n', encoding="utf-8")

    # 默认模式为 managed_only：普通手工笔记以明确 skipped 语义跳过，不报错误
    report_managed = validate_vault(vault)
    assert report_managed.mode == "managed_only"
    assert report_managed.ok is True
    assert report_managed.errors == ()
    assert report_managed.checked_files == 5
    assert report_managed.validated_files == 1
    assert report_managed.skipped_files == 4
    assert report_managed.identity_conflicts == ()

    by_name = {r.path.name: r for r in report_managed.results}
    assert by_name["managed_ok.md"].status == "ok"
    assert by_name["managed_ok.md"].ok is True
    assert by_name["managed_ok.md"].skipped is False

    for manual_name in ("manual_plain.md", "manual_with_lock.md", "manual_tech.md", "manual_tpl.md"):
        r = by_name[manual_name]
        assert r.status == "skipped"
        assert r.skipped is True
        assert r.ok is False  # 不混淆为校验成功
        assert r.skipped_reason == "unmanaged_note"
        assert r.errors == ()

    # 单篇文本/文件接口显式使用 managed_only 也支持 skipped 语义
    r_single_skip = validate_note_text(manual_with_lock.read_text(encoding="utf-8"), mode="managed_only")
    assert r_single_skip.status == "skipped"
    assert r_single_skip.skipped_reason == "unmanaged_note"
    assert r_single_skip.ok is False

    # 显式 strict_all 模式：所有手工笔记均按原严格规则报告错误
    report_strict = validate_vault(vault, mode="strict_all")
    assert report_strict.mode == "strict_all"
    assert report_strict.ok is False
    assert report_strict.validated_files == 5
    assert report_strict.skipped_files == 0

    strict_by_name = {r.path.name: r for r in report_strict.results}
    assert {"frontmatter_missing", "ai_sync_markers_missing"} == {
        i.code for i in strict_by_name["manual_plain.md"].errors
    }
    assert {"identity_missing", "ai_sync_markers_missing"} == {
        i.code for i in strict_by_name["manual_with_lock.md"].errors
    }
    assert "invalid_platform" in {i.code for i in strict_by_name["manual_tech.md"].errors}
    assert "frontmatter_yaml_invalid" in {i.code for i in strict_by_name["manual_tpl.md"].errors}

    # 非法 mode 显式报错
    with pytest.raises(ValueError):
        validate_note_text("hi", mode="invalid_mode")  # type: ignore[arg-type]


def test_manual_lock_missing_vs_malformed_ai_sync_and_readonly(tmp_path):
    vault = tmp_path / "lock_vault"
    vault.mkdir()

    # 1) 有效 PeakTome 身份 + manual_lock: true + 缺少 AI-SYNC 标记 -> 降级 warning，不报 error
    locked_no_markers = vault / "locked_no_markers.md"
    raw_locked = (
        "---\n"
        "platform: youtube\n"
        "platform_id: vid_lock_1\n"
        "manual_lock: true\n"
        "---\n\n"
        "# 用户彻底重写后的锁定笔记\n"
    )
    locked_no_markers.write_text(raw_locked, encoding="utf-8")

    # 字符串 "true" 同样兼容
    locked_str_res = validate_note_text(raw_locked.replace("manual_lock: true", 'manual_lock: "true"'))
    assert locked_str_res.ok is True
    assert locked_str_res.errors == ()
    assert [w.code for w in locked_str_res.warnings] == ["ai_sync_markers_missing"]

    # 2) 有效 PeakTome 身份 + manual_lock: true + 畸形 AI-SYNC 标记 -> 仍报 error
    locked_bad_markers = vault / "locked_bad_markers.md"
    raw_bad = (
        "---\n"
        "platform: youtube\n"
        "platform_id: vid_lock_2\n"
        "manual_lock: true\n"
        "---\n\n"
        f"{AI_END}\n倒序标记\n{AI_START}\n"
    )
    locked_bad_markers.write_text(raw_bad, encoding="utf-8")

    # 3) 有效 PeakTome 身份 + manual_lock: true + 字段类型错误 -> 仍报 error
    locked_bad_type = vault / "locked_bad_type.md"
    locked_bad_type.write_text(
        "---\nplatform: youtube\nplatform_id: vid_lock_3\nmanual_lock: true\ntags: 123\n---\n\n正文\n",
        encoding="utf-8",
    )

    # 4) 两个 manual_lock: true 笔记身份重复 -> 重复身份冲突仍正常检测
    locked_dup = vault / "locked_dup.md"
    locked_dup.write_text(raw_locked, encoding="utf-8")

    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in vault.iterdir()}
    report = validate_vault(vault)
    after = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in vault.iterdir()}
    assert before == after  # 绝不自动添加或修复 AI-SYNC 标记

    by_name = {r.path.name: r for r in report.results}
    r1 = by_name["locked_no_markers.md"]
    assert r1.ok is True
    assert r1.errors == ()
    assert [w.code for w in r1.warnings] == ["ai_sync_markers_missing"]

    r2 = by_name["locked_bad_markers.md"]
    assert r2.ok is False
    assert [e.code for e in r2.errors] == ["ai_sync_markers_invalid"]

    r3 = by_name["locked_bad_type.md"]
    assert r3.ok is False
    assert [e.code for e in r3.errors] == ["invalid_field_type"]
    assert [w.code for w in r3.warnings] == ["ai_sync_markers_missing"]

    assert len(report.identity_conflicts) == 1
    assert "youtube/vid_lock_1" in report.identity_conflicts[0].message


# ---- 10. Stage 1 Early B.1：损坏 YAML 顶层身份兜底保守性测试 ----

def test_broken_yaml_fallback_identity_rules():
    # 1) 整行注释：绝不误提取
    r_comment = validate_note_text(
        f'---\ntitle: "未闭合\n# platform: youtube\n# platform_id: v1\n---\n\n{AI_START}\nx\n{AI_END}\n'
    )
    assert r_comment.identity is None
    assert [e.code for e in r_comment.errors] == ["frontmatter_yaml_invalid"]

    # 2) 缩进嵌套键：绝不误提取为顶层身份
    r_nested = validate_note_text(
        f'---\ntitle: "未闭合\nmeta: \n  platform: youtube\n  platform_id: v1\n---\n\n{AI_START}\nx\n{AI_END}\n'
    )
    assert r_nested.identity is None

    # 3) 行内注释（无引号、双引号、单引号，含引号内 # 字面量）
    r_inline = validate_note_text(
        f'---\ntitle: "未闭合\nplatform: youtube # 来源平台\nplatform_id: vid_100 # 唯一ID\n---\n\n{AI_START}\nx\n{AI_END}\n'
    )
    assert r_inline.identity == ("youtube", "vid_100")
    assert r_inline.is_legacy_format is False

    r_quoted_inline = validate_note_text(
        f'---\ntitle: "未闭合\nplatform: "bilibili" # 注释\nplatform_id: \'BV1#hash\' # 保留引号内井号\n---\n\n{AI_START}\nx\n{AI_END}\n'
    )
    assert r_quoted_inline.identity == ("bilibili", "BV1#hash")

    # 4) 非法 platform / 非法 platform_id / 未闭合引号 / 顶层重复键：绝不强行推断
    for bad_fm in (
        'title: "未闭合\nplatform: unknown_site\nplatform_id: v1\n',
        'title: "未闭合\nplatform: youtube\nplatform_id: ../escape\n',
        'title: "未闭合\nplatform: youtube\nplatform_id: true\n',
        'title: "未闭合\nplatform: "youtube\nplatform_id: v1\n',
        'title: "未闭合\nplatform: youtube\nplatform_id: v1\nplatform_id: v2\n',
        'title: "未闭合\nplatform: youtube\nplatform_id: [1, 2]\n',
    ):
        res = validate_note_text(f"---\n{bad_fm}---\n\n{AI_START}\nx\n{AI_END}\n")
        assert res.identity is None

    # 5) 合法历史 douyin_id（字符串 & 整数 + 行内注释）
    r_leg_str = validate_note_text(
        f'---\ntitle: "未闭合\ndouyin_id: "7000000000000000002" # 旧ID\n---\n\n{AI_START}\nx\n{AI_END}\n'
    )
    assert r_leg_str.identity == ("douyin", "7000000000000000002")
    assert r_leg_str.is_legacy_format is True

    r_leg_int = validate_note_text(
        f'---\ntitle: "未闭合\ndouyin_id: 7000000000000000003 # 旧数字ID\n---\n\n{AI_START}\nx\n{AI_END}\n'
    )
    assert r_leg_int.identity == ("douyin", "7000000000000000003")
    assert r_leg_int.is_legacy_format is True


def test_identity_conflicts_not_polluted_by_invalid_fallback_or_manual_notes(tmp_path):
    vault = tmp_path / "conflict_vault"
    vault.mkdir()

    # 非法兜底身份在两篇损坏 YAML 文件中重复：绝不能进入 identity_conflicts
    (vault / "bad_fb_1.md").write_text(
        f'---\ntitle: "未闭合\nplatform: fake_site\nplatform_id: ../bad\n---\n{AI_START}\nx\n{AI_END}\n',
        encoding="utf-8",
    )
    (vault / "bad_fb_2.md").write_text(
        f'---\ntitle: "未闭合\nplatform: fake_site\nplatform_id: ../bad\n---\n{AI_START}\nx\n{AI_END}\n',
        encoding="utf-8",
    )
    # 缩进嵌套键在两篇损坏 YAML 中重复：绝不能进入 identity_conflicts
    (vault / "nested_1.md").write_text(
        f'---\ntitle: "未闭合\nmeta: \n  platform: youtube\n  platform_id: fake_nested\n---\n{AI_START}\nx\n{AI_END}\n',
        encoding="utf-8",
    )
    (vault / "nested_2.md").write_text(
        f'---\ntitle: "未闭合\nmeta: \n  platform: youtube\n  platform_id: fake_nested\n---\n{AI_START}\nx\n{AI_END}\n',
        encoding="utf-8",
    )
    # 普通手工笔记：绝不污染冲突
    (vault / "manual_1.md").write_text("# 手工笔记 1\n", encoding="utf-8")
    (vault / "manual_2.md").write_text("# 手工笔记 2\n", encoding="utf-8")

    # 真实冲突 1：新格式损坏 YAML（带行内注释） vs 旧 douyin_id 正常 YAML
    (vault / "real_broken_new.md").write_text(
        f'---\ntitle: "未闭合\nplatform: douyin # 注释\nplatform_id: 7799 # 注释\n---\n{AI_START}\nx\n{AI_END}\n',
        encoding="utf-8",
    )
    (vault / "real_valid_legacy.md").write_text(
        f'---\ndouyin_id: "7799"\n---\n{AI_START}\nx\n{AI_END}\n',
        encoding="utf-8",
    )

    # 真实冲突 2：损坏 YAML vs 正常 YAML（同 youtube/yt_dup）
    (vault / "real_broken_yt.md").write_text(
        f'---\ntitle: "未闭合\nplatform: youtube\nplatform_id: yt_dup\n---\n{AI_START}\nx\n{AI_END}\n',
        encoding="utf-8",
    )
    (vault / "real_valid_yt.md").write_text(
        _valid_note_md(platform="youtube", platform_id="yt_dup"),
        encoding="utf-8",
    )

    # managed_only 与 strict_all 均只捕获上述 2 组真实冲突，无任何假阳性污染
    for mode in ("managed_only", "strict_all"):
        report = validate_vault(vault, mode=mode)
        assert len(report.identity_conflicts) == 2
        msgs = [c.message for c in report.identity_conflicts]
        assert any("douyin/7799" in m for m in msgs)
        assert any("youtube/yt_dup" in m for m in msgs)
        assert not any("fake_site" in m or "fake_nested" in m for m in msgs)
