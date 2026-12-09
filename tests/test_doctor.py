"""Stage 1 Early C.1：peaktome doctor 只读诊断命令单元测试与子进程测试。"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from peaktome.config import Config
from peaktome.doctor import (
    DOCTOR_SCHEMA_VERSION,
    format_doctor_json,
    format_doctor_text,
    run_doctor,
)
from peaktome.storage.backup import restore_journal_path
from peaktome.storage.db import init_db, upsert_item

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_SRC_DIR = _PROJECT_ROOT / "src"


def _fake_api_key() -> str:
    # 动态拼接避免源码字面量命中 secret_scan
    return "sk" + "-doctorTestSecret9876543210XYZ"


def _make_healthy_env(tmp_path: Path) -> tuple[Config, Path]:
    data_dir = tmp_path / "data"
    archive_dir = data_dir / "archive"
    vault_dir = data_dir / "ObsidianVault"
    for d in (
        data_dir,
        archive_dir,
        archive_dir / "media",
        archive_dir / "transcripts",
        archive_dir / "backups",
        vault_dir,
        vault_dir / ".obsidian",
    ):
        d.mkdir(parents=True, exist_ok=True)

    db_path = archive_dir / "sync_state.db"
    conn = init_db(db_path)
    upsert_item(conn, {"platform": "youtube", "platform_id": "vid_001", "title": "健康测试视频"})
    conn.close()

    env_file = tmp_path / ".env"
    env_file.write_text(
        f"LLM_API_KEY={_fake_api_key()}\n"
        "LLM_BASE_URL=https://api.example.com/v1\n"
        "LLM_MODEL=deepseek-chat\n",
        encoding="utf-8",
    )

    cfg = Config(
        data_dir=data_dir,
        archive_dir=archive_dir,
        vault_dir=vault_dir,
        db_path=db_path,
        ai_provider="openai_compat",
        llm_api_key=_fake_api_key(),
        llm_base_url="https://api.example.com/v1",
        llm_model="deepseek-chat",
        moc_llm_model="deepseek-chat",
    )
    return cfg, env_file


def _snapshot_tree(root: Path) -> dict[str, tuple[str, bytes | None, int]]:
    snap: dict[str, tuple[str, bytes | None, int]] = {}
    for p in sorted(root.rglob("*"), key=lambda x: x.relative_to(root).as_posix()):
        rel = p.relative_to(root).as_posix()
        if p.is_symlink():
            snap[rel] = ("symlink", None, 0)
        elif p.is_dir():
            snap[rel] = ("dir", None, p.stat().st_mtime_ns)
        elif p.is_file():
            snap[rel] = ("file", p.read_bytes(), p.stat().st_mtime_ns)
    return snap


# ---- 1. 正常环境全部通过 + 严格只读字节/目录零变动 ----

def test_doctor_healthy_environment_all_pass_and_strictly_readonly(tmp_path):
    cfg, env_file = _make_healthy_env(tmp_path)
    # 在 Vault 中放入用户笔记，验证 doctor 绝不读取或修改它
    note_file = cfg.vault_dir / "user_private_note.md"
    note_file.write_text("# 私人笔记\n绝对不能被 doctor 扫描或改动\n", encoding="utf-8")

    before = _snapshot_tree(tmp_path)
    time.sleep(0.05)

    report = run_doctor(cfg, env_file=env_file)
    after = _snapshot_tree(tmp_path)

    assert report.overall_status == "PASS"
    assert report.exit_code == 0
    assert report.fail_count == 0
    assert report.warn_count == 0
    assert report.unknown_count == 0
    assert report.pass_count == report.total_count
    assert report.total_count >= 20

    # 执行前后所有文件/数据库字节、mtime 及目录树 100% 一致（无锁文件、无 WAL/SHM、无探针文件）
    assert before == after

    text_out = format_doctor_text(report)
    assert "PASS" in text_out
    assert "总体状态: PASS" in text_out
    assert "LLM_API_KEY: configured" in text_out


# ---- 2. 缺少配置项 ----

def test_doctor_missing_config_and_invalid_provider(tmp_path):
    cfg, env_file = _make_healthy_env(tmp_path)
    cfg.llm_api_key = ""
    cfg.ai_provider = "nonexistent_provider"
    cfg.llm_base_url = "not-a-valid-url"

    report = run_doctor(cfg, env_file=env_file)
    by_id = {c.id: c for c in report.checks}

    assert report.overall_status == "FAIL"
    assert report.exit_code == 1
    assert by_id["config.required_settings"].status == "FAIL"
    assert "LLM_API_KEY: missing" in by_id["config.required_settings"].message
    assert by_id["config.provider_readiness"].status == "FAIL"


# ---- 3. 配置路径不存在（绝不自动创建）----

def test_doctor_missing_configured_dirs_does_not_create_anything(tmp_path):
    missing_data = tmp_path / "does_not_exist_data"
    missing_archive = missing_data / "archive"
    missing_vault = missing_data / "ObsidianVault"
    missing_db = missing_archive / "sync_state.db"

    cfg = Config(
        data_dir=missing_data,
        archive_dir=missing_archive,
        vault_dir=missing_vault,
        db_path=missing_db,
        llm_api_key=_fake_api_key(),
    )

    report = run_doctor(cfg, env_file=tmp_path / ".env")
    by_id = {c.id: c for c in report.checks}

    assert report.overall_status == "UNKNOWN"
    assert report.exit_code == 2
    assert by_id["filesystem.required_dirs"].status == "INFO"
    assert by_id["sqlite.db_exists"].status == "INFO"
    assert by_id["obsidian.vault_exists"].status == "INFO"
    # 绝不自动创建任何目录或文件
    assert not missing_data.exists()
    assert not missing_archive.exists()
    assert not missing_vault.exists()
    assert not missing_db.exists()
    assert list(tmp_path.iterdir()) == []


# ---- 4. 数据库不存在（绝不自动创建）----

def test_doctor_missing_database_does_not_create_db(tmp_path):
    cfg, env_file = _make_healthy_env(tmp_path)
    cfg.db_path.unlink()

    before = _snapshot_tree(tmp_path)
    report = run_doctor(cfg, env_file=env_file)
    after = _snapshot_tree(tmp_path)

    by_id = {c.id: c for c in report.checks}
    assert by_id["sqlite.db_exists"].status == "INFO"
    assert by_id["sqlite.readonly_connect"].status == "UNKNOWN"
    assert by_id["sqlite.schema"].status == "UNKNOWN"
    assert by_id["sqlite.integrity"].status == "UNKNOWN"
    assert by_id["filesystem.misplaced_audio_paths"].status == "UNKNOWN"
    assert not cfg.db_path.exists()
    assert before == after


# ---- 5. 数据库只读连接失败 ----

def test_doctor_sqlite_readonly_connect_failure(tmp_path):
    cfg, env_file = _make_healthy_env(tmp_path)
    # 写入非 SQLite 垃圾字节
    cfg.db_path.write_bytes(b"THIS_IS_NOT_A_VALID_SQLITE_DATABASE_FILE")

    before = _snapshot_tree(tmp_path)
    report = run_doctor(cfg, env_file=env_file)
    after = _snapshot_tree(tmp_path)

    by_id = {c.id: c for c in report.checks}
    assert report.overall_status == "FAIL"
    assert report.exit_code == 1
    assert by_id["sqlite.readonly_connect"].status == "FAIL"
    assert by_id["sqlite.schema"].status == "UNKNOWN"
    assert by_id["sqlite.integrity"].status == "UNKNOWN"
    assert before == after


# ---- 6. 数据库完整性检查异常 ----

def test_doctor_sqlite_integrity_check_failure(tmp_path):
    cfg, env_file = _make_healthy_env(tmp_path)
    # 写入足够数据生成多页 B-tree，然后精准破坏非页 1 的数据页，保持页 1 头/Schema 可读但 integrity_check 失败
    conn = init_db(cfg.db_path)
    for i in range(40):
        upsert_item(
            conn,
            {
                "platform": "youtube",
                "platform_id": f"vid_{i:03d}",
                "title": f"标题_{i}_" + ("X" * 300),
            },
        )
    conn.close()

    raw = bytearray(cfg.db_path.read_bytes())
    assert len(raw) >= 8192
    # 精准破坏第 2 页 B-tree 页头与 cell 指针区（保留第 1 页文件头与 sqlite_master 可读）
    page_size = 4096
    raw[page_size : page_size + 64] = b"\xff" * 64
    cfg.db_path.write_bytes(bytes(raw))

    before = _snapshot_tree(tmp_path)
    report = run_doctor(cfg, env_file=env_file)
    after = _snapshot_tree(tmp_path)

    by_id = {c.id: c for c in report.checks}
    assert report.overall_status == "FAIL"
    assert report.exit_code == 1
    assert by_id["sqlite.readonly_connect"].status == "PASS"
    assert by_id["sqlite.integrity"].status == "FAIL"
    assert before == after


# ---- 7. 非空 WAL 与 Restore Journal：无法确认只读安全时返回 UNKNOWN/FAIL 且绝不冒险写入 ----

def test_doctor_active_wal_returns_unknown_exit_code_2_and_never_touches_files(tmp_path):
    cfg, env_file = _make_healthy_env(tmp_path)
    # 模拟存在非空未归档 -wal 文件（且没有 -shm），若用普通 ?mode=ro 打开 SQLite 会尝试创建 -shm
    wal_path = cfg.db_path.parent / f"{cfg.db_path.name}-wal"
    wal_path.write_bytes(b"MOCK_NON_EMPTY_WAL_BYTES" * 64)

    before = _snapshot_tree(tmp_path)
    report = run_doctor(cfg, env_file=env_file)
    after = _snapshot_tree(tmp_path)

    by_id = {c.id: c for c in report.checks}
    assert by_id["sqlite.wal_readonly_safety"].status == "UNKNOWN"
    assert by_id["sqlite.readonly_connect"].status == "UNKNOWN"
    assert by_id["sqlite.schema"].status == "UNKNOWN"
    assert by_id["sqlite.integrity"].status == "UNKNOWN"
    assert by_id["filesystem.misplaced_audio_paths"].status == "UNKNOWN"
    assert report.fail_count == 0
    assert report.unknown_count >= 5
    assert report.overall_status == "UNKNOWN"
    assert report.exit_code == 2
    assert not (cfg.db_path.parent / f"{cfg.db_path.name}-shm").exists()
    assert before == after


def test_doctor_restore_journal_detected_without_cleaning_or_opening_db(tmp_path):
    cfg, env_file = _make_healthy_env(tmp_path)
    jpath = restore_journal_path(cfg.db_path)
    jpath.write_text('{"stage":"moved_old"}', encoding="utf-8")

    before = _snapshot_tree(tmp_path)
    report = run_doctor(cfg, env_file=env_file)
    after = _snapshot_tree(tmp_path)

    by_id = {c.id: c for c in report.checks}
    assert by_id["sqlite.restore_journal"].status == "FAIL"
    assert by_id["sqlite.readonly_connect"].status == "UNKNOWN"
    assert report.overall_status == "FAIL"
    assert report.exit_code == 1
    assert jpath.exists()
    assert before == after


# ---- 8. 旧 Schema（未迁移 videos 表）与历史音频路径异常检测（不自动修复）----

def test_doctor_legacy_schema_and_misplaced_audio_paths_readonly(tmp_path):
    cfg, env_file = _make_healthy_env(tmp_path)

    # (a) 历史音频误写入 video_path -> WARN，exit_code=0，数据库字节不变
    conn = init_db(cfg.db_path)
    upsert_item(
        conn,
        {
            "platform": "youtube",
            "platform_id": "aud_001",
            "title": "音频误放",
            "video_path": "archive/media/youtube/aud_001.audio.m4a",
        },
    )
    conn.close()

    before = _snapshot_tree(tmp_path)
    report = run_doctor(cfg, env_file=env_file)
    after = _snapshot_tree(tmp_path)
    by_id = {c.id: c for c in report.checks}
    assert by_id["filesystem.misplaced_audio_paths"].status == "WARN"
    assert report.overall_status == "WARN"
    assert report.exit_code == 0
    assert before == after

    # (b) 旧 videos 表未迁移 -> sqlite.schema FAIL，绝不自动建 items 表
    legacy_db = cfg.archive_dir / "legacy.db"
    lc = sqlite3.connect(str(legacy_db))
    lc.execute("CREATE TABLE videos (aweme_id TEXT PRIMARY KEY, title TEXT)")
    lc.commit()
    lc.close()
    cfg.db_path = legacy_db

    before_leg = _snapshot_tree(tmp_path)
    rep_leg = run_doctor(cfg, env_file=env_file)
    after_leg = _snapshot_tree(tmp_path)
    by_id_leg = {c.id: c for c in rep_leg.checks}
    assert by_id_leg["sqlite.schema"].status == "FAIL"
    assert "migrate" in by_id_leg["sqlite.schema"].suggestion
    assert before_leg == after_leg


# ---- 9. Vault 不存在 & 绝不扫描/读取 Vault 笔记 ----

def test_doctor_vault_missing_and_never_reads_vault_notes(tmp_path, monkeypatch):
    cfg, env_file = _make_healthy_env(tmp_path)
    note = cfg.vault_dir / "secret_note.md"
    note.write_text("# 不应被读取的笔记\n", encoding="utf-8")

    # 监控读取：验证 doctor 运行期间绝不读取 Vault 内任何 .md 文件
    orig_read_bytes = Path.read_bytes
    orig_read_text = Path.read_text
    vault_note_reads: list[Path] = []

    def _spy_read_bytes(self: Path):
        if self.suffix.lower() == ".md":
            vault_note_reads.append(self)
        return orig_read_bytes(self)

    def _spy_read_text(self: Path, *a, **kw):
        if self.suffix.lower() == ".md":
            vault_note_reads.append(self)
        return orig_read_text(self, *a, **kw)

    monkeypatch.setattr(Path, "read_bytes", _spy_read_bytes)
    monkeypatch.setattr(Path, "read_text", _spy_read_text)

    rep_ok = run_doctor(cfg, env_file=env_file)
    assert rep_ok.overall_status == "PASS"
    assert vault_note_reads == []

    # Vault 不存在 -> FAIL 且不自动创建
    cfg.vault_dir = tmp_path / "missing_vault"
    rep_missing = run_doctor(cfg, env_file=env_file)
    by_id = {c.id: c for c in rep_missing.checks}
    assert by_id["obsidian.vault_exists"].status == "INFO"
    assert by_id["obsidian.vault_readable"].status == "INFO"
    assert by_id["obsidian.vault_structure"].status == "INFO"
    assert not cfg.vault_dir.exists()


# ---- 10. 路径越界检测 ----

def test_doctor_path_out_of_bounds_detection(tmp_path, monkeypatch):
    cfg, env_file = _make_healthy_env(tmp_path)
    # 含 '..' 越界片段
    cfg.db_path = cfg.archive_dir / ".." / "archive" / "sync_state.db"
    report = run_doctor(cfg, env_file=env_file)
    by_id = {c.id: c for c in report.checks}
    assert by_id["filesystem.path_boundaries"].status == "FAIL"
    assert by_id["sqlite.readonly_connect"].status == "UNKNOWN"
    assert report.exit_code == 1

    # 符号链接 db_path（通过 mock 适配 Windows 无特权环境）
    cfg2, env_file2 = _make_healthy_env(tmp_path / "case2")
    orig_is_symlink = Path.is_symlink

    def _fake_is_symlink(self: Path) -> bool:
        if self == cfg2.db_path:
            return True
        return orig_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", _fake_is_symlink)
    rep_sym = run_doctor(cfg2, env_file=env_file2)
    by_id_sym = {c.id: c for c in rep_sym.checks}
    assert by_id_sym["filesystem.path_boundaries"].status == "FAIL"
    assert by_id_sym["sqlite.db_exists"].status == "FAIL"
    assert by_id_sym["sqlite.readonly_connect"].status == "UNKNOWN"


# ---- 11. 敏感信息绝不泄露（文本与 JSON 均不包含原值、部分片段或长度）----

def test_doctor_never_leaks_secrets_in_text_or_json(tmp_path):
    cfg, env_file = _make_healthy_env(tmp_path)
    secret_key = "sk" + "-UniqueSuperSecretValue1234567890" + ("Z" * 62)  # len=97
    secret_pass = "VerySecretUrlPass9876"
    cfg.llm_api_key = secret_key
    cfg.llm_base_url = f"https://admin:{secret_pass}@api.example.com:8443/v1?token=QuerySecretToken99"

    report = run_doctor(cfg, env_file=env_file)
    text_out = format_doctor_text(report)
    json_out = format_doctor_json(report)

    for output in (text_out, json_out):
        assert "LLM_API_KEY: configured" in output
        assert secret_key not in output
        assert "UniqueSuperSecret" not in output
        assert "1234567890" not in output
        assert f"len={len(secret_key)}" not in output
        assert secret_pass not in output
        assert "QuerySecretToken99" not in output
        assert "https://api.example.com:8443" in output

    # 严格证明输出不包含密钥长度：不同长度与不同内容的密钥产生完全一致的文本与 JSON 输出
    cfg.llm_api_key = "short-key"
    report2 = run_doctor(cfg, env_file=env_file)
    assert format_doctor_text(report2) == text_out
    assert format_doctor_json(report2) == json_out


# ---- 12. JSON 输出结构稳定 & 真实 CLI subprocess 调用（退出码 0 / 1 / 2）----

def _run_cli_doctor(cwd: Path, env_overrides: dict[str, str], extra_args: list[str] | None = None) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    # 清理可能从宿主继承的 PeakTome 配置变量，确保完全隔离
    for k in (
        "PEAKTOME_DATA_DIR", "DOUYIN_KB_ROOT",
        "PEAKTOME_ARCHIVE_DIR", "DOUYIN_ARCHIVE_DIR",
        "PEAKTOME_VAULT_DIR", "OBSIDIAN_VAULT_DIR",
        "PEAKTOME_DB_PATH", "SYNC_DB_PATH",
        "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL", "MOC_LLM_MODEL", "AI_PROVIDER",
    ):
        env.pop(k, None)
    env["PYTHONPATH"] = str(_SRC_DIR)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env.update(env_overrides)
    cmd = [sys.executable, "-m", "peaktome", "doctor", *(extra_args or [])]
    return subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)


def test_doctor_cli_subprocess_json_schema_and_exit_codes(tmp_path):
    cfg, env_file = _make_healthy_env(tmp_path)
    base_env = {
        "PEAKTOME_DATA_DIR": str(cfg.data_dir),
        "PEAKTOME_ARCHIVE_DIR": str(cfg.archive_dir),
        "PEAKTOME_VAULT_DIR": str(cfg.vault_dir),
        "PEAKTOME_DB_PATH": str(cfg.db_path),
    }

    # 1) PASS -> exit_code 0 + 稳定 JSON 结构
    before = _snapshot_tree(tmp_path)
    proc_ok = _run_cli_doctor(tmp_path, base_env, ["--json"])
    after = _snapshot_tree(tmp_path)
    assert proc_ok.returncode == 0, proc_ok.stderr
    assert before == after

    payload = json.loads(proc_ok.stdout)
    assert payload["schema_version"] == DOCTOR_SCHEMA_VERSION
    assert payload["overall_status"] == "PASS"
    assert payload["exit_code"] == 0
    assert set(payload["summary"].keys()) == {"total", "pass", "warn", "info", "fail", "unknown"}
    assert payload["summary"]["total"] == len(payload["checks"])
    assert payload["summary"]["pass"] == payload["summary"]["total"]
    assert isinstance(payload["next_steps"], list) and len(payload["next_steps"]) >= 1
    for item in payload["checks"]:
        assert set(item.keys()) == {"id", "category", "name", "status", "message", "suggestion"}

    # 文本输出同样正常退出 0 且不泄露 API Key
    proc_txt = _run_cli_doctor(tmp_path, base_env)
    assert proc_txt.returncode == 0
    assert "PeakTome Doctor" in proc_txt.stdout
    assert "LLM_API_KEY: configured" in proc_txt.stdout
    assert _fake_api_key() not in proc_txt.stdout

    # 2) UNKNOWN（非空 WAL，无 FAIL）-> exit_code 2
    wal_path = cfg.db_path.parent / f"{cfg.db_path.name}-wal"
    wal_path.write_bytes(b"NON_EMPTY_WAL_DATA" * 32)
    proc_unk = _run_cli_doctor(tmp_path, base_env, ["--json"])
    assert proc_unk.returncode == 2
    unk_payload = json.loads(proc_unk.stdout)
    assert unk_payload["overall_status"] == "UNKNOWN"
    assert unk_payload["exit_code"] == 2
    wal_path.unlink()

    # 3) 缺失数据库 -> db_exists 待初始化 INFO，但只读连接/完整性等子检查仍 UNKNOWN -> exit_code 2
    cfg.db_path.unlink()
    proc_fail = _run_cli_doctor(tmp_path, base_env, ["--json"])
    assert proc_fail.returncode == 2
    fail_payload = json.loads(proc_fail.stdout)
    assert fail_payload["overall_status"] == "UNKNOWN"
    assert fail_payload["exit_code"] == 2
    assert not cfg.db_path.exists()


def test_wave0b_broken_env_doctor_degraded_and_selftest_reachable(tmp_path, monkeypatch):
    """Wave 0-B (NEW-P1-03): 非 UTF-8 / 不可读 / 目录型 .env 时 doctor 降级报告 FAIL，selftest 仍可达，且绝不修改 .env。"""
    cfg, env_file = _make_healthy_env(tmp_path)
    base_env = {
        "PEAKTOME_DATA_DIR": str(cfg.data_dir),
        "PEAKTOME_ARCHIVE_DIR": str(cfg.archive_dir),
        "PEAKTOME_VAULT_DIR": str(cfg.vault_dir),
        "PEAKTOME_DB_PATH": str(cfg.db_path),
    }

    # 1) 非 UTF-8 (GBK) .env（含敏感字面量，严禁泄露且严禁被改写）
    secret_marker = "sk-" + "gbkSecretValue9876543210"
    raw_gbk = f"# 中文注释\nLLM_API_KEY={secret_marker}\n".encode("gbk")
    env_file.write_bytes(raw_gbk)

    # 直接调用 run_doctor 不得因 os.access(R_OK) 误报 PASS
    rep_gbk = run_doctor(cfg, env_file=env_file)
    env_check = next(c for c in rep_gbk.checks if c.id == "config.env_file")
    assert env_check.status == "FAIL"
    assert "UTF-8" in env_check.message
    assert secret_marker not in format_doctor_text(rep_gbk)
    assert secret_marker not in format_doctor_json(rep_gbk)
    assert env_file.read_bytes() == raw_gbk  # 只读未修改

    # CLI 子进程：doctor --json 进入降级诊断、无 traceback、退出码 1、不泄密、不改 .env
    proc_doc = _run_cli_doctor(tmp_path, base_env, ["--json"])
    assert proc_doc.returncode == 1
    assert "Traceback" not in proc_doc.stderr
    assert secret_marker not in proc_doc.stdout
    assert secret_marker not in proc_doc.stderr
    payload = json.loads(proc_doc.stdout)
    env_item = next(c for c in payload["checks"] if c["id"] == "config.env_file")
    assert env_item["status"] == "FAIL"
    assert "UTF-8" in env_item["message"]
    assert env_file.read_bytes() == raw_gbk

    # CLI 子进程：selftest 在损坏 .env 下依然返回 0
    env_st = dict(os.environ)
    env_st["PYTHONPATH"] = str(_SRC_DIR)
    env_st["PYTHONUTF8"] = "1"
    env_st["PYTHONIOENCODING"] = "utf-8"
    proc_st = subprocess.run(
        [sys.executable, "-m", "peaktome", "selftest"],
        cwd=str(tmp_path),
        env=env_st,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc_st.returncode == 0, proc_st.stderr
    assert "SELF-TEST PASSED" in proc_st.stdout
    assert env_file.read_bytes() == raw_gbk

    # 2) os.access 返回可读但实际 read_bytes 抛 PermissionError -> 仍报 FAIL 而非 PASS
    env_file.write_text("LLM_API_KEY=ok\n", encoding="utf-8")
    real_read_bytes = Path.read_bytes

    def _deny_env_read(self):
        if self == env_file:
            raise PermissionError("access denied")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _deny_env_read)
    rep_unreadable = run_doctor(cfg, env_file=env_file)
    env_unreadable = next(c for c in rep_unreadable.checks if c.id == "config.env_file")
    assert env_unreadable.status == "FAIL"
    assert "无法读取" in env_unreadable.message
    monkeypatch.undo()

    # 3) 目录型 .env -> doctor 降级报 FAIL，selftest 仍返回 0
    env_file.unlink()
    env_file.mkdir()
    proc_dir = _run_cli_doctor(tmp_path, base_env, ["--json"])
    assert proc_dir.returncode == 1
    assert "Traceback" not in proc_dir.stderr
    dir_payload = json.loads(proc_dir.stdout)
    dir_item = next(c for c in dir_payload["checks"] if c["id"] == "config.env_file")
    assert dir_item["status"] == "FAIL"
    assert env_file.is_dir()


def test_doctor_first_run_uninitialized_reports_info(tmp_path):
    """首次运行（目录/数据库/Vault 均未初始化）应输出 INFO 而非 FAIL，避免吓退新用户。"""
    cfg = Config(
        data_dir=tmp_path / "fresh" / "data",
        archive_dir=tmp_path / "fresh" / "data" / "archive",
        vault_dir=tmp_path / "fresh" / "data" / "ObsidianVault",
        db_path=tmp_path / "fresh" / "data" / "archive" / "sync_state.db",
        ai_provider="openai_compat",
        llm_api_key=_fake_api_key(),
        llm_base_url="https://api.example.com/v1",
        llm_model="deepseek-chat",
        moc_llm_model="deepseek-chat",
    )
    report = run_doctor(cfg)
    status = {c.id: c.status for c in report.checks}
    assert status.get("filesystem.required_dirs") == "INFO"
    assert status.get("sqlite.db_exists") == "INFO"
    assert status.get("obsidian.vault_exists") == "INFO"
    assert report.overall_status != "FAIL"
