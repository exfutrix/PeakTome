"""Batch 4.1 安全加固专项测试：真实子进程 proc.kill() 崩溃注入、OS 内核锁、WAL 外部读者探测、
全局 Restore Journal 守卫、P1/P2 边界加固。

全部测试严格运行于 pytest tmp_path 隔离目录，绝不触碰真实个人数据。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from peaktome.config import Config
from peaktome.pipeline import (
    run_failures,
    run_incremental,
    run_list,
    run_search,
    run_show,
    run_topics,
)
from peaktome.storage import (
    BackupError,
    BackupIntegrityError,
    BackupMetadataError,
    DatabaseMaintenanceLock,
    IncompleteRestoreError,
    RestoreError,
    RestoreLockError,
    backup_database,
    backup_meta_path,
    cleanup_stale_backup_temps,
    corrupt_evidence_meta_path,
    init_db,
    migrate_old_videos,
    recover_incomplete_restore,
    restore_database,
    restore_journal_path,
    upsert_item,
    verify_backup,
)
from peaktome.cli import main as cli_main

_SRC_DIR = Path(__file__).resolve().parents[1] / "src"


def _subproc_env() -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{_SRC_DIR}{os.pathsep}{existing}" if existing else str(_SRC_DIR)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _spawn_python(code: str, *args: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", code, *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=_subproc_env(),
    )


def _run_python(code: str, *args: str, timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", code, *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=_subproc_env(),
        timeout=timeout,
    )


def _readline_with_timeout(proc: subprocess.Popen[str], timeout: float = 15.0) -> str:
    """跨平台带超时的子进程单行同步信号读取，避免子进程异常时无限阻塞。"""
    assert proc.stdout is not None
    result: list[str] = []
    errors: list[BaseException] = []

    def _reader() -> None:
        try:
            result.append(proc.stdout.readline())
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()
    reader.join(timeout)
    if reader.is_alive():
        proc.kill()
        proc.wait(timeout=5)
        raise TimeoutError(f"子进程在 {timeout}s 内未输出预期同步信号")
    if errors:
        raise errors[0]
    return result[0].strip() if result else ""


def _wait_ready_and_kill(proc: subprocess.Popen[str], expected_prefix: str = "READY", timeout: float = 15.0) -> str:
    assert proc.stdout is not None
    try:
        line = _readline_with_timeout(proc, timeout=timeout)
        if not line.startswith(expected_prefix):
            stderr = proc.stderr.read() if proc.stderr else ""
            raise AssertionError(f"子进程未按预期到达同步点({expected_prefix})，实际={line!r}，stderr={stderr}")
        return line
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)


def _seed_items(db_path: Path, ids: list[str]) -> None:
    conn = init_db(db_path)
    try:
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


def _create_wal_db_with_uncheckpointed_rows(
    db_path: Path,
    base_ids: list[str],
    wal_only_ids: list[str],
) -> None:
    """用真实子进程写入 WAL 脏帧并 proc.kill()，确保 -wal 中存在尚未 checkpoint 的已提交记录。"""
    _seed_items(db_path, base_ids)

    writer_code = """
import json, sqlite3, sys, time
from pathlib import Path
from peaktome.storage import init_db, upsert_item

db_path = Path(sys.argv[1])
wal_ids = json.loads(sys.argv[2])
conn = init_db(db_path)
conn.execute("PRAGMA wal_autocheckpoint=0;")
for pid in wal_ids:
    upsert_item(conn, {"platform": "youtube", "platform_id": pid, "title": f"WAL_{pid}"})
conn.commit()
print("READY_WAL", flush=True)
time.sleep(60)
"""
    p = _spawn_python(writer_code, str(db_path), json.dumps(wal_only_ids))
    _wait_ready_and_kill(p, "READY_WAL")

    wal_file = Path(f"{db_path}-wal")
    shm_file = Path(f"{db_path}-shm")
    assert wal_file.exists() and wal_file.stat().st_size > 0
    assert shm_file.exists()


def _run_recover_in_new_subprocess(db_path: Path) -> dict:
    """在全新的独立子进程中执行 recover_incomplete_restore 并返回结果与恢复后的 ID 列表。"""
    code = """
import json, sqlite3, sys
from pathlib import Path
from peaktome.storage import recover_incomplete_restore

db_path = Path(sys.argv[1])
rec = recover_incomplete_restore(db_path)
conn = sqlite3.connect(str(db_path))
try:
    ids = [r[0] for r in conn.execute("SELECT platform_id FROM items ORDER BY platform_id").fetchall()]
finally:
    conn.close()
print(json.dumps({"rec": rec, "ids": ids}, ensure_ascii=False))
"""
    res = _run_python(code, str(db_path))
    assert res.returncode == 0, f"独立恢复子进程失败: stdout={res.stdout} stderr={res.stderr}"
    return json.loads(res.stdout.strip())


# =============================================================================
# 1. P0-1 / B.1: 真实子进程强杀 —— DB 已移动、WAL 尚未移动时绝不误删原始 WAL
# =============================================================================
def test_h01_real_kill_db_moved_wal_unmoved_preserves_original_wal(tmp_path):
    db_path = tmp_path / "live.db"
    _create_wal_db_with_uncheckpointed_rows(db_path, ["base1"], ["wal_only_2"])

    # 独立子进程写入合法 prepared Journal，仅将主 DB 移至 prev_db 而把原始 WAL 留在正式路径，随后被 proc.kill()
    crash_code = """
import os, sys, time
from pathlib import Path
from peaktome.storage.backup import _atomic_write_json, restore_journal_path

db_path = Path(sys.argv[1])
prev_db = db_path.parent / ".peaktome_prev_bugwin.db"
prev_wal = db_path.parent / ".peaktome_prev_bugwin.db-wal"
prev_shm = db_path.parent / ".peaktome_prev_bugwin.db-shm"
staged_db = db_path.parent / ".peaktome_restore_bugwin.tmp.db"
staged_db.write_bytes(b"staged placeholder")

_atomic_write_json(restore_journal_path(db_path), {
    "version": "v1",
    "stage": "prepared",
    "pid": os.getpid(),
    "target_db": str(db_path.resolve()),
    "had_existing_db": True,
    "had_existing_wal": True,
    "had_existing_shm": True,
    "original_db_was_healthy": True,
    "original_item_count": 2,
    "prev_db": str(prev_db.resolve()),
    "prev_wal": str(prev_wal.resolve()),
    "prev_shm": str(prev_shm.resolve()),
    "staged_db": str(staged_db.resolve()),
})
os.replace(db_path, prev_db)
print("READY_CRASH", flush=True)
time.sleep(60)
"""
    proc = _spawn_python(crash_code, str(db_path))
    _wait_ready_and_kill(proc, "READY_CRASH")

    # 崩溃现场：主 DB 在 prev_db，原始 WAL 仍在正式路径
    assert not db_path.exists()
    assert Path(f"{db_path}-wal").exists() and Path(f"{db_path}-wal").stat().st_size > 0
    assert restore_journal_path(db_path).exists()

    # 全新独立子进程恢复：必须保住原始 WAL，完整恢复 base1 + wal_only_2
    out = _run_recover_in_new_subprocess(db_path)
    assert out["rec"]["action"] == "rolled_back"
    assert out["ids"] == ["base1", "wal_only_2"]
    assert not restore_journal_path(db_path).exists()


# =============================================================================
# 2 & 3. P0-1 / B.2 & B.3: 真实子进程强杀 —— 仅移动 SHM / 移动 SHM+WAL / 全部移动
# =============================================================================
@pytest.mark.parametrize("sync_point", ["after_move_shm", "after_move_wal", "after_move_db"])
def test_h02_real_kill_during_partial_move_shm_wal_db(tmp_path, sync_point):
    db_path = tmp_path / "live.db"
    _create_wal_db_with_uncheckpointed_rows(db_path, ["orig1"], ["wal_row2"])

    crash_code = """
import os, sys, time
from pathlib import Path
from peaktome.storage.backup import (
    DatabaseMaintenanceLock,
    _atomic_write_json,
    _move_live_db_aside,
    restore_journal_path,
)

db_path = Path(sys.argv[1])
target_hook = sys.argv[2]
prev_db = db_path.parent / ".peaktome_prev_part.db"
prev_wal = db_path.parent / ".peaktome_prev_part.db-wal"
prev_shm = db_path.parent / ".peaktome_prev_part.db-shm"
staged_db = db_path.parent / ".peaktome_restore_part.tmp.db"
staged_db.write_bytes(b"staged placeholder")

with DatabaseMaintenanceLock(db_path, operation="restore", mode="exclusive"):
    _atomic_write_json(restore_journal_path(db_path), {
        "version": "v1",
        "stage": "prepared",
        "pid": os.getpid(),
        "target_db": str(db_path.resolve()),
        "had_existing_db": True,
        "had_existing_wal": True,
        "had_existing_shm": True,
        "original_db_was_healthy": True,
        "original_item_count": 2,
        "prev_db": str(prev_db.resolve()),
        "prev_wal": str(prev_wal.resolve()),
        "prev_shm": str(prev_shm.resolve()),
        "staged_db": str(staged_db.resolve()),
    })

    def _hook(pt: str):
        if pt == target_hook:
            print(f"READY:{pt}", flush=True)
            time.sleep(60)

    _move_live_db_aside(db_path, prev_db, prev_wal, prev_shm, _sync_hook=_hook)
"""
    proc = _spawn_python(crash_code, str(db_path), sync_point)
    _wait_ready_and_kill(proc, f"READY:{sync_point}")

    # 验证对应中断窗口的真实磁盘状态
    if sync_point == "after_move_shm":
        assert db_path.exists()
        assert Path(f"{db_path}-wal").exists()
        assert not Path(f"{db_path}-shm").exists()
    elif sync_point == "after_move_wal":
        assert db_path.exists()
        assert not Path(f"{db_path}-wal").exists()
        assert not Path(f"{db_path}-shm").exists()
    else:
        assert not db_path.exists()
        assert not Path(f"{db_path}-wal").exists()

    # 新独立子进程执行安全回滚，内核锁已自动释放，原库与未 checkpoint WAL 完整恢复
    out = _run_recover_in_new_subprocess(db_path)
    assert out["rec"]["action"] == "rolled_back"
    assert out["ids"] == ["orig1", "wal_row2"]
    assert not restore_journal_path(db_path).exists()


# =============================================================================
# 4 & 5. P1-3 / B.3, B.4, B.5: 完整 restore_database 真实子进程 proc.kill() 崩溃注入
#        覆盖 prepared / moved_old / after_swap_before_journal / swapped_new
# =============================================================================
@pytest.mark.parametrize(
    "sync_point",
    ["prepared", "moved_old", "after_swap_before_journal", "swapped_new"],
)
def test_h03_real_kill_full_restore_pipeline_across_all_stages(tmp_path, sync_point):
    db_path = tmp_path / "live.db"
    _seed_items(db_path, ["bak1"])
    bak = backup_database(db_path)

    # 线上库继续演进，并留有真实未 checkpoint WAL 帧
    _create_wal_db_with_uncheckpointed_rows(db_path, ["bak1", "live2"], ["live_wal3"])

    restore_crash_code = """
