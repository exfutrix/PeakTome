"""yt-dlp 封装：统一 YouTube / Bilibili 的元数据提取、下载与字幕获取。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from videokb.utils.paths import ensure_within_dir, platform_scoped_dir, safe_identity_stem


class MissingOptionalDependencyError(RuntimeError):
    """用户尚未安装所需的可选外部 Python 依赖（如 yt-dlp）时抛出。"""


def _ytdlp():
    try:
        import yt_dlp
    except ModuleNotFoundError as e:
        if e.name == "yt_dlp":
            raise MissingOptionalDependencyError(
                '未安装可选下载依赖 yt-dlp，请先运行: pip install -e ".[download]"'
            ) from e
        raise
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


def download_media(
    url: str,
    dest_dir: Path,
    *,
    audio_only: bool = True,
    platform: str | None = None,
    platform_id: str | None = None,
) -> Path:
    """下载媒体到平台隔离目录，返回文件路径（默认只取音频，供 ASR）。

    通过平台子目录 + 稳定身份主名 + 媒体类型后缀 (.audio/.video) 隔离不同平台与不同媒体类型，
    避免跨平台同 ID 冲突、同视频音视频互覆以及异常 ID 导致的路径穿越。
    """
    target_dir = platform_scoped_dir(dest_dir, platform) if platform else dest_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    media_kind = "audio" if audio_only else "video"
    if platform_id:
        stem = safe_identity_stem(platform or "media", platform_id)
        outtmpl = str(ensure_within_dir(target_dir, target_dir / f"{stem}.{media_kind}.%(ext)s"))
    else:
        outtmpl = str(target_dir / f"%(id)s.{media_kind}.%(ext)s")

    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "outtmpl": outtmpl,
        "format": "bestaudio/best" if audio_only else "best",
        "noplaylist": True,
        "noprogress": True,
    }
    with _ytdlp().YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        out_path = Path(ydl.prepare_filename(info))
        return ensure_within_dir(target_dir, out_path)


def download_subtitles(
    url: str,
    dest_dir: Path,
    *,
    platform_id: str,
    platform: str | None = None,
    langs: list[str] | None = None,
) -> Path | None:
    """下载官方字幕（含自动字幕）到平台隔离目录，返回 .srt 路径或 None。

    使用平台子目录 + 稳定身份主名与精确前缀匹配（<stem>.srt 或 <stem>.<lang>.srt），
    避免共享目录跨平台串台、通配符注入及前缀误匹配。
    """
    target_dir = platform_scoped_dir(dest_dir, platform) if platform else dest_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    stem = safe_identity_stem(platform or "sub", platform_id)
    outtmpl = str(ensure_within_dir(target_dir, target_dir / f"{stem}.%(ext)s"))

    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "writesubtitles": True,
        "writeautomaticsub": True,
        "subtitleslangs": langs or ["zh-CN", "zh", "zh-Hans", "en"],
        "subtitlesformat": "srt",
        "outtmpl": outtmpl,
        "noprogress": True,
    }
    with _ytdlp().YoutubeDL(opts) as ydl:
        ydl.extract_info(url, download=False)
    srt_files = sorted(
        p
        for p in target_dir.iterdir()
        if p.is_file()
        and p.suffix.lower() == ".srt"
        and (p.stem == stem or p.stem.startswith(f"{stem}."))
    )
    return srt_files[0] if srt_files else None
