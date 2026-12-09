"""Stage 1 Early A：Obsidian 写入保护、UTF-8 BOM、AI-SYNC 防护、Windows 保留名与 MOC 身份/状态处理测试。"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from peaktome.config import Config
from peaktome.knowledge.obsidian import (
    AI_END,
    AI_START,
    _atomic_write,
    build_identity_map,
    check_note_write_eligibility,
    has_manual_lock,
    parse_frontmatter,
    parse_frontmatter_identity,
    sanitize_filename,
    write_note_safely,
)
from peaktome.pipeline import MocWriteSkippedError, run_moc
from peaktome.utils.paths import (
    is_windows_reserved_name,
    safe_identity_stem,
    safe_legacy_flat_path,
    safe_platform_segment,
)

ALL_22_WINDOWS_RESERVED = [
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
]

FM = {
    "platform": "youtube",
    "platform_id": "vid_bom_01",
    "title": "测试笔记",
    "author": "作者",
    "source_type": "manual",
    "collection": "",
    "source_url": "https://example.com/v",
    "publish_time": "2026-12-08",
    "category": "AI与大模型",
    "needs_visual": False,
    "tags": ["RAG"],
}


# ---- 1. UTF-8 BOM 兼容 ----

def test_utf8_bom_frontmatter_identity_and_manual_lock(tmp_path):
    """UTF-8 BOM + LF/CRLF 下正常 YAML 与损坏 YAML 兜底均可正确识别身份与 manual_lock。"""
    bom_valid = (
        "\ufeff---\r\n"
        "platform: youtube\r\n"
        "platform_id: vid_bom_01\r\n"
        "manual_lock: true\r\n"
        "---\r\n"
        f"{AI_START}\r\n旧内容\r\n{AI_END}\r\n"
        "人工批注\r\n"
    )
    fm = parse_frontmatter(bom_valid)
    assert fm["platform"] == "youtube"
    assert fm["platform_id"] == "vid_bom_01"
    assert parse_frontmatter_identity(bom_valid) == ("youtube", "vid_bom_01")
    assert has_manual_lock(bom_valid) is True

    # 损坏 YAML + UTF-8 BOM 走正则兜底，仍能识别身份与 manual_lock
    bom_broken_yaml = (
        '\ufeff---\n'
        'title: "未闭合引号\n'
        'platform: douyin\n'
        'platform_id: 7000000000000000001\n'
        'manual_lock: true\n'
        '---\n'
        '正文\n'
    )
    assert parse_frontmatter(bom_broken_yaml) == {}
    assert parse_frontmatter_identity(bom_broken_yaml) == ("douyin", "7000000000000000001")
    assert has_manual_lock(bom_broken_yaml) is True

    # build_identity_map 与 write_note_safely 在带 BOM + CRLF 原始字节文件上均保护 manual_lock
    note = tmp_path / "bom_locked.md"
    raw_bytes = bom_valid.encode("utf-8")
    note.write_bytes(raw_bytes)
    imap = build_identity_map(tmp_path)
    assert imap[("youtube", "vid_bom_01")] == [note]
    assert write_note_safely(note, FM, "试图覆盖", allow_update_ai_zone=True, vault_dir=tmp_path) == "skipped_locked"
    assert note.read_bytes() == raw_bytes

    # 未加锁的 BOM 文件允许刷新 AI 区，且保留 BOM 与人工批注
    bom_unlocked = bom_valid.replace("manual_lock: true", "manual_lock: false")
    note2 = tmp_path / "bom_unlocked.md"
    note2.write_bytes(bom_unlocked.encode("utf-8"))
    assert write_note_safely(note2, FM, "新 AI 正文", allow_update_ai_zone=True, vault_dir=tmp_path) == "updated_ai_zone"
    updated = note2.read_text(encoding="utf-8")
    assert updated.startswith("\ufeff---")
    assert "新 AI 正文" in updated
    assert "人工批注" in updated


# ---- 2. AI-SYNC 标记正常、缺失、重复、倒序与畸形 ----

@pytest.mark.parametrize(
    "body,expected_status",
    [
        # 缺失标记
        ("只有人工手写正文，没有任何同步标记。\n", "skipped_no_markers"),
        # 倒序标记（END 在 START 之前）
        (f"前言\n{AI_END}\n人工内容\n{AI_START}\n后记\n", "skipped_invalid_markers"),
        # 仅单侧 START
        (f"前言\n{AI_START}\n未闭合内容\n", "skipped_invalid_markers"),
        # 仅单侧 END
        (f"前言\n人工内容\n{AI_END}\n", "skipped_invalid_markers"),
        # 重复 START
        (f"{AI_START}\nA\n{AI_START}\nB\n{AI_END}\n人工\n", "skipped_invalid_markers"),
        # 重复 END
        (f"{AI_START}\nA\n{AI_END}\n人工\n{AI_END}\n", "skipped_invalid_markers"),
        # 多对重复标记
        (f"{AI_START}\nA\n{AI_END}\n中间人工\n{AI_START}\nB\n{AI_END}\n", "skipped_invalid_markers"),
        # 畸形未闭合注释
        ("前言\n<!-- AI-SYNC-START\n内容\n<!-- AI-SYNC-END -->\n", "skipped_invalid_markers"),
        # 合法一对旁多出畸形碎片
        (f"{AI_START}\nA\n{AI_END}\n<!-- AI-SYNC-START\n人工\n", "skipped_invalid_markers"),
    ],
)
def test_ai_sync_marker_malformed_cases_fail_safe(tmp_path, body, expected_status):
    """缺失/倒序/单侧/重复/畸形 AI-SYNC 标记必须 fail-safe 拒绝覆盖，原文件字节不变。"""
    p = tmp_path / "note.md"
    raw = (
        "---\n"
        "platform: youtube\n"
        "platform_id: vid_bom_01\n"
        "manual_lock: false\n"
        "---\n"
        f"{body}"
    )
    p.write_text(raw, encoding="utf-8")
    before_bytes = p.read_bytes()

    res = write_note_safely(p, FM, "新 AI 内容", allow_update_ai_zone=True, vault_dir=tmp_path)
    assert res == expected_status
    assert p.read_bytes() == before_bytes


def test_ai_sync_marker_normal_update_preserves_surrounding_content(tmp_path):
    """正常唯一且顺序合法的 AI-SYNC 标记可精确替换，前后人工内容完整保留。"""
    p = tmp_path / "normal.md"
    raw = (
        "---\n"
        "platform: youtube\n"
        "platform_id: vid_bom_01\n"
        "manual_lock: false\n"
        "---\n"
        "顶部人工摘录\n"
        f"{AI_START}\n旧 AI 内容\n{AI_END}\n"
        "底部人工思考\n"
    )
    p.write_text(raw, encoding="utf-8")

    res = write_note_safely(p, FM, "更新后 AI 内容 \\1 \\g<1>", allow_update_ai_zone=True, vault_dir=tmp_path)
    assert res == "updated_ai_zone"
    after = p.read_text(encoding="utf-8")
    assert "顶部人工摘录" in after
    assert "底部人工思考" in after
    assert "更新后 AI 内容 \\1 \\g<1>" in after
    assert "旧 AI 内容" not in after


# ---- 3. Windows 全部 22 个保留设备名及边界 ----

@pytest.mark.parametrize("name", ALL_22_WINDOWS_RESERVED)
def test_windows_reserved_names_all_22_protected(name):
    """全部 22 个 Windows 保留设备名及大小写/扩展名/尾随空格/点号边界均受防护。"""
    variants = [
        name,
        name.lower(),
        name.capitalize(),
        f"{name}.md",
        f"{name.lower()}.tar.gz",
        f"{name}   ",
        f"{name}...",
        f"{name} .txt",
    ]
    for v in variants:
        assert is_windows_reserved_name(v) is True
        sanitized = sanitize_filename(v)
        assert not is_windows_reserved_name(sanitized), f"sanitize_filename({v!r}) -> {sanitized!r} 仍为保留名"
        assert sanitized.startswith("_")

    stem = safe_identity_stem("youtube", name)
    assert not is_windows_reserved_name(stem)
    seg = safe_platform_segment(name)
    assert not is_windows_reserved_name(seg)


def test_windows_non_reserved_names_not_false_positive():
    """非保留设备名（CONSOLE、COM10、LPT0、my_con 等）不应被误判。"""
    for safe_name in ("CONSOLE", "COM0", "COM10", "LPT0", "LPT10", "my_con", "auxiliary", "nullable.md"):
        assert is_windows_reserved_name(safe_name) is False
        assert sanitize_filename(safe_name) == safe_name


# ---- 4. safe_legacy_flat_path 保留名安全 ----

@pytest.mark.parametrize("name", ALL_22_WINDOWS_RESERVED)
def test_safe_legacy_flat_path_rejects_windows_reserved_names(tmp_path, name):
    """safe_legacy_flat_path 必须拒绝全部 22 个保留名及其大小写/扩展名/尾随空格变体。"""
    for variant in (name, name.lower(), f"{name}.srt", f"{name.lower()} .srt", f"{name}."):
        assert safe_legacy_flat_path(tmp_path, variant) is None

    ok = safe_legacy_flat_path(tmp_path, "BV1xx411c7mD.srt")
    assert ok == tmp_path / "BV1xx411c7mD.srt"


# ---- 5 & 6. MOC 移动/重命名身份定位、manual_lock 保护与异常状态报告 ----

class _MockMocProvider:
    name = "mock"
    moc_model = "mock-moc"

    def __init__(self, reply: str = "## 更新后的 MOC 正文"):
        self.reply = reply
        self.calls = 0

    def chat(self, messages, *, temperature=0.2, response_format=None, model=None):
        self.calls += 1
        return self.reply


def _seed_topic_notes(vault_dir: Path, topic: str = "RAG", count: int = 3) -> None:
    note_dir = vault_dir / "01-AI与大模型"
    note_dir.mkdir(parents=True, exist_ok=True)
    for i in range(1, count + 1):
        (note_dir / f"note_{i}.md").write_text(
            "---\n"
            "platform: youtube\n"
            f"platform_id: v{i}\n"
            f"title: {topic} 笔记 {i}\n"
            "tags: \n"
            f"  - {topic}\n"
            "---\n"
            f"关于 {topic} 的学习内容 {i}。\n",
            encoding="utf-8",
        )


def test_run_moc_follows_moved_and_renamed_moc_file(tmp_path):
    """用户移动并重命名 MOC 后，run_moc 通过稳定身份定位原文件并保留人工内容，不创建重复 MOC。"""
    cfg = Config(
        data_dir=tmp_path,
        archive_dir=tmp_path / "archive",
        vault_dir=tmp_path / "vault",
        db_path=tmp_path / "archive" / "sync_state.db",
    )
    _seed_topic_notes(cfg.vault_dir, "RAG", count=3)

    p1 = run_moc(cfg, "RAG", min_notes=3, provider=_MockMocProvider("第一版 MOC"))
    assert p1 is not None and p1.exists()

    # 用户把 MOC 移动到自定义目录并改名，还补充了手工笔记
    moved = cfg.vault_dir / "01-AI与大模型" / "我的RAG知识总图.md"
    moved.write_text(
        p1.read_text(encoding="utf-8") + "\n## 个人总结\nMOC_MANUAL_NOTE_KEEP\n",
        encoding="utf-8",
    )
    p1.unlink()

    p2 = run_moc(cfg, "RAG", min_notes=3, provider=_MockMocProvider("第二版 MOC"))
    assert p2 == moved
    assert not p1.exists()  # 未在默认路径重新建重复 MOC
    content = moved.read_text(encoding="utf-8")
    assert "第二版 MOC" in content
    assert "第一版 MOC" not in content
    assert "MOC_MANUAL_NOTE_KEEP" in content


def test_run_moc_locked_and_invalid_markers_and_conflict_fail_safe(tmp_path):
    """MOC manual_lock（含 BOM）、AI-SYNC 倒序与多身份冲突均不得覆盖原文件，并显式抛 MocWriteSkippedError。"""
    cfg = Config(
        data_dir=tmp_path,
        archive_dir=tmp_path / "archive",
        vault_dir=tmp_path / "vault",
        db_path=tmp_path / "archive" / "sync_state.db",
    )
    _seed_topic_notes(cfg.vault_dir, "RAG", count=3)

    moc_path = run_moc(cfg, "RAG", min_notes=3, provider=_MockMocProvider("初版 MOC"))
    assert moc_path is not None

    # 1) 加锁 + UTF-8 BOM：必须不覆盖、0 次 LLM 调用，并明确报 skipped_locked
    locked_raw = "\ufeff" + moc_path.read_text(encoding="utf-8").replace("manual_lock: false", "manual_lock: true")
    moc_path.write_text(locked_raw, encoding="utf-8")
    prov_locked = _MockMocProvider("试图覆盖")
    with pytest.raises(MocWriteSkippedError) as exc_info:
        run_moc(cfg, "RAG", min_notes=3, provider=prov_locked)
    assert exc_info.value.reason == "skipped_locked"
    assert exc_info.value.path == moc_path
    assert prov_locked.calls == 0
    assert moc_path.read_text(encoding="utf-8") == locked_raw

    # 2) 解锁但破坏 AI-SYNC 为倒序：必须不覆盖、0 次 LLM 调用，并明确报 skipped_invalid_markers
    broken_raw = (
        "---\n"
        "platform: moc\n"
        "platform_id: moc_rag\n"
        "manual_lock: false\n"
        "---\n"
        f"{AI_END}\n手写内容\n{AI_START}\n"
    )
    moc_path.write_text(broken_raw, encoding="utf-8")
    prov_broken = _MockMocProvider("试图覆盖")
    with pytest.raises(MocWriteSkippedError) as exc_info2:
        run_moc(cfg, "RAG", min_notes=3, provider=prov_broken)
    assert exc_info2.value.reason == "skipped_invalid_markers"
    assert prov_broken.calls == 0
    assert moc_path.read_text(encoding="utf-8") == broken_raw

    # 3) 存在两份同身份 MOC（身份冲突）：0 次 LLM 调用即 fail-safe 拒绝
    dup_moc = cfg.vault_dir / "01-AI与大模型" / "重复MOC.md"
    dup_moc.write_text(broken_raw, encoding="utf-8")
    prov = _MockMocProvider("不应调用")
    with pytest.raises(MocWriteSkippedError) as exc_info3:
        run_moc(cfg, "RAG", min_notes=3, provider=prov)
    assert exc_info3.value.reason == "identity_conflict"
    assert prov.calls == 0


# ---- 7. 原子写入可靠落盘与异常保护 ----

def test_atomic_write_calls_fsync_and_preserves_original_on_failure(tmp_path, monkeypatch):
    """_atomic_write 正常路径调用 os.fsync；fsync 或 os.replace 失败时原文件保持完整且无残留临时文件。"""
    target = tmp_path / "target.md"
    target.write_text("原始内容-ORIGINAL", encoding="utf-8")

    # 正常路径确认调用 os.fsync
    fsync_calls: list[int] = []
    real_fsync = os.fsync

    def _spy_fsync(fd):
        fsync_calls.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", _spy_fsync)
    _atomic_write(target, "更新后内容-UPDATED")
    assert len(fsync_calls) >= 1
    assert target.read_text(encoding="utf-8") == "更新后内容-UPDATED"
    assert list(tmp_path.glob(".peaktome_tmp_*")) == []

    # 注入 os.fsync 失败：原文件完好且临时文件被清理
    def _boom_fsync(fd):
        raise OSError("模拟磁盘 fsync 失败")

    monkeypatch.setattr(os, "fsync", _boom_fsync)
    with pytest.raises(OSError, match="fsync"):
        _atomic_write(target, "半截损坏内容")
    assert target.read_text(encoding="utf-8") == "更新后内容-UPDATED"
    assert list(tmp_path.glob(".peaktome_tmp_*")) == []

    # 恢复 fsync，注入 os.replace 失败：原文件完好且临时文件被清理
    monkeypatch.setattr(os, "fsync", real_fsync)

    def _boom_replace(src, dst):
        raise OSError("模拟 os.replace 失败")

    monkeypatch.setattr(os, "replace", _boom_replace)
    with pytest.raises(OSError, match="os.replace"):
        _atomic_write(target, "替换失败内容")
    assert target.read_text(encoding="utf-8") == "更新后内容-UPDATED"
    assert list(tmp_path.glob(".peaktome_tmp_*")) == []


# ---- 8. Stage 1 Early A.1：6 个上标数字 Windows 保留设备名 ----

SUPERSCRIPT_WINDOWS_RESERVED = [
    "COM\u00b9",
    "COM\u00b2",
    "COM\u00b3",
    "LPT\u00b9",
    "LPT\u00b2",
    "LPT\u00b3",
]


@pytest.mark.parametrize("name", SUPERSCRIPT_WINDOWS_RESERVED)
def test_windows_superscript_reserved_names_protected(tmp_path, name):
    """6 个上标数字 Windows 保留设备名及大小写、扩展名、多重扩展名、尾随空格/点号均受防护。"""
    variants = [
        name,
        name.lower(),
        name.capitalize(),
        f"{name}.txt",
        f"{name.lower()}.srt",
        f"{name}.tar.gz",
        f"{name.lower()}.backup.md",
        f"{name}   ",
        f"{name}...",
        f"{name} .txt",
        f"{name.lower()} .srt",
    ]
    for v in variants:
        assert is_windows_reserved_name(v) is True, f"未识别保留设备名: {v!r}"
        sanitized = sanitize_filename(v)
        assert not is_windows_reserved_name(sanitized), f"sanitize_filename({v!r}) -> {sanitized!r} 仍为保留名"
        assert sanitized.startswith("_")
        assert safe_legacy_flat_path(tmp_path, v) is None

    stem = safe_identity_stem("youtube", name)
    assert not is_windows_reserved_name(stem)
    seg = safe_platform_segment(name)
    assert not is_windows_reserved_name(seg)


def test_windows_superscript_non_reserved_names_not_false_positive(tmp_path):
    """与上标设备名相近但合法的名称不应被误判。"""
    for safe_name in ("CONSOLE", "COM10", "LPT10", "COM\u2074", "LPT\u2070", "my_com\u00b9", "note_lpt\u00b2.md"):
        assert is_windows_reserved_name(safe_name) is False
        assert sanitize_filename(safe_name) == safe_name
        assert safe_legacy_flat_path(tmp_path, safe_name) == tmp_path / safe_name


# ---- 9. Stage 1 Early A.1：_atomic_write 全 6 类故障语义验证 ----

def test_atomic_write_pre_replace_failures_preserve_original_and_close_handles(tmp_path, monkeypatch):
    """替换前失败（mkstemp / fdopen / write / flush）均保证原文件完整、临时文件清理、句柄关闭并抛出异常。"""
    import tempfile
    import peaktome.knowledge.obsidian as obs

    target = tmp_path / "doc.md"
    target.write_text("ORIGINAL-PRE-REPLACE", encoding="utf-8")

    # 1) tempfile.mkstemp 失败
    def _boom_mkstemp(**kwargs):
        raise OSError("模拟 mkstemp 失败")

    monkeypatch.setattr(tempfile, "mkstemp", _boom_mkstemp)
    with pytest.raises(OSError, match="mkstemp"):
        _atomic_write(target, "NEW-1")
    assert target.read_text(encoding="utf-8") == "ORIGINAL-PRE-REPLACE"
    assert list(tmp_path.glob(".peaktome_tmp_*")) == []
    monkeypatch.undo()

    # 2) os.fdopen 失败：必须显式关闭原始 fd 并删除临时文件
    closed_fds: list[int] = []
    real_close = os.close

    def _spy_close(fd):
        closed_fds.append(fd)
        return real_close(fd)

    def _boom_fdopen(fd, *args, **kwargs):
        raise OSError("模拟 fdopen 失败")

    monkeypatch.setattr(os, "close", _spy_close)
    monkeypatch.setattr(os, "fdopen", _boom_fdopen)
    with pytest.raises(OSError, match="fdopen"):
        _atomic_write(target, "NEW-2")
    assert len(closed_fds) == 1
    assert target.read_text(encoding="utf-8") == "ORIGINAL-PRE-REPLACE"
    assert list(tmp_path.glob(".peaktome_tmp_*")) == []
    monkeypatch.undo()

    # 3) write() 失败：with 退出关闭句柄，删除临时文件，原文件不变
    real_fdopen = os.fdopen
    opened_files = []

    class _WriteFailWrapper:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            opened_files.append(self._inner)
            return self

        def __exit__(self, exc_type, exc, tb):
            self._inner.close()
            return False

        def write(self, data):
            raise OSError("模拟 write 失败")

        def flush(self):
            return self._inner.flush()

        def fileno(self):
            return self._inner.fileno()

    monkeypatch.setattr(os, "fdopen", lambda fd, *a, **kw: _WriteFailWrapper(real_fdopen(fd, *a, **kw)))
    with pytest.raises(OSError, match="write"):
        _atomic_write(target, "NEW-3")
    assert len(opened_files) == 1 and opened_files[0].closed is True
    assert target.read_text(encoding="utf-8") == "ORIGINAL-PRE-REPLACE"
    assert list(tmp_path.glob(".peaktome_tmp_*")) == []
    monkeypatch.undo()

    # 4) flush() 失败：with 退出关闭句柄，删除临时文件，原文件不变
    opened_files_flush = []

    class _FlushFailWrapper:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            opened_files_flush.append(self._inner)
            return self

        def __exit__(self, exc_type, exc, tb):
            self._inner.close()
            return False

        def write(self, data):
            return self._inner.write(data)

        def flush(self):
            raise OSError("模拟 flush 失败")

        def fileno(self):
            return self._inner.fileno()

    monkeypatch.setattr(os, "fdopen", lambda fd, *a, **kw: _FlushFailWrapper(real_fdopen(fd, *a, **kw)))
    with pytest.raises(OSError, match="flush"):
        _atomic_write(target, "NEW-4")
    assert len(opened_files_flush) == 1 and opened_files_flush[0].closed is True
    assert target.read_text(encoding="utf-8") == "ORIGINAL-PRE-REPLACE"
    assert list(tmp_path.glob(".peaktome_tmp_*")) == []
    monkeypatch.undo()

    # 确认模块仍可正常写入
    assert obs._atomic_write is _atomic_write


def test_atomic_write_post_replace_fsync_dir_failure_semantics(tmp_path, monkeypatch):
    """替换后 _fsync_dir 失败：新文件已替换目标路径（非原文件），无残留临时文件，异常向上抛出通知调用方。"""
    import peaktome.knowledge.obsidian as obs

    target = tmp_path / "post_replace.md"
    target.write_text("OLD-CONTENT", encoding="utf-8")

    def _boom_fsync_dir(dir_path):
        raise OSError("模拟 POSIX 父目录 fsync 失败")

    monkeypatch.setattr(obs, "_fsync_dir", _boom_fsync_dir)
    with pytest.raises(OSError, match="父目录 fsync"):
        _atomic_write(target, "NEW-REPLACED-CONTENT")

    # 关键语义：os.replace 已成功，目标文件已是新内容；仅目录项持久化未确认
    assert target.read_text(encoding="utf-8") == "NEW-REPLACED-CONTENT"
    assert list(tmp_path.glob(".peaktome_tmp_*")) == []


def test_fsync_dir_posix_closes_dir_fd_on_fsync_failure(tmp_path, monkeypatch):
    """模拟 POSIX 下 _fsync_dir 的 os.fsync 失败时，dir_fd 在 finally 中必定关闭并向上抛异常。"""
    import peaktome.knowledge.obsidian as obs

    closed: list[int] = []
    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(os, "open", lambda path, flags: 98765)
    monkeypatch.setattr(os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("dir fsync boom")))
    monkeypatch.setattr(os, "close", lambda fd: closed.append(fd))

    with pytest.raises(OSError, match="dir fsync boom"):
        obs._fsync_dir(tmp_path)
    assert closed == [98765]


# ---- Batch 2.2-A：F-01 临时文件 .md.tmp 后缀与 F-05 已有笔记身份核验 ----


def test_f01_atomic_write_uses_md_tmp_suffix_and_crash_leftover_ignored_by_vault_scans(tmp_path, monkeypatch):
    """F-01: _atomic_write 使用 .md.tmp 后缀；模拟崩溃残留后不被扫描、身份映射、MOC 或 Validator 误认。"""
    import tempfile as _tf
    from peaktome.ai.moc import collect_topic_notes
    from peaktome.knowledge.validator import validate_vault
    from peaktome.knowledge.vault_scan import iter_vault_markdown_files

    vault = tmp_path / "vault"
    note = vault / "01-AI与大模型" / "rag_vid1.md"
    seen_tmp_names: list[str] = []
    real_mkstemp = _tf.mkstemp

    def _spy_mkstemp(*args, **kwargs):
        fd, name = real_mkstemp(*args, **kwargs)
        seen_tmp_names.append(Path(name).name)
        return fd, name

    monkeypatch.setattr(_tf, "mkstemp", _spy_mkstemp)
    assert write_note_safely(note, FM, "正常 AI 内容", vault_dir=vault) == "created"
    assert len(seen_tmp_names) == 1
    assert seen_tmp_names[0].startswith(".peaktome_tmp_")
    assert seen_tmp_names[0].endswith(".md.tmp")
    assert not seen_tmp_names[0].endswith(".md")

    # 模拟进程在 os.replace 前被硬杀后残留的同目录 .md.tmp 临时文件（含完整同身份 Frontmatter）
    leftover = note.parent / ".peaktome_tmp_crash_leftover.md.tmp"
    leftover.write_text(note.read_text(encoding="utf-8"), encoding="utf-8")

    assert iter_vault_markdown_files(vault) == [note]
    imap = build_identity_map(vault)
    assert imap == {("youtube", "vid_bom_01"): [note]}
    assert len(collect_topic_notes(vault, "RAG", min_notes=1)) == 1
    report = validate_vault(vault)
    assert report.ok is True
    assert report.identity_conflicts == ()


def test_f05_write_note_safely_rejects_identity_mismatch_and_invalid_identity(tmp_path):
    """F-05: 刷新 AI Zone 前必须严格验证已有笔记 Frontmatter 身份，拒绝跨视频覆盖、缺失、损坏与冲突。"""
    vault = tmp_path / "vault"
    note = vault / "01-AI与大模型" / "collision.md"

    # 1. 创建视频 A 的笔记
    fm_a = {**FM, "platform": "youtube", "platform_id": "vid_A_123456"}
    assert write_note_safely(note, fm_a, "视频 A 正文", vault_dir=vault) == "created"
    bytes_a = note.read_bytes()

    # 同平台不同 ID 试图刷新 -> skipped_identity_mismatch，原文件字节不变
    fm_b = {**FM, "platform": "youtube", "platform_id": "vid_B_123456"}
    assert (
        check_note_write_eligibility(
            note,
            vault_dir=vault,
            expected_platform="youtube",
            expected_platform_id="vid_B_123456",
            allow_update_ai_zone=True,
        )
        == "skipped_identity_mismatch"
    )
    assert write_note_safely(note, fm_b, "视频 B 覆盖", allow_update_ai_zone=True, vault_dir=vault) == "skipped_identity_mismatch"
    assert note.read_bytes() == bytes_a

    # 不同平台同 ID 试图刷新 -> skipped_identity_mismatch
    fm_other_plat = {**FM, "platform": "bilibili", "platform_id": "vid_A_123456"}
    assert write_note_safely(note, fm_other_plat, "B站覆盖", allow_update_ai_zone=True, vault_dir=vault) == "skipped_identity_mismatch"
    assert note.read_bytes() == bytes_a

    # 相同身份正常更新
    assert write_note_safely(note, fm_a, "视频 A 二版", allow_update_ai_zone=True, vault_dir=vault) == "updated_ai_zone"
    assert "视频 A 二版" in note.read_text(encoding="utf-8")

    # 2. 合法历史 douyin_id 兼容：仅当目标为 douyin + 同 ID 时放行，否则拒绝
    legacy_note = vault / "01-AI与大模型" / "legacy_douyin.md"
    legacy_raw = (
        "---\n"
        'douyin_id: "7000000000000000002"\n'
        "title: 历史抖音笔记\n"
        "manual_lock: false\n"
        "---\n\n"
        f"{AI_START}\n旧抖音摘要\n{AI_END}\n\n人工记录\n"
    )
    legacy_note.write_text(legacy_raw, encoding="utf-8")

    fm_wrong_dy = {**FM, "platform": "douyin", "platform_id": "7000000000000000009"}
    assert write_note_safely(legacy_note, fm_wrong_dy, "错抖音", allow_update_ai_zone=True, vault_dir=vault) == "skipped_identity_mismatch"
    assert legacy_note.read_text(encoding="utf-8") == legacy_raw

    fm_wrong_plat = {**FM, "platform": "youtube", "platform_id": "7000000000000000002"}
    assert write_note_safely(legacy_note, fm_wrong_plat, "错平台", allow_update_ai_zone=True, vault_dir=vault) == "skipped_identity_mismatch"
    assert legacy_note.read_text(encoding="utf-8") == legacy_raw

    fm_ok_dy = {**FM, "platform": "douyin", "platform_id": "7000000000000000002"}
    assert write_note_safely(legacy_note, fm_ok_dy, "新抖音摘要", allow_update_ai_zone=True, vault_dir=vault) == "updated_ai_zone"
    updated_legacy = legacy_note.read_text(encoding="utf-8")
    assert "新抖音摘要" in updated_legacy
    assert "人工记录" in updated_legacy


@pytest.mark.parametrize(
    "case_name,raw_content",
    [
        ("no_frontmatter", f"# 纯手工笔记\n{AI_START}\n旧\n{AI_END}\n"),
        ("broken_yaml", f'---\ntitle: "未闭合引号\nplatform: youtube\nplatform_id: vid_bom_01\n---\n{AI_START}\n旧\n{AI_END}\n'),
        ("missing_identity", f"---\ntitle: 无身份\nmanual_lock: false\n---\n{AI_START}\n旧\n{AI_END}\n"),
        ("partial_identity_only_platform", f"---\nplatform: youtube\n---\n{AI_START}\n旧\n{AI_END}\n"),
        ("invalid_type_list", f"---\nplatform: youtube\nplatform_id: \n  - vid_bom_01\n---\n{AI_START}\n旧\n{AI_END}\n"),
        ("invalid_type_bool", f"---\nplatform: true\nplatform_id: vid_bom_01\n---\n{AI_START}\n旧\n{AI_END}\n"),
        ("invalid_type_numeric_platform", f"---\nplatform: 123\nplatform_id: vid_bom_01\n---\n{AI_START}\n旧\n{AI_END}\n"),
        ("invalid_type_float_id", f"---\nplatform: youtube\nplatform_id: .nan\n---\n{AI_START}\n旧\n{AI_END}\n"),
        (
            "conflicting_modern_and_douyin_id",
            f'---\nplatform: youtube\nplatform_id: vid_bom_01\ndouyin_id: "7000000000000000002"\n---\n{AI_START}\n旧\n{AI_END}\n',
        ),
    ],
)
def test_f05_invalid_or_unparseable_identity_fails_closed(tmp_path, case_name, raw_content):
    """F-05: 缺少 Frontmatter、YAML 损坏、字段类型非法或新旧身份冲突均必须 fail-closed 拒绝覆写。"""
    vault = tmp_path / "vault"
    p = vault / "01-AI与大模型" / f"{case_name}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(raw_content, encoding="utf-8")
    before = p.read_bytes()

    assert (
        check_note_write_eligibility(
            p,
            vault_dir=vault,
            expected_platform=FM["platform"],
            expected_platform_id=FM["platform_id"],
            allow_update_ai_zone=True,
        )
        == "skipped_invalid_identity"
    )
    assert write_note_safely(p, FM, "试图覆盖", allow_update_ai_zone=True, vault_dir=vault) == "skipped_invalid_identity"
    assert p.read_bytes() == before


def test_f05_manual_lock_precedes_identity_and_marker_checks(tmp_path):
    """manual_lock: true 即使目标身份不匹配也必须优先返回 skipped_locked 且原文件不变。"""
    vault = tmp_path / "vault"
    p = vault / "locked_other.md"
    vault.mkdir(parents=True)
    raw = f"---\nplatform: youtube\nplatform_id: other_vid\nmanual_lock: true\n---\n{AI_START}\n旧\n{AI_END}\n"
    p.write_text(raw, encoding="utf-8")
    assert write_note_safely(p, FM, "试图覆盖", allow_update_ai_zone=True, vault_dir=vault) == "skipped_locked"
    assert p.read_text(encoding="utf-8") == raw