import sys, time
from pathlib import Path
from peaktome.storage import restore_database

bak_path = Path(sys.argv[1])
db_path = Path(sys.argv[2])
target_hook = sys.argv[3]

def _hook(pt: str):
    if pt == target_hook:
        print(f"READY:{pt}", flush=True)
        time.sleep(60)

restore_database(bak_path, db_path, confirm=True, _sync_hook=_hook)
"""
    proc = _spawn_python(restore_crash_code, str(bak.backup_path), str(db_path), sync_point)
    _wait_ready_and_kill(proc, f"READY:{sync_point}")

    jpath = restore_journal_path(db_path)
    assert jpath.exists()

    if sync_point == "after_swap_before_journal":
        # 特殊关键窗口：新 DB 已替换到正式路径，但 Journal 仍停留在 moved_old
        jdata = json.loads(jpath.read_text(encoding="utf-8"))
        assert jdata["stage"] == "moved_old"
        assert db_path.exists()
        assert not Path(jdata["staged_db"]).exists()

    # 新独立子进程识别 Journal、回滚原库、通过完整性与行数校验并清理 Journal
    out = _run_recover_in_new_subprocess(db_path)
    assert out["rec"]["action"] == "rolled_back"
    assert out["ids"] == ["bak1", "live2", "live_wal3"]
    assert not jpath.exists()


def test_h04_after_swap_before_journal_hash_mismatch_fails_closed(tmp_path):
    """若在 after_swap_before_journal 窗口正式路径文件被未知内容替换，SHA-256 不匹配必须 fail closed。"""
    db_path = tmp_path / "live.db"
    _seed_items(db_path, ["bak1"])
    bak = backup_database(db_path)
    _seed_items(db_path, ["live2"])

    restore_crash_code = """
import sys, time
from pathlib import Path
from peaktome.storage import restore_database

def _hook(pt: str):
    if pt == "after_swap_before_journal":
        print("READY:swap", flush=True)
        time.sleep(60)

restore_database(Path(sys.argv[1]), Path(sys.argv[2]), confirm=True, _sync_hook=_hook)
"""
    proc = _spawn_python(restore_crash_code, str(bak.backup_path), str(db_path))
    _wait_ready_and_kill(proc, "READY:swap")

    # 篡改正式路径文件，使其 SHA-256 与 staged_sha256 不符
    db_path.write_bytes(b"FOREIGN_UNEXPECTED_DB_CONTENT")
    with pytest.raises(RestoreError, match="SHA-256"):
        recover_incomplete_restore(db_path)

    # 现场与 Journal 必须完好保留，不得误删或覆盖
    assert db_path.read_bytes() == b"FOREIGN_UNEXPECTED_DB_CONTENT"
    assert restore_journal_path(db_path).exists()


# =============================================================================
# 6, 7, 8. P0-2 / B.6, B.7, B.8: 未完成 Journal 全局前置守卫
#          覆盖 list / search / show / topics / failures / incremental / backup / migrate / init_db
# =============================================================================
def test_h05_unfinished_journal_blocks_all_normal_commands_without_creating_empty_db(tmp_path, monkeypatch, capsys):
    import peaktome.cli as cli_mod

    cfg = Config(
        data_dir=tmp_path,
        archive_dir=tmp_path / "archive",
        vault_dir=tmp_path / "vault",
        db_path=tmp_path / "archive" / "sync_state.db",
    )
    _seed_items(cfg.db_path, ["orig1"])
    bak = backup_database(cfg.db_path)
    _seed_items(cfg.db_path, ["orig2"])

    # 用真实子进程在 moved_old 阶段强杀，此时正式 sync_state.db 不存在，仅存在 prev_db + Journal
    crash_code = """
import sys, time
from pathlib import Path
from peaktome.storage import restore_database

def _hook(pt: str):
    if pt == "moved_old":
        print("READY:moved_old", flush=True)
        time.sleep(60)

restore_database(Path(sys.argv[1]), Path(sys.argv[2]), confirm=True, _sync_hook=_hook)
"""
    proc = _spawn_python(crash_code, str(bak.backup_path), str(cfg.db_path))
    _wait_ready_and_kill(proc, "READY:moved_old")
    assert not cfg.db_path.exists()
    assert restore_journal_path(cfg.db_path).exists()

    monkeypatch.setattr(cli_mod, "load_config", lambda: cfg)

    # list / incremental / backup / migrate / search / show / topics / failures 均必须安全拒绝，且绝不新建空库！
    assert cli_main(["list"]) == 1
    assert "未完成" in capsys.readouterr().err
    assert not cfg.db_path.exists()

    assert cli_main(["incremental"]) == 1
    assert "未完成" in capsys.readouterr().err
    assert not cfg.db_path.exists()

    assert cli_main(["backup"]) == 1
    assert "未完成" in capsys.readouterr().err
    assert not cfg.db_path.exists()

    assert cli_main(["migrate"]) == 1
    assert "未完成" in capsys.readouterr().err
    assert not cfg.db_path.exists()

    for fn in (
        lambda: init_db(cfg.db_path),
        lambda: run_list(cfg),
        lambda: run_search(cfg, "orig"),
        lambda: run_show(cfg, "youtube", "orig1"),
        lambda: run_topics(cfg),
        lambda: run_failures(cfg),
        lambda: run_incremental(cfg, adapter=object(), transcriber=object(), provider=object()),
        lambda: backup_database(cfg.db_path),
        lambda: migrate_old_videos(cfg.db_path, cfg.db_path),
    ):
        with pytest.raises(IncompleteRestoreError):
            fn()
        assert not cfg.db_path.exists()

    # verify-backup 校验独立备份文件不受影响且不触碰正式库
    assert cli_main(["verify-backup", str(bak.backup_path)]) == 0
    assert not cfg.db_path.exists()

    # 同样验证 swapped_new 阶段（未验证新库位于正式路径）时 backup 绝不备份未验证库
    rec = recover_incomplete_restore(cfg.db_path)
    assert rec is not None and rec["action"] == "rolled_back"
    assert _read_ids(cfg.db_path) == ["orig1", "orig2"]

    crash_swapped = """
import sys, time
from pathlib import Path
from peaktome.storage import restore_database

def _hook(pt: str):
    if pt == "swapped_new":
        print("READY:swapped_new", flush=True)
        time.sleep(60)

restore_database(Path(sys.argv[1]), Path(sys.argv[2]), confirm=True, _sync_hook=_hook)
"""
    proc2 = _spawn_python(crash_swapped, str(bak.backup_path), str(cfg.db_path))
    _wait_ready_and_kill(proc2, "READY:swapped_new")
    assert cfg.db_path.exists()

    unverified_bak = tmp_path / "should_not_exist.db"
    with pytest.raises(IncompleteRestoreError):
        backup_database(cfg.db_path, dest_path=unverified_bak)
    assert not unverified_bak.exists()


# =============================================================================
# 9. P0-2 & P0-4 / B.9: Journal 损坏、路径不匹配、目录越界、WAL 归属不明均 fail closed
# =============================================================================
def test_h06_corrupt_mismatched_and_ambiguous_journals_fail_closed(tmp_path):
    db_path = tmp_path / "live.db"
    _seed_items(db_path, ["k1", "k2"])
    bak = backup_database(db_path)
    jpath = restore_journal_path(db_path)

    # (a) Journal JSON 损坏 -> 所有读写、备份、预检与恢复均拒绝
    jpath.write_text("{broken json", encoding="utf-8")
    for fn in (
        lambda: init_db(db_path),
        lambda: backup_database(db_path),
        lambda: recover_incomplete_restore(db_path),
        lambda: restore_database(bak.backup_path, db_path, confirm=False),
        lambda: restore_database(bak.backup_path, db_path, confirm=True),
    ):
        with pytest.raises(RestoreError):
            fn()
    assert jpath.exists()

    # (b) target_db 不匹配 -> fail closed
    jpath.write_text(
        json.dumps(
            {
                "version": "v1",
                "stage": "prepared",
                "target_db": str(tmp_path / "other.db"),
                "had_existing_db": True,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(IncompleteRestoreError, match="不匹配"):
        recover_incomplete_restore(db_path)
    assert jpath.exists()

    # (c) prev_db 越出目标目录边界 -> fail closed
    outside = tmp_path.parent / ".peaktome_prev_escape.db"
    jpath.write_text(
        json.dumps(
            {
                "version": "v1",
                "stage": "prepared",
                "target_db": str(db_path),
                "had_existing_db": True,
                "prev_db": str(outside),
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(IncompleteRestoreError, match="目录边界"):
        recover_incomplete_restore(db_path)
    assert jpath.exists()

    # (d) swapped_new 阶段正式 WAL 存在、prev_wal 不存在且 had_existing_wal=True -> 无法证明归属，拒绝删除 WAL
    prev_db = tmp_path / ".peaktome_prev_ambig.db"
    shutil.copy2(bak.backup_path, prev_db)
    live_wal = Path(f"{db_path}-wal")
    live_wal.write_bytes(b"AMBIGUOUS_WAL_DATA")
    jpath.write_text(
        json.dumps(
            {
                "version": "v1",
                "stage": "swapped_new",
                "target_db": str(db_path),
                "had_existing_db": True,
                "had_existing_wal": True,
                "prev_db": str(prev_db),
                "prev_wal": str(tmp_path / ".peaktome_prev_ambig.db-wal"),
                "prev_shm": "",
                "staged_db": "",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(RestoreError, match="无法证明"):
        recover_incomplete_restore(db_path)
    assert live_wal.read_bytes() == b"AMBIGUOUS_WAL_DATA"
    assert jpath.exists()


# =============================================================================
# 10. P0-3.C / B.10: 独立子进程持有 WAL 活跃只读事务 -> 恢复必须安全拒绝
# =============================================================================
def test_h07_external_subprocess_wal_read_transaction_blocks_restore(tmp_path):
    db_path = tmp_path / "live.db"
    _seed_items(db_path, ["r1"])
    bak = backup_database(db_path)
    _seed_items(db_path, ["r2"])

    reader_code = """
