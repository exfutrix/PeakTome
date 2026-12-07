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

from videokb.config import Config
from videokb.pipeline import (
    run_failures,
    run_incremental,
    run_list,
    run_search,
    run_show,
    run_topics,
)
from videokb.storage import (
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
from videokb.ui.cli import main as cli_main

_SRC_DIR = Path(__file__).resolve().parents[1] / "src"


def _subproc_env() -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{_SRC_DIR}{os.pathsep}{existing}" if existing else str(_SRC_DIR)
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


def _wait_ready_and_kill(proc: subprocess.Popen[str], expected_prefix: str = "READY") -> str:
    assert proc.stdout is not None
    line = proc.stdout.readline().strip()
    if not line.startswith(expected_prefix):
        stderr = proc.stderr.read() if proc.stderr else ""
        proc.kill()
        proc.wait(timeout=5)
        raise AssertionError(f"子进程未按预期到达同步点({expected_prefix})，实际={line!r}，stderr={stderr}")
    proc.kill()
    proc.wait(timeout=10)
    return line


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
from videokb.storage import init_db, upsert_item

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
from videokb.storage import recover_incomplete_restore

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
from videokb.storage.backup import _atomic_write_json, restore_journal_path

db_path = Path(sys.argv[1])
prev_db = db_path.parent / ".videokb_prev_bugwin.db"
prev_wal = db_path.parent / ".videokb_prev_bugwin.db-wal"
prev_shm = db_path.parent / ".videokb_prev_bugwin.db-shm"
staged_db = db_path.parent / ".videokb_restore_bugwin.tmp.db"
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
from videokb.storage.backup import (
    DatabaseMaintenanceLock,
    _atomic_write_json,
    _move_live_db_aside,
    restore_journal_path,
)

db_path = Path(sys.argv[1])
target_hook = sys.argv[2]
prev_db = db_path.parent / ".videokb_prev_part.db"
prev_wal = db_path.parent / ".videokb_prev_part.db-wal"
prev_shm = db_path.parent / ".videokb_prev_part.db-shm"
staged_db = db_path.parent / ".videokb_restore_part.tmp.db"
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
from videokb.storage import restore_database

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
from videokb.storage import restore_database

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
    import videokb.ui.cli as cli_mod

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
from videokb.storage import restore_database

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
from videokb.storage import restore_database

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
    outside = tmp_path.parent / ".videokb_prev_escape.db"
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
    prev_db = tmp_path / ".videokb_prev_ambig.db"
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
                "prev_wal": str(tmp_path / ".videokb_prev_ambig.db-wal"),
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
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == "READY_READER"
    try:
        with pytest.raises(RestoreLockError, match="占用"):
            restore_database(bak.backup_path, db_path, confirm=True)
        # 原库毫发无损，无残留 Journal
        assert _read_ids(db_path) == ["r1", "r2"]
        assert not restore_journal_path(db_path).exists()
    finally:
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
from videokb.storage import DatabaseMaintenanceLock

db_path = Path(sys.argv[1])
op = sys.argv[2]
mode = sys.argv[3]
with DatabaseMaintenanceLock(db_path, operation=op, mode=mode):
    print("LOCK_HELD", flush=True)
    time.sleep(60)
"""
    # (a) 子进程持有共享普通操作锁 (incremental) -> 恢复独占锁必须拒绝；被强杀后无需删锁文件立即释放
    p_inc = _spawn_python(holder_code, str(db_path), "incremental", "shared")
    assert p_inc.stdout is not None
    assert p_inc.stdout.readline().strip() == "LOCK_HELD"
    try:
        with pytest.raises(RestoreLockError, match="incremental"):
            restore_database(bak.backup_path, db_path, confirm=True)
    finally:
        p_inc.kill()
        p_inc.wait(timeout=10)

    # 不删除锁文件，直接恢复必须成功
    res = restore_database(bak.backup_path, db_path, confirm=True)
    assert res.applied is True
    assert _read_ids(db_path) == ["v1"]

    # (b) 子进程 1 持有独占维护锁 -> 子进程 2 尝试获取独占锁和共享锁均失败；强杀子进程 1 后子进程 2 立即成功
    p1 = _spawn_python(holder_code, str(db_path), "restore", "exclusive")
    assert p1.stdout is not None
    assert p1.stdout.readline().strip() == "LOCK_HELD"

    try_lock_code = """
import sys
from pathlib import Path
from videokb.storage import DatabaseMaintenanceLock, RestoreLockError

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
        r_ex = _run_python(try_lock_code, str(db_path), "exclusive")
        assert r_ex.returncode == 2 and "BLOCKED:" in r_ex.stdout

        r_sh = _run_python(try_lock_code, str(db_path), "shared")
        assert r_sh.returncode == 2 and "BLOCKED:" in r_sh.stdout

        # migrate 在独占锁持有期间也必须被拒绝
        with pytest.raises(RestoreLockError):
            migrate_old_videos(db_path, db_path)
    finally:
        p1.kill()
        p1.wait(timeout=10)

    # 不手工删除锁文件，子进程 2 立即获取独占锁成功
    r_after = _run_python(try_lock_code, str(db_path), "exclusive")
    assert r_after.returncode == 0 and "ACQUIRED" in r_after.stdout


# =============================================================================
# 13. P1-1 & P2-2 / B.13: Online Backup 中途失败零临时文件残留 + overwrite=True 清理过期旧元数据
# =============================================================================
def test_h09_online_backup_mid_failure_cleans_temp_and_overwrite_clears_stale_meta(tmp_path, monkeypatch):
    import videokb.storage.backup as bak_mod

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

    # 目标文件与任何 .videokb_bak_*.tmp.db 临时文件均不得残留
    assert not out_db.exists()
    assert list(out_dir.glob(".videokb_bak_*")) == []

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
                idx += 1
                time.sleep(0.002)
        except Exception as e:
            write_errors.append(e)
        finally:
            c.close()

    t = threading.Thread(target=_writer, daemon=True)
    t.start()
    try:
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
    prev_db = tmp_path / ".videokb_prev_corrupt.db"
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
    prev_db2 = tmp_path / ".videokb_prev_mismatch.db"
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
    import videokb.storage.backup as bak_mod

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
# 19. Batch 4.1.1 N2: videokb recover-restore 只回滚 CLI 入口完整测试
# =============================================================================
def test_h15_cli_recover_restore_rollback_only_lifecycle(tmp_path, monkeypatch, capsys):
    import videokb.ui.cli as cli_mod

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
from videokb.storage import restore_database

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
from videokb.storage import DatabaseMaintenanceLock

with DatabaseMaintenanceLock(Path(sys.argv[1]), operation="list", mode="shared"):
    print("LOCK_HELD", flush=True)
    time.sleep(60)
"""
    holder = _spawn_python(holder_code, str(cfg.db_path))
    assert holder.stdout is not None
    assert holder.stdout.readline().strip() == "LOCK_HELD"
    try:
        assert cli_main(["recover-restore"]) == 1
        assert "回滚中止" in capsys.readouterr().err
        assert jpath.exists()
    finally:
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
    prev_leftover = cfg.db_path.parent / ".videokb_prev_done12.db"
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
    import videokb.storage.backup as bak_mod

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
    import videokb.storage.backup as bak_mod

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
    import videokb.storage.backup as bak_mod

    db_path = tmp_path / "archive" / "sync_state.db"
    bdir = tmp_path / "archive" / "backups"
    _seed_items(db_path, ["t1"])
    formal_bak = backup_database(db_path, backups_dir=bdir)

    old_ts = time.time() - 900.0

    # 1) 可证明属于 VideoKB 且已陈旧空闲的残留临时文件（应被清理）
    stale_bak_db = bdir / ".videokb_bak_0123456789ab.tmp.db"
    stale_bak_wal = bdir / ".videokb_bak_0123456789ab.tmp.db-wal"
    stale_bak_shm = bdir / ".videokb_bak_0123456789ab.tmp.db-shm"
    stale_json_bdir = bdir / ".videokb_json_AbCd1234.tmp"
    stale_json_dbdir = db_path.parent / ".videokb_json_EfGh5678.tmp"
    for p in (stale_bak_db, stale_bak_wal, stale_bak_shm, stale_json_bdir, stale_json_dbdir):
        p.write_bytes(b"stale temp")
        os.utime(p, (old_ts, old_ts))

    # 2) 新近创建的 VideoKB 临时文件（未达阈值，绝不能删）
    fresh_bak_db = bdir / ".videokb_bak_fedcba987654.tmp.db"
    fresh_json = bdir / ".videokb_json_Fresh999.tmp"
    fresh_bak_db.write_bytes(b"fresh temp")
    fresh_json.write_bytes(b"fresh json")

    # 3) 虽陈旧但仍被活跃 SQLite 写事务锁定的临时库（绝不能删）
    locked_bak_db = bdir / ".videokb_bak_aaaaaaaaaaaa.tmp.db"
    locked_conn = sqlite3.connect(str(locked_bak_db), isolation_level=None)
    locked_conn.execute("CREATE TABLE t (x INT);")
    locked_conn.execute("BEGIN IMMEDIATE;")
    os.utime(locked_bak_db, (old_ts, old_ts))

    # 4) 非 VideoKB 命名文件、恢复现场文件与正式备份/证据文件（即使陈旧也绝不能删）
    user_tmp = bdir / "my_notes.tmp"
    wrong_hex_tmp = bdir / ".videokb_bak_nothex123456.tmp.db"
    restore_prev = db_path.parent / ".videokb_prev_112233445566.db"
    restore_staged = db_path.parent / ".videokb_restore_112233445566.tmp.db"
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
    from videokb.storage.backup import _atomic_write_json, _sha256_file

    db_path = tmp_path / "live.db"
    _create_wal_db_with_uncheckpointed_rows(db_path, ["base1"], ["wal_orig2"])
    orig_db_sha = _sha256_file(db_path)
    orig_wal_sha = _sha256_file(Path(f"{db_path}-wal"))
    orig_shm_sha = _sha256_file(Path(f"{db_path}-shm"))

    # 构造 swapped_new 回滚走到一半被强杀的真实磁盘现场：
    # prev_db 已在上次回滚中归位至 live_db，但 prev_wal 与 prev_shm 尚未归位，且 Journal 仍为 swapped_new
    prev_db = tmp_path / ".videokb_prev_reentry.db"
    prev_wal = tmp_path / ".videokb_prev_reentry.db-wal"
    prev_shm = tmp_path / ".videokb_prev_reentry.db-shm"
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
