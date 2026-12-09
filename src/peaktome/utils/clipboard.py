"""零第三方依赖的跨平台剪贴板纯文本读取封装（Windows 优先使用 ctypes Win32 API）。"""
from __future__ import annotations

import logging
import shutil
import subprocess
import sys
import time
from typing import Callable

log = logging.getLogger(__name__)

_CF_UNICODETEXT = 13


def _read_windows_clipboard_once() -> tuple[bool, str | None]:
    """尝试单次读取 Windows 剪贴板 Unicode 文本。

    返回 `(opened_ok, text)`：
    - `(False, None)` 表示剪贴板正被其他进程占用（可短暂重试）；
    - `(True, None)` 表示剪贴板中无文本（如复制了图片/文件）或锁定为空；
    - `(True, str)` 表示成功读取到文本。
    """
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE

    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL

    if not user32.OpenClipboard(None):
        return False, None
    try:
        if not user32.IsClipboardFormatAvailable(_CF_UNICODETEXT):
            return True, None
        handle = user32.GetClipboardData(_CF_UNICODETEXT)
        if not handle:
            return True, None
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return True, None
        try:
            return True, ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def _read_windows_clipboard(
    *,
    retries: int = 3,
    retry_delay: float = 0.05,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> str | None:
    attempts = max(1, int(retries))
    for idx in range(attempts):
        try:
            opened, text = _read_windows_clipboard_once()
        except Exception as e:
            log.debug("读取 Windows 剪贴板异常: %s", e)
            return None
        if opened:
            return text
        if idx + 1 < attempts and retry_delay > 0:
            sleep_fn(retry_delay)
    return None


def _read_posix_clipboard() -> str | None:
    candidates: list[list[str]] = []
    if sys.platform == "darwin":
        candidates.append(["pbpaste"])
    else:
        candidates.extend(
            [
                ["wl-paste", "--no-newline"],
                ["xclip", "-o", "-selection", "clipboard"],
                ["xsel", "--clipboard", "--output"],
            ]
        )
    for cmd in candidates:
        if shutil.which(cmd[0]) is None:
            continue
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=2.0,
                check=False,
            )
            if proc.returncode == 0:
                return proc.stdout
        except Exception as e:
            log.debug("读取剪贴板命令 %s 失败: %s", cmd[0], e)
            continue
    return None


def read_clipboard_text(
    *,
    retries: int = 3,
    retry_delay: float = 0.05,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> str | None:
    """安全读取系统剪贴板纯文本内容；非文本、占用超限或无桌面环境均返回 None，绝不抛异常。"""
    if sys.platform == "win32":
        return _read_windows_clipboard(
            retries=retries,
            retry_delay=retry_delay,
            sleep_fn=sleep_fn,
        )
    return _read_posix_clipboard()