import sqlite3, sys, time
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("BEGIN;")
rows = conn.execute("SELECT platform_id FROM items;").fetchall()
assert len(rows) == 2
print("READY_READER", flush=True)
time.sleep(60)
"""
    proc = _spawn_python(reader_code, str(db_path))
    try:
        assert _readline_with_timeout(proc, timeout=15.0) == "READY_READER"
        with pytest.raises(RestoreLockError, match="占用"):
            restore_database(bak.backup_path, db_path, confirm=True)
        # 原库毫发无损，无残留 Journal
        assert _read_ids(db_path) == ["r1", "r2"]
        assert not restore_journal_path(db_path).exists()
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)

    # 外部只读进程结束后，恢复立即成功
    res = restore_database(bak.backup_path, db_path, confirm=True)
    assert res.applied is True
    assert _read_ids(db_path) == ["r1"]


# =============================================================================
# 11 & 12. P0-3.A & P1-2 / B.11, B.12: 独立子进程内核维护锁互斥 + proc.kill() 自动释放
# =============================================================================
def test_h08_cross_process_kernel_lock_contention_and_auto_release_on_kill(tmp_path):
    db_path = tmp_path / "live.db"
    _seed_items(db_path, ["v1"])
    bak = backup_database(db_path)
    _seed_items(db_path, ["v2"])

    holder_code = """
import sys, time
from pathlib import Path
from peaktome.storage import DatabaseMaintenanceLock

db_path = Path(sys.argv[1])
op = sys.argv[2]
mode = sys.argv[3]
with DatabaseMaintenanceLock(db_path, operation=op, mode=mode):
    print("LOCK_HELD", flush=True)
    time.sleep(60)
"""
    # (a) 子进程持有共享普通操作锁 (incremental) -> 恢复独占锁必须拒绝；被强杀后无需删锁文件立即释放
    p_inc = _spawn_python(holder_code, str(db_path), "incremental", "shared")
    try:
        assert _readline_with_timeout(p_inc, timeout=15.0) == "LOCK_HELD"
        with pytest.raises(RestoreLockError, match="incremental"):
            restore_database(bak.backup_path, db_path, confirm=True)
    finally:
        if p_inc.poll() is None:
            p_inc.kill()
        p_inc.wait(timeout=10)

    # 不删除锁文件，直接恢复必须成功
    res = restore_database(bak.backup_path, db_path, confirm=True)
    assert res.applied is True
    assert _read_ids(db_path) == ["v1"]

    # (b) 子进程 1 持有独占维护锁 -> 子进程 2 尝试获取独占锁和共享锁均失败；强杀子进程 1 后子进程 2 立即成功
    p1 = _spawn_python(holder_code, str(db_path), "restore", "exclusive")

    try_lock_code = """
import sys
from pathlib import Path
from peaktome.storage import DatabaseMaintenanceLock, RestoreLockError

db_path = Path(sys.argv[1])
mode = sys.argv[2]
try:
    with DatabaseMaintenanceLock(db_path, operation="probe", mode=mode):
        print("ACQUIRED")
        sys.exit(0)
except RestoreLockError as e:
    print(f"BLOCKED:{e}")
    sys.exit(2)
"""
    try:
        assert _readline_with_timeout(p1, timeout=15.0) == "LOCK_HELD"
        r_ex = _run_python(try_lock_code, str(db_path), "exclusive")
        assert r_ex.returncode == 2 and "BLOCKED:" in r_ex.stdout

        r_sh = _run_python(try_lock_code, str(db_path), "shared")
        assert r_sh.returncode == 2 and "BLOCKED:" in r_sh.stdout

        # migrate 在独占锁持有期间也必须被拒绝
        with pytest.raises(RestoreLockError):
            migrate_old_videos(db_path, db_path)
    finally:
        if p1.poll() is None:
            p1.kill()
        p1.wait(timeout=10)

    # 不手工删除锁文件，子进程 2 立即获取独占锁成功
    r_after = _run_python(try_lock_code, str(db_path), "exclusive")
    assert r_after.returncode == 0 and "ACQUIRED" in r_after.stdout


# =============================================================================
# 13. P1-1 & P2-2 / B.13: Online Backup 中途失败零临时文件残留 + overwrite=True 清理过期旧元数据
# =============================================================================
def test_h09_online_backup_mid_failure_cleans_temp_and_overwrite_clears_stale_meta(tmp_path, monkeypatch):
    import peaktome.storage.backup as bak_mod

    db_path = tmp_path / "live.db"
    _seed_items(db_path, ["b1", "b2"])
    out_dir = tmp_path / "out"
    out_db = out_dir / "target.db"

    # (a) 模拟 src_conn.backup() 中途抛出 sqlite3.DatabaseError（使用连接包装拦截 backup 方法）
    real_connect = sqlite3.connect

    class _FailingBackupConn:
        def __init__(self, inner: sqlite3.Connection):
            self._inner = inner

        def execute(self, *a, **k):
            return self._inner.execute(*a, **k)

        def backup(self, *a, **k):
            raise sqlite3.OperationalError("simulated I/O error mid-backup")

        def close(self):
            self._inner.close()

    def _wrapped_connect(path_str, *a, **k):
        conn = real_connect(path_str, *a, **k)
        if Path(str(path_str)).name == db_path.name:
            return _FailingBackupConn(conn)
        return conn

    monkeypatch.setattr(bak_mod.sqlite3, "connect", _wrapped_connect)
    with pytest.raises(BackupError, match="Online Backup 失败"):
        backup_database(db_path, dest_path=out_db)
    monkeypatch.undo()

    # 目标文件与任何 .peaktome_bak_*.tmp.db 临时文件均不得残留
    assert not out_db.exists()
    assert list(out_dir.glob(".peaktome_bak_*")) == []

    # (b) overwrite=True 覆盖旧备份时，若新 .meta.json 写入失败：保留新 .db 且必须移除旧 .meta.json 防 SHA-256 冲突
    first = backup_database(db_path, dest_path=out_db)
    assert first.meta_path.exists()
    old_sha = first.sha256

    _seed_items(db_path, ["b3"])

    def _fail_meta(path: Path, data: dict):
        raise OSError("simulated disk full on meta")

    monkeypatch.setattr(bak_mod, "_atomic_write_json", _fail_meta)
    with pytest.raises(BackupMetadataError) as exc:
        backup_database(db_path, dest_path=out_db, overwrite=True)
    monkeypatch.undo()

    assert exc.value.sha256 != old_sha
    assert out_db.is_file()
    # 过期旧 .meta.json 已被移除，因此 verify_backup 校验新 .db 不会报 SHA-256 冲突
    assert not backup_meta_path(out_db).exists()
    ver = verify_backup(out_db)
    assert ver.integrity_ok is True
    assert ver.item_count == 3
    assert ver.sha256 == exc.value.sha256


# =============================================================================
# 14. P2-4 / B.14: 备份期间并发短写入，Online Backup 结果保持一致性
# =============================================================================
def test_h10_online_backup_concurrent_short_writes_consistent(tmp_path):
    db_path = tmp_path / "concurrent_write.db"
    _seed_items(db_path, [f"init_{i:03d}" for i in range(40)])

    stop_evt = threading.Event()
    started_evt = threading.Event()
    write_errors: list[Exception] = []
    written = {"n": 0}

    def _writer():
        c = sqlite3.connect(str(db_path), timeout=5.0)
        c.execute("PRAGMA busy_timeout=5000;")
        try:
            idx = 0
            while not stop_evt.is_set() and idx < 40:
                upsert_item(c, {"platform": "youtube", "platform_id": f"w_{idx:03d}", "title": f"并发写_{idx}"})
                written["n"] += 1
                started_evt.set()
                idx += 1
                time.sleep(0.002)
        except Exception as e:
            write_errors.append(e)
            started_evt.set()
        finally:
            c.close()

    t = threading.Thread(target=_writer, daemon=True)
    t.start()
    try:
        assert started_evt.wait(timeout=5.0), "并发写线程未在预期时间内启动"
        res = backup_database(db_path, pages_per_step=1, sleep_secs=0.003)
    finally:
        stop_evt.set()
        t.join(timeout=10.0)

    assert write_errors == []
    assert written["n"] >= 1
    ver = verify_backup(res.backup_path)
    final_count = len(_read_ids(db_path))
    assert ver.integrity_ok is True
    assert ver.metadata_verified is True
    assert 40 <= ver.item_count <= final_count


# =============================================================================
# 15. P0-4 / B.15: 回滚后完整性、Schema 与行数验证（验证失败时绝不删除 Journal）
# =============================================================================
def test_h11_post_rollback_verification_refuses_journal_cleanup_on_failure(tmp_path):
    db_path = tmp_path / "live.db"
    _seed_items(db_path, ["p1", "p2"])
    bak = backup_database(db_path)

    # (a) prev_db 已损坏且 Journal 记录原库原本健康 -> 回滚后验证失败，必须保留 Journal
    prev_db = tmp_path / ".peaktome_prev_corrupt.db"
    prev_db.write_bytes(b"CORRUPTED_PREV_DB")
    db_path.unlink()
    jpath = restore_journal_path(db_path)
    jpath.write_text(
        json.dumps(
            {
                "version": "v1",
                "stage": "moved_old",
                "target_db": str(db_path),
                "had_existing_db": True,
                "original_db_was_healthy": True,
                "original_item_count": 2,
                "prev_db": str(prev_db),
                "prev_wal": "",
                "prev_shm": "",
                "staged_db": "",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(RestoreError, match="验证未通过"):
        recover_incomplete_restore(db_path)
    assert jpath.exists()

    # (b) prev_db 虽合法但行数与 Journal 记录的 original_item_count 不一致 -> 必须保留 Journal
    prev_db2 = tmp_path / ".peaktome_prev_mismatch.db"
    shutil.copy2(bak.backup_path, prev_db2)  # 仅 2 条记录
    db_path.unlink()
    jpath.write_text(
        json.dumps(
            {
                "version": "v1",
                "stage": "moved_old",
                "target_db": str(db_path),
                "had_existing_db": True,
                "original_db_was_healthy": True,
                "original_item_count": 99,
                "prev_db": str(prev_db2),
                "prev_wal": "",
                "prev_shm": "",
                "staged_db": "",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(RestoreError, match="行数"):
        recover_incomplete_restore(db_path)
    assert jpath.exists()


# =============================================================================
# 16. P2-1 / B.16: 目标数据库路径为 Symlink 时拒绝恢复
# =============================================================================
def test_h12_symlink_target_db_rejected(tmp_path):
    real_db = tmp_path / "real.db"
    _seed_items(real_db, ["orig1"])
    bak = backup_database(real_db)
    _seed_items(real_db, ["orig2"])

    link_db = tmp_path / "link.db"
    try:
        os.symlink(real_db, link_db)
    except OSError as e:
        pytest.skip(f"当前平台/权限不支持创建文件符号链接（{e}），无法运行真实 OS Symlink 测试")

    assert link_db.is_symlink()
    with pytest.raises(RestoreError, match="符号链接"):
        restore_database(bak.backup_path, link_db, confirm=False)
    with pytest.raises(RestoreError, match="符号链接"):
        restore_database(bak.backup_path, link_db, confirm=True)
    # 链接目标原库必须毫发无损
    assert _read_ids(real_db) == ["orig1", "orig2"]


def test_h12b_symlink_guard_rejects_db_wal_shm_and_journal_unit(tmp_path, monkeypatch):
    """替代单元测试：在无文件符号链接权限的 Windows 环境下验证目标库/WAL/SHM/Journal 符号链接拒绝逻辑。"""
    db_path = tmp_path / "live.db"
    _seed_items(db_path, ["orig1"])
    bak = backup_database(db_path)
    _seed_items(db_path, ["orig2"])

    for target_name in (db_path.name, f"{db_path.name}-wal", f"{db_path.name}-shm", restore_journal_path(db_path).name):
        orig_is_symlink = Path.is_symlink

        def _fake_is_symlink(self, _name=target_name):
            if self.name == _name:
                return True
            return orig_is_symlink(self)

        monkeypatch.setattr(Path, "is_symlink", _fake_is_symlink)
        with pytest.raises(RestoreError, match="符号链接"):
            restore_database(bak.backup_path, db_path, confirm=False)
        with pytest.raises(RestoreError, match="符号链接"):
            restore_database(bak.backup_path, db_path, confirm=True)
        monkeypatch.undo()

    assert _read_ids(db_path) == ["orig1", "orig2"]


# =============================================================================
# 17. P1-4: 损坏数据库现场证据副本（非 .db 后缀 + .evidence.json + 禁止直接恢复 + 不吞 WAL 错误）
# =============================================================================
def test_h13_corrupt_evidence_copy_manifest_and_non_restorable(tmp_path, monkeypatch):
    import peaktome.storage.backup as bak_mod

    db_path = tmp_path / "live.db"
    _seed_items(db_path, ["good1"])
    good_bak = backup_database(db_path)

    # 构造损坏库与伴生 WAL/SHM
    db_path.write_bytes(b"CORRUPT_DB_BYTES")
    Path(f"{db_path}-wal").write_bytes(b"CORRUPT_WAL_BYTES")
    Path(f"{db_path}-shm").write_bytes(b"CORRUPT_SHM_BYTES")

    res = restore_database(good_bak.backup_path, db_path, confirm=True)
    assert res.applied is True
    assert res.safety_backup_path is not None
    ev_path = res.safety_backup_path
    assert ev_path.name.endswith(".corrupt_evidence")
    assert not ev_path.name.endswith(".db")
    assert Path(f"{ev_path}.wal_evidence").read_bytes() == b"CORRUPT_WAL_BYTES"
    assert Path(f"{ev_path}.shm_evidence").read_bytes() == b"CORRUPT_SHM_BYTES"

    ev_meta = corrupt_evidence_meta_path(ev_path)
    assert ev_meta.is_file()
    meta = json.loads(ev_meta.read_text(encoding="utf-8"))
    assert meta["consistent_backup"] is False
    assert meta["source_db_name"] == "live.db"
    assert meta["files"]["db"]["copied"] is True
    assert meta["files"]["wal"]["copied"] is True
    assert meta["files"]["shm"]["copied"] is True
    assert meta["created_at"]

    # 现场证据副本绝不允许交给普通 verify_backup / restore_database
    with pytest.raises(BackupIntegrityError, match="现场证据"):
        verify_backup(ev_path)
    with pytest.raises(BackupIntegrityError, match="现场证据"):
        restore_database(ev_path, db_path, confirm=True)

    # WAL 复制失败绝不静默吞掉：必须记录到当次操作生成的 .evidence.json 并中止恢复
    before_ev_files = set((tmp_path / "backups").glob("*.evidence.json"))
    db_path.write_bytes(b"CORRUPT_DB_2")
    Path(f"{db_path}-wal").write_bytes(b"LOCKED_WAL")
    real_copy = bak_mod._copy_file_with_fsync

    def _fail_wal_copy(src: Path, dst: Path):
        if src.name.endswith("-wal"):
            raise PermissionError("simulated WAL copy error")
        return real_copy(src, dst)

    monkeypatch.setattr(bak_mod, "_copy_file_with_fsync", _fail_wal_copy)
    with pytest.raises(RestoreError, match="WAL") as exc_info:
        restore_database(good_bak.backup_path, db_path, confirm=True)
    monkeypatch.undo()

    new_ev_files = set((tmp_path / "backups").glob("*.evidence.json")) - before_ev_files
    assert len(new_ev_files) == 1
    returned_ev_meta = getattr(exc_info.value, "evidence_meta_path", None)
    assert isinstance(returned_ev_meta, Path) and returned_ev_meta.is_file()
    assert returned_ev_meta in new_ev_files

    latest_ev = json.loads(returned_ev_meta.read_text(encoding="utf-8"))
    assert latest_ev["consistent_backup"] is False
    assert latest_ev["files"]["wal"]["copied"] is False
    assert "simulated WAL copy error" in latest_ev["files"]["wal"]["error"]


# =============================================================================
# 18. P2-3: verify_backup 对手工复制的 WAL 备份正确重放伴生 WAL 且不污染原目录
# =============================================================================
def test_h14_verify_backup_manual_wal_copy_replays_wal_without_mutating_dir(tmp_path):
    db_path = tmp_path / "live.db"
    _create_wal_db_with_uncheckpointed_rows(db_path, ["base1"], ["wal_row2", "wal_row3"])

    manual_dir = tmp_path / "manual_backup"
    manual_dir.mkdir()
    manual_db = manual_dir / "copied.db"
    manual_wal = Path(f"{manual_db}-wal")
    shutil.copy2(db_path, manual_db)
    shutil.copy2(Path(f"{db_path}-wal"), manual_wal)
    # 故意不复制 -shm，模拟手工只拷贝 .db + .db-wal
    assert not Path(f"{manual_db}-shm").exists()

    mtime_before = manual_db.stat().st_mtime_ns
    ver = verify_backup(manual_db)
    assert ver.integrity_ok is True
    # 必须包含 WAL 中尚未 checkpoint 的 2 条记录，总共 3 条
    assert ver.item_count == 3
    # 绝不污染原备份目录（不生成 -shm，不改 mtime）
    assert not Path(f"{manual_db}-shm").exists()
    assert manual_db.stat().st_mtime_ns == mtime_before


# =============================================================================
# 19. Batch 4.1.1 N2: peaktome recover-restore 只回滚 CLI 入口完整测试
# =============================================================================
def test_h15_cli_recover_restore_rollback_only_lifecycle(tmp_path, monkeypatch, capsys):
    import peaktome.cli as cli_mod

    cfg = Config(
        data_dir=tmp_path,
        archive_dir=tmp_path / "archive",
        vault_dir=tmp_path / "vault",
        db_path=tmp_path / "archive" / "sync_state.db",
    )
    _seed_items(cfg.db_path, ["v1"])
    bak = backup_database(cfg.db_path)
    _seed_items(cfg.db_path, ["v2"])
    monkeypatch.setattr(cli_mod, "load_config", lambda: cfg)

    # (a) 无未完成 Journal 时安全返回 0 并提示无需回滚，原数据库不变
    assert cli_main(["recover-restore"]) == 0
    assert "无需回滚" in capsys.readouterr().out
    assert _read_ids(cfg.db_path) == ["v1", "v2"]

    # (b) 真实子进程恢复到 swapped_new 时被强杀 -> recover-restore 只回滚到原库 (v1, v2)，绝不继续应用新备份 (v1)
    crash_code = """
