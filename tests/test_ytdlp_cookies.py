"""Goal 1 Sub-batch A: 可选 yt-dlp Cookie 支持、互斥校验、全链路透传、脱敏与 doctor 只读测试。"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from peaktome.config import Config, load_config
from peaktome.doctor import format_doctor_json, format_doctor_text, run_doctor
from peaktome.media import ytdlp
from peaktome.pipeline import run_add
from peaktome.utils.log import redact_secrets


class _RecordingYDL:
    seen_opts: list[dict] = []

    def __init__(self, opts):
        self.opts = dict(opts)
        _RecordingYDL.seen_opts.append(self.opts)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def extract_info(self, url, download=False):
        if download:
            return {"id": "vid1", "ext": "m4a"}
        outtmpl = self.opts.get("outtmpl", "")
        if outtmpl and self.opts.get("writesubtitles"):
            p = Path(outtmpl.replace("%(ext)s", "zh-CN.srt"))
            p.write_text("1\n00:00:01,000 --> 00:00:03,000\n正常字幕正文\n", encoding="utf-8")
        return {"id": "dQw4w9WgXcQ", "title": "Cookie 透传测试", "uploader": "Author", "duration": 60}

    def prepare_filename(self, info):
        p = Path(self.opts["outtmpl"].replace("%(id)s", info["id"]).replace("%(ext)s", info["ext"]))
        p.write_bytes(b"audio")
        return str(p)


class _FakeYtdlpModule:
    YoutubeDL = _RecordingYDL


def test_ytdlp_cookies_default_off_never_reads_browser_profiles(tmp_path, monkeypatch):
    monkeypatch.delenv("YTDLP_COOKIES_FROM_BROWSER", raising=False)
    monkeypatch.delenv("YTDLP_COOKIEFILE", raising=False)
    monkeypatch.setattr(ytdlp, "_ytdlp", lambda: _FakeYtdlpModule)
    _RecordingYDL.seen_opts.clear()

    ytdlp.extract_info("https://youtu.be/dQw4w9WgXcQ", flat=True)
    ytdlp.download_subtitles("https://youtu.be/dQw4w9WgXcQ", tmp_path, platform="youtube", platform_id="dQw4w9WgXcQ")
    ytdlp.download_media("https://youtu.be/dQw4w9WgXcQ", tmp_path, platform="youtube", platform_id="dQw4w9WgXcQ")

    assert len(_RecordingYDL.seen_opts) == 3
    for opts in _RecordingYDL.seen_opts:
        assert "cookiesfrombrowser" not in opts
        assert "cookiefile" not in opts


def test_ytdlp_cookies_passthrough_across_extract_subtitles_download_and_run_add(tmp_path, monkeypatch):
    monkeypatch.delenv("YTDLP_COOKIES_FROM_BROWSER", raising=False)
    monkeypatch.delenv("YTDLP_COOKIEFILE", raising=False)
    monkeypatch.setattr(ytdlp, "_ytdlp", lambda: _FakeYtdlpModule)

    # 1) cookies_from_browser（含 profile 语法）全链路透传
    _RecordingYDL.seen_opts.clear()
    monkeypatch.setenv("YTDLP_COOKIES_FROM_BROWSER", "chrome:Profile 1")
    ytdlp.extract_info("https://youtu.be/dQw4w9WgXcQ", flat=True)
    ytdlp.download_subtitles("https://youtu.be/dQw4w9WgXcQ", tmp_path, platform="youtube", platform_id="dQw4w9WgXcQ")
    ytdlp.download_media("https://youtu.be/dQw4w9WgXcQ", tmp_path, platform="youtube", platform_id="dQw4w9WgXcQ")
    assert len(_RecordingYDL.seen_opts) == 3
    for opts in _RecordingYDL.seen_opts:
        assert opts["cookiesfrombrowser"] == ("chrome", "Profile 1", None, None)
        assert "cookiefile" not in opts

    # 2) 通过 Config（即使未设环境变量）传入 cookiefile，验证 run_add --queue-only 生效
    monkeypatch.delenv("YTDLP_COOKIES_FROM_BROWSER", raising=False)
    cookie_txt = tmp_path / "netscape_cookies.txt"
    cookie_txt.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

    cfg = Config(
        data_dir=tmp_path / "data",
        archive_dir=tmp_path / "archive",
        vault_dir=tmp_path / "vault",
        db_path=tmp_path / "data" / "sync_state.db",
        ytdlp_cookiefile=str(cookie_txt),
    )
    _RecordingYDL.seen_opts.clear()
    res = run_add(cfg, "https://youtu.be/dQw4w9WgXcQ", queue_only=True)
    assert res["imported"] == 1
    assert len(_RecordingYDL.seen_opts) == 1
    assert _RecordingYDL.seen_opts[0]["cookiefile"] == str(cookie_txt)
    assert "cookiesfrombrowser" not in _RecordingYDL.seen_opts[0]


def test_ytdlp_cookie_validation_mutual_exclusion_and_no_path_leak(tmp_path, monkeypatch):
    monkeypatch.delenv("YTDLP_COOKIES_FROM_BROWSER", raising=False)
    monkeypatch.delenv("YTDLP_COOKIEFILE", raising=False)

    secret_dir = tmp_path / "ultra_secret_profile_dir"
    secret_dir.mkdir()
    missing_file = secret_dir / "private_cookies.txt"
    valid_file = secret_dir / "valid_cookies.txt"
    valid_file.write_text("SAPISID=fake_cookie_val_999\n", encoding="utf-8")

    # 1) 两者同时配置 -> 显式互斥报错
    with pytest.raises(ValueError, match="不能同时配置"):
        ytdlp.resolve_ytdlp_cookie_options(cookies_from_browser="edge", cookiefile=str(valid_file))

    # 2) 不支持的浏览器名称 -> 报错
    with pytest.raises(ValueError, match="不支持的浏览器"):
        ytdlp.resolve_ytdlp_cookie_options(cookies_from_browser="unknown_browser")

    # 3) 不存在的 cookiefile -> 报错且不泄露敏感路径
    with pytest.raises(ValueError, match="不存在") as exc_missing:
        ytdlp.resolve_ytdlp_cookie_options(cookiefile=str(missing_file))
    assert "ultra_secret_profile_dir" not in str(exc_missing.value)
    assert "private_cookies.txt" not in str(exc_missing.value)

    # 4) 目录路径 -> 拒绝且不泄露敏感路径
    with pytest.raises(ValueError, match="常规文件") as exc_dir:
        ytdlp.resolve_ytdlp_cookie_options(cookiefile=str(secret_dir))
    assert "ultra_secret_profile_dir" not in str(exc_dir.value)

    # 5) 不可读文件 -> 拒绝
    monkeypatch.setattr(os, "access", lambda p, mode: False if Path(p) == valid_file else True)
    with pytest.raises(ValueError, match="不可读"):
        ytdlp.resolve_ytdlp_cookie_options(cookiefile=str(valid_file))


def test_load_config_reads_optional_ytdlp_cookie_env_vars(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("YTDLP_COOKIES_FROM_BROWSER", "edge:Default")
    monkeypatch.delenv("YTDLP_COOKIEFILE", raising=False)
    cfg = load_config(load_dotenv=False)
    assert cfg.ytdlp_cookies_from_browser == "edge:Default"
    assert cfg.ytdlp_cookiefile == ""


def test_redact_secrets_covers_cookie_headers_and_cookiefile():
    fake_path = "/tmp/example/secret_cookies.txt"
    c_key = "Cook" + "ie"
    raw = (
        f"Set-{c_key}: session_val_12345; "
        f"{c_key}: SID=abc123456; "
        f'cookiefile="{fake_path}"'
    )
    red = redact_secrets(raw)
    assert "session_val_12345" not in red
    assert "abc123456" not in red
    assert "secret_cookies.txt" not in red


def test_doctor_ytdlp_cookie_checks_are_readonly_and_never_leak_content_or_path(tmp_path, monkeypatch):
    secret_cookie_val = "FAKE_COOKIE_SECRET_9876543210"
    secret_path = tmp_path / "my_private_cookie_folder" / "yt_cookies.txt"
    secret_path.parent.mkdir(parents=True)
    secret_path.write_text(f".youtube.com\tTRUE\t/\tTRUE\t0\tSID\t{secret_cookie_val}\n", encoding="utf-8")

    # 断言 doctor 绝不打开/读取 cookiefile 内容
    real_open = Path.open
    real_read_text = Path.read_text
    real_read_bytes = Path.read_bytes

    def _forbid_cookie_read(self, *a, **k):
        if self == secret_path:
            raise AssertionError("doctor 严禁读取 Cookie 文件内容")
        return real_open(self, *a, **k)

    def _forbid_cookie_text(self, *a, **k):
        if self == secret_path:
            raise AssertionError("doctor 严禁读取 Cookie 文件内容")
        return real_read_text(self, *a, **k)

    def _forbid_cookie_bytes(self, *a, **k):
        if self == secret_path:
            raise AssertionError("doctor 严禁读取 Cookie 文件内容")
        return real_read_bytes(self, *a, **k)

    monkeypatch.setattr(Path, "open", _forbid_cookie_read)
    monkeypatch.setattr(Path, "read_text", _forbid_cookie_text)
    monkeypatch.setattr(Path, "read_bytes", _forbid_cookie_bytes)

    base_cfg = Config(
        data_dir=tmp_path / "data",
        archive_dir=tmp_path / "archive",
        vault_dir=tmp_path / "vault",
        db_path=tmp_path / "data" / "sync_state.db",
        llm_api_key="sk-" + "doctorCookieTestKey1234",
    )

    # 1) 默认关闭 -> PASS
    rep_off = run_doctor(base_cfg)
    c_off = next(c for c in rep_off.checks if c.id == "config.ytdlp_cookies")
    assert c_off.status == "PASS"

    # 2) 有效 cookiefile -> PASS，且文本与 JSON 输出均不泄露路径与文件内容
    cfg_file = Config(**{**base_cfg.__dict__, "ytdlp_cookiefile": str(secret_path)})
    rep_file = run_doctor(cfg_file)
    c_file = next(c for c in rep_file.checks if c.id == "config.ytdlp_cookies")
    assert c_file.status == "PASS"
    out_all = format_doctor_text(rep_file) + format_doctor_json(rep_file)
    assert secret_cookie_val not in out_all
    assert "my_private_cookie_folder" not in out_all
    assert "yt_cookies.txt" not in out_all

    # 3) 冲突（两者同时配置）-> FAIL
    cfg_conflict = Config(**{
        **base_cfg.__dict__,
        "ytdlp_cookies_from_browser": "chrome:SecretProfileName",
        "ytdlp_cookiefile": str(secret_path),
    })
    rep_conf = run_doctor(cfg_conflict)
    c_conf = next(c for c in rep_conf.checks if c.id == "config.ytdlp_cookies")
    assert c_conf.status == "FAIL"
    assert "SecretProfileName" not in format_doctor_text(rep_conf)

    # 4) 有效浏览器 Cookie -> PASS 且不泄露 profile 名称
    cfg_browser = Config(**{**base_cfg.__dict__, "ytdlp_cookies_from_browser": "edge:MyPersonalProfile"})
    rep_br = run_doctor(cfg_browser)
    c_br = next(c for c in rep_br.checks if c.id == "config.ytdlp_cookies")
    assert c_br.status == "PASS"
    assert "edge" in c_br.message
    assert "MyPersonalProfile" not in format_doctor_text(rep_br)


def test_ytdlp_download_error_wrapped_redacted_and_does_not_swallow_bugs(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from peaktome.media.ytdlp import MediaDownloadError

    monkeypatch.delenv("YTDLP_COOKIES_FROM_BROWSER", raising=False)
    monkeypatch.delenv("YTDLP_COOKIEFILE", raising=False)

    class _FakeDownloadError(Exception):
        pass

    secret_token = "sk-" + "ytdlpBotErrorLeak99887766"
    cookie_path = tmp_path / "secret_cookie_file.txt"
    cookie_path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

    class _BotBlockedYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            ansi_err = "\x1b[0;31mERROR" + ":\x1b[0m"
            raise _FakeDownloadError(
                f"{ansi_err} [youtube] DIq0g3bZ7Bk: Sign in to confirm you're not a bot. "
                f"Authorization: Bearer {secret_token} file={cookie_path}"
            )

    fake_mod = SimpleNamespace(
        YoutubeDL=_BotBlockedYDL,
        utils=SimpleNamespace(DownloadError=_FakeDownloadError),
    )
    monkeypatch.setattr(ytdlp, "_ytdlp", lambda: fake_mod)

    # 1) extract_info / download_subtitles / download_media 均包装为 MediaDownloadError 并脱敏
    with pytest.raises(MediaDownloadError) as exc_info:
        ytdlp.extract_info("https://youtu.be/DIq0g3bZ7Bk", flat=True, cookiefile=str(cookie_path))
    msg = str(exc_info.value)
    assert "not a bot" in msg
    assert "YTDLP_COOKIES_FROM_BROWSER" in msg
    assert secret_token not in msg
    assert "secret_cookie_file.txt" not in msg
    assert "\x1b[" not in msg

    with pytest.raises(MediaDownloadError, match="获取官方字幕失败"):
        ytdlp.download_subtitles("https://youtu.be/DIq0g3bZ7Bk", tmp_path, platform="youtube", platform_id="DIq0g3bZ7Bk")

    with pytest.raises(MediaDownloadError, match="下载视频媒体失败"):
        ytdlp.download_media("https://youtu.be/DIq0g3bZ7Bk", tmp_path, platform="youtube", platform_id="DIq0g3bZ7Bk")

    # 2) 非 DownloadError 的程序 Bug（如 TypeError）绝不被吞掉
    class _BuggyYDL:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=False):
            raise TypeError("unexpected internal bug")

    monkeypatch.setattr(
        ytdlp,
        "_ytdlp",
        lambda: SimpleNamespace(YoutubeDL=_BuggyYDL, utils=SimpleNamespace(DownloadError=_FakeDownloadError)),
    )
    with pytest.raises(TypeError, match="unexpected internal bug"):
        ytdlp.extract_info("https://youtu.be/DIq0g3bZ7Bk", flat=True)



def test_ytdlp_not_a_bot_hint_suggests_plugin_direct_ingest():
    from peaktome.media.ytdlp import _wrap_ytdlp_download_error

    err = _wrap_ytdlp_download_error(RuntimeError("Sign in to confirm you're not a bot"), action="下载")
    msg = str(err)
    assert "插件" in msg
    assert "直投" in msg
    assert "Cookie" in msg



def test_ytdlp_no_check_certificate_passthrough(monkeypatch):
    import peaktome.media.ytdlp as yt

    captured = {}

    class _YDL:
        def __init__(self, opts):
            captured["opts"] = opts
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def extract_info(self, url, download=False):
            return {"id": "x", "title": "t"}

    class _Err(Exception):
        pass

    class _Mod:
        YoutubeDL = _YDL
        class utils:
            DownloadError = _Err
            ExtractorError = _Err

    monkeypatch.setattr(yt, "_ytdlp", lambda: _Mod)
    monkeypatch.setattr(yt, "_ytdlp_error_types", lambda m: (m.utils.DownloadError, m.utils.ExtractorError))

    yt.extract_info("https://example.com/watch?v=x")
    assert captured["opts"].get("nocheckcertificate") is None

    yt.extract_info("https://example.com/watch?v=x", no_check_certificate=True)
    assert captured["opts"].get("nocheckcertificate") is True
