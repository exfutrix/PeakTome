"""yt-dlp 封装：统一 YouTube / Bilibili 的元数据提取、下载与字幕获取。"""
from __future__ import annotations

from pathlib import Path
from typing import Any


def _ytdlp():
    import yt_dlp
    return yt_dlp


def extract_info(url: str, *, flat: bool = False) -> dict:
    """提取单条/列表元数据（不下载）。flat=True 仅枚举列表条目（快）。"""
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "extract_flat": flat,
        "noprogress": True,
    }
    with _ytdlp().YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)


def download_media(url: str, dest_dir: Path, *, audio_only: bool = True) -> Path:
    """下载媒体到 dest_dir，返回文件路径（默认只取音频，供 ASR）。"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "outtmpl": str(dest_dir / "%(id)s.%(ext)s"),
        "format": "bestaudio/best" if audio_only else "best",
        "noplaylist": True,
        "noprogress": True,
    }
    with _ytdlp().YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        return Path(ydl.prepare_filename(info))


def download_subtitles(url: str, dest_dir: Path, *, platform_id: str, langs: list[str] | None = None) -> Path | None:
    """下载官方字幕（含自动字幕）到 dest_dir，返回 .srt 路径或 None。

    platform_id 用于命名字幕文件并精确匹配，避免共享目录下串台。
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "writesubtitles": True,
        "writeautomaticsub": True,
        "subtitleslangs": langs or ["zh-CN", "zh", "zh-Hans", "en"],
        "subtitlesformat": "srt",
        "outtmpl": str(dest_dir / f"{platform_id}.%(ext)s"),
        "noprogress": True,
    }
    with _ytdlp().YoutubeDL(opts) as ydl:
        ydl.extract_info(url, download=False)
    srt_files = sorted(dest_dir.glob(f"{platform_id}*.srt"))
    return srt_files[0] if srt_files else None