import sys, time
from pathlib import Path
from peaktome.storage import restore_database

def _hook(pt: str):
    if pt == "swapped_new":
        print("READY:swapped_new", flush=True)
        time.sleep(60)

restore_database(Path(sys.argv[1]), Path(sys.argv[2]), confirm=True, _sync_hook=_hook)
"""
    proc = _spawn_python(crash_code, str(bak.backup_path), str(cfg.db_path))
    _wait_ready_and_kill(proc, "READY:swapped_new")
    jpath = restore_journal_path(cfg.db_path)
    assert jpath.exists()

    # (c) 外部进程持有共享维护锁时，recover-restore 必须遵守独占锁并拒绝执行，保留 Journal
    holder_code = """
import sys, time
from pathlib import Path
from peaktome.storage import DatabaseMaintenanceLock

with DatabaseMaintenanceLock(Path(sys.argv[1]), operation="list", mode="shared"):
    print("LOCK_HELD", flush=True)
    time.sleep(60)
"""
    holder = _spawn_python(holder_code, str(cfg.db_path))
    try:
        assert _readline_with_timeout(holder, timeout=15.0) == "LOCK_HELD"
        assert cli_main(["recover-restore"]) == 1
        assert "回滚中止" in capsys.readouterr().err
        assert jpath.exists()
    finally:
        if holder.poll() is None:
            holder.kill()
        holder.wait(timeout=10)

    # (d) 锁释放后执行 recover-restore：成功回滚到原状态 ["v1", "v2"] 并清理 Journal
    assert cli_main(["recover-restore"]) == 0
    out_ok = capsys.readouterr().out
    assert "安全回滚" in out_ok
    assert not jpath.exists()
    assert _read_ids(cfg.db_path) == ["v1", "v2"]

    # (e) 重复执行 recover-restore：幂等返回 0，不改动已恢复的数据库
    assert cli_main(["recover-restore"]) == 0
    assert "无需回滚" in capsys.readouterr().out
    assert _read_ids(cfg.db_path) == ["v1", "v2"]

    # (f) Journal 损坏或状态矛盾时，recover-restore 返回 1 并保留 Journal 证据
    jpath.write_text("{corrupt_journal_json", encoding="utf-8")
    assert cli_main(["recover-restore"]) == 1
    assert "回滚中止" in capsys.readouterr().err
    assert jpath.exists()
    jpath.unlink()

    # (g) Journal 处于 verified 阶段中断时，recover-restore 完成收尾清理
    prev_leftover = cfg.db_path.parent / ".peaktome_prev_done12.db"
    prev_leftover.write_bytes(b"old")
    jpath.write_text(
        json.dumps(
            {
                "version": "v1",
                "stage": "verified",
                "target_db": str(cfg.db_path.resolve()),
                "had_existing_db": True,
                "prev_db": str(prev_leftover.resolve()),
                "prev_wal": "",
                "prev_shm": "",
                "staged_db": "",
                "expected_item_count": 2,
            }
        ),
        encoding="utf-8",
    )
    assert cli_main(["recover-restore"]) == 0
    assert "收尾清理" in capsys.readouterr().out
    assert not jpath.exists()
    assert not prev_leftover.exists()
    assert _read_ids(cfg.db_path) == ["v1", "v2"]


# =============================================================================
# 20. Batch 4.1.1 N3: _fsync_dir() 错误传播与故障注入恢复测试
# =============================================================================
def test_h16_fsync_dir_raises_on_posix_and_prevents_unsafe_journal_advance(tmp_path, monkeypatch):
    import errno
    import peaktome.storage.backup as bak_mod

    # (a) 验证 POSIX 分支下目录 open / fsync 失败绝不静默吞错，且确保关闭 fd
    closed_fds: list[int] = []
    monkeypatch.setattr(bak_mod.os, "name", "posix", raising=False)
    monkeypatch.setattr(bak_mod.os, "open", lambda p, flags: 777)
    monkeypatch.setattr(bak_mod.os, "fsync", lambda fd: (_ for _ in ()).throw(OSError(errno.EIO, "posix dir fsync EIO")))
    monkeypatch.setattr(bak_mod.os, "close", lambda fd: closed_fds.append(fd))

    with pytest.raises(OSError, match="posix dir fsync EIO"):
        bak_mod._fsync_dir(tmp_path)
    assert closed_fds == [777]
    monkeypatch.undo()

    # (b) 在替换新库后、推进 swapped_new Journal 前注入 _fsync_dir 失败（且持续失败使进程内回滚也受阻）
    db_path = tmp_path / "live.db"
    _seed_items(db_path, ["orig1", "orig2"])
    old_bak = backup_database(db_path)

    new_src = tmp_path / "new_src.db"
    _seed_items(new_src, ["new_only"])
    new_bak = backup_database(new_src)
    assert old_bak.backup_path.exists()

    jpath = restore_journal_path(db_path)
    fail_active = {"on": False}
    real_fsync_dir = bak_mod._fsync_dir

    def _faulty_fsync_dir(d: Path):
        if fail_active["on"]:
            raise OSError(errno.EIO, "injected directory fsync failure")
        return real_fsync_dir(d)

    def _arm_on_moved_old(pt: str):
        if pt == "moved_old":
            # moved_old Journal 已落盘；接下来 os.replace(staged_db, target_db_path) 后的 _fsync_dir 将失败
            fail_active["on"] = True

    monkeypatch.setattr(bak_mod, "_fsync_dir", _faulty_fsync_dir)
    with pytest.raises(RestoreError) as exc:
        restore_database(new_bak.backup_path, db_path, confirm=True, _sync_hook=_arm_on_moved_old)
    assert "injected directory fsync failure" in str(exc.value)

    # Journal 绝不能越权推进到 swapped_new，仍保持 moved_old 并完整保留在磁盘上
    assert jpath.exists()
    jdata = json.loads(jpath.read_text(encoding="utf-8"))
    assert jdata["stage"] == "moved_old"

    # 故障解除后，通过 recover_incomplete_restore 能够完整回滚至原库 ["orig1", "orig2"]
    fail_active["on"] = False
    monkeypatch.undo()
    rec = recover_incomplete_restore(db_path)
    assert rec is not None and rec["action"] == "rolled_back"
    assert not jpath.exists()
    assert _read_ids(db_path) == ["orig1", "orig2"]

    # (c) Online Backup 提交后 _fsync_dir 失败必须抛出 BackupError，不得静默成功
    def _always_fail_fsync(d: Path):
        raise OSError(errno.EIO, "backup dir fsync failed")

    monkeypatch.setattr(bak_mod, "_fsync_dir", _always_fail_fsync)
    with pytest.raises(BackupError, match="fsync"):
        backup_database(db_path, dest_path=tmp_path / "fsync_fail_bak.db")
    monkeypatch.undo()


# =============================================================================
# 21. Batch 4.1.1 P2-1: _assert_db_exclusive_usable() 五类错误严格分类测试
# =============================================================================
def test_h17_exclusive_probe_five_error_categories_fail_closed(tmp_path, monkeypatch):
    import errno
    import peaktome.storage.backup as bak_mod

    db_path = tmp_path / "live.db"
    _seed_items(db_path, ["keep1", "keep2"])
    bak = backup_database(db_path)
    _seed_items(db_path, ["keep3"])

    def _make_sqlite_err(cls, msg: str, code: int | None = None):
        err = cls(msg)
        if code is not None:
            err.sqlite_errorcode = code
        return err

    orig_connect = sqlite3.connect

    def _patch_target_connect(exc_to_raise: Exception):
        def _target_only_connect(path_str, *a, **k):
            if Path(str(path_str)) == db_path and k.get("timeout") == 0.0:
                raise exc_to_raise
            return orig_connect(path_str, *a, **k)

        return _target_only_connect

    # 1. 锁冲突 -> RestoreLockError (保留原始异常上下文)
    lock_exc = _make_sqlite_err(sqlite3.OperationalError, "database is locked", sqlite3.SQLITE_BUSY)
    monkeypatch.setattr(bak_mod.sqlite3, "connect", _patch_target_connect(lock_exc))
    with pytest.raises(RestoreLockError) as e_lock:
        restore_database(bak.backup_path, db_path, confirm=True)
    assert e_lock.value.__cause__ is lock_exc
    monkeypatch.undo()
    assert _read_ids(db_path) == ["keep1", "keep2", "keep3"]

    # 3. 普通文件系统 I/O 错误 -> RestoreError (fail closed，绝不当作损坏库覆盖)
    for io_exc in (
        _make_sqlite_err(sqlite3.OperationalError, "disk I/O error", sqlite3.SQLITE_IOERR),
        _make_sqlite_err(sqlite3.OperationalError, "database or disk is full", sqlite3.SQLITE_FULL),
    ):
        monkeypatch.setattr(bak_mod.sqlite3, "connect", _patch_target_connect(io_exc))
        with pytest.raises(RestoreError, match="I/O|权限") as e_io:
            restore_database(bak.backup_path, db_path, confirm=True)
        assert not isinstance(e_io.value, RestoreLockError)
        assert e_io.value.__cause__ is io_exc
        monkeypatch.undo()

    # 文件头读取阶段遭遇磁盘 EIO 同样必须 fail closed
    real_open = Path.open

    def _eio_open(self, *a, **k):
        if self == db_path:
            raise OSError(errno.EIO, "low-level read EIO")
        return real_open(self, *a, **k)

    monkeypatch.setattr(Path, "open", _eio_open)
    with pytest.raises(RestoreError, match="I/O") as e_hdr_io:
        restore_database(bak.backup_path, db_path, confirm=True)
    assert e_hdr_io.value.__cause__ is not None
    monkeypatch.undo()
    assert _read_ids(db_path) == ["keep1", "keep2", "keep3"]

    # 4. 数据库无法打开 (SQLITE_CANTOPEN) -> RestoreError (fail closed)
    cantopen = _make_sqlite_err(sqlite3.OperationalError, "unable to open database file", sqlite3.SQLITE_CANTOPEN)
    monkeypatch.setattr(bak_mod.sqlite3, "connect", _patch_target_connect(cantopen))
    with pytest.raises(RestoreError, match="无法打开") as e_open:
        restore_database(bak.backup_path, db_path, confirm=True)
    assert e_open.value.__cause__ is cantopen
    monkeypatch.undo()
    assert _read_ids(db_path) == ["keep1", "keep2", "keep3"]

    # 5. 未知错误 -> RestoreError (fail closed，绝不默认当作数据库损坏)
    for unk_exc in (
        sqlite3.OperationalError("unrecognized custom vfs failure"),
        RuntimeError("unexpected probe runtime error"),
    ):
        monkeypatch.setattr(bak_mod.sqlite3, "connect", _patch_target_connect(unk_exc))
        with pytest.raises(RestoreError, match="未知错误") as e_unk:
            restore_database(bak.backup_path, db_path, confirm=True)
        assert e_unk.value.__cause__ is unk_exc
        monkeypatch.undo()
    assert _read_ids(db_path) == ["keep1", "keep2", "keep3"]
    assert list((tmp_path / "backups").glob("*.corrupt_evidence")) == []

    # 2. 确证数据库损坏 (SQLITE_CORRUPT / malformed) -> 允许保留现场证据并完成恢复
    corrupt_exc = _make_sqlite_err(sqlite3.DatabaseError, "database disk image is malformed", sqlite3.SQLITE_CORRUPT)
    monkeypatch.setattr(bak_mod.sqlite3, "connect", _patch_target_connect(corrupt_exc))
    res = restore_database(bak.backup_path, db_path, confirm=True)
    monkeypatch.undo()
    assert res.applied is True
    assert res.safety_backup_path is not None and res.safety_backup_path.name.endswith(".corrupt_evidence")
    assert _read_ids(db_path) == ["keep1", "keep2"]


# =============================================================================
# 22. Batch 4.1.1 P2-5: 残留临时文件安全清理 & overwrite 中断元数据一致性测试
# =============================================================================
def test_h18_safe_temp_cleanup_and_overwrite_metadata_consistency(tmp_path, monkeypatch):
    import peaktome.storage.backup as bak_mod

    db_path = tmp_path / "archive" / "sync_state.db"
    bdir = tmp_path / "archive" / "backups"
    _seed_items(db_path, ["t1"])
    formal_bak = backup_database(db_path, backups_dir=bdir)

    old_ts = time.time() - 900.0

    # 1) 可证明属于 PeakTome 且已陈旧空闲的残留临时文件（应被清理）
    stale_bak_db = bdir / ".peaktome_bak_0123456789ab.tmp.db"
    stale_bak_wal = bdir / ".peaktome_bak_0123456789ab.tmp.db-wal"
    stale_bak_shm = bdir / ".peaktome_bak_0123456789ab.tmp.db-shm"
    stale_json_bdir = bdir / ".peaktome_json_AbCd1234.tmp"
    stale_json_dbdir = db_path.parent / ".peaktome_json_EfGh5678.tmp"
    for p in (stale_bak_db, stale_bak_wal, stale_bak_shm, stale_json_bdir, stale_json_dbdir):
        p.write_bytes(b"stale temp")
        os.utime(p, (old_ts, old_ts))

    # 2) 新近创建的 PeakTome 临时文件（未达阈值，绝不能删）
    fresh_bak_db = bdir / ".peaktome_bak_fedcba987654.tmp.db"
    fresh_json = bdir / ".peaktome_json_Fresh999.tmp"
    fresh_bak_db.write_bytes(b"fresh temp")
    fresh_json.write_bytes(b"fresh json")

    # 3) 虽陈旧但仍被活跃 SQLite 写事务锁定的临时库（绝不能删）
    locked_bak_db = bdir / ".peaktome_bak_aaaaaaaaaaaa.tmp.db"
    locked_conn = sqlite3.connect(str(locked_bak_db), isolation_level=None)
    locked_conn.execute("CREATE TABLE t (x INT);")
    locked_conn.execute("BEGIN IMMEDIATE;")
    os.utime(locked_bak_db, (old_ts, old_ts))

    # 4) 非 PeakTome 命名文件、恢复现场文件与正式备份/证据文件（即使陈旧也绝不能删）
    user_tmp = bdir / "my_notes.tmp"
    wrong_hex_tmp = bdir / ".peaktome_bak_nothex123456.tmp.db"
    restore_prev = db_path.parent / ".peaktome_prev_112233445566.db"
    restore_staged = db_path.parent / ".peaktome_restore_112233445566.tmp.db"
    evidence_file = bdir / "pre_restore_raw_sync_20261208_000000_aabbcc.corrupt_evidence"
    for p in (user_tmp, wrong_hex_tmp, restore_prev, restore_staged, evidence_file):
        p.write_bytes(b"must keep")
        os.utime(p, (old_ts, old_ts))

    try:
        # 存在活跃维护锁时必须拒绝清理
        with DatabaseMaintenanceLock(db_path, operation="backup", mode="shared"):
            with pytest.raises(RestoreLockError):
                cleanup_stale_backup_temps(db_path, backups_dir=bdir, min_age_seconds=300.0)

        # 存在未完成 Restore Journal 时必须拒绝清理
        jpath = restore_journal_path(db_path)
        jpath.write_text(
            json.dumps(
                {
                    "version": "v1",
                    "stage": "prepared",
                    "target_db": str(db_path.resolve()),
                    "had_existing_db": True,
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(IncompleteRestoreError):
            cleanup_stale_backup_temps(db_path, backups_dir=bdir, min_age_seconds=300.0)
        jpath.unlink()

        cleaned = cleanup_stale_backup_temps(db_path, backups_dir=bdir, min_age_seconds=300.0)
        assert set(cleaned) == {
            stale_bak_db,
            stale_bak_wal,
            stale_bak_shm,
            stale_json_bdir,
            stale_json_dbdir,
        }

        for p in (stale_bak_db, stale_bak_wal, stale_bak_shm, stale_json_bdir, stale_json_dbdir):
            assert not p.exists()

        for p in (
            formal_bak.backup_path,
            formal_bak.meta_path,
            fresh_bak_db,
            fresh_json,
            locked_bak_db,
            user_tmp,
            wrong_hex_tmp,
            restore_prev,
            restore_staged,
            evidence_file,
        ):
            assert p.exists(), f"不应被删除的文件被误删: {p}"
    finally:
        locked_conn.execute("ROLLBACK;")
        locked_conn.close()

    # 5) 验证 overwrite=True 在 os.replace(.db) 刚完成、写新 .meta.json 前中断时，不会留下旧 .meta.json 导致 SHA-256 冲突
    fixed_out = bdir / "fixed_overwrite.db"
    b1 = backup_database(db_path, dest_path=fixed_out)
    assert backup_meta_path(fixed_out).exists()

    _seed_items(db_path, ["t2", "t3"])
    real_replace = bak_mod.os.replace

    def _crash_right_after_db_replace(src, dst):
        real_replace(src, dst)
        if Path(str(dst)) == fixed_out:
            raise RuntimeError("simulated abrupt abort right after db replace before new meta write")

    monkeypatch.setattr(bak_mod.os, "replace", _crash_right_after_db_replace)
    with pytest.raises(RuntimeError, match="simulated abrupt abort"):
        backup_database(db_path, dest_path=fixed_out, overwrite=True)
    monkeypatch.undo()

    # 新 .db 已就位且旧 H1 .meta.json 已提前移除，不会产生新库配旧 SHA-256 的假损坏冲突
    assert fixed_out.exists()
    assert not backup_meta_path(fixed_out).exists()
    ver = verify_backup(fixed_out)
    assert ver.integrity_ok is True
    assert ver.item_count == 3
    assert ver.sha256 != b1.sha256


# =============================================================================
# 23. Batch 4.1.1 P2-4: 回滚中途再次中断（prev_db 已归位、prev_wal 未归位）的安全幂等重入验证
# =============================================================================
def test_h19_rollback_reentry_after_mid_rollback_kill_with_wal(tmp_path):
    from peaktome.storage.backup import _atomic_write_json, _sha256_file

    db_path = tmp_path / "live.db"
    _create_wal_db_with_uncheckpointed_rows(db_path, ["base1"], ["wal_orig2"])
    orig_db_sha = _sha256_file(db_path)
    orig_wal_sha = _sha256_file(Path(f"{db_path}-wal"))
    orig_shm_sha = _sha256_file(Path(f"{db_path}-shm"))

    # 构造 swapped_new 回滚走到一半被强杀的真实磁盘现场：
    # prev_db 已在上次回滚中归位至 live_db，但 prev_wal 与 prev_shm 尚未归位，且 Journal 仍为 swapped_new
    prev_db = tmp_path / ".peaktome_prev_reentry.db"
    prev_wal = tmp_path / ".peaktome_prev_reentry.db-wal"
    prev_shm = tmp_path / ".peaktome_prev_reentry.db-shm"
    os.replace(Path(f"{db_path}-wal"), prev_wal)
    os.replace(Path(f"{db_path}-shm"), prev_shm)

    jpath = restore_journal_path(db_path)
    _atomic_write_json(
        jpath,
        {
            "version": "v1",
            "stage": "swapped_new",
            "pid": 999999,
            "target_db": str(db_path.resolve()),
            "had_existing_db": True,
            "had_existing_wal": True,
            "had_existing_shm": True,
            "original_db_was_healthy": True,
            "original_item_count": 2,
            "original_db_sha256": orig_db_sha,
            "original_wal_sha256": orig_wal_sha,
            "original_shm_sha256": orig_shm_sha,
            "prev_db": str(prev_db.resolve()),
            "prev_wal": str(prev_wal.resolve()),
            "prev_shm": str(prev_shm.resolve()),
            "staged_db": "",
        },
    )

    # 第二次在独立子进程执行 recover_incomplete_restore：通过 original_db_sha256 识别已归位主库，继续归位 WAL/SHM 并验证清理
    out = _run_recover_in_new_subprocess(db_path)
    assert out["rec"]["action"] == "rolled_back"
    assert out["ids"] == ["base1", "wal_orig2"]
    assert not jpath.exists()
    assert not prev_wal.exists()
    assert not prev_shm.exists()


# =============================================================================
# 24. Batch 4.1.2 T1: W1 真实子进程强杀（删旧 metadata 后、替换正式 DB 前）
# =============================================================================
def test_h20_t1_real_kill_overwrite_after_unlink_old_meta(tmp_path):
    from peaktome.storage.backup import _sha256_file

    db_path = tmp_path / "live.db"
    _seed_items(db_path, ["v1", "v2"])
    target_bak = tmp_path / "backups" / "fixed.db"
    first = backup_database(db_path, dest_path=target_bak)
    old_sha = first.sha256
    assert backup_meta_path(target_bak).is_file()

    # 演进源库后执行 overwrite=True，在删除旧 metadata 后立即真实强杀子进程
    _seed_items(db_path, ["v3"])
    kill_code = """
