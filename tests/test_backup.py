"""Batch 4 专项测试：SQLite Online Backup、校验、跨平台维护锁、Restore Journal 与安全恢复。

全部测试严格运行于 pytest tmp_path 隔离目录，绝不触碰真实个人数据。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from peaktome.config import Config
from peaktome.storage import (
    BackupError,
    BackupIntegrityError,
    BackupMetadataError,
    DatabaseMaintenanceLock,
    RestoreError,
    RestoreLockError,
    SchemaCompatibilityError,
    backup_database,
    backup_meta_path,
    db_lock_path,
    init_db,
    migrate_old_videos,
    recover_incomplete_restore,
    restore_database,
    restore_journal_path,
    upsert_item,
    verify_backup,
)
from peaktome.cli import main as cli_main


def _seed_items(db_path: Path, ids: list[str], *, journal_mode: str = "WAL") -> None:
    conn = init_db(db_path)
    try:
        if journal_mode.upper() != "WAL":
            conn.execute(f"PRAGMA journal_mode={journal_mode};")
        for pid in ids:
            upsert_item(conn, {"platform": "youtube", "platform_id": pid, "title": f"标题_{pid}"})
        conn.commit()
    finally:
        conn.close()


def _read_ids(db_path: Path) -> list[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        return [r[0] for r in conn.execute("SELECT platform_id FROM items ORDER BY platform_id").fetchall()]
    finally:
        conn.close()


# 1. 普通（DELETE 模式）数据库备份与恢复
def test_01_standard_db_backup_and_restore(tmp_path):
    db_path = tmp_path / "sync_state.db"
    _seed_items(db_path, ["v1", "v2"], journal_mode="DELETE")

    res = backup_database(db_path)
    assert res.backup_path.is_file()
    assert res.meta_path.is_file()
    assert res.item_count == 2
    assert res.integrity_ok is True
    meta = json.loads(res.meta_path.read_text(encoding="utf-8"))
    assert meta["sha256"] == res.sha256
    assert meta["source_db_name"] == "sync_state.db"

    # 变更线上库，再恢复回备份状态
    _seed_items(db_path, ["v3", "v4"], journal_mode="DELETE")
    assert _read_ids(db_path) == ["v1", "v2", "v3", "v4"]

    rres = restore_database(res.backup_path, db_path, confirm=True)
    assert rres.applied is True
    assert rres.verified_item_count == 2
    assert rres.safety_backup_path is not None and rres.safety_backup_path.is_file()
    assert _read_ids(db_path) == ["v1", "v2"]


# 2. WAL 模式（含未 checkpoint 脏帧）备份与恢复，防旧 WAL/SHM 污染
def test_02_wal_mode_uncheckpointed_backup_and_restore(tmp_path):
    db_path = tmp_path / "wal.db"
    conn = init_db(db_path)
    try:
        conn.execute("PRAGMA wal_autocheckpoint=0;")
        upsert_item(conn, {"platform": "youtube", "platform_id": "w1", "title": "WAL记录1"})
        upsert_item(conn, {"platform": "youtube", "platform_id": "w2", "title": "WAL记录2"})
        conn.commit()
        wal_file = Path(f"{db_path}-wal")
        assert wal_file.exists() and wal_file.stat().st_size > 0

        # 在 WAL 未 checkpoint 且连接仍打开期间执行 Online Backup
        res = backup_database(db_path)
        assert res.item_count == 2
        assert not Path(f"{res.backup_path}-wal").exists()
        assert not Path(f"{res.backup_path}-shm").exists()

        # 继续在原库写入更多未 checkpoint 脏帧后关闭连接
        upsert_item(conn, {"platform": "youtube", "platform_id": "w3", "title": "WAL新增3"})
        conn.commit()
    finally:
        conn.close()

    # 恢复到 w1/w2 备份，确认旧 WAL 帧绝不会被重放到新库
    rres = restore_database(res.backup_path, db_path, confirm=True)
    assert rres.applied is True
    assert _read_ids(db_path) == ["w1", "w2"]


# 3. 备份过程中数据库存在并发读取活动
def test_03_concurrent_reads_during_backup(tmp_path):
    db_path = tmp_path / "concurrent.db"
    _seed_items(db_path, [f"v{i:03d}" for i in range(60)])

    stop_evt = threading.Event()
    started_evt = threading.Event()
    read_errors: list[Exception] = []
    read_count = {"n": 0}

    def _reader():
        c = sqlite3.connect(str(db_path), timeout=5.0)
        c.execute("PRAGMA busy_timeout=5000;")
        try:
            while not stop_evt.is_set():
                cnt = c.execute("SELECT COUNT(*) FROM items").fetchone()[0]
                assert cnt == 60
                read_count["n"] += 1
                started_evt.set()
                time.sleep(0.002)
        except Exception as e:
            read_errors.append(e)
            started_evt.set()
        finally:
            c.close()

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    try:
        assert started_evt.wait(timeout=5.0), "并发读线程未在预期时间内启动"
        # 故意使用较小 pages_per_step 制造多步并发窗口
        res = backup_database(db_path, pages_per_step=1, sleep_secs=0.005)
        assert res.item_count == 60
        assert res.integrity_ok is True
    finally:
        stop_evt.set()
        t.join(timeout=5.0)

    assert read_errors == []
    assert read_count["n"] >= 1


# 4. 备份完整性校验 & .meta.json SHA-256 不匹配拒绝恢复
def test_04_verify_backup_integrity_and_sha256_mismatch(tmp_path):
    db_path = tmp_path / "live.db"
    _seed_items(db_path, ["v1", "v2"])
    res = backup_database(db_path)

    ver = verify_backup(res.backup_path)
    assert ver.integrity_ok is True
    assert ver.metadata_present is True
    assert ver.metadata_verified is True

    # 篡改 .meta.json 中的 sha256 -> verify_backup 与 restore_database 必须拒绝
    meta = json.loads(res.meta_path.read_text(encoding="utf-8"))
    meta["sha256"] = "0" * 64
    res.meta_path.write_text(json.dumps(meta), encoding="utf-8")

    with pytest.raises(BackupIntegrityError, match="SHA-256"):
        verify_backup(res.backup_path)
    with pytest.raises(BackupIntegrityError, match="SHA-256"):
        restore_database(res.backup_path, db_path, confirm=True)


# 5. 损坏备份（空文件 / 非 SQLite 文本 / 截断文件）拒绝恢复且不触碰原库
def test_05_corrupted_backup_rejected_without_touching_live_db(tmp_path):
    db_path = tmp_path / "live.db"
    _seed_items(db_path, ["keep1", "keep2"])
    before_ids = _read_ids(db_path)

    empty_bak = tmp_path / "empty.db"
    empty_bak.write_bytes(b"")

    text_bak = tmp_path / "not_sqlite.db"
    text_bak.write_text("this is not a sqlite database", encoding="utf-8")

    valid_res = backup_database(db_path)
    trunc_bak = tmp_path / "truncated.db"
    trunc_bak.write_bytes(valid_res.backup_path.read_bytes()[:128])

    for bad in (empty_bak, text_bak, trunc_bak):
        with pytest.raises(BackupIntegrityError):
            restore_database(bad, db_path, confirm=True)

    assert _read_ids(db_path) == before_ids
    assert not restore_journal_path(db_path).exists()


# 6. 恢复失败时自动回滚，原数据库毫发无损
def test_06_restore_failure_rolls_back_original_db_intact(tmp_path, monkeypatch):
    import peaktome.storage.backup as bak_mod

    db_path = tmp_path / "live.db"
    _seed_items(db_path, ["orig1", "orig2"])
    bak = backup_database(db_path)

    _seed_items(db_path, ["new3"])
    assert _read_ids(db_path) == ["new3", "orig1", "orig2"]

    # 模拟恢复后自检失败（仅在 swapped_new 阶段首次自检抛异常，随后允许回滚后验证真实执行）
    real_inspect = bak_mod._inspect_sqlite_connection
    injected = {"done": False}
    jpath = restore_journal_path(db_path)

    def _boom_post_check(conn):
        if not injected["done"] and jpath.exists():
            jdata = json.loads(jpath.read_text(encoding="utf-8"))
            if jdata.get("stage") == "swapped_new":
                injected["done"] = True
                raise BackupIntegrityError("simulated post-restore integrity failure")
        return real_inspect(conn)

    monkeypatch.setattr(bak_mod, "_inspect_sqlite_connection", _boom_post_check)

    with pytest.raises(RestoreError, match="自动回滚"):
        restore_database(bak.backup_path, db_path, confirm=True)

    assert injected["done"] is True
    # 原数据库必须完整回滚为含 new3 的原状，并通过回滚后验证才清理 Journal
    assert _read_ids(db_path) == ["new3", "orig1", "orig2"]
    assert not jpath.exists()


# 7. 恢复前保护原库（涵盖健康原库与已损坏原库两种场景）
def test_07_pre_restore_safety_backup_healthy_and_corrupted_live_db(tmp_path):
    db_path = tmp_path / "live.db"
    _seed_items(db_path, ["good1", "good2"])
    good_bak = backup_database(db_path)

    # (a) 线上库健康时恢复 -> 生成一致性 pre_restore_*.db
    _seed_items(db_path, ["latest3"])
    r1 = restore_database(good_bak.backup_path, db_path, confirm=True)
    assert r1.safety_backup_path is not None
    assert "pre_restore_" in r1.safety_backup_path.name
    assert _read_ids(r1.safety_backup_path) == ["good1", "good2", "latest3"]

    # (b) 线上库已被破坏 -> 降级保留 pre_restore_raw_* 现场副本，并成功恢复健康备份
    db_path.write_bytes(b"CORRUPTED_LIVE_DB_BYTES")
    r2 = restore_database(good_bak.backup_path, db_path, confirm=True)
    assert r2.applied is True
    assert r2.safety_backup_path is not None
    assert "pre_restore_raw_" in r2.safety_backup_path.name
    assert r2.safety_backup_path.read_bytes() == b"CORRUPTED_LIVE_DB_BYTES"
    assert _read_ids(db_path) == ["good1", "good2"]


# 8. 备份目标与源数据库路径冲突 & 默认拒绝覆盖已有备份
def test_08_backup_path_conflict_and_no_overwrite(tmp_path):
    db_path = tmp_path / "live.db"
    _seed_items(db_path, ["v1"])

    with pytest.raises(BackupError, match="冲突"):
        backup_database(db_path, dest_path=db_path)
    with pytest.raises(BackupError, match="冲突"):
        backup_database(db_path, dest_path=Path(f"{db_path}-wal"))
    with pytest.raises(BackupError, match="冲突"):
        backup_database(db_path, dest_path=Path(f"{db_path}-shm"))

    fixed = tmp_path / "fixed.db"
    backup_database(db_path, dest_path=fixed)
    with pytest.raises(BackupError, match="已存在"):
        backup_database(db_path, dest_path=fixed, overwrite=False)

    with pytest.raises(RestoreError, match="相同"):
        restore_database(db_path, db_path, confirm=True)


# 9. Schema 与迁移版本兼容性校验
def test_09_schema_and_migration_compatibility(tmp_path):
    # (a) 仅含旧版 videos 表（未迁移）-> 拒绝恢复
    legacy_db = tmp_path / "legacy_only.db"
    c = sqlite3.connect(str(legacy_db))
    c.execute("CREATE TABLE videos (aweme_id TEXT PRIMARY KEY, title TEXT DEFAULT '', author TEXT DEFAULT '', source_type TEXT DEFAULT 'favorite', collection_name TEXT DEFAULT '', share_url TEXT DEFAULT '', publish_time TEXT DEFAULT '', video_path TEXT DEFAULT '', transcript_path TEXT DEFAULT '', note_path TEXT DEFAULT '', asr_status TEXT DEFAULT 'pending', note_status TEXT DEFAULT 'pending', needs_visual INTEGER DEFAULT 0, category TEXT DEFAULT '', tags_json TEXT DEFAULT '[]')")
    c.execute("INSERT INTO videos (aweme_id, title) VALUES ('10001', '旧视频')")
    c.commit()
    c.close()

    with pytest.raises(SchemaCompatibilityError, match="videos"):
        verify_backup(legacy_db)

    # (b) 经 migrate_old_videos 迁移后的双表库（videos + items）-> 兼容通过且可恢复
    assert migrate_old_videos(legacy_db, legacy_db) == 1
    migrated_bak = backup_database(legacy_db)
    ver_mig = verify_backup(migrated_bak.backup_path)
    assert ver_mig.item_count == 1
    assert "items" in ver_mig.tables and "videos" in ver_mig.tables

    # (c) 未来高版本 user_version=99 -> 拒绝恢复
    future_db = tmp_path / "future.db"
    _seed_items(future_db, ["f1"])
    cf = sqlite3.connect(str(future_db))
    cf.execute("PRAGMA user_version=99;")
    cf.commit()
    cf.close()
    with pytest.raises(SchemaCompatibilityError, match="user_version"):
        verify_backup(future_db)

    # (d) items 表缺少必需列 -> 拒绝恢复
    incomplete_db = tmp_path / "incomplete.db"
    ci = sqlite3.connect(str(incomplete_db))
    ci.execute("CREATE TABLE items (platform TEXT NOT NULL, platform_id TEXT NOT NULL, PRIMARY KEY (platform, platform_id))")
    ci.commit()
    ci.close()
    with pytest.raises(SchemaCompatibilityError, match="缺少必需字段"):
        verify_backup(incomplete_db)


# 10. 缺失文件与目录写权限异常
def test_10_missing_files_and_permission_errors(tmp_path, monkeypatch):
    with pytest.raises(BackupError, match="不存在"):
        backup_database(tmp_path / "missing.db")
    with pytest.raises(BackupError, match="不存在"):
        verify_backup(tmp_path / "no_such_backup.db")

    db_path = tmp_path / "live.db"
    _seed_items(db_path, ["v1"])

    orig_mkdir = Path.mkdir

    def _deny_mkdir(self, *a, **k):
        if "denied_dir" in str(self):
            raise PermissionError("Access denied")
        return orig_mkdir(self, *a, **k)

    monkeypatch.setattr(Path, "mkdir", _deny_mkdir)
    with pytest.raises(BackupError, match="无法创建备份目录"):
        backup_database(db_path, dest_path=tmp_path / "denied_dir" / "out.db")


# 11. 多次连续备份与多次往返恢复（不自动删除旧备份）
def test_11_multiple_backups_and_roundtrip_restores(tmp_path):
    db_path = tmp_path / "multi.db"
    bdir = tmp_path / "backups"

    _seed_items(db_path, ["a1"])
    b1 = backup_database(db_path, backups_dir=bdir)

    _seed_items(db_path, ["a2"])
    b2 = backup_database(db_path, backups_dir=bdir)
    assert b1.backup_path != b2.backup_path  # 同一秒也不会撞名覆盖

    _seed_items(db_path, ["a3"])
    assert _read_ids(db_path) == ["a1", "a2", "a3"]

    r1 = restore_database(b1.backup_path, db_path, safety_backup_dir=bdir, confirm=True)
    assert _read_ids(db_path) == ["a1"]

    restore_database(b2.backup_path, db_path, safety_backup_dir=bdir, confirm=True)
    assert _read_ids(db_path) == ["a1", "a2"]

    # 还能从第 1 次恢复前自动保存的 safety backup 回到 3 条记录
    assert r1.safety_backup_path is not None
    restore_database(r1.safety_backup_path, db_path, safety_backup_dir=bdir, confirm=True)
    assert _read_ids(db_path) == ["a1", "a2", "a3"]

    # 所有历史备份与安全备份均完好保留（不自动删除）
    assert b1.backup_path.exists()
    assert b2.backup_path.exists()
    assert r1.safety_backup_path.exists()


# 12. 备份中途异常零半成品残留
def test_12_backup_interruption_leaves_no_partial_file(tmp_path, monkeypatch):
    import peaktome.storage.backup as bak_mod

    db_path = tmp_path / "live.db"
    _seed_items(db_path, ["v1"])
    out_file = tmp_path / "out" / "interrupted.db"

    real_verify = bak_mod.verify_backup

    def _fail_tmp_verify(p: Path):
        if p.name.startswith(".peaktome_bak_"):
            raise BackupIntegrityError("simulated interrupted backup")
        return real_verify(p)

    monkeypatch.setattr(bak_mod, "verify_backup", _fail_tmp_verify)
    with pytest.raises(BackupIntegrityError):
        backup_database(db_path, dest_path=out_file)

    assert not out_file.exists()
    assert not backup_meta_path(out_file).exists()
    assert list((tmp_path / "out").glob(".peaktome_bak_*")) == []


# 13. Restore Journal 崩溃/断电恢复（强制约束 #1）：未完成事务优先安全回滚
def test_13_restore_journal_crash_recovery_rolls_back_incomplete_restore(tmp_path):
    db_path = tmp_path / "live.db"
    _seed_items(db_path, ["orig1", "orig2"])
    orig_bak = backup_database(db_path)

    # 造第二个备份
    _seed_items(db_path, ["target3"])
    target_bak = backup_database(db_path)

    # 模拟进程在 swapped_new 阶段突然崩溃：旧库被移至 prev_db，staged_db 已替换至线上库（不再存在），线上库未校验，Journal 残留
    prev_db = tmp_path / ".peaktome_prev_crash.db"
    staged_db = tmp_path / ".peaktome_restore_crash.tmp.db"
    os.replace(orig_bak.backup_path, prev_db)
    db_path.write_bytes(b"UNVERIFIED_PARTIAL_AFTER_CRASH")

    jpath = restore_journal_path(db_path)
    jpath.write_text(
        json.dumps(
            {
                "version": "v1",
                "stage": "swapped_new",
                "pid": 999999,
                "target_db": str(db_path),
                "had_existing_db": True,
                "had_existing_wal": False,
                "had_existing_shm": False,
                "original_db_was_healthy": True,
                "original_item_count": 2,
                "prev_db": str(prev_db),
                "prev_wal": str(tmp_path / ".peaktome_prev_crash.db-wal"),
                "prev_shm": str(tmp_path / ".peaktome_prev_crash.db-shm"),
                "staged_db": str(staged_db),
            }
        ),
        encoding="utf-8",
    )

    # (a) 直接调用 recover_incomplete_restore 优先安全回滚旧库并验证通过后清理 Journal
    rec = recover_incomplete_restore(db_path)
    assert rec is not None and rec["action"] == "rolled_back"
    assert not jpath.exists()
    assert not prev_db.exists()
    assert not staged_db.exists()
    assert _read_ids(db_path) == ["orig1", "orig2"]

    # (b) 再次模拟 moved_old 阶段崩溃，随后直接执行 restore_database -> 先回滚旧库并保留为 safety backup，再完成新恢复
    prev_db2 = tmp_path / ".peaktome_prev_crash2.db"
    os.replace(db_path, prev_db2)
    jpath.write_text(
        json.dumps(
            {
                "version": "v1",
                "stage": "moved_old",
                "pid": 999999,
                "target_db": str(db_path),
                "had_existing_db": True,
                "prev_db": str(prev_db2),
                "prev_wal": "",
                "prev_shm": "",
                "staged_db": "",
            }
        ),
        encoding="utf-8",
    )
    rres = restore_database(target_bak.backup_path, db_path, confirm=True)
    assert rres.applied is True
    assert rres.recovered_incomplete_journal is True
    assert not jpath.exists()
    assert _read_ids(db_path) == ["orig1", "orig2", "target3"]
    # 回滚出来的旧库已被安全备份下来
    assert rres.safety_backup_path is not None
    assert _read_ids(rres.safety_backup_path) == ["orig1", "orig2"]


# 14. Restore 跨平台独占性检查（强制约束 #2）：维护锁 + 僵死锁清理 + SQLite BEGIN EXCLUSIVE 探测
def test_14_restore_exclusivity_lock_and_busy_probe(tmp_path):
    db_path = tmp_path / "live.db"
    _seed_items(db_path, ["v1"])
    bak = backup_database(db_path)
    _seed_items(db_path, ["v2"])

    # (a) 另一活跃操作持有 DatabaseMaintenanceLock（模拟 incremental 运行中）-> 拒绝恢复
    with DatabaseMaintenanceLock(db_path, operation="incremental"):
        with pytest.raises(RestoreLockError, match="incremental"):
            restore_database(bak.backup_path, db_path, confirm=True)
    assert _read_ids(db_path) == ["v1", "v2"]

    # (b) 另一 SQLite 连接持有活跃事务（无维护锁文件）-> 跨平台 BEGIN EXCLUSIVE 探测拒绝恢复
    holder = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE;")
        with pytest.raises(RestoreLockError, match="占用"):
            restore_database(bak.backup_path, db_path, confirm=True)
    finally:
        holder.execute("ROLLBACK;")
        holder.close()
    assert _read_ids(db_path) == ["v1", "v2"]

    # (c) 残留陈旧元数据且无内核锁持有的锁文件 -> 内核锁直接获取成功，不依赖删文件或 PID 探测
    lpath = db_lock_path(db_path)
    lpath.write_text(json.dumps({"pid": 999999, "operation": "incremental", "mode": "exclusive"}), encoding="utf-8")
    rres = restore_database(bak.backup_path, db_path, confirm=True)
    assert rres.applied is True
    # 锁文件保持不删除（防止 TOCTOU），但内核锁已释放可立即再次获取
    with DatabaseMaintenanceLock(db_path, operation="verify_unlocked", mode="exclusive"):
        pass
    assert _read_ids(db_path) == ["v1"]


# 15. DB 与 .meta.json 独立提交语义（强制约束 #3）：元数据失败报错但保留已验证 .db 且仍可校验/恢复
def test_15_db_and_metadata_commit_semantics(tmp_path, monkeypatch):
    import peaktome.storage.backup as bak_mod

    db_path = tmp_path / "live.db"
    _seed_items(db_path, ["m1", "m2"])
    out_db = tmp_path / "backups" / "meta_fail.db"

    def _boom_meta(path: Path, data: dict):
        raise OSError("disk full writing meta.json")

    monkeypatch.setattr(bak_mod, "_atomic_write_json", _boom_meta)

    with pytest.raises(BackupMetadataError) as exc:
        backup_database(db_path, dest_path=out_db)

    # 已验证的 .db 必须保留，.meta.json 不存在
    assert exc.value.backup_path == out_db
    assert out_db.is_file()
    assert not backup_meta_path(out_db).exists()

    # 保留的 .db 仍可通过 SQLite 完整性与 Schema 校验并完成恢复
    ver = verify_backup(out_db)
    assert ver.integrity_ok is True
    assert ver.metadata_present is False
    assert ver.metadata_verified is False
    assert ver.item_count == 2

    monkeypatch.undo()
    _seed_items(db_path, ["m3"])
    rres = restore_database(out_db, db_path, confirm=True)
    assert rres.applied is True
    assert _read_ids(db_path) == ["m1", "m2"]


# 16. CLI backup / verify-backup / restore（无 --yes 预检，有 --yes 正式恢复）
def test_16_cli_backup_verify_restore_dry_run_and_confirm(tmp_path, monkeypatch, capsys):
    import peaktome.cli as cli_mod

    cfg = Config(
        data_dir=tmp_path,
        archive_dir=tmp_path / "archive",
        vault_dir=tmp_path / "vault",
        db_path=tmp_path / "archive" / "sync_state.db",
    )
    _seed_items(cfg.db_path, ["c1", "c2"])
    monkeypatch.setattr(cli_mod, "load_config", lambda: cfg)

    out_db = tmp_path / "archive" / "backups" / "cli_bak.db"
    assert cli_main(["backup", "--output", str(out_db)]) == 0
    assert out_db.is_file()
    assert backup_meta_path(out_db).is_file()

    assert cli_main(["verify-backup", str(out_db)]) == 0
    assert "校验通过" in capsys.readouterr().out

    # 变更正式库后，不带 --yes 运行 restore -> 仅预检，绝不修改正式库
    _seed_items(cfg.db_path, ["c3"])
    assert cli_main(["restore", str(out_db)]) == 0
    out_dry = capsys.readouterr().out
    assert "预检通过" in out_dry and "--yes" in out_dry
    assert _read_ids(cfg.db_path) == ["c1", "c2", "c3"]

    # 显式传 --yes -> 执行正式恢复
    assert cli_main(["restore", str(out_db), "--yes"]) == 0
    out_apply = capsys.readouterr().out
    assert "恢复成功" in out_apply
    assert _read_ids(cfg.db_path) == ["c1", "c2"]
