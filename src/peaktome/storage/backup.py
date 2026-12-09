"""SQLite Online Backup、完整性/Schema 校验、OS 内核维护锁与带 Restore Journal 的安全恢复。"""
from __future__ import annotations

import ctypes
import datetime as dt
import errno
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import stat
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .db import REQUIRED_ITEMS_COLUMNS, SUPPORTED_USER_VERSION, init_db

if os.name == "nt":
    import ctypes.wintypes as _wintypes
    import msvcrt as _msvcrt
else:
    import fcntl as _fcntl

log = logging.getLogger(__name__)

BACKUP_FORMAT_VERSION = "v1"
_SQLITE_MAGIC = b"SQLite format 3\x00"
_VALID_JOURNAL_STAGES = frozenset({"prepared", "moved_old", "swapped_new", "verified"})
_CORRUPT_EVIDENCE_SUFFIX = ".corrupt_evidence"
_RE_BAK_TMP = re.compile(r"^\.peaktome_bak_[0-9a-f]{12}\.tmp\.db(?:-(?:wal|shm))?$")
_RE_JSON_TMP = re.compile(r"^\.peaktome_json_[A-Za-z0-9_-]{6,20}\.tmp$")

# Windows LockFileEx 常量：锁定远超诊断 JSON 长度的哨兵字节，确保锁定期间其他进程仍可读取诊断信息
_WIN_LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
_WIN_LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
_WIN_LOCK_OFFSET = 0x40000000
_WIN_ERROR_LOCK_VIOLATION = 33
_WIN_ERROR_IO_PENDING = 997

if os.name == "nt":
    class _WinOverlapped(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", _wintypes.DWORD),
            ("OffsetHigh", _wintypes.DWORD),
            ("hEvent", _wintypes.HANDLE),
        ]

    _win_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _win_kernel32.LockFileEx.argtypes = [
        _wintypes.HANDLE,
        _wintypes.DWORD,
        _wintypes.DWORD,
        _wintypes.DWORD,
        _wintypes.DWORD,
        ctypes.POINTER(_WinOverlapped),
    ]
    _win_kernel32.LockFileEx.restype = _wintypes.BOOL
    _win_kernel32.UnlockFileEx.argtypes = [
        _wintypes.HANDLE,
        _wintypes.DWORD,
        _wintypes.DWORD,
        _wintypes.DWORD,
        ctypes.POINTER(_WinOverlapped),
    ]
    _win_kernel32.UnlockFileEx.restype = _wintypes.BOOL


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
    """数据库 Schema 或迁移版本与当前 PeakTome 不兼容。"""


class RestoreError(RuntimeError):
    """SQLite 恢复阶段异常基类。"""


class RestoreLockError(RestoreError):
    """数据库正被其他进程或连接占用，拒绝操作。"""


class IncompleteRestoreError(RestoreError):
    """存在未完成或损坏的 Restore Journal，拒绝普通数据库访问以保护恢复现场。"""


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


def corrupt_evidence_meta_path(evidence_path: Path) -> Path:
    return Path(f"{evidence_path}.evidence.json")


def restore_journal_path(target_db_path: Path) -> Path:
    return Path(f"{target_db_path}.restore_journal.json")


def db_lock_path(db_path: Path) -> Path:
    return Path(f"{db_path}.peaktome.lock")


def _wal_path(db_path: Path) -> Path:
    return Path(f"{db_path}-wal")


def _shm_path(db_path: Path) -> Path:
    return Path(f"{db_path}-shm")


def _now_iso() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def _norm_resolved(path: Path) -> str:
    return os.path.normcase(str(path.resolve(strict=False)))