import sys, time
from pathlib import Path
from peaktome.storage import backup_database

def _hook(pt: str):
    if pt == "after_unlink_old_meta":
        print(f"READY:{pt}", flush=True)
        time.sleep(60)

backup_database(Path(sys.argv[1]), dest_path=Path(sys.argv[2]), overwrite=True, _sync_hook=_hook)
"""
    proc = _spawn_python(kill_code, str(db_path), str(target_bak))
    _wait_ready_and_kill(proc, "READY:after_unlink_old_meta")

    # 旧 DB 仍完整存在且哈希不变，旧 metadata 已缺失
    assert target_bak.is_file()
    assert _sha256_file(target_bak) == old_sha
    assert not backup_meta_path(target_bak).exists()

    # verify_backup 能通过 SQLite integrity 与 Schema 校验
    ver = verify_backup(target_bak)
    assert ver.integrity_ok is True
    assert ver.metadata_present is False
    assert ver.metadata_verified is False
    assert ver.item_count == 2

    # 使用该旧备份恢复到隔离数据库后，原始记录完整
    isolated_restore_db = tmp_path / "restored_t1" / "sync_state.db"
    rres = restore_database(target_bak, isolated_restore_db, confirm=True)
    assert rres.applied is True
    assert _read_ids(isolated_restore_db) == ["v1", "v2"]


# =============================================================================
# 25. Batch 4.1.2 T2: W2 真实子进程强杀（新 DB 替换成功后、写新 metadata 前）
# =============================================================================
def test_h21_t2_real_kill_overwrite_after_replace_backup_db(tmp_path):
    from peaktome.storage.backup import _sha256_file

    db_path = tmp_path / "live.db"
    _seed_items(db_path, ["v1"])
    target_bak = tmp_path / "backups" / "fixed.db"
    first = backup_database(db_path, dest_path=target_bak)
    old_sha = first.sha256
    assert backup_meta_path(target_bak).is_file()

    _seed_items(db_path, ["v2", "v3"])
    kill_code = """
