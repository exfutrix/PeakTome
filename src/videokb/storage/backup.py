"""SQLite Online Backup、完整性/Schema 校验、跨平台维护锁与带 Restore Journal 的安全恢复。"""
from __future__ import annotations

import ctypes
import datetime as dt
import hashlib
import json
import logging
import os
import secrets
import shutil
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .db import REQUIRED_ITEMS_COLUMNS, SUPPORTED_USER_VERSION, init_db

log = logging.getLogger(__name__)

BACKUP_FORMAT_VERSION = "v1"
_SQLITE_MAGIC = b"SQLite format 3\x00"


class BackupError(RuntimeError):
    """SQLite 备份阶段异常基类。"""


class BackupMetadataError(BackupError):
    """已验证的 .db 备份文件已保留，但伴生 .meta.json 写入失败。"""

    def __init__(self, message: str, *, backup_path: Path, sha256: str, item_count: int):
        super().__init__(message)
        self.backup_path = backup_path
        self.sha256 = sha256
        self.item_count = item_count


class BackupIntegrityError(BackupError):
    """备份文件损坏、非 SQLite 数据库、integrity_check 失败或 SHA-256 不匹配。"""


class SchemaCompatibilityError(BackupError):
    """数据库 Schema 或迁移版本与当前 VideoKB 不兼容。"""


class RestoreError(RuntimeError):
    """SQLite 恢复阶段异常基类。"""


class RestoreLockError(RestoreError):
    """数据库正被其他进程或连接占用，拒绝恢复。"""


@dataclass(frozen=True)
class BackupVerification:
    backup_path: Path
    sha256: str
    size_bytes: int
    integrity_ok: bool
    user_version: int
    tables: tuple[str, ...]
    item_count: int
    metadata_present: bool
    metadata_verified: bool


@dataclass(frozen=True)
class BackupResult:
    backup_path: Path
    meta_path: Path
    sha256: str
    size_bytes: int
    user_version: int
    item_count: int
    integrity_ok: bool


@dataclass(frozen=True)
class RestoreResult:
    applied: bool
    target_db_path: Path
    backup_path: Path
    safety_backup_path: Path | None
    verified_item_count: int
    recovered_incomplete_journal: bool
    sha256: str
    metadata_verified: bool


def backup_meta_path(backup_path: Path) -> Path:
    return Path(f"{backup_path}.meta.json")


def restore_journal_path(target_db_path: Path) -> Path:
    return Path(f"{target_db_path}.restore_journal.json")


def db_lock_path(db_path: Path) -> Path:
    return Path(f"{db_path}.videokb.lock")


def _wal_path(db_path: Path) -> Path:
    return Path(f"{db_path}-wal")


def _shm_path(db_path: Path) -> Path:
    return Path(f"{db_path}-shm")