def _fsync_dir(dir_path: Path) -> None:
    """在 POSIX 上对父目录执行 fsync 以持久化目录项变更；失败时直接抛出 OSError。

    平台能力说明：
    - POSIX：通过 O_RDONLY | O_DIRECTORY 打开目录 fd 并执行 os.fsync(fd)，任何失败均直接抛出 OSError，
      绝不静默吞错推进 Restore Journal。
    - Windows：NTFS 不支持通过标准目录 fd 执行 POSIX 语义的目录 fsync，此处显式跳过（平台不支持），
      不等同于具备 POSIX 同等级断电目录项持久化保证。
    """
    if os.name == "nt":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(str(dir_path), flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """在目标文件同目录创建安全临时文件，完成写入、flush、fsync 后原子替换并同步父目录。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        fd, tmp_path = tempfile.mkstemp(dir=str(path.parent), prefix=".peaktome_json_", suffix=".tmp")
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
        _fsync_dir(path.parent)
    except Exception:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    _atomic_write_bytes(path, payload)


def _copy_file_with_fsync(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    with src.open("rb") as fin, dst.open("wb") as fout:
        shutil.copyfileobj(fin, fout, length=65536)
        fout.flush()
        os.fsync(fout.fileno())
    _fsync_dir(dst.parent)


def _same_path(a: Path, b: Path) -> bool:
    try:
        if a.exists() and b.exists():
            return os.path.samefile(a, b)
    except OSError:
        pass
    return _norm_resolved(a) == _norm_resolved(b)


def _paths_conflict_with_db(candidate: Path, db_path: Path) -> bool:
    for protected in (db_path, _wal_path(db_path), _shm_path(db_path)):
        if _same_path(candidate, protected):
            return True
    return False


class DatabaseMaintenanceLock:
    """跨平台 OS 内核文件维护锁。

    实现机制：
    - Windows：使用 kernel32.LockFileEx（LOCKFILE_FAIL_IMMEDIATELY + 可选 LOCKFILE_EXCLUSIVE_LOCK）
      锁定哨兵字节偏移 0x40000000，诊断 JSON 位于文件头部，避免强制字节锁阻断诊断读取。
    - POSIX：使用 fcntl.flock（LOCK_EX/LOCK_SH | LOCK_NB）。
    - 锁的有效性完全由内核文件句柄决定，绝不依赖 PID 存活探测，也绝不通过 unlink 删除锁文件。
    - 进程异常退出或被强杀（SIGKILL / TerminateProcess）时，操作系统内核自动释放锁。

    模式划分：
    - mode="shared"：普通数据库读写与在线备份操作锁（允许并发读取与在线备份，但与恢复/迁移互斥）。
    - mode="exclusive"：恢复、Journal 回滚、迁移及默认维护独占锁（与所有其他操作互斥）。
    """

    def __init__(self, db_path: Path, *, operation: str = "maintenance", mode: str = "exclusive"):
        if mode not in ("exclusive", "shared"):
            raise ValueError(f"不支持的维护锁模式: {mode}")
        self.db_path = db_path.resolve(strict=False)
        self.lock_path = db_lock_path(self.db_path)
        self.operation = operation
        self.mode = mode
        self._fd: int | None = None
        self._acquired = False

    def acquire(self) -> None:
        if self._acquired:
            return
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        except OSError as e:
            raise RestoreLockError(f"无法打开数据库维护锁文件({self.lock_path.name}): {e}") from e

        exclusive = self.mode == "exclusive"
        locked = False
        try:
            if os.name == "nt":
                handle = _msvcrt.get_osfhandle(fd)
                ov = _WinOverlapped(Offset=_WIN_LOCK_OFFSET, OffsetHigh=0)
                flags = _WIN_LOCKFILE_FAIL_IMMEDIATELY | (
                    _WIN_LOCKFILE_EXCLUSIVE_LOCK if exclusive else 0
                )
                ok = _win_kernel32.LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(ov))
                if not ok:
                    err = ctypes.get_last_error()
                    if err in (_WIN_ERROR_LOCK_VIOLATION, _WIN_ERROR_IO_PENDING):
                        locked = False
                    else:
                        raise OSError(f"LockFileEx failed with WinError {err}")
                else:
                    locked = True
            else:
                lock_flag = (_fcntl.LOCK_EX if exclusive else _fcntl.LOCK_SH) | _fcntl.LOCK_NB
                try:
                    _fcntl.flock(fd, lock_flag)
                    locked = True
                except BlockingIOError:
                    locked = False
                except OSError as e:
                    if e.errno in (errno.EACCES, errno.EAGAIN):
                        locked = False
                    else:
                        raise
        except Exception as e:
            try:
                os.close(fd)
            except OSError:
                pass
            if isinstance(e, RestoreLockError):
                raise
            raise RestoreLockError(f"获取数据库维护锁异常({self.lock_path.name}): {e}") from e

        if not locked:
            try:
                os.close(fd)
            except OSError:
                pass
            info = self._read_lock_info()
            if info:
                holder_pid = info.get("pid", "?")
                holder_op = info.get("operation", "unknown")
                holder_mode = info.get("mode", "unknown")
                raise RestoreLockError(
                    f"数据库正被其他 PeakTome 进程占用（PID={holder_pid}，操作={holder_op}，模式={holder_mode}），"
                    f"请先停止相关进程后再重试。"
                )
            raise RestoreLockError(
                f"数据库维护锁({self.lock_path.name})正被其他 PeakTome 进程持有，请先停止相关进程后再重试。"
            )

        self._fd = fd
        self._acquired = True
        self._write_diagnostic_info(fd)

    def _write_diagnostic_info(self, fd: int) -> None:
        payload = json.dumps(
            {
                "pid": os.getpid(),
                "operation": self.operation,
                "mode": self.mode,
                "started_at": _now_iso(),
            },
            ensure_ascii=False,
        ).encode("utf-8")
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            os.ftruncate(fd, 0)
            os.write(fd, payload)
            if self.mode == "exclusive":
                os.fsync(fd)
        except OSError:
            # 诊断信息写入仅用于人类可读报错，不影响内核锁语义
            pass

    def _read_lock_info(self) -> dict[str, Any] | None:
        try:
            data = json.loads(self.lock_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return None

    def release(self) -> None:
        if not self._acquired or self._fd is None:
            return
        fd = self._fd
        self._fd = None
        self._acquired = False
        try:
            if self.mode == "exclusive":
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    os.ftruncate(fd, 0)
                except OSError:
                    pass
            if os.name == "nt":
                handle = _msvcrt.get_osfhandle(fd)
                ov = _WinOverlapped(Offset=_WIN_LOCK_OFFSET, OffsetHigh=0)
                _win_kernel32.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(ov))
            else:
                _fcntl.flock(fd, _fcntl.LOCK_UN)
        except OSError as e:
            log.warning("释放数据库内核维护锁异常: %s (%s)", self.lock_path.name, e)
        finally:
            try:
                os.close(fd)
            except OSError as e:
                log.warning("关闭数据库维护锁句柄异常: %s (%s)", self.lock_path.name, e)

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
                "检测到旧版未迁移数据库（仅含 videos 表，缺少 items 表），请先执行 peaktome migrate 迁移后再使用。"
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


def _verify_sqlite_in_isolated_temp(db_file: Path) -> tuple[int, tuple[str, ...], int]:
    """将数据库及其伴生 WAL/SHM（如存在）复制到隔离临时目录只读校验，绝不污染原目录。"""
    with tempfile.TemporaryDirectory(prefix="peaktome_verify_") as td:
        tmp_copy = Path(td) / "verify.db"
        shutil.copy2(db_file, tmp_copy)
        src_wal = _wal_path(db_file)
        if src_wal.exists():
            shutil.copy2(src_wal, _wal_path(tmp_copy))
        src_shm = _shm_path(db_file)
        if src_shm.exists():
            shutil.copy2(src_shm, _shm_path(tmp_copy))
        c2 = sqlite3.connect(str(tmp_copy), timeout=5.0)
        try:
            c2.execute("PRAGMA busy_timeout=5000;")
            # 先触发一次只读表扫描让 SQLite 在隔离副本内完成 WAL 恢复，再开启 query_only
            c2.execute("SELECT name FROM sqlite_master LIMIT 1;").fetchall()
            c2.execute("PRAGMA query_only=ON;")
            return _inspect_sqlite_connection(c2)
        except (BackupIntegrityError, SchemaCompatibilityError):
            raise
        except sqlite3.DatabaseError as e:
            raise BackupIntegrityError(f"SQLite 数据库校验失败: {e}") from e
        finally:
            c2.close()


def _verify_sqlite_file_readonly(db_file: Path) -> tuple[int, tuple[str, ...], int]:
    """只读校验 SQLite 文件，绝不向目标文件所在目录写入 -wal/-shm 或修改 mtime。"""
    try:
        with db_file.open("rb") as f:
            header = f.read(20)
    except OSError as e:
        raise BackupIntegrityError(f"无法读取备份文件: {e}") from e
    if len(header) < 20 or header[:16] != _SQLITE_MAGIC:
        raise BackupIntegrityError("文件不是有效的 SQLite 3 数据库（文件头校验失败）")

    # 若存在伴生 WAL/SHM，或文件头标记为 WAL 模式（byte 18/19 == 2，直接以 ?mode=ro 打开会在同目录生成 -wal/-shm），统一在隔离临时目录校验
    if _wal_path(db_file).exists() or _shm_path(db_file).exists() or header[18] == 2 or header[19] == 2:
        return _verify_sqlite_in_isolated_temp(db_file)

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(_sqlite_ro_uri(db_file), uri=True, timeout=5.0)
        conn.execute("PRAGMA busy_timeout=5000;")
        return _inspect_sqlite_connection(conn)
    except (BackupIntegrityError, SchemaCompatibilityError):
        raise
    except sqlite3.OperationalError:
        return _verify_sqlite_in_isolated_temp(db_file)
    except sqlite3.DatabaseError as e:
        raise BackupIntegrityError(f"SQLite 数据库校验失败: {e}") from e
    finally:
        if conn is not None:
            conn.close()


def _assert_not_corrupt_evidence_file(backup_path: Path) -> None:
    if backup_path.name.endswith(_CORRUPT_EVIDENCE_SUFFIX):
        raise BackupIntegrityError(
            f"该文件是损坏数据库现场证据副本({backup_path.name})，不是可恢复的一致性备份，禁止直接恢复。"
        )
    ev_meta = corrupt_evidence_meta_path(backup_path)
    if ev_meta.exists():
        try:
            ev_data = json.loads(ev_meta.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            ev_data = {}
        if isinstance(ev_data, dict) and ev_data.get("consistent_backup") is False:
            raise BackupIntegrityError(
                f"检测到伴生现场证据清单({ev_meta.name}，consistent_backup=false)，该文件不是可恢复的一致性备份。"
            )


def verify_backup(backup_path: Path) -> BackupVerification:
    """校验备份文件完整性、.meta.json SHA-256（如存在）与 PeakTome Schema 兼容性。"""
    if not backup_path.exists():
        raise BackupError(f"备份文件不存在: {backup_path}")
    if not backup_path.is_file():
        raise BackupError(f"备份路径不是普通文件: {backup_path}")

    _assert_not_corrupt_evidence_file(backup_path)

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


def _generate_backup_filename(stem: str, prefix: str | None = None, *, suffix: str = ".db") -> str:
    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    rand = secrets.token_hex(3)
    base = prefix or stem
    return f"{base}_{ts}_{rand}{suffix}"


def _cleanup_sqlite_sidecars(db_path: Path) -> list[str]:
    """清理指定 SQLite 文件的 -wal/-shm 伴生文件，返回清理失败的路径列表。"""
    failed: list[str] = []
    for p in (_wal_path(db_path), _shm_path(db_path)):
        if p.exists():
            try:
                p.unlink()
            except OSError as e:
                log.warning("清理临时 SQLite 伴生文件失败: %s (%s)", p, e)
                failed.append(f"{p} ({e})")
    return failed


def _cleanup_uncommitted_backup_temp(tmp_path: Path) -> list[str]:
    """清理未提交的备份临时文件及其伴生文件，返回清理失败的路径列表。"""
    failed = _cleanup_sqlite_sidecars(tmp_path)
    if tmp_path.exists():
        try:
            tmp_path.unlink()
        except OSError as e:
            log.warning("清理未提交备份临时文件失败: %s (%s)", tmp_path, e)
            failed.append(f"{tmp_path} ({e})")
    return failed


def _load_and_validate_journal(jpath: Path, target_db_path: Path) -> dict[str, Any]:
    """严格读取并校验 Restore Journal 的结构、目标路径匹配与目录边界，失败时 fail closed。"""
    if jpath.is_symlink():
        raise IncompleteRestoreError(f"检测到符号链接形式的 Restore Journal({jpath.name})，已安全拒绝。")

    try:
        journal = json.loads(jpath.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
        raise IncompleteRestoreError(
            f"检测到损坏或不可读的 Restore Journal({jpath.name})，请人工核查现场后再操作: {e}"
        ) from e

    if not isinstance(journal, dict):
        raise IncompleteRestoreError(f"Restore Journal 结构非法({jpath.name})，已安全拒绝。")

    stage = str(journal.get("stage") or "")
    if stage not in _VALID_JOURNAL_STAGES:
        raise IncompleteRestoreError(
            f"Restore Journal 包含未知或非法阶段({stage!r})，已保留现场并拒绝操作。"
        )

    raw_target = journal.get("target_db")
    if not isinstance(raw_target, str) or not raw_target.strip():
        raise IncompleteRestoreError(f"Restore Journal 缺少 target_db 字段({jpath.name})，已安全拒绝。")
    if _norm_resolved(Path(raw_target)) != _norm_resolved(target_db_path):
        raise IncompleteRestoreError(
            f"Restore Journal 的 target_db 与当前目标数据库路径不匹配，已保留现场并拒绝操作。"
        )

    had_existing_db = journal.get("had_existing_db")
    if not isinstance(had_existing_db, bool):
        raise IncompleteRestoreError(f"Restore Journal 缺少合法的 had_existing_db 标记({jpath.name})。")

    expected_dir = _norm_resolved(target_db_path.parent)
    field_prefixes = (
        ("prev_db", ".peaktome_prev_"),
        ("prev_wal", ".peaktome_prev_"),
        ("prev_shm", ".peaktome_prev_"),
        ("staged_db", ".peaktome_restore_"),
    )
    for key, prefix in field_prefixes:
        raw = journal.get(key)
        if raw is None or raw == "":
            continue
        if not isinstance(raw, str):
            raise IncompleteRestoreError(f"Restore Journal 字段 {key} 类型非法({jpath.name})。")
        p = Path(raw)
        if p.is_symlink():
            raise IncompleteRestoreError(f"Restore Journal 字段 {key} 指向符号链接，已安全拒绝。")
        if _norm_resolved(p.parent) != expected_dir:
            raise IncompleteRestoreError(
                f"Restore Journal 字段 {key} 超出目标数据库所在目录边界，已保留现场并拒绝操作。"
            )
        if not p.name.startswith(prefix):
            raise IncompleteRestoreError(
                f"Restore Journal 字段 {key} 文件名不符合内部暂存规范({p.name})，已安全拒绝。"
            )
        if _paths_conflict_with_db(p, target_db_path) or _same_path(p, jpath):
            raise IncompleteRestoreError(
                f"Restore Journal 字段 {key} 与正式数据库或 Journal 路径冲突，已安全拒绝。"
            )

    return journal


def assert_no_incomplete_restore(db_path: Path) -> None:
    """全局 Restore Journal 前置守卫：存在未完成或损坏的恢复事务时立即拒绝普通数据库访问。"""
    jpath = restore_journal_path(db_path)
    if not jpath.exists() and not jpath.is_symlink():
        return
    journal = _load_and_validate_journal(jpath, db_path)
    stage = journal["stage"]
    raise IncompleteRestoreError(
        f"检测到未完成的数据库恢复事务({jpath.name}，当前阶段={stage})，已拒绝访问数据库以避免覆盖恢复现场或使用未经验证的数据库；"
        f"请先执行 `peaktome recover-restore` 安全回滚到原状态（或执行 `peaktome restore <backup_path> --yes`）。"
    )


def _restore_old_metadata_atomically(
    meta_file: Path,
    old_meta_bytes: bytes | None,
) -> tuple[str, Exception | None]:
    """在 overwrite 失败路径上尝试原子恢复旧 .meta.json；返回附加说明文本与恢复异常（如有）。"""
    if old_meta_bytes is None or meta_file.exists():
        return "", None
    try:
        _atomic_write_bytes(meta_file, old_meta_bytes)
        return "；已原子恢复旧元数据文件", None
    except Exception as restore_err:
        log.error("原子恢复旧元数据文件失败(%s): %s", meta_file, restore_err)
        return f"；且原子恢复旧元数据失败({type(restore_err).__name__}: {restore_err})", restore_err


def _backup_database_core(
    src_db_path: Path,
    dest_path: Path | None = None,
    *,
    backups_dir: Path | None = None,
    overwrite: bool = False,
    pages_per_step: int = 256,
    sleep_secs: float = 0.05,
    prefix: str | None = None,
    _sync_hook: Callable[[str], None] | None = None,
) -> BackupResult:
    assert_no_incomplete_restore(src_db_path)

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

    tmp_path = target_path.parent / f".peaktome_bak_{secrets.token_hex(6)}.tmp.db"
    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    committed_db = False
    ver: BackupVerification

    try:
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
                except Exception as close_err:
                    log.warning("关闭备份目标连接失败: %s", close_err)
                dst_conn = None
            if src_conn is not None:
                try:
                    src_conn.close()
                except Exception as close_err:
                    log.warning("关闭备份源连接失败: %s", close_err)
                src_conn = None

        sidecar_errs = _cleanup_sqlite_sidecars(tmp_path)
        if sidecar_errs:
            raise BackupError(f"清理临时备份伴生文件失败: {'; '.join(sidecar_errs)}")

        ver = verify_backup(tmp_path)
        post_verify_sidecar_errs = _cleanup_sqlite_sidecars(tmp_path)
        if post_verify_sidecar_errs:
            raise BackupError(f"清理校验后临时备份伴生文件失败: {'; '.join(post_verify_sidecar_errs)}")
        meta_file = backup_meta_path(target_path)
        old_meta_bytes: bytes | None = None
        old_meta_unlinked = False
        if overwrite and meta_file.exists():
            # 在覆盖正式 .db 之前先移除旧 .meta.json，避免进程在替换 .db 后、写新 .meta.json 前被强杀导致新库配旧 SHA-256
            try:
                old_meta_bytes = meta_file.read_bytes()
            except OSError as e:
                raise BackupError(f"覆盖备份前读取旧元数据文件失败({meta_file}): {e}") from e
            try:
                meta_file.unlink()
                old_meta_unlinked = True
                _fsync_dir(meta_file.parent)
            except OSError as e:
                restore_note, restore_err = (
                    _restore_old_metadata_atomically(meta_file, old_meta_bytes)
                    if old_meta_unlinked
                    else ("", None)
                )
                err = BackupError(f"覆盖备份前清理旧元数据文件失败({meta_file}): {e}{restore_note}")
                if restore_err is not None:
                    err.metadata_restore_error = restore_err  # type: ignore[attr-defined]
                raise err from e

        if _sync_hook is not None and old_meta_unlinked:
            _sync_hook("after_unlink_old_meta")

        try:
            os.replace(tmp_path, target_path)
        except OSError as e:
            restore_note, restore_err = (
                _restore_old_metadata_atomically(meta_file, old_meta_bytes)
                if old_meta_unlinked
                else ("", None)
            )
            err = BackupError(f"提交正式备份文件失败({target_path}): {e}{restore_note}")
            if restore_err is not None:
                err.metadata_restore_error = restore_err  # type: ignore[attr-defined]
            raise err from e

        committed_db = True
        if _sync_hook is not None:
            _sync_hook("after_replace_backup_db")
        try:
            _fsync_dir(target_path.parent)
        except OSError as e:
            raise BackupError(f"正式备份文件已替换但目录同步(fsync)失败({target_path}): {e}") from e
    except Exception as orig_err:
        if not committed_db:
            cleanup_errs = _cleanup_uncommitted_backup_temp(tmp_path)
            if cleanup_errs:
                detail = "; ".join(cleanup_errs)
                if isinstance(orig_err, BackupError):
                    raise type(orig_err)(f"{orig_err}（另：临时文件清理失败: {detail}）") from orig_err
                raise BackupError(f"{orig_err}（另：临时文件清理失败: {detail}）") from orig_err
        raise

    # 独立原子提交 .meta.json；失败时绝不删除已正式提交并验证的 .db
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
        stale_note = ""
        if meta_file.exists():
            # overwrite=True 覆盖旧备份后若新 .meta.json 失败，必须移除旧 .meta.json 防止新旧 SHA-256 冲突
            try:
                meta_file.unlink()
                _fsync_dir(meta_file.parent)
                stale_note = "；已移除过期旧元数据以避免 SHA-256 冲突"
            except OSError as rm_err:
                stale_note = f"；警告：未能移除旧元数据({meta_file}: {rm_err})，请手工删除旧 .meta.json"
        raise BackupMetadataError(
            f"SQLite 备份文件已通过完整性校验并保留({target_path})，但伴生元数据写入失败: {e}{stale_note}",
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


def backup_database(
    src_db_path: Path,
    dest_path: Path | None = None,
    *,
    backups_dir: Path | None = None,
    overwrite: bool = False,
    pages_per_step: int = 256,
    sleep_secs: float = 0.05,
    prefix: str | None = None,
    _sync_hook: Callable[[str], None] | None = None,
) -> BackupResult:
    """使用 SQLite Online Backup API 创建一致性单文件备份与独立原子提交的 .meta.json。

    提交语义：
    1. overwrite=False 获取共享维护锁（保持普通备份并发能力），overwrite=True 获取独占维护锁（防并发覆盖元数据错配）；
       并检查未完成 Restore Journal（防止备份恢复中间态）。
    2. 先在临时文件完成在线备份与 integrity_check/Schema 校验，再原子提交正式 .db；任何前置失败均清理临时文件。
    3. .meta.json 单独原子写入；若失败，保留已验证的 .db，清理过期旧 .meta.json 并抛 BackupMetadataError。
    """
    lock_mode = "exclusive" if overwrite else "shared"
    lock_op = "backup_overwrite" if overwrite else "backup"
    with DatabaseMaintenanceLock(src_db_path, operation=lock_op, mode=lock_mode):
        return _backup_database_core(
            src_db_path,
            dest_path=dest_path,
            backups_dir=backups_dir,
            overwrite=overwrite,
            pages_per_step=pages_per_step,
            sleep_secs=sleep_secs,
            prefix=prefix,
            _sync_hook=_sync_hook,
        )


def _is_sqlite_temp_in_use(tmp_db_path: Path) -> bool:
    """非阻塞探测残留 .peaktome_bak_*.tmp.db 是否仍被某个进程或 SQLite 连接占用；无法确认空闲时保守返回 True。"""
    if not tmp_db_path.exists():
        return False
    try:
        with tmp_db_path.open("rb") as f:
            header = f.read(16)
    except OSError:
        return True
    # 尚未写入完整 SQLite 头部的半成品临时文件，不调用 sqlite3.connect 以免副作用删除伴生文件
    if len(header) < 16 or header != _SQLITE_MAGIC:
        return False

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(tmp_db_path), timeout=0.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=0;")
        conn.execute("PRAGMA locking_mode=EXCLUSIVE;")
        conn.execute("BEGIN EXCLUSIVE;")
        conn.execute("ROLLBACK;")
        return False
    except sqlite3.OperationalError as e:
        msg = str(e).lower()
        if "locked" in msg or "busy" in msg:
            return True
        raw_code = getattr(e, "sqlite_errorcode", None)
        base_code = (raw_code & 0xFF) if isinstance(raw_code, int) else None
        if base_code in (getattr(sqlite3, "SQLITE_CORRUPT", 11), getattr(sqlite3, "SQLITE_NOTADB", 26)):
            return False
        return True
    except sqlite3.DatabaseError as e:
        msg = str(e).lower()
        if "not a database" in msg or "malformed" in msg or "corrupt" in msg:
            return False
        return True
    except OSError:
        return True
    finally:
        if conn is not None:
            try:
                conn.execute("PRAGMA locking_mode=NORMAL;")
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass


def _cleanup_stale_backup_temps_unlocked(
    db_path: Path,
    *,
    backups_dir: Path | None = None,
    min_age_seconds: float = 300.0,
) -> list[Path]:
    """在已持独占维护锁且无未完成 Journal 的前提下，仅清理可证明属于 PeakTome 的陈旧残留临时文件。"""
    if min_age_seconds < 0:
        raise ValueError("min_age_seconds 不能为负数")

    now = time.time()
    bdir = backups_dir or (db_path.parent / "backups")
    cleaned: list[Path] = []

    scan_specs: list[tuple[Path, bool]] = [(db_path.parent, False)]
    if not _same_path(bdir, db_path.parent):
        scan_specs.append((bdir, True))
    else:
        scan_specs = [(db_path.parent, True)]

    for scan_dir, allow_bak_tmp in scan_specs:
        if not scan_dir.exists() or not scan_dir.is_dir() or scan_dir.is_symlink():
            continue
        dir_changed = False
        bak_groups: dict[str, list[tuple[Path, float]]] = {}

        with os.scandir(scan_dir) as it:
            for entry in it:
                if entry.is_symlink():
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue

                name = entry.name
                p = Path(entry.path)
                if _RE_JSON_TMP.match(name):
                    if now - st.st_mtime >= min_age_seconds:
                        try:
                            p.unlink()
                            cleaned.append(p)
                            dir_changed = True
                        except OSError as e:
                            log.warning("清理残留 JSON 临时文件失败: %s (%s)", p.name, e)
                elif allow_bak_tmp and _RE_BAK_TMP.match(name):
                    base_name = name[:-4] if name.endswith(("-wal", "-shm")) else name
                    bak_groups.setdefault(base_name, []).append((p, st.st_mtime))

        for base_name, members in bak_groups.items():
            # 同一临时备份组的全部文件均须达到最小陈旧阈值
            if any(now - mtime < min_age_seconds for _, mtime in members):
                continue
            base_path = scan_dir / base_name
            if base_path.exists() and _is_sqlite_temp_in_use(base_path):
                continue
            # 按 -shm -> -wal -> .tmp.db 顺序清理
            ordered = sorted(
                (p for p, _ in members),
                key=lambda x: 0 if x.name.endswith("-shm") else (1 if x.name.endswith("-wal") else 2),
            )
            for p in ordered:
                if not p.exists():
                    # SQLite 连接关闭时可能已自动回收空的临时 -wal/-shm
                    cleaned.append(p)
                    dir_changed = True
                    continue
                try:
                    p.unlink()
                    cleaned.append(p)
                    dir_changed = True
                except OSError as e:
                    log.warning("清理残留备份临时文件失败: %s (%s)", p.name, e)

        if dir_changed:
            try:
                _fsync_dir(scan_dir)
            except OSError as e:
                log.warning("清理残留临时文件后目录同步失败: %s (%s)", scan_dir, e)

    return sorted(cleaned)


def cleanup_stale_backup_temps(
    db_path: Path,
    *,
    backups_dir: Path | None = None,
    min_age_seconds: float = 300.0,
) -> list[Path]:
    """安全清理可证明属于 PeakTome 的陈旧备份/JSON 临时文件。

    安全边界：
    1. 必须获取目标数据库的独占内核维护锁，确保当前没有任何活跃的 PeakTome 备份/读写/恢复进程。
    2. 必须通过 Restore Journal 前置守卫，绝不触碰未完成恢复现场或 .peaktome_prev_* / .peaktome_restore_*。
    3. 不使用宽泛 glob，仅用严格锚定正则精确匹配 `.peaktome_bak_<12hex>.tmp.db[-wal|-shm]` 与 `.peaktome_json_<id>.tmp`。
    4. 仅扫描该数据库自身目录与归属 backups 目录，绝不删除正式 `.db`、`.meta.json`、`.corrupt_evidence` 或 `.evidence.json`。
    5. 结合最小陈旧时间阈值与非阻塞 SQLite 独占锁探测，确保绝不误删活跃临时文件。
    """
    with DatabaseMaintenanceLock(db_path, operation="cleanup_temps", mode="exclusive"):
        assert_no_incomplete_restore(db_path)
        return _cleanup_stale_backup_temps_unlocked(
            db_path,
            backups_dir=backups_dir,
            min_age_seconds=min_age_seconds,
        )


def _classify_sqlite_probe_exception(e: Exception) -> bool:
    """精确区分 SQLite 独占性探测异常的 5 类原因。

    仅在能够确证为「数据库文件本身损坏（且非锁冲突/非 I/O 故障/非无法打开）」时返回 False；
    其余任何锁冲突、文件系统 I/O 错误、无法打开或未知错误一律 fail closed 抛出异常。
    """
    raw_code = getattr(e, "sqlite_errorcode", None)
    base_code = (raw_code & 0xFF) if isinstance(raw_code, int) else None
    msg = str(e).lower()

    # 1. 锁冲突 -> RestoreLockError
    if base_code in (
        getattr(sqlite3, "SQLITE_BUSY", 5),
        getattr(sqlite3, "SQLITE_LOCKED", 6),
    ) or any(tok in msg for tok in ("database is locked", "table is locked", "schema is locked", "locked", "busy")):
        raise RestoreLockError(
            f"数据库当前正被其他进程或外部 SQLite 连接占用({e})，无法确认安全替换条件；"
            f"请先停止所有 PeakTome 进程并关闭外部 SQLite 工具后再恢复。"
        ) from e

    # 3. 普通文件系统 I/O / 权限 / 磁盘满 / 只读错误 -> RestoreError (fail closed)
    if isinstance(e, OSError) or base_code in (
        getattr(sqlite3, "SQLITE_IOERR", 10),
        getattr(sqlite3, "SQLITE_FULL", 13),
        getattr(sqlite3, "SQLITE_PERM", 3),
        getattr(sqlite3, "SQLITE_READONLY", 8),
    ) or any(
        tok in msg
        for tok in (
            "disk i/o error",
            "i/o error",
            "ioerr",
            "database or disk is full",
            "disk full",
            "readonly database",
            "permission denied",
            "access denied",
        )
    ):
        raise RestoreError(
            f"探测目标数据库时发生文件系统 I/O 或权限错误({e})，无法证明安全恢复条件，已拒绝恢复。"
        ) from e

    # 4. 数据库无法打开 / 内存不足 -> RestoreError (fail closed)
    if base_code in (
        getattr(sqlite3, "SQLITE_CANTOPEN", 14),
        getattr(sqlite3, "SQLITE_NOMEM", 7),
    ) or any(tok in msg for tok in ("unable to open database file", "cannot open", "cantopen", "out of memory")):
        raise RestoreError(
            f"目标数据库无法打开({e})，无法证明独占性与安全替换条件，已拒绝恢复。"
        ) from e

    # 2. 确证数据库损坏 -> 允许降级保存现场证据副本后恢复
    if isinstance(e, sqlite3.DatabaseError) and (
        base_code in (
            getattr(sqlite3, "SQLITE_CORRUPT", 11),
            getattr(sqlite3, "SQLITE_NOTADB", 26),
        )
        or any(
            tok in msg
            for tok in (
                "file is not a database",
                "database disk image is malformed",
                "malformed",
                "corrupt",
            )
        )
    ):
        return False

    # 5. 未知错误 -> 绝不假定为数据库损坏，严格 fail closed
    raise RestoreError(
        f"探测目标数据库独占性时发生未知错误({type(e).__name__}: {e})，无法证明安全恢复条件，已拒绝恢复。"
    ) from e


def _assert_db_exclusive_usable(target_db_path: Path) -> tuple[bool, int | None]:
    """跨平台探测目标 SQLite 是否存在活跃外部读写连接并检查健康状态。

    严格区分 5 类异常：
    1. 锁或共享冲突 -> 抛 RestoreLockError。
    2. 确证数据库损坏或 Schema 不兼容 -> 返回 (False, None)（允许降级保留现场证据副本并恢复）。
    3. 文件系统 I/O 或权限错误 -> 抛 RestoreError（fail closed）。
    4. 数据库无法打开或非普通文件 -> 抛 RestoreError（fail closed）。
    5. 未知异常 -> 抛 RestoreError（fail closed）。
    """
    try:
        st = target_db_path.stat()
    except FileNotFoundError:
        return False, None
    except OSError as e:
        if e.errno in (errno.EACCES, errno.EPERM) or getattr(e, "winerror", None) in (32, 33):
            raise RestoreLockError(
                f"目标数据库正被其他进程独占或拒绝访问({e})，无法确认安全替换条件，已拒绝恢复。"
            ) from e
        raise RestoreError(
            f"无法读取目标数据库文件状态（文件系统 I/O 错误: {e}），无法证明安全恢复条件，已拒绝恢复。"
        ) from e

    if not stat.S_ISREG(st.st_mode):
        raise RestoreError(f"目标数据库路径不是普通文件({target_db_path})，无法安全恢复。")

    # 先只读校验 16 字节 SQLite 文件头，避免对非 SQLite 损坏文件调用 sqlite3.connect 破坏伴生 WAL/SHM 现场
    try:
        with target_db_path.open("rb") as f:
            header = f.read(16)
    except OSError as e:
        if e.errno in (errno.EACCES, errno.EPERM) or getattr(e, "winerror", None) in (32, 33):
            raise RestoreLockError(
                f"目标数据库文件正被其他进程锁定或拒绝访问({e})，无法确认安全替换条件，已拒绝恢复。"
            ) from e
        raise RestoreError(
            f"读取目标数据库文件头时发生文件系统 I/O 错误({e})，无法证明安全恢复条件，已拒绝恢复。"
        ) from e
    if len(header) < 16 or header != _SQLITE_MAGIC:
        return False, None

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(target_db_path), timeout=0.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=0;")
        conn.execute("PRAGMA locking_mode=EXCLUSIVE;")
        conn.execute("BEGIN EXCLUSIVE;")
        conn.execute("ROLLBACK;")

        jm_row = conn.execute("PRAGMA journal_mode;").fetchone()
        jm = str(jm_row[0]).lower() if jm_row else ""
        if jm == "wal":
            ckpt = conn.execute("PRAGMA wal_checkpoint(TRUNCATE);").fetchone()
            if ckpt is not None and int(ckpt[0]) != 0:
                raise RestoreLockError(
                    "检测到 SQLite WAL 存在未释放的外部读取或检查点占用（wal_checkpoint busy != 0），"
                    "请先关闭所有外部 SQLite 工具后再恢复。"
                )

        try:
            _, _, item_count = _inspect_sqlite_connection(conn)
            return True, item_count
        except (BackupIntegrityError, SchemaCompatibilityError):
            return False, None
    except RestoreError:
        raise
    except Exception as e:
        _classify_sqlite_probe_exception(e)
        return False, None
    finally:
        if conn is not None:
            try:
                conn.execute("PRAGMA locking_mode=NORMAL;")
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass


def _create_raw_safety_copy(target_db_path: Path, safety_dir: Path, *, reason: str) -> Path:
    """当原库损坏无法执行 Online Backup 时，保存明确标注非一致性备份的现场证据副本与 .evidence.json。"""
    safety_dir.mkdir(parents=True, exist_ok=True)
    raw_name = _generate_backup_filename(
        target_db_path.stem,
        prefix=f"pre_restore_raw_{target_db_path.stem}",
        suffix=_CORRUPT_EVIDENCE_SUFFIX,
    )
    raw_dst = safety_dir / raw_name
    _copy_file_with_fsync(target_db_path, raw_dst)

    sidecar_status: dict[str, dict[str, Any]] = {}
    copy_errors: list[str] = []
    for label, src_side, dst_side in (
        ("wal", _wal_path(target_db_path), Path(f"{raw_dst}.wal_evidence")),
        ("shm", _shm_path(target_db_path), Path(f"{raw_dst}.shm_evidence")),
    ):
        if not src_side.exists():
            sidecar_status[label] = {"present": False, "copied": False, "filename": "", "error": ""}
            continue
        try:
            _copy_file_with_fsync(src_side, dst_side)
            sidecar_status[label] = {
                "present": True,
                "copied": True,
                "filename": dst_side.name,
                "error": "",
            }
        except OSError as e:
            log.error("复制损坏数据库伴生 %s 现场证据失败(%s): %s", label.upper(), src_side.name, e)
            sidecar_status[label] = {
                "present": True,
                "copied": False,
                "filename": dst_side.name,
                "error": str(e),
            }
            copy_errors.append(f"{label.upper()}({src_side.name}): {e}")

    ev_meta_path = corrupt_evidence_meta_path(raw_dst)
    evidence_payload = {
        "evidence_format_version": BACKUP_FORMAT_VERSION,
        "consistent_backup": False,
        "reason": reason,
        "created_at": _now_iso(),
        "source_db_name": target_db_path.name,
        "files": {
            "db": {"present": True, "copied": True, "filename": raw_dst.name, "error": ""},
            "wal": sidecar_status["wal"],
            "shm": sidecar_status["shm"],
        },
    }
    _atomic_write_json(ev_meta_path, evidence_payload)

    if copy_errors:
        err = RestoreError(
            f"保存损坏数据库伴生 WAL/SHM 现场证据失败({'; '.join(copy_errors)})；"
            f"已记录证据清单于 {ev_meta_path}，已中止恢复以防丢失原始现场。"
        )
        err.evidence_meta_path = ev_meta_path  # type: ignore[attr-defined]
        raise err
    return raw_dst


def _create_pre_restore_safety_backup(
    target_db_path: Path,
    safety_dir: Path,
    *,
    original_db_was_healthy: bool = True,
) -> Path:
    """恢复前强制保护当前正式数据库（在已持恢复独占锁前提下，优先 Online Backup，原库损坏时降级现场证据副本）。"""
    if not original_db_was_healthy:
        log.warning("原数据库已损坏或 Schema 不兼容，跳过 Online Backup 直接保留现场证据副本: %s", target_db_path.name)
        return _create_raw_safety_copy(
            target_db_path,
            safety_dir,
            reason="原数据库损坏或未通过完整性/Schema 预检，无法执行 Online Backup",
        )
    try:
        res = _backup_database_core(
            target_db_path,
            backups_dir=safety_dir,
            prefix=f"pre_restore_{target_db_path.stem}",
        )
        return res.backup_path
    except BackupMetadataError as e:
        log.warning("恢复前安全备份的 .meta.json 写入失败，但 .db 已保留: %s", e.backup_path)
        return e.backup_path
    except (BackupIntegrityError, SchemaCompatibilityError, BackupError) as e:
        log.warning("原数据库无法执行 Online Backup（可能已损坏: %s），降级保留现场证据副本", e)
        return _create_raw_safety_copy(target_db_path, safety_dir, reason=str(e))


def _rollback_journal_files(journal: dict[str, Any], target_db_path: Path) -> None:
    """按 Restore Journal 与真实磁盘文件状态逐项证明归属并执行安全回滚。

    核心不变量：
    - 绝不因 prev_db 存在就无条件删除正式路径上的 WAL/SHM。
    - 仅在能严格证明正式路径上的 WAL/SHM 属于新数据库（新库已替换且原始 WAL/SHM 已有备份或原本不存在）时才允许清理。
    - 任何文件状态与 Journal 阶段矛盾或归属不明确的情况，均 fail closed 保留现场并抛 RestoreError。
    """
    stage = str(journal["stage"])
    had_existing_db = bool(journal["had_existing_db"])
    had_existing_wal = journal.get("had_existing_wal")
    had_existing_shm = journal.get("had_existing_shm")

    prev_db = Path(journal["prev_db"]) if journal.get("prev_db") else None
    prev_wal = Path(journal["prev_wal"]) if journal.get("prev_wal") else None
    prev_shm = Path(journal["prev_shm"]) if journal.get("prev_shm") else None
    staged_db = Path(journal["staged_db"]) if journal.get("staged_db") else None
    staged_sha256 = str(journal.get("staged_sha256") or "")
    orig_db_sha256 = str(journal.get("original_db_sha256") or "")
    orig_wal_sha256 = str(journal.get("original_wal_sha256") or "")
    orig_shm_sha256 = str(journal.get("original_shm_sha256") or "")

    live_db = target_db_path
    live_wal = _wal_path(target_db_path)
    live_shm = _shm_path(target_db_path)

    live_db_ex = live_db.exists()
    live_wal_ex = live_wal.exists()
    live_shm_ex = live_shm.exists()
    prev_db_ex = bool(prev_db and prev_db.exists())
    prev_wal_ex = bool(prev_wal and prev_wal.exists())
    prev_shm_ex = bool(prev_shm and prev_shm.exists())
    staged_ex = bool(staged_db and staged_db.exists())

    # 0) 幂等重入检测：若上一次回滚在中途（prev_db 已归位到 live_db 后）因 fsync 错误或强杀中断，通过原库 SHA-256 严格证明
    already_restored_main_db = (
        had_existing_db
        and not prev_db_ex
        and live_db_ex
        and bool(orig_db_sha256)
        and _sha256_file(live_db).lower() == orig_db_sha256.lower()
    )

    # 1) 判定新数据库是否已经替换到正式路径
    new_db_swapped_in = False
    if stage == "swapped_new":
        if staged_ex:
            raise RestoreError(
                "Restore Journal 阶段为 swapped_new，但暂存新库文件仍然存在，文件状态矛盾，已保留现场并拒绝自动回滚。"
            )
        new_db_swapped_in = not already_restored_main_db
    elif stage == "moved_old":
        if staged_ex:
            if live_db_ex and not already_restored_main_db:
                raise RestoreError(
                    "Restore Journal 阶段为 moved_old 且暂存新库未移动，但正式路径存在未知数据库文件，已保留现场并拒绝自动回滚。"
                )
            new_db_swapped_in = False
        elif live_db_ex:
            if already_restored_main_db:
                new_db_swapped_in = False
            else:
                # 中断窗口：os.replace(staged_db, live_db) 已执行，但 Journal 尚未推进到 swapped_new
                if not staged_sha256:
                    raise RestoreError(
                        "Restore Journal 阶段为 moved_old 且正式路径存在数据库，但缺少 staged_sha256 无法证明归属，已保留现场并拒绝自动清理。"
                    )
                actual_live_sha = _sha256_file(live_db)
                if actual_live_sha.lower() != staged_sha256.lower():
                    raise RestoreError(
                        "Restore Journal 阶段为 moved_old，正式路径数据库的 SHA-256 与暂存新库不一致，无法确认归属，已保留现场并拒绝覆盖。"
                    )
                new_db_swapped_in = True
        else:
            if staged_db is not None and not prev_db_ex:
                raise RestoreError(
                    "Restore Journal 阶段为 moved_old，但暂存新库与正式数据库均不存在，状态异常，已保留现场。"
                )
            if staged_db is not None and prev_db_ex:
                raise RestoreError(
                    "Restore Journal 阶段为 moved_old，但暂存新库与正式数据库均不存在，状态异常，已保留现场。"
                )
            new_db_swapped_in = False
    elif stage == "prepared":
        if prev_db_ex and live_db_ex:
            raise RestoreError(
                "Restore Journal 阶段为 prepared，但正式数据库与旧库备份同时存在，状态矛盾，已保留现场并拒绝自动回滚。"
            )
        if prev_wal_ex and live_wal_ex:
            raise RestoreError(
                "Restore Journal 阶段为 prepared，但正式 WAL 与旧 WAL 备份同时存在，状态矛盾，已保留现场并拒绝自动回滚。"
            )
        if prev_shm_ex and live_shm_ex:
            raise RestoreError(
                "Restore Journal 阶段为 prepared，但正式 SHM 与旧 SHM 备份同时存在，状态矛盾，已保留现场并拒绝自动回滚。"
            )
        new_db_swapped_in = False
    else:
        raise RestoreError(f"回滚不接受的 Journal 阶段: {stage!r}")

    # 2) 校验主 DB 回滚前提
    if had_existing_db:
        if new_db_swapped_in:
            if not prev_db_ex:
                raise RestoreError(
                    "原数据库存在且新库已替换，但旧数据库备份文件(prev_db)缺失，无法安全回滚，已保留现场。"
                )
        else:
            if prev_db_ex and live_db_ex:
                raise RestoreError("正式数据库与旧数据库备份同时存在且归属不明，已保留现场并拒绝自动回滚。")
            if not prev_db_ex and not live_db_ex:
                raise RestoreError("原数据库与旧数据库备份均缺失，无法恢复原库，已保留现场。")
    else:
        if prev_db_ex:
            raise RestoreError("Journal 记录原数据库不存在，但磁盘存在 prev_db，状态矛盾，已保留现场。")

    # 3) 逐个校验 WAL 与 SHM 归属证明，绝不误删原始 WAL/SHM
    proven_new_sidecars: list[Path] = []
    for label, live_side, live_ex, prev_ex, had_orig, orig_side_sha in (
        ("WAL", live_wal, live_wal_ex, prev_wal_ex, had_existing_wal, orig_wal_sha256),
        ("SHM", live_shm, live_shm_ex, prev_shm_ex, had_existing_shm, orig_shm_sha256),
    ):
        if not live_ex:
            continue
        if new_db_swapped_in:
            if prev_ex or had_orig is False:
                proven_new_sidecars.append(live_side)
            else:
                raise RestoreError(
                    f"无法证明正式路径上的 {label} 文件属于新数据库（prev_{label.lower()} 不存在且不能排除原 {label} 残留），"
                    f"已保留现场并拒绝自动清理。"
                )
        elif already_restored_main_db:
            if prev_ex:
                # 上次回滚已归位主 DB 但尚未归位伴生文件，若正式路径仍有残留新伴生文件且 prev_ex 存在，安全清理后由下方归位 prev_side
                proven_new_sidecars.append(live_side)
            elif had_orig is False:
                # 原库本无伴生文件，当前残留伴生文件必属新库，安全清理
                proven_new_sidecars.append(live_side)
            elif had_orig is True and orig_side_sha and _sha256_file(live_side).lower() == orig_side_sha.lower():
                # 伴生文件也已在上次回滚中归位并通过哈希确认，保留不动
                pass
            else:
                raise RestoreError(
                    f"回滚重入时无法确认正式路径 {label} 文件归属，已保留现场并拒绝自动清理。"
                )
        else:
            if prev_ex:
                raise RestoreError(
                    f"新库尚未替换但正式 {label} 与旧 {label} 备份同时存在，状态矛盾，已保留现场并拒绝自动清理。"
                )
            # 新库未替换且无 prev_side：正式路径上的 WAL/SHM 属于原数据库，绝不删除！

    # 4) 执行原子归位与父目录 fsync
    parent_dir = target_db_path.parent
    for new_side in proven_new_sidecars:
        if new_side.exists():
            new_side.unlink()
            _fsync_dir(parent_dir)

    if new_db_swapped_in:
        if had_existing_db:
            assert prev_db is not None
            os.replace(prev_db, live_db)
            _fsync_dir(parent_dir)
        else:
            if live_db.exists():
                live_db.unlink()
                _fsync_dir(parent_dir)
    else:
        if had_existing_db and prev_db_ex:
            assert prev_db is not None
            os.replace(prev_db, live_db)
            _fsync_dir(parent_dir)

    # 无论 prev_db 是否移动，只要 prev_wal / prev_shm 存在就完整归位
    if prev_wal_ex:
        assert prev_wal is not None
        os.replace(prev_wal, live_wal)
        _fsync_dir(parent_dir)
    if prev_shm_ex:
        assert prev_shm is not None
        os.replace(prev_shm, live_shm)
        _fsync_dir(parent_dir)

    if staged_ex and staged_db is not None:
        _cleanup_sqlite_sidecars(staged_db)
        try:
            staged_db.unlink()
            _fsync_dir(parent_dir)
        except OSError as e:
            log.warning("清理暂存新库文件失败: %s (%s)", staged_db.name, e)


def _verify_post_rollback(journal: dict[str, Any], target_db_path: Path) -> None:
    """回滚完成后强制验证数据库完整性、Schema 与关键数据行数，通过后才允许清理 Journal。"""
    had_existing_db = bool(journal["had_existing_db"])
    if not had_existing_db:
        if target_db_path.exists():
            raise RestoreError("回滚后正式路径仍存在多余数据库文件，验证未通过，已保留 Journal。")
        return

    if not target_db_path.exists():
        raise RestoreError("回滚后正式数据库文件缺失，验证未通过，已保留 Journal。")

    original_healthy = journal.get("original_db_was_healthy", True)
    if original_healthy is False:
        return

    try:
        _, _, actual_count = _verify_sqlite_file_readonly(target_db_path)
    except (BackupIntegrityError, SchemaCompatibilityError, BackupError) as e:
        raise RestoreError(
            f"回滚后数据库完整性/Schema 验证未通过({e})，已保留 Restore Journal 与现场供人工核查。"
        ) from e

    expected_orig = journal.get("original_item_count")
    if isinstance(expected_orig, int) and actual_count != expected_orig:
        raise RestoreError(
            f"回滚后关键数据行数与 Journal 记录不一致（期望 {expected_orig}，实际 {actual_count}），"
            f"已保留 Restore Journal 供人工核查。"
        )


def _rollback_and_verify_journal(
    journal: dict[str, Any],
    target_db_path: Path,
    jpath: Path,
) -> dict[str, Any]:
    """在已持恢复独占锁前提下处理未完成 Journal，并仅在验证通过后清理 Journal。"""
    stage = str(journal["stage"])
    parent_dir = target_db_path.parent

    if stage == "verified":
        # 已完成验证但清理阶段中断：仍须再次核验正式库健康后再删 prev_* 与 Journal
        if not target_db_path.exists():
            raise RestoreError("Journal 阶段为 verified 但正式数据库缺失，已保留现场与 Journal。")
        try:
            _, _, actual_count = _verify_sqlite_file_readonly(target_db_path)
        except (BackupIntegrityError, SchemaCompatibilityError, BackupError) as e:
            raise RestoreError(f"verified 阶段收尾前核验正式库失败({e})，已保留现场与 Journal。") from e
        expected_new = journal.get("expected_item_count")
        if isinstance(expected_new, int) and actual_count != expected_new:
            raise RestoreError(
                f"verified 阶段收尾前核验行数不匹配（期望 {expected_new}，实际 {actual_count}），已保留 Journal。"
            )
        for key in ("prev_db", "prev_wal", "prev_shm", "staged_db"):
            raw = journal.get(key)
            if raw:
                p = Path(raw)
                if p.exists():
                    try:
                        p.unlink()
                    except OSError as e:
                        log.warning("verified 阶段清理临时文件失败: %s (%s)", p.name, e)
        try:
            jpath.unlink(missing_ok=True)
            _fsync_dir(parent_dir)
        except OSError as e:
            raise RestoreError(f"verified 阶段清理 Restore Journal 或目录同步失败({jpath.name}): {e}") from e
        return {"action": "finalized_cleanup", "previous_stage": stage, "target_db": str(target_db_path)}

    try:
        _rollback_journal_files(journal, target_db_path)
    except OSError as e:
        raise RestoreError(f"处理未完成 Restore Journal（阶段={stage}）回滚失败: {e}") from e

    _verify_post_rollback(journal, target_db_path)

    try:
        jpath.unlink(missing_ok=True)
        _fsync_dir(parent_dir)
    except OSError as e:
        raise RestoreError(f"回滚已验证通过但清理 Restore Journal 或目录同步失败({jpath.name}): {e}") from e
    return {"action": "rolled_back", "previous_stage": stage, "target_db": str(target_db_path)}


def _recover_incomplete_restore_unlocked(target_db_path: Path) -> dict[str, Any] | None:
    jpath = restore_journal_path(target_db_path)
    if not jpath.exists() and not jpath.is_symlink():
        return None
    _assert_target_not_symlink(target_db_path)
    journal = _load_and_validate_journal(jpath, target_db_path)
    result = _rollback_and_verify_journal(journal, target_db_path, jpath)
    default_backups_dir = target_db_path.parent / "backups"
    try:
        _cleanup_stale_backup_temps_unlocked(
            target_db_path,
            backups_dir=default_backups_dir,
            min_age_seconds=300.0,
        )
    except Exception as clean_err:
        log.warning("recover-restore 完成后清理默认备份目录陈旧临时文件失败（不影响已完成恢复）: %s", clean_err)
    return result


def recover_incomplete_restore(target_db_path: Path) -> dict[str, Any] | None:
    """在独占维护锁保护下检查并处理未完成的 Restore Journal（验证通过后才清理 Journal）。"""
    jpath = restore_journal_path(target_db_path)
    if not jpath.exists() and not jpath.is_symlink():
        return None
    _assert_target_not_symlink(target_db_path)
    with DatabaseMaintenanceLock(target_db_path, operation="recover", mode="exclusive"):
        return _recover_incomplete_restore_unlocked(target_db_path)


def _move_live_db_aside(
    target_db_path: Path,
    prev_db: Path,
    prev_wal: Path,
    prev_shm: Path,
    *,
    _sync_hook: Callable[[str], None] | None = None,
) -> None:
    """按 SHM -> WAL -> 主 DB 顺序原子移走旧库文件，并在每步执行父目录 fsync。

    为什么先移 SHM、再移 WAL、最后移主 DB：
    - 若在中途被强杀，主 DB 仍留在正式路径，回滚只需将已移走的 prev_wal / prev_shm 原样归位；
    - 即使发生异常部分移动，也绝不会留下「主 DB 已移走、原始 WAL 暴露在正式路径被误判为新 WAL 删除」的风险。
    """
    parent_dir = target_db_path.parent
    moved: list[tuple[Path, Path]] = []
    steps = [
        (_shm_path(target_db_path), prev_shm, "after_move_shm"),
        (_wal_path(target_db_path), prev_wal, "after_move_wal"),
        (target_db_path, prev_db, "after_move_db"),
    ]
    try:
        for src, dst, hook_name in steps:
            if src.exists():
                os.replace(src, dst)
                moved.append((src, dst))
                _fsync_dir(parent_dir)
                if _sync_hook is not None:
                    _sync_hook(hook_name)
    except OSError as e:
        for src, dst in reversed(moved):
            if dst.exists():
                try:
                    os.replace(dst, src)
                    _fsync_dir(parent_dir)
                except OSError:
                    pass
        raise RestoreLockError(
            f"无法安全移走当前数据库文件（可能正被其他进程占用）: {e}；原数据库已保持不变。"
        ) from e


def _assert_target_not_symlink(target_db_path: Path) -> None:
    for label, p in (
        ("目标数据库", target_db_path),
        ("目标 WAL", _wal_path(target_db_path)),
        ("目标 SHM", _shm_path(target_db_path)),
        ("Restore Journal", restore_journal_path(target_db_path)),
    ):
        if p.is_symlink():
            raise RestoreError(f"{label}路径为符号链接({p})，拒绝恢复以防意外覆盖链接目标。")


def restore_database(
    backup_path: Path,
    target_db_path: Path,
    *,
    safety_backup_dir: Path | None = None,
    confirm: bool = False,
    _sync_hook: Callable[[str], None] | None = None,
) -> RestoreResult:
    """验证并安全恢复 SQLite 数据库。

    - confirm=False：仅执行只读预检（不触碰正式数据库）；若存在损坏 Journal 则 fail closed。
    - confirm=True：获取独占内核维护锁 -> 检查并验证回滚未完成 Journal -> 探测 SQLite 独占性 ->
      暂存并校验备份 -> 保护现有库 -> 原子写入 Restore Journal -> 按 SHM->WAL->DB 顺序移走旧库 ->
      原子替换新库并 fsync -> 恢复后完整性/Schema/行数验证 -> 清理临时文件与 Journal。
    """
    _assert_target_not_symlink(target_db_path)

    if _paths_conflict_with_db(backup_path, target_db_path):
        raise RestoreError(f"备份文件路径不能与目标数据库或其 WAL/SHM 文件相同: {backup_path}")

    # 1) 恢复前只读校验备份（不触碰正式数据库）
    ver = verify_backup(backup_path)
    if not confirm:
        # 预检阶段也校验已存在的 Journal 是否损坏，损坏时立即 fail closed
        jpath_preview = restore_journal_path(target_db_path)
        if jpath_preview.exists() or jpath_preview.is_symlink():
            _load_and_validate_journal(jpath_preview, target_db_path)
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

    # 2) 获取独占内核维护锁
    with DatabaseMaintenanceLock(target_db_path, operation="restore", mode="exclusive"):
        _assert_target_not_symlink(target_db_path)

        # 3) 启动恢复前检查未完成的 Restore Journal（优先安全回滚并验证）
        recovered_info = _recover_incomplete_restore_unlocked(target_db_path)
        recovered_journal = recovered_info is not None

        # 4) 跨平台 SQLite 独占性探测 + 原库健康状态与行数基线采集
        original_db_was_healthy, original_item_count = _assert_db_exclusive_usable(target_db_path)

        # 5) 将备份暂存至目标同目录临时文件并二次验证，确保同文件系统原子 os.replace 可行
        run_tag = secrets.token_hex(6)
        staged_db = target_db_path.parent / f".peaktome_restore_{run_tag}.tmp.db"
        prev_db = target_db_path.parent / f".peaktome_prev_{run_tag}.db"
        prev_wal = target_db_path.parent / f".peaktome_prev_{run_tag}.db-wal"
        prev_shm = target_db_path.parent / f".peaktome_prev_{run_tag}.db-shm"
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
                safety_backup_path = _create_pre_restore_safety_backup(
                    target_db_path,
                    safety_dir,
                    original_db_was_healthy=original_db_was_healthy,
                )
            except Exception as e:
                try:
                    staged_db.unlink(missing_ok=True)
                except OSError:
                    pass
                wrap_err = RestoreError(f"恢复前保护当前数据库失败，已中止恢复: {e}")
                if hasattr(e, "evidence_meta_path"):
                    wrap_err.evidence_meta_path = getattr(e, "evidence_meta_path")  # type: ignore[attr-defined]
                raise wrap_err from e
        else:
            # 原主库不存在但存在孤立 WAL/SHM 时拒绝盲目覆盖
            if _wal_path(target_db_path).exists() or _shm_path(target_db_path).exists():
                try:
                    staged_db.unlink(missing_ok=True)
                except OSError:
                    pass
                raise RestoreError("目标主数据库不存在但发现孤立的 WAL/SHM 文件，状态不明，已拒绝恢复。")

        # 6.5) 备份拷贝期间可能耗时数百毫秒，移动文件前再次执行快速非阻塞独占性复核以收敛外部介入窗口
        if had_existing_db and original_db_was_healthy:
            _assert_db_exclusive_usable(target_db_path)

        # 7) 在移动任何正式数据库文件之前，记录真实存在的 WAL/SHM 与原文件 SHA-256 并原子写入 Restore Journal (stage="prepared")
        had_existing_wal = _wal_path(target_db_path).exists()
        had_existing_shm = _shm_path(target_db_path).exists()
        orig_db_sha = _sha256_file(target_db_path) if had_existing_db else ""
        orig_wal_sha = _sha256_file(_wal_path(target_db_path)) if had_existing_wal else ""
        orig_shm_sha = _sha256_file(_shm_path(target_db_path)) if had_existing_shm else ""
        journal_data: dict[str, Any] = {
            "version": BACKUP_FORMAT_VERSION,
            "stage": "prepared",
            "pid": os.getpid(),
            "started_at": _now_iso(),
            "updated_at": _now_iso(),
            "target_db": str(target_db_path.resolve(strict=False)),
            "had_existing_db": had_existing_db,
            "had_existing_wal": had_existing_wal,
            "had_existing_shm": had_existing_shm,
            "original_db_was_healthy": original_db_was_healthy,
            "original_item_count": original_item_count,
            "original_db_sha256": orig_db_sha,
            "original_wal_sha256": orig_wal_sha,
            "original_shm_sha256": orig_shm_sha,
            "prev_db": str(prev_db.resolve(strict=False)),
            "prev_wal": str(prev_wal.resolve(strict=False)),
            "prev_shm": str(prev_shm.resolve(strict=False)),
            "staged_db": str(staged_db.resolve(strict=False)),
            "staged_sha256": staged_ver.sha256,
            "safety_backup": str(safety_backup_path.resolve(strict=False)) if safety_backup_path else "",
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
            # 尚未移动任何正式库文件；若临时 Journal 已替换但目录 fsync 失败，优先尝试清理以免无故锁库
            try:
                jpath.unlink(missing_ok=True)
            except OSError:
                pass
            raise RestoreError(f"写入 Restore Journal 失败，已中止恢复: {e}") from e

        if _sync_hook is not None:
            _sync_hook("prepared")

        def _update_journal(stage: str) -> None:
            next_data = {**journal_data, "stage": stage, "updated_at": _now_iso()}
            _atomic_write_json(jpath, next_data)
            journal_data.update(next_data)

        try:
            # 8) 按 SHM -> WAL -> 主 DB 顺序移走旧数据库文件（每步均 fsync 父目录），完成后再推进 Journal
            if had_existing_db:
                _move_live_db_aside(
                    target_db_path,
                    prev_db,
                    prev_wal,
                    prev_shm,
                    _sync_hook=_sync_hook,
                )
            _update_journal("moved_old")
            if _sync_hook is not None:
                _sync_hook("moved_old")

            # 9) 原子替换为新库 + 父目录 fsync，持久化完成后再推进 Journal 到 swapped_new
            os.replace(staged_db, target_db_path)
            _fsync_dir(target_db_path.parent)
            if _sync_hook is not None:
                _sync_hook("after_swap_before_journal")
            _update_journal("swapped_new")
            if _sync_hook is not None:
                _sync_hook("swapped_new")

            # 10) 恢复后强制自检（init_db 恢复 WAL/busy_timeout + integrity_check + Schema + 行数）
            post_conn = init_db(target_db_path, _allow_during_restore=True)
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
            # 若磁盘上 Journal 已经落入 verified（新库已自检通过，仅目录 fsync 报错），保留 verified Journal 交由 recover-restore 收尾
            disk_stage = ""
            try:
                if jpath.exists():
                    disk_stage = str(json.loads(jpath.read_text(encoding="utf-8")).get("stage") or "")
            except Exception:
                disk_stage = ""
            if disk_stage == "verified":
                raise RestoreError(
                    f"恢复新库已通过自检，但持久化 verified Journal 阶段时发生错误({e})；"
                    f"Restore Journal 已保留于 {jpath}，请执行 `peaktome recover-restore` 完成收尾清理。"
                ) from e

            # 进程内异常基于 Restore Journal 安全回滚，并强制通过回滚后验证才允许删除 Journal
            try:
                _rollback_and_verify_journal(journal_data, target_db_path, jpath)
            except Exception as rb_err:
                raise RestoreError(
                    f"恢复失败({e})且自动回滚/验证受阻({rb_err})；Restore Journal 已保留于 {jpath}"
                ) from e
            if isinstance(e, RestoreError):
                raise
            raise RestoreError(f"恢复失败并已自动回滚至原数据库: {e}") from e

        # 11) 全部校验通过后清理临时回滚文件与 Restore Journal（保留 pre_restore_* 安全备份）
        for p in (prev_db, prev_wal, prev_shm, staged_db):
            if p.exists():
                try:
                    p.unlink()
                except OSError as e:
                    log.warning("清理恢复临时文件失败: %s (%s)", p.name, e)
        try:
            jpath.unlink(missing_ok=True)
            _fsync_dir(target_db_path.parent)
        except OSError as e:
            raise RestoreError(
                f"恢复已成功验证但最终清理 Restore Journal 或同步目录失败({jpath.name}: {e})；"
                f"请执行 `peaktome recover-restore` 完成收尾清理。"
            ) from e

        # 仅当未显式指定外部目录或路径等于默认 backups 目录时，才在独占锁保护下自动清理陈旧临时文件
        default_backups_dir = target_db_path.parent / "backups"
        if safety_backup_dir is None or _same_path(safety_dir, default_backups_dir):
            try:
                _cleanup_stale_backup_temps_unlocked(
                    target_db_path,
                    backups_dir=default_backups_dir,
                    min_age_seconds=300.0,
                )
            except Exception as clean_err:
                log.warning("恢复后清理默认备份目录陈旧临时文件失败（不影响已完成恢复）: %s", clean_err)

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