import sys, time
from pathlib import Path
from peaktome.storage import backup_database

def _hook(pt: str):
    if pt == "after_replace_backup_db":
        print(f"READY:{pt}", flush=True)
        time.sleep(60)

backup_database(Path(sys.argv[1]), dest_path=Path(sys.argv[2]), overwrite=True, _sync_hook=_hook)
"""
    proc = _spawn_python(kill_code, str(db_path), str(target_bak))
    _wait_ready_and_kill(proc, "READY:after_replace_backup_db")

    # 新 DB 已完整存在，旧 metadata 已提前删除不会造成 SHA-256 冲突
    assert target_bak.is_file()
    new_sha = _sha256_file(target_bak)
    assert new_sha != old_sha
    assert not backup_meta_path(target_bak).exists()

    ver = verify_backup(target_bak)
    assert ver.integrity_ok is True
    assert ver.metadata_present is False
    assert ver.metadata_verified is False
    assert ver.item_count == 3

    isolated_restore_db = tmp_path / "restored_t2" / "sync_state.db"
    rres = restore_database(target_bak, isolated_restore_db, confirm=True)
    assert rres.applied is True
    assert _read_ids(isolated_restore_db) == ["v1", "v2", "v3"]


# =============================================================================
# 26. Batch 4.1.2 T3: W1b 旧 metadata 删除后 _fsync_dir 失败（原子恢复成功与恢复失败双路径）
# =============================================================================
def test_h22_t3_w1b_fsync_dir_failure_atomic_meta_recovery_and_error_chain(tmp_path, monkeypatch):
    import errno
    import peaktome.storage.backup as bak_mod
    from peaktome.storage.backup import _sha256_file

    db_path = tmp_path / "live.db"
    _seed_items(db_path, ["m1", "m2"])
    target_bak = tmp_path / "backups" / "w1b.db"
    first = backup_database(db_path, dest_path=target_bak)
    meta_file = backup_meta_path(target_bak)
    orig_db_sha = first.sha256
    orig_meta_bytes = meta_file.read_bytes()

    _seed_items(db_path, ["m3"])
    real_fsync_dir = bak_mod._fsync_dir

    # (a) 首次目录 fsync（旧 metadata unlink 后）抛 OSError，随后原子恢复旧 metadata 成功
    calls = {"n": 0}

    def _fail_once_on_unlink_fsync(d: Path):
        if d == meta_file.parent and not meta_file.exists() and calls["n"] == 0:
            calls["n"] += 1
            raise OSError(errno.EIO, "w1b unlink dir fsync EIO")
        return real_fsync_dir(d)

    monkeypatch.setattr(bak_mod, "_fsync_dir", _fail_once_on_unlink_fsync)
    with pytest.raises(BackupError, match="已原子恢复旧元数据") as exc_ok:
        backup_database(db_path, dest_path=target_bak, overwrite=True)
    monkeypatch.undo()

    assert calls["n"] == 1
    assert isinstance(exc_ok.value.__cause__, OSError)
    assert _sha256_file(target_bak) == orig_db_sha
    assert meta_file.is_file()
    assert meta_file.read_bytes() == orig_meta_bytes
    assert list(target_bak.parent.glob(".peaktome_bak_*")) == []
    assert list(target_bak.parent.glob(".peaktome_json_*")) == []
    ver_a = verify_backup(target_bak)
    assert ver_a.metadata_verified is True and ver_a.item_count == 2

    # (b) 目录 fsync 持续失败导致旧 metadata 原子恢复也失败 -> 绝不静默吞掉，同时保留原始异常与恢复异常
    def _fail_all_bdir_fsync(d: Path):
        if d == meta_file.parent:
            raise OSError(errno.EIO, "w1b persistent dir fsync EIO")
        return real_fsync_dir(d)

    monkeypatch.setattr(bak_mod, "_fsync_dir", _fail_all_bdir_fsync)
    with pytest.raises(BackupError) as exc_both:
        backup_database(db_path, dest_path=target_bak, overwrite=True)
    monkeypatch.undo()

    msg = str(exc_both.value)
    assert "w1b persistent dir fsync EIO" in msg
    assert "原子恢复旧元数据失败" in msg
    assert isinstance(exc_both.value.__cause__, OSError)
    restore_sub_err = getattr(exc_both.value, "metadata_restore_error", None)
    assert isinstance(restore_sub_err, OSError)
    # 旧 DB 仍然完好未被破坏，且不存在半截临时文件
    assert _sha256_file(target_bak) == orig_db_sha
    assert list(target_bak.parent.glob(".peaktome_bak_*")) == []
    assert list(target_bak.parent.glob(".peaktome_json_*")) == []


# =============================================================================
# 27. Batch 4.1.2 T4: W3 正式 DB os.replace 失败（不执行真实替换，原子恢复旧 metadata）
# =============================================================================
def test_h23_t4_w3_os_replace_failure_preserves_old_db_and_restores_meta(tmp_path, monkeypatch):
    import peaktome.storage.backup as bak_mod
    from peaktome.storage.backup import _sha256_file

    db_path = tmp_path / "live.db"
    _seed_items(db_path, ["old1", "old2"])
    target_bak = tmp_path / "backups" / "w3.db"
    first = backup_database(db_path, dest_path=target_bak)
    meta_file = backup_meta_path(target_bak)
    orig_db_sha = first.sha256
    orig_meta_bytes = meta_file.read_bytes()

    _seed_items(db_path, ["new3"])
    real_replace = bak_mod.os.replace

    # 仅在替换正式备份 .db 时直接抛 OSError（绝不先调用 real_replace），允许 _atomic_write_bytes 恢复 meta_file
    def _fail_db_replace_only(src, dst):
        if Path(str(dst)) == target_bak:
            raise PermissionError("simulated WinError 32 on target backup db")
        return real_replace(src, dst)

    monkeypatch.setattr(bak_mod.os, "replace", _fail_db_replace_only)
    with pytest.raises(BackupError, match="已原子恢复旧元数据") as exc_w3:
        backup_database(db_path, dest_path=target_bak, overwrite=True)
    monkeypatch.undo()

    assert isinstance(exc_w3.value.__cause__, PermissionError)
    assert _sha256_file(target_bak) == orig_db_sha
    assert meta_file.is_file()
    assert meta_file.read_bytes() == orig_meta_bytes
    assert list(target_bak.parent.glob(".peaktome_bak_*")) == []
    assert list(target_bak.parent.glob(".peaktome_json_*")) == []

    ver = verify_backup(target_bak)
    assert ver.integrity_ok is True
    assert ver.metadata_verified is True
    assert ver.sha256 == orig_db_sha
    assert ver.item_count == 2


# =============================================================================
# 28. Batch 4.1.2 T5: W4 双独立子进程并发 overwrite=True（独占锁防 DB 与 metadata 错配）
# =============================================================================
def test_h24_t5_concurrent_subprocesses_overwrite_exclusive_lock(tmp_path):
    db_path = tmp_path / "live.db"
    _seed_items(db_path, ["init1"])
    target_bak = tmp_path / "backups" / "shared_target.db"
    backup_database(db_path, dest_path=target_bak)

    _seed_items(db_path, ["v2", "v3"])

    # 进程 A 进入 overwrite=True，持独占锁停在 after_unlink_old_meta 等待父进程信号后再完成写入
    proc_a_code = """