def _now_iso() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    tmp_path: str | None = None
    try:
        fd, tmp_path = tempfile.mkstemp(dir=str(path.parent), prefix=".videokb_json_", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    except Exception:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def _copy_file_with_fsync(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    with src.open("rb") as fin, dst.open("wb") as fout:
        shutil.copyfileobj(fin, fout, length=65536)
        fout.flush()
        os.fsync(fout.fileno())


def _same_path(a: Path, b: Path) -> bool:
    try:
        if a.exists() and b.exists():
            return os.path.samefile(a, b)
    except OSError:
        pass
    return os.path.normcase(str(a.resolve())) == os.path.normcase(str(b.resolve()))


def _paths_conflict_with_db(candidate: Path, db_path: Path) -> bool:
    for protected in (db_path, _wal_path(db_path), _shm_path(db_path)):
        if _same_path(candidate, protected):
            return True
    return False


def _is_pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return kernel32.GetLastError() == ERROR_ACCESS_DENIED
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return False
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


class DatabaseMaintenanceLock:
    """跨平台轻量数据库维护锁（O_CREAT|O_EXCL 原子建锁 + 存活 PID 检查 + 僵死锁清理）。"""

    def __init__(self, db_path: Path, *, operation: str = "maintenance"):
        self.db_path = db_path
        self.lock_path = db_lock_path(db_path)
        self.operation = operation
        self._token = secrets.token_hex(8)
        self._acquired = False

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {
                "pid": os.getpid(),
                "operation": self.operation,
                "token": self._token,
                "started_at": _now_iso(),
            },
            ensure_ascii=False,
        )

        for _ in range(2):
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        f.write(payload)
                        f.flush()
                        os.fsync(f.fileno())
                except Exception:
                    try:
                        self.lock_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise
                self._acquired = True
                return
            except FileExistsError:
                info = self._read_lock_info()
                if info is None:
                    # 可能是并发建锁刚创建空文件，稍等后重读；仍无法读取则保守拒绝
                    time.sleep(0.05)
                    info = self._read_lock_info()
                if info is not None:
                    holder_pid = info.get("pid")
                    holder_op = info.get("operation", "unknown")
                    if isinstance(holder_pid, int) and _is_pid_alive(holder_pid):
                        raise RestoreLockError(
                            f"数据库正被其他 VideoKB 进程占用（PID={holder_pid}，操作={holder_op}），"
                            f"请先停止相关进程后再重试。"
                        )
                    # 持有进程已不存在，清理僵死锁并重试建锁
                    log.warning("检测到僵死数据库维护锁（PID=%s），将清理后重试: %s", holder_pid, self.lock_path.name)
                    try:
                        self.lock_path.unlink(missing_ok=True)
                    except OSError as e:
                        raise RestoreLockError(f"无法清理僵死维护锁: {e}") from e
                    continue
                raise RestoreLockError(
                    f"检测到现有数据库维护锁({self.lock_path.name})且无法确认持有进程状态，已安全拒绝。"
                )

        raise RestoreLockError(f"获取数据库维护锁失败（并发争用）: {self.lock_path.name}")

    def _read_lock_info(self) -> dict[str, Any] | None:
        try:
            data = json.loads(self.lock_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return None

    def release(self) -> None:
        if not self._acquired:
            return
        self._acquired = False
        info = self._read_lock_info()
        if info is not None and info.get("token") != self._token:
            return
        try:
            self.lock_path.unlink(missing_ok=True)
        except OSError as e:
            log.warning("释放数据库维护锁失败: %s (%s)", self.lock_path.name, e)

    def __enter__(self) -> "DatabaseMaintenanceLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def _sqlite_ro_uri(path: Path) -> str:
    posix = path.resolve().as_posix()
    if not posix.startswith("/"):
        posix = "/" + posix
    return f"file:{quote(posix, safe='/:')}?mode=ro"


def _inspect_sqlite_connection(conn: sqlite3.Connection) -> tuple[int, tuple[str, ...], int]:
    """检查 SQLite 连接的 integrity_check、user_version、items Schema 兼容性及行数。"""
    rows = conn.execute("PRAGMA integrity_check;").fetchall()
    if not rows or len(rows) != 1 or str(rows[0][0]).lower() != "ok":
        detail = "; ".join(str(r[0]) for r in rows[:3]) if rows else "无返回"
        raise BackupIntegrityError(f"SQLite integrity_check 失败: {detail}")

    user_version = int(conn.execute("PRAGMA user_version;").fetchone()[0])
    if user_version > SUPPORTED_USER_VERSION:
        raise SchemaCompatibilityError(
            f"不兼容的高版本数据库 Schema（user_version={user_version} > 当前支持上限 {SUPPORTED_USER_VERSION}）"
        )

    tables = tuple(
        sorted(
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            if not str(r[0]).startswith("sqlite_")
        )
    )
    if "items" not in tables:
        if "videos" in tables:
            raise SchemaCompatibilityError(
                "检测到旧版未迁移数据库（仅含 videos 表，缺少 items 表），请先执行 videokb migrate 迁移后再使用。"
            )
        raise SchemaCompatibilityError(f"数据库缺少核心 items 表（当前表: {list(tables)}）")

    col_rows = conn.execute("PRAGMA table_info(items);").fetchall()
    col_names = {str(r[1]) for r in col_rows}
    missing = [c for c in REQUIRED_ITEMS_COLUMNS if c not in col_names]
    if missing:
        raise SchemaCompatibilityError(f"items 表缺少必需字段: {', '.join(missing)}")

    pk_cols = [str(r[1]) for r in sorted((r for r in col_rows if int(r[5]) > 0), key=lambda r: int(r[5]))]
    if pk_cols != ["platform", "platform_id"]:
        raise SchemaCompatibilityError(
            f"items 表主键不兼容（期望 ['platform', 'platform_id']，实际 {pk_cols}）"
        )

    item_count = int(conn.execute("SELECT COUNT(*) FROM items").fetchone()[0])
    return user_version, tables, item_count


def _verify_sqlite_file_readonly(db_file: Path) -> tuple[int, tuple[str, ...], int]:
    """只读校验 SQLite 文件，绝不向目标文件所在目录写入 -wal/-shm 或修改 mtime。"""
    try:
        with db_file.open("rb") as f:
            header = f.read(16)
    except OSError as e:
        raise BackupIntegrityError(f"无法读取备份文件: {e}") from e
    if len(header) < 16 or header != _SQLITE_MAGIC:
        raise BackupIntegrityError("文件不是有效的 SQLite 3 数据库（文件头校验失败）")

    # 优先以只读 URI 打开；若该备份为无 -shm 的 WAL 文件导致只读打开受限，则拷贝到临时目录校验
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(_sqlite_ro_uri(db_file), uri=True, timeout=5.0)
        conn.execute("PRAGMA busy_timeout=5000;")
        return _inspect_sqlite_connection(conn)
    except (BackupIntegrityError, SchemaCompatibilityError):
        raise
    except sqlite3.OperationalError:
        # 兜底：隔离临时目录副本校验，确保不污染原备份文件
        with tempfile.TemporaryDirectory(prefix="videokb_verify_") as td:
            tmp_copy = Path(td) / "verify.db"
            shutil.copy2(db_file, tmp_copy)
            c2 = sqlite3.connect(str(tmp_copy), timeout=5.0)
            try:
                c2.execute("PRAGMA query_only=ON;")
                return _inspect_sqlite_connection(c2)
            except (BackupIntegrityError, SchemaCompatibilityError):
                raise
            except sqlite3.DatabaseError as e:
                raise BackupIntegrityError(f"SQLite 数据库校验失败: {e}") from e
            finally:
                c2.close()
    except sqlite3.DatabaseError as e:
        raise BackupIntegrityError(f"SQLite 数据库校验失败: {e}") from e
    finally:
        if conn is not None:
            conn.close()


def verify_backup(backup_path: Path) -> BackupVerification:
    """校验备份文件完整性、.meta.json SHA-256（如存在）与 VideoKB Schema 兼容性。"""
    if not backup_path.exists():
        raise BackupError(f"备份文件不存在: {backup_path}")
    if not backup_path.is_file():
        raise BackupError(f"备份路径不是普通文件: {backup_path}")

    try:
        size_bytes = backup_path.stat().st_size
    except OSError as e:
        raise BackupError(f"无法读取备份文件状态: {e}") from e
    if size_bytes == 0:
        raise BackupIntegrityError(f"备份文件为空: {backup_path}")

    actual_sha256 = _sha256_file(backup_path)
    meta_file = backup_meta_path(backup_path)
    metadata_present = meta_file.exists()
    metadata_verified = False

    if metadata_present:
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
            raise BackupIntegrityError(f"伴生元数据文件(.meta.json)损坏或不可读: {e}") from e
        if not isinstance(meta, dict) or not meta.get("sha256"):
            raise BackupIntegrityError("伴生元数据文件(.meta.json)缺少 sha256 字段")
        if str(meta["sha256"]).lower() != actual_sha256.lower():
            raise BackupIntegrityError(
                f"备份文件 SHA-256 校验不匹配（元数据={meta['sha256'][:16]}...，实际={actual_sha256[:16]}...），"
                f"文件可能已损坏或被篡改，拒绝恢复。"
            )
        metadata_verified = True

    user_version, tables, item_count = _verify_sqlite_file_readonly(backup_path)
    return BackupVerification(
        backup_path=backup_path,
        sha256=actual_sha256,
        size_bytes=size_bytes,
        integrity_ok=True,
        user_version=user_version,
        tables=tables,
        item_count=item_count,
        metadata_present=metadata_present,
        metadata_verified=metadata_verified,
    )


def _generate_backup_filename(stem: str, prefix: str | None = None) -> str:
    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    rand = secrets.token_hex(3)
    base = prefix or stem
    return f"{base}_{ts}_{rand}.db"


def _cleanup_sqlite_sidecars(db_path: Path) -> None:
    for p in (_wal_path(db_path), _shm_path(db_path)):
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass


def backup_database(
    src_db_path: Path,
    dest_path: Path | None = None,
    *,
    backups_dir: Path | None = None,
    overwrite: bool = False,
    pages_per_step: int = 256,
    sleep_secs: float = 0.05,
    prefix: str | None = None,
) -> BackupResult:
    """使用 SQLite Online Backup API 创建一致性单文件备份与独立原子提交的 .meta.json。

    提交语义：
    1. 先在临时文件完成在线备份与 integrity_check/Schema 校验，再原子提交正式 .db。
    2. .meta.json 单独原子写入；若元数据写入失败，保留已验证的 .db 并抛 BackupMetadataError。
    """
    if not src_db_path.exists() or not src_db_path.is_file():
        raise BackupError(f"源数据库文件不存在: {src_db_path}")

    if dest_path is None:
        out_dir = backups_dir or (src_db_path.parent / "backups")
        target_path = out_dir / _generate_backup_filename(src_db_path.stem, prefix=prefix)
    elif dest_path.exists() and dest_path.is_dir():
        target_path = dest_path / _generate_backup_filename(src_db_path.stem, prefix=prefix)
    else:
        target_path = dest_path

    if _paths_conflict_with_db(target_path, src_db_path):
        raise BackupError(f"备份目标路径不能与源数据库或其 WAL/SHM 文件冲突: {target_path}")
    if target_path.exists() and not overwrite:
        raise BackupError(f"备份目标文件已存在且未允许覆盖: {target_path}")

    try:
        target_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise BackupError(f"无法创建备份目录: {e}") from e

    tmp_path = target_path.parent / f".videokb_bak_{secrets.token_hex(6)}.tmp.db"
    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(str(src_db_path), timeout=5.0)
        src_conn.execute("PRAGMA busy_timeout=5000;")
        src_conn.execute("PRAGMA query_only=ON;")

        dst_conn = sqlite3.connect(str(tmp_path), timeout=5.0)
        dst_conn.execute("PRAGMA busy_timeout=5000;")

        src_conn.backup(dst_conn, pages=pages_per_step, sleep=sleep_secs)
        dst_conn.commit()
    except sqlite3.DatabaseError as e:
        raise BackupError(f"SQLite Online Backup 失败: {e}") from e
    except OSError as e:
        raise BackupError(f"备份写入失败: {e}") from e
    finally:
        if dst_conn is not None:
            try:
                dst_conn.close()
            except Exception:
                pass
        if src_conn is not None:
            try:
                src_conn.close()
            except Exception:
                pass

    # 校验并原子提交正式 .db（失败时清理临时文件，绝不留下半成品）
    try:
        _cleanup_sqlite_sidecars(tmp_path)
        ver = verify_backup(tmp_path)
        os.replace(tmp_path, target_path)
    except Exception:
        _cleanup_sqlite_sidecars(tmp_path)
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    # 独立原子提交 .meta.json；失败时保留已验证的 .db 并明确抛 BackupMetadataError
    meta_file = backup_meta_path(target_path)
    meta_payload = {
        "backup_format_version": BACKUP_FORMAT_VERSION,
        "created_at": _now_iso(),
        "source_db_name": src_db_path.name,
        "backup_filename": target_path.name,
        "sha256": ver.sha256,
        "size_bytes": ver.size_bytes,
        "sqlite_version": sqlite3.sqlite_version,
        "user_version": ver.user_version,
        "item_count": ver.item_count,
        "integrity_check": "ok",
    }
    try:
        _atomic_write_json(meta_file, meta_payload)
    except OSError as e:
        raise BackupMetadataError(
            f"SQLite 备份文件已通过完整性校验并保留({target_path})，但伴生元数据写入失败: {e}",
            backup_path=target_path,
            sha256=ver.sha256,
            item_count=ver.item_count,
        ) from e

    return BackupResult(
        backup_path=target_path,
        meta_path=meta_file,
        sha256=ver.sha256,
        size_bytes=ver.size_bytes,
        user_version=ver.user_version,
        item_count=ver.item_count,
        integrity_ok=True,
    )


def _assert_db_exclusive_usable(target_db_path: Path) -> bool:
    """跨平台探测目标 SQLite 是否被其他进程或连接占用。

    返回 True 表示目标库为健康可读 SQLite 且当前无其他连接占用；
    返回 False 表示目标库已损坏（允许继续执行原始拷贝保护+恢复）；
    若检测到锁定/占用则直接抛 RestoreLockError。
    """
    if not target_db_path.exists():
        return True
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(target_db_path), timeout=0.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=0;")
        conn.execute("BEGIN EXCLUSIVE;")
        conn.execute("ROLLBACK;")
        return True
    except sqlite3.OperationalError as e:
        msg = str(e).lower()
        if "locked" in msg or "busy" in msg:
            raise RestoreLockError(
                f"数据库当前正被其他进程或数据库连接占用({e})，无法确认安全替换条件；请先停止所有 VideoKB 进程后再恢复。"
            ) from e
        # 其他操作错误（如损坏文件头）按损坏库处理
        return False
    except sqlite3.DatabaseError:
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _create_raw_safety_copy(target_db_path: Path, safety_dir: Path) -> Path:
    """当原库已损坏无法使用 Online Backup 时，保留原库与伴生 WAL/SHM 的只读现场副本。"""
    safety_dir.mkdir(parents=True, exist_ok=True)
    raw_name = _generate_backup_filename(target_db_path.stem, prefix=f"pre_restore_raw_{target_db_path.stem}")
    raw_dst = safety_dir / raw_name
    _copy_file_with_fsync(target_db_path, raw_dst)
    for src_side, dst_side in ((_wal_path(target_db_path), _wal_path(raw_dst)), (_shm_path(target_db_path), _shm_path(raw_dst))):
        if src_side.exists():
            try:
                _copy_file_with_fsync(src_side, dst_side)
            except OSError:
                pass
    return raw_dst


def _create_pre_restore_safety_backup(target_db_path: Path, safety_dir: Path) -> Path:
    """恢复前强制保护当前正式数据库（优先 Online Backup，原库损坏时降级原始拷贝）。"""
    try:
        res = backup_database(
            target_db_path,
            backups_dir=safety_dir,
            prefix=f"pre_restore_{target_db_path.stem}",
        )
        return res.backup_path
    except BackupMetadataError as e:
        # 即使 .meta.json 失败，已验证的 .db 安全备份仍然有效
        log.warning("恢复前安全备份的 .meta.json 写入失败，但 .db 已保留: %s", e.backup_path)
        return e.backup_path
    except (BackupIntegrityError, SchemaCompatibilityError, BackupError) as e:
        log.warning("原数据库无法执行 Online Backup（可能已损坏: %s），降级保留原始文件现场拷贝", e)
        return _create_raw_safety_copy(target_db_path, safety_dir)


def _rollback_journal_files(journal: dict[str, Any], target_db_path: Path) -> None:
    """按 Restore Journal 执行安全回滚，将旧数据库与 WAL/SHM 完整归位。"""
    prev_db = Path(journal["prev_db"]) if journal.get("prev_db") else None
    prev_wal = Path(journal["prev_wal"]) if journal.get("prev_wal") else None
    prev_shm = Path(journal["prev_shm"]) if journal.get("prev_shm") else None
    staged_db = Path(journal["staged_db"]) if journal.get("staged_db") else None

    if prev_db and prev_db.exists():
        # 先清理可能已替换上去的新文件与新伴生文件，再把原库三件套完整归位
        for p in (_wal_path(target_db_path), _shm_path(target_db_path)):
            if p.exists():
                p.unlink()
        if target_db_path.exists():
            target_db_path.unlink()
        os.replace(prev_db, target_db_path)
        if prev_wal and prev_wal.exists():
            os.replace(prev_wal, _wal_path(target_db_path))
        if prev_shm and prev_shm.exists():
            os.replace(prev_shm, _shm_path(target_db_path))
    else:
        # 旧库未曾移动：若存在未验证的新库且原库本来不存在，则清理新库
        if journal.get("had_existing_db") is False:
            for p in (target_db_path, _wal_path(target_db_path), _shm_path(target_db_path)):
                if p.exists():
                    p.unlink()

    if staged_db and staged_db.exists():
        _cleanup_sqlite_sidecars(staged_db)
        try:
            staged_db.unlink()
        except OSError:
            pass


def recover_incomplete_restore(target_db_path: Path) -> dict[str, Any] | None:
    """检查并处理未完成的 Restore Journal（优先执行安全回滚，确保断电/崩溃后数据一致）。"""
    jpath = restore_journal_path(target_db_path)
    if not jpath.exists():
        return None

    try:
        journal = json.loads(jpath.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
        raise RestoreError(f"检测到损坏的 Restore Journal({jpath.name})，请人工核查后再操作: {e}") from e

    if not isinstance(journal, dict):
        raise RestoreError(f"Restore Journal 结构非法: {jpath.name}")

    stage = str(journal.get("stage") or "")
    if stage == "verified":
        # 已通过全部恢复后校验，仅在清理阶段中断：安全收尾清理临时文件与 Journal
        for key in ("prev_db", "prev_wal", "prev_shm", "staged_db"):
            raw = journal.get(key)
            if raw:
                p = Path(raw)
                if p.exists():
                    try:
                        p.unlink()
                    except OSError:
                        pass
        jpath.unlink(missing_ok=True)
        return {"action": "finalized_cleanup", "previous_stage": stage, "target_db": str(target_db_path)}

    # 未验证完成（prepared / moved_old / swapped_new）：优先安全回滚
    try:
        _rollback_journal_files(journal, target_db_path)
    except OSError as e:
        raise RestoreError(f"处理未完成 Restore Journal（阶段={stage}）回滚失败: {e}") from e

    jpath.unlink(missing_ok=True)
    return {"action": "rolled_back", "previous_stage": stage, "target_db": str(target_db_path)}


def _move_live_db_aside(
    target_db_path: Path,
    prev_db: Path,
    prev_wal: Path,
    prev_shm: Path,
) -> None:
    """原子移走旧数据库三件套；若任一步失败（如被占用），立即把已移走的文件还原。"""
    moved: list[tuple[Path, Path]] = []
    pairs = [
        (target_db_path, prev_db),
        (_wal_path(target_db_path), prev_wal),
        (_shm_path(target_db_path), prev_shm),
    ]
    try:
        for src, dst in pairs:
            if src.exists():
                os.replace(src, dst)
                moved.append((src, dst))
    except OSError as e:
        for src, dst in reversed(moved):
            if dst.exists():
                try:
                    os.replace(dst, src)
                except OSError:
                    pass
        raise RestoreLockError(
            f"无法安全移走当前数据库文件（可能正被其他进程占用）: {e}；原数据库已保持不变。"
        ) from e


def restore_database(
    backup_path: Path,
    target_db_path: Path,
    *,
    safety_backup_dir: Path | None = None,
    confirm: bool = False,
) -> RestoreResult:
    """验证并安全恢复 SQLite 数据库。

    - confirm=False：仅执行只读预检（不触碰正式数据库）。
    - confirm=True：获取跨平台维护锁 -> 检查并回滚未完成 Journal -> 探测独占性 ->
      预检并暂存备份 -> 保护现有库 -> 写入 Restore Journal -> 原子替换并清理 WAL/SHM ->
      恢复后完整性/Schema/行数验证 -> 清理临时文件与 Journal。
    """
    if _paths_conflict_with_db(backup_path, target_db_path):
        raise RestoreError(f"备份文件路径不能与目标数据库或其 WAL/SHM 文件相同: {backup_path}")

    # 1) 恢复前只读校验备份（不触碰正式数据库）
    ver = verify_backup(backup_path)
    if not confirm:
        return RestoreResult(
            applied=False,
            target_db_path=target_db_path,
            backup_path=backup_path,
            safety_backup_path=None,
            verified_item_count=ver.item_count,
            recovered_incomplete_journal=False,
            sha256=ver.sha256,
            metadata_verified=ver.metadata_verified,
        )

    target_db_path.parent.mkdir(parents=True, exist_ok=True)
    safety_dir = safety_backup_dir or (target_db_path.parent / "backups")

    # 2) 获取跨平台维护锁
    with DatabaseMaintenanceLock(target_db_path, operation="restore"):
        # 3) 启动恢复前检查未完成的 Restore Journal（优先安全回滚）
        recovered_info = recover_incomplete_restore(target_db_path)
        recovered_journal = recovered_info is not None

        # 4) 跨平台 SQLite 独占性探测（防止在 incremental 或其他连接活跃期间替换）
        _assert_db_exclusive_usable(target_db_path)

        # 5) 将备份暂存至目标同目录临时文件并二次验证，确保同文件系统原子 os.replace 可行
        run_tag = secrets.token_hex(6)
        staged_db = target_db_path.parent / f".videokb_restore_{run_tag}.tmp.db"
        prev_db = target_db_path.parent / f".videokb_prev_{run_tag}.db"
        prev_wal = target_db_path.parent / f".videokb_prev_{run_tag}.db-wal"
        prev_shm = target_db_path.parent / f".videokb_prev_{run_tag}.db-shm"
        jpath = restore_journal_path(target_db_path)

        try:
            _copy_file_with_fsync(backup_path, staged_db)
            staged_ver = verify_backup(staged_db)
            if staged_ver.sha256 != ver.sha256:
                raise BackupIntegrityError("暂存副本 SHA-256 与源备份不一致，中止恢复")
        except Exception:
            try:
                staged_db.unlink(missing_ok=True)
            except OSError:
                pass
            raise

        # 6) 恢复前强制保护当前正式数据库
        had_existing_db = target_db_path.exists()
        safety_backup_path: Path | None = None
        if had_existing_db:
            try:
                safety_backup_path = _create_pre_restore_safety_backup(target_db_path, safety_dir)
            except Exception as e:
                try:
                    staged_db.unlink(missing_ok=True)
                except OSError:
                    pass
                raise RestoreError(f"恢复前保护当前数据库失败，已中止恢复: {e}") from e

        # 7) 在移动正式数据库文件之前，先原子写入 Restore Journal (stage="prepared")
        journal_data: dict[str, Any] = {
            "version": BACKUP_FORMAT_VERSION,
            "stage": "prepared",
            "pid": os.getpid(),
            "started_at": _now_iso(),
            "updated_at": _now_iso(),
            "target_db": str(target_db_path),
            "had_existing_db": had_existing_db,
            "prev_db": str(prev_db),
            "prev_wal": str(prev_wal),
            "prev_shm": str(prev_shm),
            "staged_db": str(staged_db),
            "safety_backup": str(safety_backup_path) if safety_backup_path else "",
            "backup_filename": backup_path.name,
            "expected_item_count": ver.item_count,
        }
        try:
            _atomic_write_json(jpath, journal_data)
        except OSError as e:
            try:
                staged_db.unlink(missing_ok=True)
            except OSError:
                pass
            raise RestoreError(f"写入 Restore Journal 失败，已中止恢复: {e}") from e

        def _update_journal(stage: str) -> None:
            journal_data["stage"] = stage
            journal_data["updated_at"] = _now_iso()
            _atomic_write_json(jpath, journal_data)

        try:
            # 8) 移走旧数据库及其 WAL/SHM
            if had_existing_db:
                _move_live_db_aside(target_db_path, prev_db, prev_wal, prev_shm)
            _update_journal("moved_old")

            # 9) 原子替换为新库并确保无残留旧 WAL/SHM
            os.replace(staged_db, target_db_path)
            for stray in (_wal_path(target_db_path), _shm_path(target_db_path)):
                if stray.exists():
                    stray.unlink()
            _update_journal("swapped_new")

            # 10) 恢复后强制自检（init_db 恢复 WAL/busy_timeout + integrity_check + Schema + 行数）
            post_conn = init_db(target_db_path)
            try:
                _, _, post_count = _inspect_sqlite_connection(post_conn)
            finally:
                post_conn.close()
            if post_count != ver.item_count:
                raise BackupIntegrityError(
                    f"恢复后关键数据行数校验失败（期望 {ver.item_count}，实际 {post_count}）"
                )
            _update_journal("verified")
        except Exception as e:
            # 进程内异常立即基于 Restore Journal 安全回滚
            try:
                _rollback_journal_files(journal_data, target_db_path)
                jpath.unlink(missing_ok=True)
            except OSError as rb_err:
                raise RestoreError(
                    f"恢复失败({e})且自动回滚受阻({rb_err})；Restore Journal 已保留于 {jpath}"
                ) from e
            if isinstance(e, RestoreError):
                raise
            raise RestoreError(f"恢复失败并已自动回滚至原数据库: {e}") from e

        # 11) 全部校验通过后清理临时回滚文件与 Restore Journal（保留 pre_restore_* 安全备份）
        for p in (prev_db, prev_wal, prev_shm, staged_db):
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass
        try:
            jpath.unlink(missing_ok=True)
        except OSError as e:
            log.warning("恢复已成功验证但清理 Restore Journal 失败: %s (%s)", jpath.name, e)

        return RestoreResult(
            applied=True,
            target_db_path=target_db_path,
            backup_path=backup_path,
            safety_backup_path=safety_backup_path,
            verified_item_count=ver.item_count,
            recovered_incomplete_journal=recovered_journal,
            sha256=ver.sha256,
            metadata_verified=ver.metadata_verified,
        )
