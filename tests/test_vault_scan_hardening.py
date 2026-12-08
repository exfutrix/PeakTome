"""Stage 1 Early Closeout Batch 2.1：共享 Vault 扫描边界、身份映射、MOC 与历史 note_path 安全测试。

全部测试严格运行于 pytest tmp_path 隔离目录，绝不触碰真实 Obsidian Vault、数据库或 .env。
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from videokb.ai.moc import collect_topic_notes
from videokb.config import Config
from videokb.knowledge.obsidian import (
    AI_END,
    AI_START,
    build_identity_map,
    write_note_safely,
)
from videokb.knowledge.vault_scan import (
    is_symlink_or_junction,
    iter_vault_markdown_files,
    validate_vault_note_target,
)
from videokb.pipeline import (
    MocWriteSkippedError,
    _analyze_pending,
    run_moc,
    run_reanalyze,
    run_show,
)
from videokb.storage.db import init_db, upsert_item


class _MockProvider:
    def __init__(self, category: str = "AI与大模型"):
        self.category = category
        self.chat_prompts: list[str] = []
        self.json_calls = 0

    def chat(self, messages, *, temperature=0.2, response_format=None, model=None) -> str:
        self.chat_prompts.append("\n".join(m.get("content", "") for m in messages))
        return "## 一、核心概念与原理\n基于有效知识笔记汇总。\n"

    def structured_json(self, messages, *, temperature=0.2, model=None) -> dict:
        self.json_calls += 1
        return {
            "category": self.category,
            "tags": ["RAG"],
            "one_line_takeaway": "更新后的核心结论",
            "core_points": ["要点1"],
            "actionable_steps_or_code": "无",
            "structured_notes": "结构化内容",
            "further_study": ["问题1"],
        }


def _make_note(platform: str, pid: str, title: str, *, tag: str = "RAG", locked: bool = False) -> str:
    lock_val = "true" if locked else "false"
    return (
        "---\n"
        f"platform: {platform}\n"
        f"platform_id: {pid}\n"
        f"title: {title}\n"
        f"manual_lock: {lock_val}\n"
        f"tags: \n  - {tag}\n"
        "---\n\n"
        f"# {title}\n\n"
        f"{AI_START}\n"
        f"正文内容：{title} ({pid}) 讨论 {tag}。\n"
        f"{AI_END}\n\n"
        "## 我的批注与实践记录\n"
        "手工批注保留。\n"
    )


def _make_cfg(tmp_path: Path, vault_dir: Path | None = None) -> Config:
    return Config(
        data_dir=tmp_path / "data",
        archive_dir=tmp_path / "archive",
        vault_dir=vault_dir or (tmp_path / "vault"),
        db_path=tmp_path / "archive" / "sync_state.db",
    )


def _seed_pending_item(
    cfg: Config,
    platform: str,
    pid: str,
    title: str,
    *,
    note_path: str = "",
) -> Path:
    srt = cfg.archive_dir / "transcripts" / platform / f"{pid}.srt"
    srt.parent.mkdir(parents=True, exist_ok=True)
    srt.write_text("1\n00:00:01,000 --> 00:00:05,000\nRAG 系统架构讲解。\n", encoding="utf-8")
    conn = init_db(cfg.db_path)
    try:
        upsert_item(
            conn,
            {
                "platform": platform,
                "platform_id": pid,
                "title": title,
                "asr_status": "done",
                "note_status": "pending",
                "transcript_path": str(srt),
                "note_path": note_path,
            },
        )
    finally:
        conn.close()
    return srt


# =============================================================================
# 5.1 共享 Vault 遍历工具（iter_vault_markdown_files / validate_vault_note_target）
# =============================================================================

def test_iter_vault_excludes_hidden_dirs_but_keeps_dotted_dirs_and_dot_files(tmp_path):
    vault = tmp_path / "test_vault"
    expected_included = [
        "01.AI-notes/note_a.md",
        "normal/.dot_markdown.md",  # 隐藏文件（非隐藏目录）不得被误排除
        "normal/UPPER.MD",
        "normal/normal_note.md",
        "v1.1-学习笔记/sub/note_b.Md",
    ]
    expected_excluded = [
        ".trash/deleted_note.md",
        ".obsidian/internal_note.md",
        ".hidden/hidden_note.md",
        ".templates/template.md",
        "normal/.nested_hidden/secret.md",
        "normal/readme.txt",
    ]
    for rel in expected_included + expected_excluded:
        p = vault / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# test\n", encoding="utf-8")

    found = iter_vault_markdown_files(vault)
    found_rels = [p.relative_to(vault).as_posix() for p in found]
    assert found_rels == sorted(expected_included)


def test_iter_vault_under_hidden_parent_dir_and_exclude_dirs(tmp_path):
    vault = tmp_path / ".hidden_parent" / "99-专题汇总-MOC" / "my_vault"
    for rel in (
        "normal/ok.md",
        "99-专题汇总-MOC/MOC-RAG.md",
        "Archive/Old/old_note.md",
        "Archive/Keep/keep_note.md",
        ".trash/del.md",
    ):
        p = vault / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# test\n", encoding="utf-8")

    # Vault 位于隐藏父目录和同名父目录 99-专题汇总-MOC 下，均不得误过滤 Vault 内正常笔记
    found = iter_vault_markdown_files(vault, exclude_dirs=("99-专题汇总-MOC", "Archive/Old"))
    rels = [p.relative_to(vault).as_posix() for p in found]
    assert rels == ["Archive/Keep/keep_note.md", "normal/ok.md"]


def test_iter_vault_nonexistent_or_file_path_is_readonly(tmp_path):
    missing = tmp_path / "does_not_exist"
    assert iter_vault_markdown_files(missing) == []
    assert not missing.exists()  # 绝不创建目录

    plain_file = tmp_path / "not_a_dir.md"
    plain_file.write_text("hi", encoding="utf-8")
    assert iter_vault_markdown_files(plain_file) == []


def test_iter_vault_skips_symlinks_and_outside_paths_mocked(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_md = outside / "secret.md"
    outside_md.write_text("# outside\n", encoding="utf-8")

    normal_md = vault / "normal" / "ok.md"
    fake_file_link = vault / "normal" / "file_link.md"
    fake_dir_link = vault / "dir_link"
    escaped_md = vault / "normal" / "escaped.md"
    for p in (normal_md, fake_file_link, fake_dir_link / "inner.md", escaped_md):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# test\n", encoding="utf-8")

    orig_is_symlink = Path.is_symlink
    orig_resolve = Path.resolve

    def _fake_is_symlink(self: Path) -> bool:
        if self in (fake_file_link, fake_dir_link):
            return True
        return orig_is_symlink(self)

    def _fake_resolve(self: Path, strict: bool = False) -> Path:
        if self == escaped_md:
            return orig_resolve(outside_md, strict=False)
        return orig_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "is_symlink", _fake_is_symlink)
    monkeypatch.setattr(Path, "resolve", _fake_resolve)

    found = iter_vault_markdown_files(vault)
    rels = [p.relative_to(vault).as_posix() for p in found]
    assert rels == ["normal/ok.md"]


def test_iter_vault_real_os_symlinks_skipped(tmp_path):
    vault = tmp_path / "vault"
    outside = tmp_path / "outside"
    (vault / "normal").mkdir(parents=True)
    outside.mkdir()
    (vault / "normal" / "ok.md").write_text("# ok\n", encoding="utf-8")
    outside_md = outside / "outside.md"
    outside_md.write_text("# outside\n", encoding="utf-8")

    try:
        os.symlink(outside_md, vault / "normal" / "link_outside.md")
        os.symlink(outside, vault / "link_dir", target_is_directory=True)
    except OSError as e:
        pytest.skip(f"当前平台/权限不支持创建 OS 符号链接（{e}），已由单元测试覆盖")

    found = iter_vault_markdown_files(vault)
    rels = [p.relative_to(vault).as_posix() for p in found]
    assert rels == ["normal/ok.md"]


def test_iter_vault_windows_ntfs_junction_skipped(tmp_path):
    if os.name != "nt":
        pytest.skip("NTFS Junction 测试仅适用于 Windows 平台")
    if getattr(os.path, "isjunction", None) is None:
        pytest.skip("当前 Python 运行时不支持 os.path.isjunction")

    vault = tmp_path / "vault"
    outside = tmp_path / "outside"
    (vault / "normal").mkdir(parents=True)
    outside.mkdir()
    (vault / "normal" / "ok.md").write_text("# ok\n", encoding="utf-8")
    (outside / "secret.md").write_text(_make_note("youtube", "junc_ext", "外部机密"), encoding="utf-8")

    junction_dir = vault / "junc_dir"
    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction_dir), str(outside)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not junction_dir.exists():
        pytest.skip(f"当前环境无法创建 NTFS Junction: {proc.stderr.strip()}")

    try:
        assert is_symlink_or_junction(junction_dir) is True
        found = iter_vault_markdown_files(vault)
        rels = [p.relative_to(vault).as_posix() for p in found]
        assert rels == ["normal/ok.md"]

        # 通过 Junction 写入目标也必须被拒绝
        ok, reason = validate_vault_note_target(vault, junction_dir / "secret.md")
        assert ok is False
        assert reason
    finally:
        # 仅删除目录联接本身，不删除外部目标目录
        subprocess.run(["cmd", "/c", "rmdir", str(junction_dir)], capture_output=True, check=False)


# =============================================================================
# 5.2 build_identity_map() 与隐蔽目录隔离
# =============================================================================

def test_build_identity_map_five_dirs_only_indexes_normal(tmp_path):
    vault = tmp_path / "test_vault"
    layout = {
        "normal/normal_note.md": ("youtube", "id_normal", "正常笔记"),
        ".trash/deleted_note.md": ("youtube", "id_trash", "回收站笔记"),
        ".obsidian/internal_note.md": ("youtube", "id_obsidian", "插件内部笔记"),
        ".hidden/hidden_note.md": ("youtube", "id_hidden", "隐藏目录笔记"),
        ".templates/template.md": ("youtube", "id_template", "模板笔记"),
    }
    for rel, (plat, pid, title) in layout.items():
        p = vault / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(_make_note(plat, pid, title), encoding="utf-8")

    imap = build_identity_map(vault)
    assert list(imap.keys()) == [("youtube", "id_normal")]
    assert imap[("youtube", "id_normal")] == [vault / "normal" / "normal_note.md"]


def test_hidden_dir_duplicate_no_false_conflict_while_normal_duplicate_still_fails(tmp_path):
    cfg = _make_cfg(tmp_path)
    active = cfg.vault_dir / "normal" / "active.md"
    trash_dup = cfg.vault_dir / ".trash" / "deleted_copy.md"
    obsidian_dup = cfg.vault_dir / ".obsidian" / "cached_copy.md"
    for p, title in ((active, "活跃笔记"), (trash_dup, "回收站副本"), (obsidian_dup, "插件副本")):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(_make_note("youtube", "vid_dup_ok", title), encoding="utf-8")

    trash_before = trash_dup.read_text(encoding="utf-8")
    _seed_pending_item(cfg, "youtube", "vid_dup_ok", "活跃笔记")

    conn = init_db(cfg.db_path)
    try:
        n = _analyze_pending(conn, cfg, "youtube", limit=5, allow_update=True, provider=_MockProvider())
        row = dict(conn.execute("SELECT note_status, note_path, error FROM items WHERE platform_id='vid_dup_ok'").fetchone())
    finally:
        conn.close()

    assert n == 1
    assert row["note_status"] == "done"
    assert Path(row["note_path"]) == active
    assert "更新后的核心结论" in active.read_text(encoding="utf-8")
    assert trash_dup.read_text(encoding="utf-8") == trash_before

    # 正常目录内重复身份仍必须 fail-closed
    second_normal = cfg.vault_dir / "02-AI工具与Agent" / "duplicate_normal.md"
    second_normal.parent.mkdir(parents=True, exist_ok=True)
    second_normal.write_text(_make_note("youtube", "vid_dup_ok", "正常目录重复"), encoding="utf-8")
    assert len(build_identity_map(cfg.vault_dir)[("youtube", "vid_dup_ok")]) == 2

    conn = init_db(cfg.db_path)
    try:
        conn.execute("UPDATE items SET note_status='pending' WHERE platform_id='vid_dup_ok'")
        conn.commit()
        n2 = _analyze_pending(conn, cfg, "youtube", limit=5, allow_update=True, provider=_MockProvider())
        row2 = dict(conn.execute("SELECT note_status, error FROM items WHERE platform_id='vid_dup_ok'").fetchone())
    finally:
        conn.close()

    assert n2 == 0
    assert row2["note_status"] == "failed"
    assert "身份冲突" in row2["error"]


def test_trash_only_note_and_moc_never_resurrected_into_trash(tmp_path):
    cfg = _make_cfg(tmp_path)
    trash_note = cfg.vault_dir / ".trash" / "old_note.md"
    trash_moc = cfg.vault_dir / ".trash" / "MOC-RAG系统化学习指南.md"
    normal_src = cfg.vault_dir / "normal" / "source_rag.md"
    for p, content in (
        (trash_note, _make_note("youtube", "vid_del", "已删笔记")),
        (trash_moc, _make_note("moc", "moc_rag", "已删MOC")),
        (normal_src, _make_note("youtube", "vid_src", "有效来源笔记")),
    ):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")

    trash_note_before = trash_note.read_text(encoding="utf-8")
    trash_moc_before = trash_moc.read_text(encoding="utf-8")

    # 注意：历史 note_path 为空（或未污染），仅回收站残留同名身份文件
    _seed_pending_item(cfg, "youtube", "vid_del", "已删笔记")
    conn = init_db(cfg.db_path)
    try:
        n = _analyze_pending(conn, cfg, "youtube", limit=5, allow_update=True, provider=_MockProvider())
        row = dict(conn.execute("SELECT note_status, note_path FROM items WHERE platform_id='vid_del'").fetchone())
    finally:
        conn.close()

    assert n == 1
    assert row["note_status"] == "done"
    created_note = Path(row["note_path"])
    assert ".trash" not in created_note.relative_to(cfg.vault_dir).parts
    assert created_note.is_file()
    assert trash_note.read_text(encoding="utf-8") == trash_note_before

    moc_out = run_moc(cfg, "RAG", min_notes=1, provider=_MockProvider())
    assert moc_out is not None
    assert ".trash" not in moc_out.relative_to(cfg.vault_dir).parts
    assert moc_out.parent.name == "99-专题汇总-MOC"
    assert trash_moc.read_text(encoding="utf-8") == trash_moc_before


# =============================================================================
# 5.3 collect_topic_notes() 与 MOC 边界
# =============================================================================

def test_collect_topic_notes_excludes_hidden_and_moc_relative_only(tmp_path):
    # Vault 位于名为 99-专题汇总-MOC 的上级父目录下，验证不会误过滤整个 Vault
    vault = tmp_path / "99-专题汇总-MOC" / "user_vault"
    files = {
        "normal/normal_note.md": _make_note("youtube", "n1", "正常笔记"),
        "01.AI-notes/dotted_note.md": _make_note("youtube", "n2", "点号目录笔记"),
        "99-专题汇总-MOC/MOC-RAG.md": _make_note("moc", "moc_rag", "已有MOC"),
        ".trash/deleted_note.md": _make_note("youtube", "n3", "回收站绝密内容"),
        ".obsidian/internal_note.md": _make_note("youtube", "n4", "插件绝密内容"),
        ".hidden/hidden_note.md": _make_note("youtube", "n5", "隐藏绝密内容"),
        ".templates/template.md": _make_note("youtube", "n6", "模板绝密内容"),
    }
    for rel, content in files.items():
        p = vault / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")

    notes = collect_topic_notes(vault, "RAG", min_notes=1)
    stems = [s for s, _ in notes]
    assert stems == ["dotted_note", "normal_note"]

    # 进一步验证经 run_moc 送入 LLM 的提示词绝不含隐藏目录内容
    cfg = _make_cfg(tmp_path, vault_dir=vault)
    prov = _MockProvider()
    moc_path = run_moc(cfg, "RAG", min_notes=1, provider=prov)
    assert moc_path is not None
    assert len(prov.chat_prompts) == 1
    prompt_text = prov.chat_prompts[0]
    for forbidden in ("回收站绝密内容", "插件绝密内容", "隐藏绝密内容", "模板绝密内容"):
        assert forbidden not in prompt_text
    assert "正常笔记" in prompt_text
    assert "点号目录笔记" in prompt_text


def test_collect_topic_notes_never_reads_symlink_file(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    normal = vault / "normal" / "ok.md"
    sym_fake = vault / "normal" / "sym.md"
    normal.parent.mkdir(parents=True)
    normal.write_text(_make_note("youtube", "n1", "正常笔记"), encoding="utf-8")
    sym_fake.write_text(_make_note("youtube", "n2", "符号链接外部机密"), encoding="utf-8")

    orig_is_symlink = Path.is_symlink
    orig_read_text = Path.read_text
    read_paths: list[Path] = []

    def _fake_is_symlink(self: Path) -> bool:
        if self == sym_fake:
            return True
        return orig_is_symlink(self)

    def _spy_read_text(self: Path, *args, **kwargs) -> str:
        read_paths.append(self)
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_symlink", _fake_is_symlink)
    monkeypatch.setattr(Path, "read_text", _spy_read_text)

    notes = collect_topic_notes(vault, "RAG", min_notes=1)
    assert [s for s, _ in notes] == ["ok"]
    assert sym_fake not in read_paths


# =============================================================================
# 5.4 历史 note_path 安全检查（fail-closed 且不改写历史数据库路径）
# =============================================================================

@pytest.mark.parametrize(
    "case_name",
    ["trash", "obsidian", "outside", "symlink"],
)
def test_unsafe_historical_note_path_fails_closed_without_mutating_db_or_files(
    tmp_path, monkeypatch, case_name: str
):
    cfg = _make_cfg(tmp_path)
    cfg.vault_dir.mkdir(parents=True, exist_ok=True)
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(parents=True, exist_ok=True)

    if case_name == "trash":
        unsafe_target = cfg.vault_dir / ".trash" / "old.md"
    elif case_name == "obsidian":
        unsafe_target = cfg.vault_dir / ".obsidian" / "internal.md"
    elif case_name == "outside":
        unsafe_target = outside_dir / "external.md"
    else:
        unsafe_target = cfg.vault_dir / "normal" / "link_note.md"

    unsafe_target.parent.mkdir(parents=True, exist_ok=True)
    sentinel = _make_note("youtube", f"hist_{case_name}", "原始受保护内容")
    unsafe_target.write_text(sentinel, encoding="utf-8")

    if case_name == "symlink":
        orig_is_symlink = Path.is_symlink

        def _fake_is_symlink(self: Path) -> bool:
            if self == unsafe_target:
                return True
            return orig_is_symlink(self)

        monkeypatch.setattr(Path, "is_symlink", _fake_is_symlink)

    _seed_pending_item(cfg, "youtube", f"hist_{case_name}", "测试标题", note_path=str(unsafe_target))
    prov = _MockProvider()

    conn = init_db(cfg.db_path)
    try:
        n = _analyze_pending(conn, cfg, "youtube", limit=5, allow_update=True, provider=prov)
        row = dict(
            conn.execute(
                "SELECT note_status, note_path, error FROM items WHERE platform_id=?",
                (f"hist_{case_name}",),
            ).fetchone()
        )
    finally:
        conn.close()

    # 1. 不得写入任何不安全目标，也不得浪费 LLM 调用
    assert n == 0
    assert prov.json_calls == 0
    assert unsafe_target.read_text(encoding="utf-8") == sentinel
    # 2. 数据库状态标记 failed，但绝不自动修改或清空历史 note_path
    assert row["note_status"] == "failed"
    assert row["note_path"] == str(unsafe_target)
    assert "不安全的历史 note_path" in row["error"]
    # 3. Vault 内不得擅自新建副本文件
    assert iter_vault_markdown_files(cfg.vault_dir) == []
    # 4. run_show 也不得从不安全路径读取预览内容，且保留原字段展示
    shown = run_show(cfg, "youtube", f"hist_{case_name}")
    assert shown is not None
    assert shown["note_path"] == str(unsafe_target)
    assert shown["note_preview"] == ""


def test_write_note_safely_rejects_symlink_and_hidden_vault_target(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    fm = {"platform": "youtube", "platform_id": "s1", "title": "测试"}

    # 隐藏目录目标被 vault_dir 边界拒绝
    hidden_target = vault / ".trash" / "bad.md"
    res_hidden = write_note_safely(hidden_target, fm, "正文", vault_dir=vault)
    assert res_hidden == "skipped_unsafe_path"
    assert not hidden_target.exists()

    # 越界目录被 vault_dir 边界拒绝
    outside_target = tmp_path / "outside.md"
    res_outside = write_note_safely(outside_target, fm, "正文", vault_dir=vault)
    assert res_outside == "skipped_unsafe_path"
    assert not outside_target.exists()

    # 文件符号链接即使不传 vault_dir 也被拒绝
    sym_target = vault / "normal" / "link.md"
    sym_target.parent.mkdir(parents=True)
    sym_target.write_text("KEEP", encoding="utf-8")
    orig_is_symlink = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda self: True if self == sym_target else orig_is_symlink(self))
    res_sym = write_note_safely(sym_target, fm, "新正文", allow_update_ai_zone=True)
    assert res_sym == "skipped_unsafe_path"
    assert sym_target.read_text(encoding="utf-8") == "KEEP"


def test_valid_historical_note_path_and_relocation_no_regression(tmp_path):
    cfg = _make_cfg(tmp_path)
    _seed_pending_item(cfg, "youtube", "vid_ok", "正常视频")
    conn = init_db(cfg.db_path)
    try:
        n1 = _analyze_pending(conn, cfg, "youtube", limit=5, allow_update=False, provider=_MockProvider())
        row1 = dict(conn.execute("SELECT note_status, note_path FROM items WHERE platform_id='vid_ok'").fetchone())
    finally:
        conn.close()

    assert n1 == 1
    assert row1["note_status"] == "done"
    orig_note = Path(row1["note_path"])
    assert orig_note.is_file()

    # 用户在正常目录内重命名并移动笔记（原历史 note_path 属于合法 Vault 路径）
    moved = cfg.vault_dir / "01.AI-notes" / "用户改名后.md"
    moved.parent.mkdir(parents=True, exist_ok=True)
    orig_note.rename(moved)

    n2 = run_reanalyze(cfg, "youtube", platform_id="vid_ok", provider=_MockProvider(), limit=5)
    assert n2 == 1
    assert not orig_note.exists()
    assert moved.is_file()
    assert "手工批注" in moved.read_text(encoding="utf-8") or "我的批注与实践记录" in moved.read_text(encoding="utf-8")

    shown = run_show(cfg, "youtube", "vid_ok")
    assert shown is not None
    assert Path(shown["note_path"]) == moved
    assert "更新后的核心结论" in shown["note_preview"]


def test_unsafe_category_folder_config_rejected_before_write(tmp_path):
    cfg = _make_cfg(tmp_path)
    cfg.category_dirs["AI与大模型"] = ".hidden_cat"
    _seed_pending_item(cfg, "youtube", "vid_badcat", "恶意分类目录")

    conn = init_db(cfg.db_path)
    try:
        n = _analyze_pending(conn, cfg, "youtube", limit=5, allow_update=False, provider=_MockProvider())
        row = dict(conn.execute("SELECT note_status, error, note_path FROM items WHERE platform_id='vid_badcat'").fetchone())
    finally:
        conn.close()

    assert n == 0
    assert row["note_status"] == "failed"
    assert "不安全的目标写入路径" in row["error"]
    assert row["note_path"] == ""
    assert not (cfg.vault_dir / ".hidden_cat").exists()