import sys
from pathlib import Path
from peaktome.storage import backup_database

def _hook(pt: str):
    if pt == "after_unlink_old_meta":
        print("A_IN_OVERWRITE", flush=True)
        sys.stdin.readline()

res = backup_database(Path(sys.argv[1]), dest_path=Path(sys.argv[2]), overwrite=True, _sync_hook=_hook)
print(f"A_DONE:{res.sha256}", flush=True)
"""
    proc_a = subprocess.Popen(
        [sys.executable, "-c", proc_a_code, str(db_path), str(target_bak)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=_subproc_env(),
    )
    assert proc_a.stdout is not None and proc_a.stdin is not None

    # 进程 B 同时对同一目标执行 overwrite=True -> 必须被独占内核锁立即拒绝
    proc_b_code = """
import sys
from pathlib import Path
from peaktome.storage import RestoreLockError, backup_database

try:
    backup_database(Path(sys.argv[1]), dest_path=Path(sys.argv[2]), overwrite=True)
    print("B_UNEXPECTED_SUCCESS")
    sys.exit(0)
except RestoreLockError as e:
    print(f"B_LOCKED:{e}")
    sys.exit(2)
"""
    try:
        assert _readline_with_timeout(proc_a, timeout=15.0) == "A_IN_OVERWRITE"
        res_b = _run_python(proc_b_code, str(db_path), str(target_bak))
        assert res_b.returncode == 2
        assert "B_LOCKED:" in res_b.stdout
    finally:
        if proc_a.poll() is None:
            try:
                proc_a.stdin.write("go\n")
                proc_a.stdin.flush()
            except OSError:
                pass
        try:
            out_a, err_a = proc_a.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            proc_a.kill()
            out_a, err_a = proc_a.communicate(timeout=5)

    assert proc_a.returncode == 0, f"进程 A 失败: stdout={out_a} stderr={err_a}"
    a_sha = [line.split(":", 1)[1] for line in out_a.splitlines() if line.startswith("A_DONE:")][0]

    # 最终 DB 与 metadata SHA-256 完全一致且全部来自进程 A
    ver = verify_backup(target_bak)
    assert ver.integrity_ok is True
    assert ver.metadata_verified is True
    assert ver.sha256 == a_sha
    assert ver.item_count == 3


# =============================================================================
# 29. Batch 4.1.2 T6: 独立子进程 backup（原子提交后持共享锁）与 cleanup_stale_backup_temps 并发测试
# =============================================================================
def test_h25_t6_cleanup_concurrent_with_real_slow_backup_subprocess(tmp_path):
    db_path = tmp_path / "archive" / "sync_state.db"
    bdir = tmp_path / "archive" / "backups"
    conn = init_db(db_path)
    try:
        pad = "知识内容填充_" * 320
        for i in range(200):
            upsert_item(conn, {"platform": "youtube", "platform_id": f"slow_{i:03d}", "title": f"T_{i}", "description": pad})
        conn.commit()
    finally:
        conn.close()

    # 预热进程 B（完成 Python 启动与模块导入后阻塞等待指令）
    cleanup_code = """
import sys
from pathlib import Path
from peaktome.storage import RestoreLockError, cleanup_stale_backup_temps

print("B_READY", flush=True)
sys.stdin.readline()
try:
    cleanup_stale_backup_temps(Path(sys.argv[1]), backups_dir=Path(sys.argv[2]), min_age_seconds=0.0)
    print("CLEANUP_UNEXPECTED_OK", flush=True)
    sys.exit(0)
except RestoreLockError as e:
    print(f"CLEANUP_BLOCKED:{e}", flush=True)
    sys.exit(2)
"""

    # 进程 A 通过 backup_database(..., _sync_hook=...) 在正式 .db 完成原子替换后确定性暂停：
    # 此时正式备份文件已落盘，临时 .tmp.db 已原子重命名，但进程 A 仍在 backup_database() 内持有共享维护锁。
    backup_code = """
import json, sys
from pathlib import Path
from peaktome.storage import backup_database

def _hook(stage: str) -> None:
    if stage == "after_replace_backup_db":
        print("A_PAUSED_AFTER_REPLACE", flush=True)
        line = sys.stdin.readline()
        if not line:
            raise RuntimeError("父进程在释放进程 A 前关闭了 stdin")

