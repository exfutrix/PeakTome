"""分享文案 URL 提取、平台识别与规范化去重键（零外部依赖）。"""
from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# 匹配 http(s) 链接，排除空白、尖括号、引号与常见中文全角标点/空白
_RAW_URL_RE = re.compile(
    r"https?://[^\s<>\"'`\u3000\u3001\u3002\uff01\uff0c\uff1a\uff1b\uff1f"
    r"\u300a\u300b\u300c\u300d\u300e\u300f\u3010\u3011\uff08\uff09\u201c\u201d\u2018\u2019]+",
    re.IGNORECASE,
)

# 尾随标点与失配右括号清理集合
_TRAILING_PUNCT = ".,;:!?~'\"`·…"
_CLOSING_TO_OPENING = {")": "(", "]": "[", "}": "{"}

_BILIBILI_BV_RE = re.compile(r"(BV[0-9A-Za-z]{10})(?![0-9A-Za-z])")
_BILIBILI_AV_RE = re.compile(r"/(av\d+)(?:/|$|\?)", re.IGNORECASE)
_YOUTUBE_ID_RE = re.compile(r"^[0-9A-Za-z_-]{11}$")
_YOUTUBE_PATH_ID_RE = re.compile(r"^/(?:shorts|live|embed|v)/([0-9A-Za-z_-]{11})(?:/|$)")
_DOUYIN_PATH_ID_RE = re.compile(r"^/(?:share/)?(?:video|note)/(\d+)(?:/|$)")
_TIKTOK_PATH_ID_RE = re.compile(r"^/(?:@[^/]+/)?(?:video|v)/(\d+)(?:/|$)")
_NUMERIC_ID_RE = re.compile(r"^\d{10,22}$")

_TRACKING_QUERY_KEYS: frozenset[str] = frozenset(
    {
        "vd_source",
        "share_source",
        "share_medium",
        "share_plat",
        "share_session_id",
        "share_tag",
        "share_from",
        "spm_id_from",
        "from_spmid",
        "buvid",
        "is_story_h5",
        "mid",
        "plat_id",
        "timestamp",
        "unique_k",
        "up_id",
        "si",
        "feature",
        "pp",
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
    }
)


def _trim_trailing_noise(raw_url: str) -> str:
    """清理链接尾随标点与未成对的右括号，保留合法成对括号。"""
    url = raw_url.strip()
    while url:
        last = url[-1]
        if last in _TRAILING_PUNCT:
            url = url[:-1]
            continue
        if last in _CLOSING_TO_OPENING:
            opening = _CLOSING_TO_OPENING[last]
            if url.count(last) > url.count(opening):
                url = url[:-1]
                continue
        break
    return url


def match_supported_platform(url: str) -> str | None:
    """严格按 URL 主机名识别 KnowReel 支持的平台（youtube / bilibili / douyin），不支持返回 None。"""
    try:
        parsed = urlsplit((url or "").strip())
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https"):
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return None
    if host == "youtube.com" or host.endswith(".youtube.com") or host == "youtu.be":
        return "youtube"
    if host == "bilibili.com" or host.endswith(".bilibili.com") or host == "b23.tv":
        return "bilibili"
    if (
        host == "douyin.com"
        or host.endswith(".douyin.com")
        or host == "iesdouyin.com"
        or host.endswith(".iesdouyin.com")
    ):
        return "douyin"
    if host == "tiktok.com" or host.endswith(".tiktok.com"):
        return "tiktok"
    return None


def extract_supported_urls(text: str | None) -> list[str]:
    """从任意分享文案中提取 KnowReel 支持的平台视频链接，清理尾随噪声并去重保序。"""
    if not text or not isinstance(text, str):
        return []
    found: list[str] = []
    seen: set[str] = set()
    for match in _RAW_URL_RE.finditer(text):
        cleaned = _trim_trailing_noise(match.group(0))
        if not cleaned:
            continue
        if match_supported_platform(cleaned) is None:
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            found.append(cleaned)
    return found


def extract_video_identity_hint(url: str) -> tuple[str, str] | None:
    """纯离线从规范链接中解析 (platform, platform_id) 提示；短链或列表链接返回 None。"""
    platform = match_supported_platform(url)
    if platform is None:
        return None
    parsed = urlsplit(url.strip())
    host = (parsed.hostname or "").lower().rstrip(".")
    path = parsed.path or ""

    if platform == "bilibili":
        m_bv = _BILIBILI_BV_RE.search(path)
        if m_bv:
            return ("bilibili", m_bv.group(1))
        m_av = _BILIBILI_AV_RE.search(path)
        if m_av:
            return ("bilibili", m_av.group(1).lower())
        return None

    if platform == "youtube":
        if host == "youtu.be":
            seg = path.strip("/").split("/")[0] if path.strip("/") else ""
            if _YOUTUBE_ID_RE.fullmatch(seg):
                return ("youtube", seg)
            return None
        for k, v in parse_qsl(parsed.query, keep_blank_values=False):
            if k == "v" and _YOUTUBE_ID_RE.fullmatch(v):
                return ("youtube", v)
        m_path = _YOUTUBE_PATH_ID_RE.match(path)
        if m_path:
            return ("youtube", m_path.group(1))
        return None

    if platform == "douyin":
        m_dy = _DOUYIN_PATH_ID_RE.match(path)
        if m_dy:
            return ("douyin", m_dy.group(1))
        for k, v in parse_qsl(parsed.query, keep_blank_values=False):
            if k == "modal_id" and _NUMERIC_ID_RE.fullmatch(v):
                return ("douyin", v)
        return None

    if platform == "tiktok":
        m_tt = _TIKTOK_PATH_ID_RE.match(path)
        if m_tt:
            return ("tiktok", m_tt.group(1))
        return None

    return None


def canonicalize_url_key(url: str) -> str:
    """生成稳定的会话去重键：能识别视频 ID 时归一为 platform:id，否则剥离分享追踪参数。"""
    hint = extract_video_identity_hint(url)
    if hint is not None:
        return f"{hint[0]}:{hint[1]}"
    parsed = urlsplit((url or "").strip())
    scheme = parsed.scheme.lower() or "https"
    host = (parsed.hostname or "").lower().rstrip(".")
    netloc = f"{host}:{parsed.port}" if parsed.port else host
    path = parsed.path.rstrip("/") or "/"
    kept_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_QUERY_KEYS
    ]
    kept_query.sort()
    return urlunsplit((scheme, netloc, path, urlencode(kept_query), ""))
