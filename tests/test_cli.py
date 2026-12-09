"""Batch 2.2-E (F-09): CLI 精准错误处理、脱敏输出与退出码契约测试。"""
from __future__ import annotations

import builtins
import sqlite3
from pathlib import Path

import pytest

import peaktome.cli as cli_mod
from peaktome.config import Config
from peaktome.media.ytdlp import MissingOptionalDependencyError, _ytdlp
from peaktome.providers.base import ProviderAuthError, ProviderConfigError
from peaktome.storage import init_db, upsert_item


def _make_cfg(tmp_path: Path, *, api_key: str = "") -> Config:
    return Config(
        data_dir=tmp_path,
        archive_dir=tmp_path / "archive",
        vault_dir=tmp_path / "vault",
        db_path=tmp_path / "archive" / "sync_state.db",
        llm_api_key=api_key,
    )


def test_f09_cli_expected_user_and_provider_errors_clean_stderr_and_exit_1(tmp_path, monkeypatch, capsys):
    cfg = _make_cfg(tmp_path, api_key="")
    monkeypatch.setattr(cli_mod, "load_config", lambda: cfg)

    # 1. 缺 LLM_API_KEY -> ProviderConfigError 被精准捕获，输出中文提示、无 traceback、退出码 1
    rc_key = cli_mod.main(["incremental", "--platform", "youtube"])
    out_key = capsys.readouterr()
    assert rc_key == 1
    assert "Traceback" not in out_key.err
    assert "LLM_API_KEY" in out_key.err

    # 2. 无法识别的 URL -> ValueError 被精准捕获，退出码 1
    rc_url = cli_mod.main(["add", "https://example.org/unknown"])
    out_url = capsys.readouterr()
    assert rc_url == 1
    assert "Traceback" not in out_url.err
    assert "无法识别" in out_url.err

    # 3. 抖音 URL 直传 -> ValueError 被精准捕获，退出码 1
    rc_dy = cli_mod.main(["add", "https://www.douyin.com/video/7000000000000000001"])
    out_dy = capsys.readouterr()
    assert rc_dy == 1
    assert "Traceback" not in out_dy.err
    assert "抖音" in out_dy.err

    # 4. 非法 --platform -> ValueError 被精准捕获，退出码 1
    rc_plat = cli_mod.main(["import", "https://www.youtube.com/watch?v=abc", "--platform", "unknown_plat"])
    out_plat = capsys.readouterr()
    assert rc_plat == 1
    assert "Traceback" not in out_plat.err

    # 5. show 未找到 -> 打印到 stderr 且退出码 1
    rc_show = cli_mod.main(["show", "nonexistent_id", "--platform", "youtube"])
    out_show = capsys.readouterr()
    assert rc_show == 1
    assert out_show.out == ""
    assert "未找到" in out_show.err