res = backup_database(
    Path(sys.argv[1]),
    backups_dir=Path(sys.argv[2]),
    _sync_hook=_hook,
)
print(json.dumps({"backup_path": str(res.backup_path), "sha256": res.sha256, "count": res.item_count}), flush=True)
"""

    proc_b: subprocess.Popen[str] | None = None
    proc_a: subprocess.Popen[str] | None = None
    try:
        proc_b = subprocess.Popen(
            [sys.executable, "-c", cleanup_code, str(db_path), str(bdir)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=_subproc_env(),
        )
        assert proc_b.stdout is not None and proc_b.stdin is not None
        ready_b = _readline_with_timeout(proc_b, timeout=15.0)
        assert ready_b == "B_READY", f"进程 B 未正常就绪: got={ready_b!r}"

        proc_a = subprocess.Popen(
            [sys.executable, "-c", backup_code, str(db_path), str(bdir)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=_subproc_env(),
        )
        assert proc_a.stdout is not None and proc_a.stdin is not None
        paused_a = _readline_with_timeout(proc_a, timeout=20.0)
        assert paused_a == "A_PAUSED_AFTER_REPLACE", f"进程 A 未到达原子提交后暂停点: got={paused_a!r}"

        # 确认进程 A 仍停留在 backup_database() 内部持有共享维护锁，且正式 .db 已完成原子提交
        assert proc_a.poll() is None
        committed_dbs = [p for p in bdir.glob("sync_state_*.db") if p.is_file()]
        assert len(committed_dbs) == 1, f"应存在 1 个已原子提交的正式备份文件，实际: {committed_dbs}"
        committed_db = committed_dbs[0]
        assert committed_db.stat().st_size > 0
        # 临时备份文件已完成原子重命名，不再存在
        assert list(bdir.glob(".peaktome_bak_*.tmp.db")) == []

        # 在进程 A 持有共享维护锁的确定性窗口内触发进程 B 执行 cleanup_stale_backup_temps
        proc_b.stdin.write("go\n")
        proc_b.stdin.flush()
        out_b, err_b = proc_b.communicate(timeout=15)
        assert proc_b.returncode == 2, f"进程 B 未按预期被独占维护锁阻止: stdout={out_b} stderr={err_b}"
        assert "CLEANUP_BLOCKED:" in out_b

        # 进程 B 被拒绝后，进程 A 仍处于暂停点且正式备份文件未被误删
        assert proc_a.poll() is None
        assert committed_db.is_file()

        # 释放进程 A 完成后续目录同步、.meta.json 提交并正常退出
        proc_a.stdin.write("resume\n")
        proc_a.stdin.flush()
        out_a, err_a = proc_a.communicate(timeout=20)
        assert proc_a.returncode == 0, f"备份进程 A 异常退出: stdout={out_a} stderr={err_a}"
    finally:
        for p in (proc_a, proc_b):
            if p is not None and p.poll() is None:
                p.kill()
                p.wait(timeout=5)

    info_a = json.loads(out_a.strip())
    bak_file = Path(info_a["backup_path"])
    assert bak_file == committed_db
    assert bak_file.is_file()
    assert list(bdir.glob(".peaktome_bak_*.tmp.db")) == []
    assert list(bdir.glob(".peaktome_bak_*")) == []
    ver = verify_backup(bak_file)
    assert ver.integrity_ok is True
    assert ver.metadata_verified is True
    assert ver.item_count == 200
    assert info_a["count"] == 200
    assert ver.sha256 == info_a["sha256"]


# =============================================================================
# 30. Batch 4.1.2 T7: recover-restore 对正式 DB / WAL / SHM 为 Symlink 的拒绝与证据保护
# =============================================================================
def test_h26_t7_recover_restore_rejects_symlink_targets_before_any_mutation(tmp_path, monkeypatch, capsys):
    import peaktome.cli as cli_mod

    cfg = Config(
        data_dir=tmp_path,
        archive_dir=tmp_path / "archive",
        vault_dir=tmp_path / "vault",
        db_path=tmp_path / "archive" / "sync_state.db",
    )
    _seed_items(cfg.db_path, ["orig1", "orig2"])
    bak = backup_database(cfg.db_path)
    monkeypatch.setattr(cli_mod, "load_config", lambda: cfg)

    external_file = tmp_path / "external_dir" / "precious.dat"
    external_file.parent.mkdir(parents=True, exist_ok=True)
    external_file.write_bytes(b"EXTERNAL_UNTOUCHED_DATA")

    # 构造未完成恢复现场（prev_db、staged_db 与 Journal 均在场）
    prev_db = cfg.db_path.parent / ".peaktome_prev_sym123.db"
    staged_db = cfg.db_path.parent / ".peaktome_restore_sym123.tmp.db"
    shutil.copy2(bak.backup_path, prev_db)
    shutil.copy2(bak.backup_path, staged_db)
    jpath = restore_journal_path(cfg.db_path)
    jpath.write_text(
        json.dumps(
            {
                "version": "v1",
                "stage": "prepared",
                "target_db": str(cfg.db_path.resolve()),
                "had_existing_db": True,
                "prev_db": str(prev_db.resolve()),
                "prev_wal": "",
                "prev_shm": "",
                "staged_db": str(staged_db.resolve()),
            }
        ),
        encoding="utf-8",
    )

    # 若平台支持真实 os.symlink，先验证真实 OS 符号链接指向外部文件时绝不触碰外部文件或在其旁建锁
    real_symlink_supported = False
    cfg.db_path.unlink()
    try:
        os.symlink(external_file, cfg.db_path)
        real_symlink_supported = True
    except OSError:
        shutil.copy2(bak.backup_path, cfg.db_path)

    if real_symlink_supported:
        assert cli_main(["recover-restore"]) == 1
        assert "符号链接" in capsys.readouterr().err
        assert jpath.exists() and prev_db.exists() and staged_db.exists()
        assert external_file.read_bytes() == b"EXTERNAL_UNTOUCHED_DATA"
        assert not Path(f"{external_file}.peaktome.lock").exists()
        cfg.db_path.unlink()
        shutil.copy2(bak.backup_path, cfg.db_path)

    # 跨平台完整覆盖正式 DB、WAL、SHM 三类目标路径被替换为 Symlink 的前置拦截
    for sym_target in (cfg.db_path, Path(f"{cfg.db_path}-wal"), Path(f"{cfg.db_path}-shm")):
        orig_is_symlink = Path.is_symlink

        def _mock_symlink(self, _t=sym_target):
            if self == _t:
                return True
            return orig_is_symlink(self)

        monkeypatch.setattr(Path, "is_symlink", _mock_symlink)
        assert cli_main(["recover-restore"]) == 1
        err_text = capsys.readouterr().err
        assert "符号链接" in err_text
        # 任何文件均未移动或删除，Journal 与现场证据完整保留，外部文件未触碰
        assert jpath.exists()
        assert prev_db.exists()
        assert staged_db.exists()
        assert external_file.read_bytes() == b"EXTERNAL_UNTOUCHED_DATA"
        monkeypatch.setattr(Path, "is_symlink", orig_is_symlink)


# =============================================================================
# 31. Batch 4.1.2 T8: 自定义备份目录清理边界 & recover-restore 清理错误隔离测试
# =============================================================================
def test_h27_t8_custom_backup_dir_cleanup_boundary_and_error_isolation(tmp_path, monkeypatch):
    import peaktome.storage.backup as bak_mod

    db_path = tmp_path / "archive" / "sync_state.db"
    default_bdir = tmp_path / "archive" / "backups"
    custom_bdir = tmp_path / "external_custom_backups"
    custom_bdir.mkdir(parents=True, exist_ok=True)

    _seed_items(db_path, ["a1", "a2"])
    bak = backup_database(db_path, backups_dir=default_bdir)
    _seed_items(db_path, ["a3"])

    old_ts = time.time() - 900.0

    # 在外部自定义 safety_backup_dir 与默认 backups 目录分别放置陈旧的 PeakTome 临时文件
    ext_stale_bak = custom_bdir / ".peaktome_bak_111111111111.tmp.db"
    ext_stale_json = custom_bdir / ".peaktome_json_ExtAbc12.tmp"
    def_stale_bak = default_bdir / ".peaktome_bak_222222222222.tmp.db"
    for p in (ext_stale_bak, ext_stale_json, def_stale_bak):
        p.write_bytes(b"stale temp content")
        os.utime(p, (old_ts, old_ts))

    # (a) 显式传入外部自定义 safety_backup_dir 执行 restore_database -> 绝不能自动扫描或清理外部目录
    r1 = restore_database(bak.backup_path, db_path, safety_backup_dir=custom_bdir, confirm=True)
    assert r1.applied is True
    assert r1.safety_backup_path is not None and r1.safety_backup_path.parent == custom_bdir
    assert ext_stale_bak.exists(), "显式外部自定义备份目录不应被自动清理"
    assert ext_stale_json.exists(), "显式外部自定义备份目录不应被自动清理"
    assert def_stale_bak.exists()

    # (b) 使用默认 backups 目录恢复 -> 自动清理默认目录陈旧临时文件，保留正式备份/metadata/evidence
    ev_keep = default_bdir / "pre_restore_raw_sync_20261208_000000_ffffff.corrupt_evidence"
    ev_meta_keep = corrupt_evidence_meta_path(ev_keep)
    ev_keep.write_bytes(b"evidence")
    ev_meta_keep.write_text('{"consistent_backup": false}', encoding="utf-8")
    os.utime(ev_keep, (old_ts, old_ts))
    os.utime(ev_meta_keep, (old_ts, old_ts))

    r2 = restore_database(bak.backup_path, db_path, confirm=True)
    assert r2.applied is True
    assert not def_stale_bak.exists()
    assert bak.backup_path.exists() and bak.meta_path.exists()
    assert ev_keep.exists() and ev_meta_keep.exists()

    # (c) recover-restore 成功后自动清理默认目录陈旧临时文件；且若清理函数抛异常，绝不影响已完成的回滚成功结果
    def_stale_bak2 = default_bdir / ".peaktome_bak_333333333333.tmp.db"
    def_stale_bak2.write_bytes(b"stale2")
    os.utime(def_stale_bak2, (old_ts, old_ts))

    jpath = restore_journal_path(db_path)
    jpath.write_text(
        json.dumps(
            {
                "version": "v1",
                "stage": "prepared",
                "target_db": str(db_path.resolve()),
                "had_existing_db": True,
                "original_db_was_healthy": True,
                "original_item_count": 2,
                "prev_db": "",
                "prev_wal": "",
                "prev_shm": "",
                "staged_db": "",
            }
        ),
        encoding="utf-8",
    )

    def _boom_cleanup(*a, **k):
        raise OSError("simulated post-recover cleanup failure")

    monkeypatch.setattr(bak_mod, "_cleanup_stale_backup_temps_unlocked", _boom_cleanup)
    rec = recover_incomplete_restore(db_path)
    monkeypatch.undo()

    assert rec is not None and rec["action"] == "rolled_back"
    assert not jpath.exists()
    assert _read_ids(db_path) == ["a1", "a2"]
    assert def_stale_bak2.exists()

    # 正常无故障下再次验证 recover-restore 会清理默认目录中的陈旧临时文件
    jpath.write_text(
        json.dumps(
            {
                "version": "v1",
                "stage": "prepared",
                "target_db": str(db_path.resolve()),
                "had_existing_db": True,
                "original_db_was_healthy": True,
                "original_item_count": 2,
                "prev_db": "",
                "prev_wal": "",
                "prev_shm": "",
                "staged_db": "",
            }
        ),
        encoding="utf-8",
    )
    rec2 = recover_incomplete_restore(db_path)
    assert rec2 is not None and rec2["action"] == "rolled_back"
    assert not def_stale_bak2.exists()
