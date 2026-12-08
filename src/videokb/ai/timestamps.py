"""可验证来源的视频时间戳平台跳转链接生成（纯内存、幂等、Markdown 安全）。

设计边界：
- 仅对可追溯到原始 SRT/VTT 字幕实际时间区间的候选时间戳生成跳转链接；
  无字幕时间源、不在任何字幕区间内、字幕序号与时间不匹配或超出已知视频时长的时间戳一律保留纯文本。
- 绝不将 LLM 自行编造的时间戳视为可信来源，绝不仅凭 `timestamp <= video_duration` 判定合法。
- 仅支持 URL 规则经过独立验证的平台（YouTube 11 位 ID、Bilibili BV/av ID）；
  Douyin 与其他未验证平台或非法/缺失视频 ID 一律保留纯文本。
- 严格保护围栏代码块、行内代码、已有 Markdown 链接/图片、引用链接、Obsidian 双链与 HTML 注释，
  确保重复执行完全幂等，绝不修改原始 SRT 或用户手工笔记。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from videokb.models.enums import Platform

from .chunking import parse_srt_blocks

SUPPORTED_DEEP_LINK_PLATFORMS: frozenset[str] = frozenset(
    {Platform.YOUTUBE.value, Platform.BILIBILI.value}
)

_SRT_TIME_RE = re.compile(
    r"^(?:(?P<h>\d{1,2}):)?(?P<m>\d{2}):(?P<s>\d{2})[,.](?P<ms>\d{3})$"
)
_DISPLAY_TIME_RE = re.compile(
    r"^(?:(?P<h>\d{1,2}):)?(?P<m>\d{1,2}):(?P<s>\d{2})$"
)
_TIMESTAMP_TOKEN_RE = re.compile(
    r"^\[(?P<clock>(?:\d{1,2}:)?\d{1,2}:\d{2})(?:\s+#(?P<cue>\d+))?\]"
)
_YOUTUBE_ID_RE = re.compile(r"^[0-9A-Za-z_-]{11}$")
_BILIBILI_BV_RE = re.compile(r"^BV[0-9A-Za-z]{10}$")
_BILIBILI_AV_RE = re.compile(r"^av\d+$")
_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_AUTOLINK_RE = re.compile(r"^<https?://[^>\s]+>")
_REF_DEF_RE = re.compile(r"^[ ]{0,3}\[[^\]]+\]:[ \t]+\S+")


@dataclass(frozen=True)
class VerifiedCueSpan:
    """源自原始 SRT/VTT 字幕的可验证时间区间（整数秒闭区间 [start_sec, end_sec]）。"""

    source_index: str
    start_sec: int
    end_sec: int


@dataclass(frozen=True)
class TimestampSourceIndex:
    """从原始 SRT/VTT 字幕提取的可验证时间戳证据索引。"""

    cues: tuple[VerifiedCueSpan, ...]
    by_index: dict[str, tuple[VerifiedCueSpan, ...]]

    @property
    def has_verified_cues(self) -> bool:
        return bool(self.cues)


def parse_srt_time_to_seconds(ts: str) -> int | None:
    """解析 SRT/VTT 时间字符串（如 00:01:25,300 或 01:25.000）为向下取整秒数。"""
    m = _SRT_TIME_RE.match((ts or "").strip())
    if not m:
        return None
    h = int(m.group("h")) if m.group("h") is not None else 0
    minutes = int(m.group("m"))
    seconds = int(m.group("s"))
    if seconds >= 60:
        return None
    if m.group("h") is not None and minutes >= 60:
        return None
    return h * 3600 + minutes * 60 + seconds


def parse_display_timestamp(clock: str) -> int | None:
    """解析笔记中展示的时钟时间戳（MM:SS 或 HH:MM:SS）为整数秒，非法钟表字段返回 None。"""
    m = _DISPLAY_TIME_RE.match((clock or "").strip())
    if not m:
        return None
    h = int(m.group("h")) if m.group("h") is not None else 0
    minutes = int(m.group("m"))
    seconds = int(m.group("s"))
    if seconds >= 60:
        return None
    if m.group("h") is not None and minutes >= 60:
        return None
    return h * 3600 + minutes * 60 + seconds


def build_timestamp_source_index(transcript_text: str) -> TimestampSourceIndex:
    """从原始 SRT/VTT 逐字稿构建可验证时间区间索引（纯只读内存解析）。"""
    if not transcript_text or not transcript_text.strip():
        return TimestampSourceIndex(cues=(), by_index={})

    blocks = parse_srt_blocks(transcript_text)
    cues: list[VerifiedCueSpan] = []
    grouped: dict[str, list[VerifiedCueSpan]] = {}

    for block in blocks:
        if not block.start_time or not block.end_time:
            continue
        start_sec = parse_srt_time_to_seconds(block.start_time)
        end_sec = parse_srt_time_to_seconds(block.end_time)
        if start_sec is None or end_sec is None or end_sec < start_sec:
            continue
        idx = (block.source_index or "").strip()
        span = VerifiedCueSpan(source_index=idx, start_sec=start_sec, end_sec=end_sec)
        cues.append(span)
        if idx:
            grouped.setdefault(idx, []).append(span)

    return TimestampSourceIndex(
        cues=tuple(cues),
        by_index={k: tuple(v) for k, v in grouped.items()},
    )


def is_verified_timestamp(
    seconds: int,
    source_index: TimestampSourceIndex,
    *,
    cue_index: str | None = None,
    video_duration: int = 0,
) -> bool:
    """判断候选时间戳是否具备原始字幕来源依据且未超出已知视频时长。

    规则：
    - 无有效字幕时间轴来源时一律返回 False（绝不退化为仅按 video_duration 判定）。
    - 已知 video_duration > 0 且 seconds > video_duration 时返回 False。
    - 带字幕序号 `[MM:SS #N]` 时，要求字幕序号 #N 真实存在且 seconds 落在该序号字幕的真实区间内。
    - 不带序号 `[MM:SS]` 时，要求 seconds 落在至少一条真实字幕区间 `[start_sec, end_sec]` 内。
    """
    if seconds < 0:
        return False
    if not source_index.has_verified_cues:
        return False
    if video_duration > 0 and seconds > video_duration:
        return False

    if cue_index is not None:
        matched = source_index.by_index.get(cue_index)
        if not matched:
            return False
        return any(c.start_sec <= seconds <= c.end_sec for c in matched)

    return any(c.start_sec <= seconds <= c.end_sec for c in source_index.cues)


def _extract_bilibili_part_number(source_url: str, platform_id: str) -> int | None:
    """仅当 source_url 指向同一 Bilibili 视频且含合法分 P 参数（>=2）时提取 p 值。"""
    u = (source_url or "").strip()
    if not u:
        return None
    parsed = urlsplit(u)
    host = (parsed.hostname or "").lower()
    if not (host == "bilibili.com" or host.endswith(".bilibili.com")):
        return None
    if platform_id not in parsed.path:
        return None
    p_vals = parse_qs(parsed.query).get("p")
    if not p_vals or not p_vals[0].isdigit():
        return None
    p_num = int(p_vals[0])
    return p_num if p_num >= 2 else None


def build_platform_timestamp_url(
    platform: Platform | str,
    platform_id: str,
    seconds: int,
    *,
    source_url: str = "",
) -> str | None:
    """为经过独立验证的平台构建规范时间戳跳转 URL；未支持平台或非法 ID 返回 None。

    已验证平台规则：
    - youtube（11 位 [0-9A-Za-z_-] ID）：https://www.youtube.com/watch?v=<id>&t=<sec>s
    - bilibili（BV + 10 位字母数字，或 av + 数字）：https://www.bilibili.com/video/<id>?t=<sec>
      （若原链接含合法同视频分 P 参数 p>=2，保留为 ?p=<p>&t=<sec>）
    - douyin 及其他未知平台：返回 None（保留纯文本）。
    """
    plat = platform.value if isinstance(platform, Platform) else str(platform or "").strip().lower()
    pid = str(platform_id or "").strip()
    if not pid or seconds < 0:
        return None

    if plat == Platform.YOUTUBE.value:
        if not _YOUTUBE_ID_RE.fullmatch(pid):
            return None
        return f"https://www.youtube.com/watch?v={pid}&t={seconds}s"

    if plat == Platform.BILIBILI.value:
        if not (_BILIBILI_BV_RE.fullmatch(pid) or _BILIBILI_AV_RE.fullmatch(pid)):
            return None
        part_num = _extract_bilibili_part_number(source_url, pid)
        if part_num is not None:
            return f"https://www.bilibili.com/video/{pid}?p={part_num}&t={seconds}"
        return f"https://www.bilibili.com/video/{pid}?t={seconds}"

    return None


def _is_escaped(line: str, pos: int) -> bool:
    backslashes = 0
    k = pos - 1
    while k >= 0 and line[k] == "\\":
        backslashes += 1
        k -= 1
    return (backslashes % 2) == 1


def _find_inline_code_end(line: str, start: int) -> int | None:
    """给定 start 处的反引号起点，返回匹配闭合反引号之后的结束索引；未闭合返回 None。"""
    n = len(line)
    tick_end = start
    while tick_end < n and line[tick_end] == "`":
        tick_end += 1
    tick_len = tick_end - start

    i = tick_end
    while i < n:
        if line[i] == "`":
            run_end = i
            while run_end < n and line[run_end] == "`":
                run_end += 1
            if run_end - i == tick_len:
                return run_end
            i = run_end
        else:
            i += 1
    return None


def _find_matching_bracket(line: str, open_pos: int) -> int | None:
    """查找与 open_pos 处 '[' 匹配的 ']'（尊重行内代码、转义字符与嵌套方括号）。"""
    n = len(line)
    depth = 0
    i = open_pos
    while i < n:
        ch = line[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "`":
            code_end = _find_inline_code_end(line, i)
            if code_end is not None:
                i = code_end
                continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None


def _find_matching_paren(line: str, open_pos: int) -> int | None:
    """查找 Markdown 链接目标 '(' 对应的闭合 ')'（支持 URL 中嵌套成对括号）。"""
    n = len(line)
    depth = 0
    i = open_pos
    while i < n:
        ch = line[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None


def _try_consume_existing_markdown_link(line: str, start: int) -> int | None:
    """若 start 处是已有 Markdown 链接或图片（[...](...) / [...][...] / ![...](...)），返回结束索引。"""
    n = len(line)
    bracket_start = start
    if line[start] == "!":
        if start + 1 >= n or line[start + 1] != "[":
            return None
        bracket_start = start + 1
    elif line[start] != "[":
        return None

    close_bracket = _find_matching_bracket(line, bracket_start)
    if close_bracket is None:
        return None

    after = close_bracket + 1
    if after >= n:
        return None

    # 内联链接/图片：[label](url)
    if line[after] == "(":
        close_paren = _find_matching_paren(line, after)
        if close_paren is not None:
            return close_paren + 1
        return None

    # 引用链接/图片：[label][ref] 或 [label][]
    if line[after] == "[":
        close_ref = _find_matching_bracket(line, after)
        if close_ref is not None:
            return close_ref + 1
        return None

    return None


def _try_consume_wikilink(line: str, start: int) -> int | None:
    """若 start 处是 Obsidian 双链 [[...]] 或嵌入 ![[...]]，返回结束索引。"""
    offset = 0
    if line.startswith("![[", start):
        offset = 3
    elif line.startswith("[[", start):
        offset = 2
    else:
        return None
    end_idx = line.find("]]", start + offset)
    if end_idx == -1:
        return None
    return end_idx + 2


def _linkify_line(
    line: str,
    *,
    platform: Platform | str,
    platform_id: str,
    source_index: TimestampSourceIndex,
    source_url: str,
    video_duration: int,
) -> str:
    if _REF_DEF_RE.match(line):
        return line

    n = len(line)
    out: list[str] = []
    i = 0
    while i < n:
        ch = line[i]

        # 1) 行内代码跨度：原样保留
        if ch == "`" and not _is_escaped(line, i):
            code_end = _find_inline_code_end(line, i)
            if code_end is not None:
                out.append(line[i:code_end])
                i = code_end
                continue
            run_end = i
            while run_end < n and line[run_end] == "`":
                run_end += 1
            out.append(line[i:run_end])
            i = run_end
            continue

        # 2) HTML 注释与自动链接：原样保留
        if ch == "<" and not _is_escaped(line, i):
            if line.startswith("<!--", i):
                end_comment = line.find("-->", i + 4)
                if end_comment != -1:
                    out.append(line[i : end_comment + 3])
                    i = end_comment + 3
                    continue
            auto_m = _AUTOLINK_RE.match(line[i:])
            if auto_m:
                out.append(auto_m.group(0))
                i += len(auto_m.group(0))
                continue

        # 3) 已有 Markdown 链接 / 图片（含自身已生成链接，保证完全幂等）
        if ch in ("!", "[") and not _is_escaped(line, i):
            link_end = _try_consume_existing_markdown_link(line, i)
            if link_end is not None:
                out.append(line[i:link_end])
                i = link_end
                continue

            # 4) Obsidian 双链 [[...]] / ![[...]]
            wiki_end = _try_consume_wikilink(line, i)
            if wiki_end is not None:
                out.append(line[i:wiki_end])
                i = wiki_end
                continue

        # 5) 独立候选时间戳 `[MM:SS]` / `[HH:MM:SS]` / `[MM:SS #N]`
        if ch == "[" and not _is_escaped(line, i):
            ts_m = _TIMESTAMP_TOKEN_RE.match(line[i:])
            if ts_m:
                raw_token = ts_m.group(0)
                clock = ts_m.group("clock")
                cue = ts_m.group("cue")
                seconds = parse_display_timestamp(clock)
                if seconds is not None and is_verified_timestamp(
                    seconds,
                    source_index,
                    cue_index=cue,
                    video_duration=video_duration,
                ):
                    url = build_platform_timestamp_url(
                        platform,
                        platform_id,
                        seconds,
                        source_url=source_url,
                    )
                    if url is not None:
                        label = raw_token[1:-1]
                        out.append(f"[{label}]({url})")
                        i += len(raw_token)
                        continue
                out.append(raw_token)
                i += len(raw_token)
                continue

        out.append(ch)
        i += 1

    return "".join(out)


def linkify_verified_timestamps(
    markdown: str,
    *,
    platform: Platform | str,
    platform_id: str,
    transcript_text: str | None = None,
    source_index: TimestampSourceIndex | None = None,
    source_url: str = "",
    video_duration: int = 0,
) -> str:
    """将 Markdown 中经过原始字幕来源验证的时间戳转换为平台跳转链接（幂等、纯函数）。

    若平台不支持、视频 ID 非法、或缺少可验证字幕时间轴，则原样返回 markdown。
    """
    if not markdown:
        return markdown

    # 平台与视频 ID 前置快速校验：不支持平台或非法 ID 绝不改动任何文本
    if build_platform_timestamp_url(platform, platform_id, 0, source_url=source_url) is None:
        return markdown

    idx = source_index if source_index is not None else build_timestamp_source_index(transcript_text or "")
    if not idx.has_verified_cues:
        return markdown

    result_lines: list[str] = []
    in_fence: tuple[str, int] | None = None

    for line in markdown.splitlines(keepends=True):
        if in_fence is not None:
            fence_char, fence_len = in_fence
            result_lines.append(line)
            close_pat = rf"^[ ]{{0,3}}{re.escape(fence_char)}{{{fence_len},}}[ \t]*\r?\n?$"
            if re.match(close_pat, line):
                in_fence = None
            continue

        open_m = _FENCE_OPEN_RE.match(line)
        if open_m:
            fence_str = open_m.group(1)
            info_str = open_m.group(2)
            # CommonMark：反引号围栏的 info string 中不得再出现反引号
            if not (fence_str[0] == "`" and "`" in info_str):
                in_fence = (fence_str[0], len(fence_str))
                result_lines.append(line)
                continue

        result_lines.append(
            _linkify_line(
                line,
                platform=platform,
                platform_id=platform_id,
                source_index=idx,
                source_url=source_url,
                video_duration=video_duration,
            )
        )

    return "".join(result_lines)
