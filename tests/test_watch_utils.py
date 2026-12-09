"""Goal 3 子批次 A：分享文案 URL 提取、剪贴板读取容错与桌面通知降级单元测试。"""
from __future__ import annotations

import logging
import subprocess

from peaktome.utils import (
    canonicalize_url_key,
    extract_supported_urls,
    extract_video_identity_hint,
    match_supported_platform,
    read_clipboard_text,
    send_desktop_notification,
)
from peaktome.utils import clipboard as clipboard_mod
from peaktome.utils import notify as notify_mod


# ---- 1. 分享文案 URL 提取与边界字符清理 ----

def test_extract_supported_urls_from_messy_share_texts():
    bili_share = (
        "【DeepSeek 新出的 Super Agent 是什么？真有用么？】 "
        "https://www.bilibili.com/video/BV1kr4h6fExw/?share_source=copy_web&vd_source=abc123 "
        "复制打开 B 站"
    )
    assert extract_supported_urls(bili_share) == [
        "https://www.bilibili.com/video/BV1kr4h6fExw/?share_source=copy_web&vd_source=abc123"
    ]

    b23_share = "【好课分享】https://b23.tv/abcXYZ1！快来看（https://youtu.be/DIq0g3bZ7Bk）。"
    assert extract_supported_urls(b23_share) == [
        "https://b23.tv/abcXYZ1",
        "https://youtu.be/DIq0g3bZ7Bk",
    ]

    douyin_share = "8.23 复制打开抖音，看看【测试作品】 https://v.douyin.com/iRNBho6u/ 09/12"
    assert extract_supported_urls(douyin_share) == ["https://v.douyin.com/iRNBho6u/"]

    iesdouyin_share = "推荐视频：https://www.iesdouyin.com/share/video/7123456789012345678/，"
    assert extract_supported_urls(iesdouyin_share) == [
        "https://www.iesdouyin.com/share/video/7123456789012345678/"
    ]


def test_extract_supported_urls_filters_unsupported_and_spoofed_domains():
    text = (
        "普通网址 https://example.com/video/123 "
        "伪造域名 https://evil.com/?redirect=https://www.bilibili.com/video/BV1kr4h6fExw "
        "伪造后缀 https://notbilibili.com/video/BV1kr4h6fExw "
        "合法 YouTube https://www.youtube.com/watch?v=DIq0g3bZ7Bk&si=track123)"
    )
    assert extract_supported_urls(text) == [
        "https://www.youtube.com/watch?v=DIq0g3bZ7Bk&si=track123"
    ]
    assert match_supported_platform("https://notbilibili.com/video/BV1kr4h6fExw") is None
    assert match_supported_platform("ftp://youtube.com/watch?v=DIq0g3bZ7Bk") is None
    assert extract_supported_urls("") == []
    assert extract_supported_urls(None) == []


def test_identity_hint_and_canonicalize_url_key():
    assert extract_video_identity_hint(
        "https://www.bilibili.com/video/BV1kr4h6fExw/?share_source=copy_web&vd_source=xyz"
    ) == ("bilibili", "BV1kr4h6fExw")
    assert extract_video_identity_hint("https://youtu.be/DIq0g3bZ7Bk?si=999") == (
        "youtube",
        "DIq0g3bZ7Bk",
    )
    assert extract_video_identity_hint("https://www.youtube.com/shorts/DIq0g3bZ7Bk") == (
        "youtube",
        "DIq0g3bZ7Bk",
    )
    assert extract_video_identity_hint("https://www.douyin.com/video/7123456789012345678") == (
        "douyin",
        "7123456789012345678",
    )
    assert extract_video_identity_hint("https://www.douyin.com/discover?modal_id=7123456789012345678") == (
        "douyin",
        "7123456789012345678",
    )
    assert extract_video_identity_hint("https://www.tiktok.com/@alice/video/7300000000000000001") == (
        "tiktok",
        "7300000000000000001",
    )
    assert match_supported_platform("https://vm.tiktok.com/ZM6abc123/") == "tiktok"
    assert match_supported_platform("https://vt.tiktok.com/ZS6xyz456/") == "tiktok"
    assert extract_video_identity_hint("https://b23.tv/abcXYZ1") is None

    # 同一视频不同分享追踪参数归一为同一去重键
    k1 = canonicalize_url_key("https://www.bilibili.com/video/BV1kr4h6fExw/?vd_source=aaa")
    k2 = canonicalize_url_key("https://www.bilibili.com/video/BV1kr4h6fExw/?share_source=copy_web")
    assert k1 == k2 == "bilibili:BV1kr4h6fExw"

    # 短链剥离追踪参数后归一
    s1 = canonicalize_url_key("https://b23.tv/abcXYZ1?utm_source=wechat")
    s2 = canonicalize_url_key("https://b23.tv/abcXYZ1")
    assert s1 == s2


