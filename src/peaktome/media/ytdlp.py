"""yt-dlp 封装：统一 YouTube / Bilibili 的元数据提取、下载与字幕获取。"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from peaktome.utils.log import redact_secrets
from peaktome.utils.paths import ensure_within_dir, platform_scoped_dir, safe_identity_stem

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")
_BOT_OR_AUTH_HINT_RE = re.compile(
    r"(?:not a bot|sign in to confirm|use --cookies|login required|cookies-from-browser)",
    re.IGNORECASE,
)


class MediaDownloadError(RuntimeError):
    """平台元数据/字幕/媒体拉取失败（如反机器人校验、视频不可用或鉴权失败）时抛出的已脱敏领域异常。"""


def _ytdlp_error_types(ytdlp_mod: Any) -> tuple[type[BaseException], ...]:
    utils_mod = getattr(ytdlp_mod, "utils", None)
    types: list[type[BaseException]] = []
    for name in ("DownloadError", "ExtractorError"):
        cls = getattr(utils_mod, name, None)
        if isinstance(cls, type) and issubclass(cls, BaseException):
            types.append(cls)
    return tuple(types)


def _wrap_ytdlp_download_error(
    exc: BaseException,
    *,
    action: str,
    cookiefile_path: str | None = None,
) -> MediaDownloadError:
    raw = _ANSI_ESCAPE_RE.sub("", str(exc) or "")
    if cookiefile_path:
        raw = raw.replace(cookiefile_path, "<cookiefile>")
    redacted = redact_secrets(raw)
    summary = " ".join(redacted.split())[:300]
    hint = ""
    if _BOT_OR_AUTH_HINT_RE.search(redacted):
        hint = "（提示：目标平台触发登录/反机器人校验，建议通过浏览器插件播放视频后直投音频流（无需导出 Cookie），或在 .env 中配置 YTDLP_COOKIES_FROM_BROWSER / YTDLP_COOKIEFILE 后重试）"
    elif "403" in redacted:
        hint = "（提示：目标平台触发 403 风控拦截，可尝试使用 PeakTome 浏览器插件直投、切换网络环境，或在 .env 中配置 Cookie 后重试）"
    return MediaDownloadError(f"{action}失败：{summary}{hint}")

SUPPORTED_COOKIE_BROWSERS: frozenset[str] = frozenset(
    {"brave", "chrome", "chromium", "edge", "firefox", "opera", "safari", "vivaldi", "whale"}
)


def parse_cookies_from_browser(spec: str) -> tuple[str, ...]:
    """解析并校验 yt-dlp 的 BROWSER[+KEYRING][:PROFILE][::CONTAINER] 规范。"""
    raw = (spec or "").strip()
    if not raw:
        raise ValueError("YTDLP_COOKIES_FROM_BROWSER 不能为空。")

    container: str | None = None
    if "::" in raw:
        raw, container_part = raw.split("::", 1)
        container = container_part.strip() or None

    profile: str | None = None
    if ":" in raw:
        raw, profile_part = raw.split(":", 1)
        profile = profile_part.strip() or None

    keyring: str | None = None
    if "+" in raw:
        raw, keyring_part = raw.split("+", 1)
        keyring = keyring_part.strip() or None

    browser = raw.strip().lower()
    if not browser or browser not in SUPPORTED_COOKIE_BROWSERS:
        supported = ", ".join(sorted(SUPPORTED_COOKIE_BROWSERS))
        raise ValueError(
            f"不支持的浏览器 Cookie 来源：{browser or '(空)'}（支持：{supported}）"
        )

    if profile is None and keyring is None and container is None:
        return (browser,)
    return (browser, profile, keyring, container)


def resolve_ytdlp_cookie_options(
    *,
    cookies_from_browser: str | None = None,
    cookiefile: str | None = None,
) -> dict[str, Any]:
    """解析并校验可选 yt-dlp Cookie 配置（默认关闭；两者互斥；绝不读取或泄露 Cookie 内容/敏感路径）。"""
    if cookies_from_browser is None and cookiefile is None:
        browser_val = os.environ.get("YTDLP_COOKIES_FROM_BROWSER", "").strip()
        file_val = os.environ.get("YTDLP_COOKIEFILE", "").strip()
    else:
        browser_val = (cookies_from_browser or "").strip()
        file_val = (cookiefile or "").strip()

    if not browser_val and not file_val:
        return {}

    if browser_val and file_val:
        raise ValueError(
            "不能同时配置 YTDLP_COOKIES_FROM_BROWSER 与 YTDLP_COOKIEFILE，请仅保留其一以避免隐式覆盖。"
        )

    if browser_val:
        return {"cookiesfrombrowser": parse_cookies_from_browser(browser_val)}

    cookie_path = Path(file_val).expanduser()
    if not cookie_path.exists():
        raise ValueError("YTDLP_COOKIEFILE 指定的 Cookie 文件不存在，请检查路径配置。")
    if not cookie_path.is_file():
        raise ValueError("YTDLP_COOKIEFILE 必须指向常规文件，不能是目录。")
    if not os.access(cookie_path, os.R_OK):
        raise ValueError("YTDLP_COOKIEFILE 指定的 Cookie 文件不可读，请检查文件权限。")
    return {"cookiefile": str(cookie_path)}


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


def _apply_sleep_opts(
    opts: dict[str, Any],
    *,
    sleep_interval: float = 0.0,
    max_sleep_interval: float = 0.0,
    sleep_interval_subtitles: float = 0.0,
) -> None:
    """将随机请求间隔注入 yt-dlp opts（仅当 > 0，避免默认/单条产生真实 time.sleep）。"""
    if sleep_interval > 0:
        opts["sleep_interval"] = sleep_interval
    if max_sleep_interval > 0:
        opts["max_sleep_interval"] = max_sleep_interval
    if sleep_interval_subtitles > 0:
        opts["sleep_interval_subtitles"] = sleep_interval_subtitles


def extract_info(
    url: str,
    *,
    flat: bool = False,
    cookies_from_browser: str | None = None,
    cookiefile: str | None = None,
    no_check_certificate: bool = False,
    sleep_interval: float = 0.0,
    max_sleep_interval: float = 0.0,
) -> dict:
    """提取单条/列表元数据（不下载）。flat=True 仅枚举列表条目（快）。"""
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "extract_flat": flat,
        "noprogress": True,
    }
    cookie_opts = resolve_ytdlp_cookie_options(
        cookies_from_browser=cookies_from_browser,
        cookiefile=cookiefile,
    )
    opts.update(cookie_opts)
    if no_check_certificate:
        opts["nocheckcertificate"] = True
    _apply_sleep_opts(opts, sleep_interval=sleep_interval, max_sleep_interval=max_sleep_interval)
    ytdlp_mod = _ytdlp()
    dl_errors = _ytdlp_error_types(ytdlp_mod)
    try:
        with ytdlp_mod.YoutubeDL(opts) as ydl:
            return ydl.extract_info(url, download=False)
    except dl_errors as e:
        raise _wrap_ytdlp_download_error(
            e,
            action="提取视频元数据",
            cookiefile_path=cookie_opts.get("cookiefile"),
        ) from e


def download_media(
    url: str,
    dest_dir: Path,
    *,
    audio_only: bool = True,
    platform: str | None = None,
    platform_id: str | None = None,
    cookies_from_browser: str | None = None,
    cookiefile: str | None = None,
    no_check_certificate: bool = False,
    sleep_interval: float = 0.0,
    max_sleep_interval: float = 0.0,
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
    cookie_opts = resolve_ytdlp_cookie_options(
        cookies_from_browser=cookies_from_browser,
        cookiefile=cookiefile,
    )
    opts.update(cookie_opts)
    if no_check_certificate:
        opts["nocheckcertificate"] = True
    _apply_sleep_opts(opts, sleep_interval=sleep_interval, max_sleep_interval=max_sleep_interval)
    ytdlp_mod = _ytdlp()
    dl_errors = _ytdlp_error_types(ytdlp_mod)
    try:
        with ytdlp_mod.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            out_path = Path(ydl.prepare_filename(info))
            return ensure_within_dir(target_dir, out_path)
    except dl_errors as e:
        raise _wrap_ytdlp_download_error(
            e,
            action="下载视频媒体",
            cookiefile_path=cookie_opts.get("cookiefile"),
        ) from e


DEFAULT_SUBTITLE_LANGS: tuple[str, ...] = ("zh-CN", "zh-Hans", "zh-TW", "zh-Hant", "zh", "en")
SUPPORTED_SUBTITLE_EXTS: frozenset[str] = frozenset({".srt", ".vtt"})


def _subtitle_lang_rank(lang_tag: str, langs: list[str]) -> int:
    """按配置语言优先级计算确定性排名（越小越优先）。"""
    if not lang_tag:
        return len(langs) * 2
    tag_low = lang_tag.lower()
    best = len(langs) * 2 + 1
    for idx, pref in enumerate(langs):
        pref_low = (pref or "").strip().lower()
        if not pref_low:
            continue
        if tag_low == pref_low:
            best = min(best, idx * 2)
        elif (
            tag_low.startswith(f"{pref_low}-")
            or tag_low.startswith(f"{pref_low}.")
            or tag_low.startswith(f"{pref_low}_")
        ):
            best = min(best, idx * 2 + 1)
    return best


def _is_valid_subtitle_candidate(path: Path) -> bool:
    from peaktome.ai.notes import validate_transcript_text

    try:
        if not path.is_file() or path.stat().st_size <= 0:
            return False
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    ok, _ = validate_transcript_text(text)
    return ok


def select_best_subtitle(
    target_dir: Path,
    stem: str,
    langs: list[str] | tuple[str, ...] | None = None,
) -> Path | None:
    """在 target_dir 中按确定性规则挑选最佳有效字幕文件。

    排序规则：(语言优先级, 格式优先级 [.srt < .vtt], 文件名小写)：
    - 仅匹配 `<stem>.{srt,vtt}` 或 `<stem>.<lang>.{srt,vtt}`，避免前缀串台；
    - 跳过 0 字节或仅含时间轴/元数据的无效字幕文件；
    - 语言优先级高于格式优先级（如中文 VTT 优于英文 SRT），同一语言下 SRT 优先于 VTT。
    """
    if not target_dir.is_dir():
        return None
    effective_langs = list(langs) if langs else list(DEFAULT_SUBTITLE_LANGS)
    candidates: list[tuple[int, int, str, Path]] = []
    for p in target_dir.iterdir():
        if not p.is_file():
            continue
        ext = p.suffix.lower()
        if ext not in SUPPORTED_SUBTITLE_EXTS:
            continue
        if p.stem != stem and not p.stem.startswith(f"{stem}."):
            continue
        if not _is_valid_subtitle_candidate(p):
            continue
        lang_tag = "" if p.stem == stem else p.stem[len(stem) + 1 :]
        lang_rank = _subtitle_lang_rank(lang_tag, effective_langs)
        fmt_rank = 0 if ext == ".srt" else 1
        candidates.append((lang_rank, fmt_rank, p.name.lower(), p))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    return candidates[0][3]


def download_subtitles(
    url: str,
    dest_dir: Path,
    *,
    platform_id: str,
    platform: str | None = None,
    langs: list[str] | None = None,
    cookies_from_browser: str | None = None,
    cookiefile: str | None = None,
    no_check_certificate: bool = False,
    sleep_interval: float = 0.0,
    max_sleep_interval: float = 0.0,
    sleep_interval_subtitles: float = 0.0,
) -> Path | None:
    """下载官方字幕（含自动字幕）到平台隔离目录，返回最佳有效 .srt/.vtt 路径或 None。

    使用平台子目录 + 稳定身份主名与精确前缀匹配（<stem>.{srt,vtt} 或 <stem>.<lang>.{srt,vtt}），
    按语言优先级为主、同语言 SRT 优先于 VTT 的确定性规则择优，避免字母序误选与前缀串台。
    """
    target_dir = platform_scoped_dir(dest_dir, platform) if platform else dest_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    stem = safe_identity_stem(platform or "sub", platform_id)
    outtmpl = str(ensure_within_dir(target_dir, target_dir / f"{stem}.%(ext)s"))
    effective_langs = list(langs) if langs else list(DEFAULT_SUBTITLE_LANGS)

    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "writesubtitles": True,
        "writeautomaticsub": True,
        "subtitleslangs": effective_langs,
        "subtitlesformat": "srt/vtt/best",
        "outtmpl": outtmpl,
        "noprogress": True,
    }
    cookie_opts = resolve_ytdlp_cookie_options(
        cookies_from_browser=cookies_from_browser,
        cookiefile=cookiefile,
    )
    opts.update(cookie_opts)
    if no_check_certificate:
        opts["nocheckcertificate"] = True
    _apply_sleep_opts(
        opts,
        sleep_interval=sleep_interval,
        max_sleep_interval=max_sleep_interval,
        sleep_interval_subtitles=sleep_interval_subtitles,
    )
    ytdlp_mod = _ytdlp()
    dl_errors = _ytdlp_error_types(ytdlp_mod)
    try:
        with ytdlp_mod.YoutubeDL(opts) as ydl:
            ydl.extract_info(url, download=False)
    except dl_errors as e:
        raise _wrap_ytdlp_download_error(
            e,
            action="获取官方字幕",
            cookiefile_path=cookie_opts.get("cookiefile"),
        ) from e
    return select_best_subtitle(target_dir, stem, effective_langs)