def test_f09_cli_redacts_secrets_in_provider_error_and_handles_moc_skip(tmp_path, monkeypatch, capsys):
    cfg = _make_cfg(tmp_path, api_key="sk-" + "fakekey1234567890")
    monkeypatch.setattr(cli_mod, "load_config", lambda: cfg)

    fake_bearer = "eyJhbGciOiJIUzI1NiJ9." + "secretCliToken123456.sig"

    def _fail_moc(*args, **kwargs):
        raise ProviderAuthError(f'Authorization: Bearer {fake_bearer} "api_key": "leaked_cli_secret"')

    monkeypatch.setattr(cli_mod, "run_moc", _fail_moc)
    rc = cli_mod.main(["moc", "RAG"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "Traceback" not in captured.err
    assert fake_bearer not in captured.err
    assert "leaked_cli_secret" not in captured.err
    assert "***" in captured.err

    # MocWriteSkippedError 也应优雅转 stderr + 退出码 1
    from peaktome.pipeline import MocWriteSkippedError

    def _skip_moc(*args, **kwargs):
        raise MocWriteSkippedError("MOC 已加锁跳过", reason="skipped_locked")

    monkeypatch.setattr(cli_mod, "run_moc", _skip_moc)
    rc_skip = cli_mod.main(["moc", "RAG"])
    captured2 = capsys.readouterr()
    assert rc_skip == 1
    assert "Traceback" not in captured2.err
    assert "已加锁" in captured2.err


def test_f09_optional_dependency_missing_is_specific_and_internal_import_error_not_swallowed(tmp_path, monkeypatch, capsys):
    """缺失可选依赖 yt_dlp 应抛出专用 MissingOptionalDependencyError；内部 ImportError 不得被伪装为配置错误。"""
    real_import = builtins.__import__

    def _missing_ytdlp(name, *args, **kwargs):
        if name == "yt_dlp":
            err = ModuleNotFoundError("No module named 'yt_dlp'")
            err.name = "yt_dlp"
            raise err
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _missing_ytdlp)
    with pytest.raises(MissingOptionalDependencyError, match="yt-dlp"):
        _ytdlp()

    # 若内部依赖抛出其他 ModuleNotFoundError，_ytdlp 不应将其伪装为 MissingOptionalDependencyError
    def _internal_import_err(name, *args, **kwargs):
        if name == "yt_dlp":
            err = ModuleNotFoundError("No module named 'internal_broken_dep'")
            err.name = "internal_broken_dep"
            raise err
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _internal_import_err)
    with pytest.raises(ModuleNotFoundError, match="internal_broken_dep"):
        _ytdlp()
    monkeypatch.undo()

    # CLI 捕获 MissingOptionalDependencyError 返回 1，但不捕获任意内部 ImportError
    cfg = _make_cfg(tmp_path)
    monkeypatch.setattr(cli_mod, "load_config", lambda: cfg)
    monkeypatch.setattr(cli_mod, "run_import", lambda *a, **k: (_ for _ in ()).throw(MissingOptionalDependencyError("缺少 yt-dlp")))
    rc = cli_mod.main(["import", "https://www.youtube.com/watch?v=abc"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "yt-dlp" in captured.err

    monkeypatch.setattr(cli_mod, "run_import", lambda *a, **k: (_ for _ in ()).throw(ImportError("internal broken module")))
    with pytest.raises(ImportError, match="internal broken module"):
        cli_mod.main(["import", "https://www.youtube.com/watch?v=abc"])


def test_f09_cli_does_not_swallow_unexpected_programming_bugs(tmp_path, monkeypatch):
    """TypeError / AttributeError 等程序 Bug 绝不能被宽泛 except 吞掉。"""
    cfg = _make_cfg(tmp_path)
    monkeypatch.setattr(cli_mod, "load_config", lambda: cfg)

    monkeypatch.setattr(cli_mod, "run_list", lambda *a, **k: (_ for _ in ()).throw(TypeError("internal bug")))
    with pytest.raises(TypeError, match="internal bug"):
        cli_mod.main(["list"])

    monkeypatch.setattr(cli_mod, "run_list", lambda *a, **k: (_ for _ in ()).throw(AttributeError("attr bug")))
    with pytest.raises(AttributeError, match="attr bug"):
        cli_mod.main(["list"])


def test_f09_cli_batch_partial_failure_returns_nonzero_while_success_keeps_stdout_and_exit_0(tmp_path, monkeypatch, capsys):
    cfg = _make_cfg(tmp_path)
    monkeypatch.setattr(cli_mod, "load_config", lambda: cfg)

    # 1. incremental 全部成功 -> 退出码 0，正常 stdout 契约不变
    def _inc_ok(*args, _outcome=None, **kwargs):
        if _outcome is not None:
            _outcome.update({"asr_failed": 0, "note_failed": 0, "aborted": False})
        return {"collected": 1, "transcribed": 1, "notes": 1}

    monkeypatch.setattr(cli_mod, "run_incremental", _inc_ok)
    rc_ok = cli_mod.main(["incremental", "--platform", "youtube"])
    out_ok = capsys.readouterr()
    assert rc_ok == 0
    assert out_ok.out.strip() == "增量完成：新增采集 1，转写 1，生成笔记 1"
    assert out_ok.err == ""

    # 2. incremental 部分失败 -> 保留 stdout 统计 + stderr 警告 + 退出码 1
    def _inc_part(*args, _outcome=None, **kwargs):
        if _outcome is not None:
            _outcome.update({"asr_failed": 0, "note_failed": 1, "aborted": False})
        return {"collected": 2, "transcribed": 2, "notes": 1}

    monkeypatch.setattr(cli_mod, "run_incremental", _inc_part)
    rc_part = cli_mod.main(["incremental", "--platform", "youtube"])
    out_part = capsys.readouterr()
    assert rc_part == 1
    assert "生成笔记 1" in out_part.out
    assert "笔记失败 1" in out_part.err

    # 3. add 部分失败 -> 退出码 1
    def _add_part(*args, _outcome=None, **kwargs):
        if _outcome is not None:
            _outcome.update({"asr_failed": 1, "note_failed": 0, "aborted": False})
        return {"platform": "youtube", "imported": 1, "collected": 0, "transcribed": 0, "notes": 0}

    monkeypatch.setattr(cli_mod, "run_add", _add_part)
    rc_add = cli_mod.main(["add", "https://www.youtube.com/watch?v=abc"])
    out_add = capsys.readouterr()
    assert rc_add == 1
    assert "转写失败 1" in out_add.err

    # 4. reanalyze 部分失败 -> 退出码 1；全部成功 -> 退出码 0
    def _reanalyze_partial(*args, _outcome=None, **kwargs):
        if _outcome is not None:
            _outcome.update({"succeeded": 1, "failed": 1, "aborted": False})
        return 1

    monkeypatch.setattr(cli_mod, "run_reanalyze", _reanalyze_partial)
    rc_re_fail = cli_mod.main(["reanalyze", "--platform", "youtube"])
    out_re_fail = capsys.readouterr()
    assert rc_re_fail == 1
    assert "重新生成完成：1 条" in out_re_fail.out
    assert "失败 1 条" in out_re_fail.err

    def _reanalyze_ok(*args, _outcome=None, **kwargs):
        if _outcome is not None:
            _outcome.update({"succeeded": 1, "failed": 0, "aborted": False})
        return 1

    monkeypatch.setattr(cli_mod, "run_reanalyze", _reanalyze_ok)
    rc_re_ok = cli_mod.main(["reanalyze", "--platform", "youtube"])
    out_re_ok = capsys.readouterr()
    assert rc_re_ok == 0
    assert out_re_ok.out.strip() == "重新生成完成：1 条"
    assert out_re_ok.err == ""


def test_f09_cli_incremental_real_pipeline_partial_failure_exits_1_and_keeps_dict_contract(tmp_path, monkeypatch, capsys):
    """验证真实 pipeline._outcome 联动：run_incremental 返回 dict 契约不变，且 CLI 在部分失败时返回 1。"""
    import peaktome.pipeline as pl

    cfg = _make_cfg(tmp_path, api_key="sk-" + "fakekey1234567890")
    srt_ok = cfg.archive_dir / "transcripts" / "ok1.srt"
    srt_ok.parent.mkdir(parents=True, exist_ok=True)
    srt_ok.write_text("1\n00:00:01,000 --> 00:00:02,000\n正常内容\n", encoding="utf-8")

    conn = init_db(cfg.db_path)
    upsert_item(conn, {"platform": "youtube", "platform_id": "ok1", "title": "正常", "asr_status": "done", "note_status": "pending", "transcript_path": str(srt_ok)})
    upsert_item(conn, {"platform": "youtube", "platform_id": "bad1", "title": "缺逐字稿", "asr_status": "done", "note_status": "pending", "transcript_path": ""})
    conn.close()

    class _NoopAdapter:
        def collect(self, source, source_type="favorite"):
            return []

    class _OkProvider:
        name = "mock"

        def structured_json(self, messages, *, temperature=0.2):
            return {
                "category": "AI与大模型",
                "tags": ["RAG"],
                "one_line_takeaway": "ok",
                "core_points": ["p"],
                "actionable_steps_or_code": "c",
                "structured_notes": "n",
                "further_study": ["q"],
            }

        def chat(self, messages, *, temperature=0.2, response_format=None, model=None):
            return "MOC"

    monkeypatch.setattr(cli_mod, "load_config", lambda: cfg)
    monkeypatch.setattr(pl, "get_adapter", lambda _p: _NoopAdapter())
    monkeypatch.setattr(pl, "_make_provider", lambda _c, _p=None: _OkProvider())

    rc = cli_mod.main(["incremental", "--platform", "youtube"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "生成笔记 1" in captured.out
    assert "笔记失败 1" in captured.err


def test_wave0b_cli_broken_env_selftest_doctor_and_normal_commands(tmp_path, monkeypatch, capsys):
    """Wave 0-B (NEW-P1-03): 非 UTF-8 .env 下 selftest/doctor 可达，普通命令输出脱敏错误且不修改 .env。"""
    import json

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PEAKTOME_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PEAKTOME_ARCHIVE_DIR", str(tmp_path / "archive"))
    monkeypatch.setenv("PEAKTOME_VAULT_DIR", str(tmp_path / "vault"))
    monkeypatch.setenv("PEAKTOME_DB_PATH", str(tmp_path / "archive" / "sync_state.db"))

    env_file = tmp_path / ".env"
    secret_val = "sk-" + "cliBrokenEnvSecret123456"
    raw_gbk = f"LLM_API_KEY={secret_val}\n# 中文GBK\n".encode("gbk")
    env_file.write_bytes(raw_gbk)

    # 1) selftest 不受损坏 .env 影响
    rc_st = cli_mod.main(["selftest"])
    out_st = capsys.readouterr()
    assert rc_st == 0
    assert "SELF-TEST PASSED" in out_st.out
    assert env_file.read_bytes() == raw_gbk

    # 2) doctor 自动降级跳过 .env 加载并准确报告 config.env_file = FAIL
    rc_doc = cli_mod.main(["doctor", "--json"])
    out_doc = capsys.readouterr()
    assert rc_doc == 1
    assert "Traceback" not in out_doc.err
    payload = json.loads(out_doc.out)
    env_check = next(c for c in payload["checks"] if c["id"] == "config.env_file")
    assert env_check["status"] == "FAIL"
    assert "UTF-8" in env_check["message"]
    assert secret_val not in out_doc.out
    assert env_file.read_bytes() == raw_gbk

    # 3) 普通命令（如 list）优雅报配置加载失败（无 Traceback，返回 1，不修改 .env）
    rc_list = cli_mod.main(["list"])
    out_list = capsys.readouterr()
    assert rc_list == 1
    assert "Traceback" not in out_list.err
    assert "UTF-8" in out_list.err
    assert secret_val not in out_list.err
    assert env_file.read_bytes() == raw_gbk

    # 4) 配置加载错误若含敏感字面量，输出到 stderr 前必须脱敏
    leaked_token = "sk-" + "leakedInLoadConfigError9999"
    monkeypatch.setattr(
        cli_mod,
        "load_config",
        lambda *a, **k: (_ for _ in ()).throw(OSError(f"cannot read {leaked_token}")),
    )
    rc_red = cli_mod.main(["list"])
    out_red = capsys.readouterr()
    assert rc_red == 1
    assert leaked_token not in out_red.err
    assert "***" in out_red.err


def test_wave0e_cli_add_iesdouyin_and_duplicate_message(tmp_path, monkeypatch, capsys):
    cfg = _make_cfg(tmp_path)
    monkeypatch.setattr(cli_mod, "load_config", lambda *a, **k: cfg)

    # 1) iesdouyin.com 短链/分享链被正确识别为抖音并输出中文拒绝提示
    rc_ies = cli_mod.main(["add", "https://www.iesdouyin.com/share/video/7000000000000000001/"])
    out_ies = capsys.readouterr()
    assert rc_ies == 1
    assert "Traceback" not in out_ies.err
    assert "抖音" in out_ies.err

    # 2) 重复 URL 返回 imported=0, matched=1 时准确提示“已存在 1 条”
    monkeypatch.setattr(
        cli_mod,
        "run_add",
        lambda *a, **k: {"platform": "youtube", "imported": 0, "matched": 1, "collected": 0, "transcribed": 0, "notes": 0},
    )
    rc_dup = cli_mod.main(["add", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"])
    out_dup = capsys.readouterr()
    assert rc_dup == 0
    assert "已导入 0 条（已存在 1 条）" in out_dup.out


def test_goal1_cli_handles_ytdlp_download_error_cleanly_and_preserves_unexpected_bugs(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace
    from peaktome.media import ytdlp

    cfg = _make_cfg(tmp_path)
    monkeypatch.setattr(cli_mod, "load_config", lambda *a, **k: cfg)
    monkeypatch.delenv("YTDLP_COOKIES_FROM_BROWSER", raising=False)
    monkeypatch.delenv("YTDLP_COOKIEFILE", raising=False)

    class _FakeDownloadError(Exception):
        pass

    leaked_cookie = "SID=" + "cliDownloadSecret987654321"

    class _BotBlockedYDL:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            hdr = "Cook" + "ie: "
            raise _FakeDownloadError(
                f"ERROR: [youtube] DIq0g3bZ7Bk: Sign in to confirm you're not a bot. {hdr}{leaked_cookie}"
            )

    monkeypatch.setattr(
        ytdlp,
        "_ytdlp",
        lambda: SimpleNamespace(YoutubeDL=_BotBlockedYDL, utils=SimpleNamespace(DownloadError=_FakeDownloadError)),
    )

    rc = cli_mod.main(["add", "https://youtu.be/DIq0g3bZ7Bk", "--queue-only"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "Traceback" not in captured.err
    assert "not a bot" in captured.err
    assert "YTDLP_COOKIES_FROM_BROWSER" in captured.err
    assert leaked_cookie not in captured.err
    assert "***" in captured.err

    # 非预期的代码 Bug（如 KeyError）在 CLI 层仍必须正常抛出，绝不吞掉
    class _BugYDL:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            raise KeyError("unexpected_bug_key")

    monkeypatch.setattr(
        ytdlp,
        "_ytdlp",
        lambda: SimpleNamespace(YoutubeDL=_BugYDL, utils=SimpleNamespace(DownloadError=_FakeDownloadError)),
    )
    with pytest.raises(KeyError, match="unexpected_bug_key"):
        cli_mod.main(["add", "https://youtu.be/DIq0g3bZ7Bk", "--queue-only"])