# ---- 2. 零依赖剪贴板读取容错 ----

def test_clipboard_windows_retry_on_busy_and_non_text_fallback(monkeypatch):
    monkeypatch.setattr(clipboard_mod.sys, "platform", "win32")
    slept: list[float] = []

    # (a) 前两次被占用，第三次成功读取
    calls = {"n": 0}

    def _flaky_once():
        calls["n"] += 1
        if calls["n"] < 3:
            return False, None
        return True, "https://youtu.be/DIq0g3bZ7Bk"

    monkeypatch.setattr(clipboard_mod, "_read_windows_clipboard_once", _flaky_once)
    assert read_clipboard_text(retries=3, retry_delay=0.01, sleep_fn=slept.append) == "https://youtu.be/DIq0g3bZ7Bk"
    assert len(slept) == 2

    # (b) 非文本剪贴板（如图片/文件）：直接返回 None，不重试
    slept.clear()
    monkeypatch.setattr(clipboard_mod, "_read_windows_clipboard_once", lambda: (True, None))
    assert read_clipboard_text(retries=3, retry_delay=0.01, sleep_fn=slept.append) is None
    assert slept == []

    # (c) 持续占用或异常：安全返回 None，绝不抛异常
    monkeypatch.setattr(clipboard_mod, "_read_windows_clipboard_once", lambda: (_ for _ in ()).throw(OSError("busy")))
    assert read_clipboard_text(retries=2, retry_delay=0.0, sleep_fn=slept.append) is None


def test_clipboard_posix_graceful_fallback_without_tools(monkeypatch):
    monkeypatch.setattr(clipboard_mod.sys, "platform", "linux")
    monkeypatch.setattr(clipboard_mod.shutil, "which", lambda _name: None)
    assert read_clipboard_text() is None


# ---- 3. 桌面通知无黑框传参、脱敏与优雅降级 ----

def test_desktop_notification_disabled_and_linux_headless_fallback(monkeypatch, caplog):
    assert send_desktop_notification("PeakTome", "hello", enabled=False) is False

    monkeypatch.setattr(notify_mod.sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    with caplog.at_level(logging.INFO):
        ok = send_desktop_notification("PeakTome", "处理失败 sk-" + "abcdef1234567890abcd")
    assert ok is False
    assert "abcdef1234567890abcd" not in caplog.text
    assert "***" in caplog.text


def test_desktop_notification_windows_silent_popen_and_secret_redaction(monkeypatch):
    monkeypatch.setattr(notify_mod.sys, "platform", "win32")
    monkeypatch.setattr(notify_mod.shutil, "which", lambda name: "powershell.exe" if name == "powershell" else None)

    recorded: dict = {}

    def _fake_popen(cmd, **kwargs):
        recorded["cmd"] = cmd
        recorded["kwargs"] = kwargs
        return object()

    monkeypatch.setattr(notify_mod.subprocess, "Popen", _fake_popen)
    ok = send_desktop_notification(
        "PeakTome",
        "失败原因：token sk-" + "abcdef1234567890abcd\n换行测试",
        enabled=True,
    )
    assert ok is True
    assert "-WindowStyle" in recorded["cmd"]
    assert "Hidden" in recorded["cmd"]
    env = recorded["kwargs"]["env"]
    assert env["PEAKTOME_NOTIFY_TITLE"] == "PeakTome"
    assert "abcdef1234567890abcd" not in env["PEAKTOME_NOTIFY_MSG"]
    assert "***" in env["PEAKTOME_NOTIFY_MSG"]
    assert "\n" not in env["PEAKTOME_NOTIFY_MSG"]
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        assert recorded["kwargs"]["creationflags"] == subprocess.CREATE_NO_WINDOW

    # Popen 抛 OSError 时优雅降级返回 False，绝不抛异常
    monkeypatch.setattr(notify_mod.subprocess, "Popen", lambda *a, **kw: (_ for _ in ()).throw(OSError("no ps")))
    assert send_desktop_notification("PeakTome", "测试") is False
