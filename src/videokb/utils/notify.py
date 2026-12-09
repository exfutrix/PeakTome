"""零第三方依赖的轻量桌面通知封装（脱敏、无黑框、跨平台优雅降级）。"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys

from .log import redact_secrets

log = logging.getLogger(__name__)

# Windows 静默通知脚本：通过环境变量读取标题和正文（杜绝命令行注入），
# 优先调用原生 WinRT Toast，失败时优雅回退至 NotifyIcon 气泡通知。
_WIN_NOTIFY_PS_SCRIPT = r"""
$ErrorActionPreference = 'SilentlyContinue'
$title = $env:KNOWREEL_NOTIFY_TITLE
$msg = $env:KNOWREEL_NOTIFY_MSG
try {
    [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
    [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
    $escTitle = [System.Security.SecurityElement]::Escape($title)
    $escMsg = [System.Security.SecurityElement]::Escape($msg)
    $xmlStr = "<toast><visual><binding template='ToastGeneric'><text>$escTitle</text><text>$escMsg</text></binding></visual></toast>"
    $xml = New-Object Windows.Data.Xml.Dom.XmlDocument
    $xml.LoadXml($xmlStr)
    $toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
    $appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
    [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)
    exit 0
} catch {
}
try {
    Add-Type -AssemblyName System.Windows.Forms
    Add-Type -AssemblyName System.Drawing
    $n = New-Object System.Windows.Forms.NotifyIcon
    $n.Icon = [System.Drawing.SystemIcons]::Information
    $n.BalloonTipTitle = $title
    $n.BalloonTipText = $msg
    $n.Visible = $true
    $n.ShowBalloonTip(3000)
    Start-Sleep -Milliseconds 3500
    $n.Dispose()
} catch {
}
""".strip()


def _sanitize_notification_text(text: str, max_len: int = 160) -> str:
    cleaned = redact_secrets(str(text or ""))
    cleaned = " ".join(cleaned.replace("\r", " ").replace("\n", " ").split())
    if len(cleaned) > max_len:
        return cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def _send_windows_notification(title: str, message: str) -> bool:
    ps = shutil.which("powershell") or shutil.which("pwsh")
    if not ps:
        log.info("[通知降级] %s: %s", title, message)
        return False

    env = os.environ.copy()
    env["KNOWREEL_NOTIFY_TITLE"] = title
    env["KNOWREEL_NOTIFY_MSG"] = message

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    startupinfo = None
    if hasattr(subprocess, "STARTUPINFO"):
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 0)
        startupinfo.wShowWindow = 0

    try:
        subprocess.Popen(
            [ps, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", _WIN_NOTIFY_PS_SCRIPT],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
            startupinfo=startupinfo,
        )
        return True
    except Exception as e:
        log.info("[通知降级] %s: %s (%s)", title, message, e)
        return False


def _send_macos_notification(title: str, message: str) -> bool:
    if not shutil.which("osascript"):
        log.info("[通知降级] %s: %s", title, message)
        return False
    try:
        subprocess.Popen(
            [
                "osascript",
                "-e",
                "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run",
                title,
                message,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except Exception as e:
        log.info("[通知降级] %s: %s (%s)", title, message, e)
        return False


def _send_linux_notification(title: str, message: str) -> bool:
    has_display = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    if not has_display or not shutil.which("notify-send"):
        log.info("[通知降级] %s: %s", title, message)
        return False
    try:
        subprocess.Popen(
            ["notify-send", "--app-name=KnowReel", title, message],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except Exception as e:
        log.info("[通知降级] %s: %s (%s)", title, message, e)
        return False


def send_desktop_notification(title: str, message: str, *, enabled: bool = True) -> bool:
    """发送轻量原生桌面通知；禁用、无桌面环境或调用失败时优雅降级为日志，绝不抛异常。"""
    safe_title = _sanitize_notification_text(title, max_len=80) or "KnowReel"
    safe_msg = _sanitize_notification_text(message, max_len=200)
    if not enabled:
        return False
    if sys.platform == "win32":
        return _send_windows_notification(safe_title, safe_msg)
    if sys.platform == "darwin":
        return _send_macos_notification(safe_title, safe_msg)
    return _send_linux_notification(safe_title, safe_msg)
