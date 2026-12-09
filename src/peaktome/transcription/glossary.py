"""纯内存、确定性 SRT / VTT 字幕术语纠错模块。

设计原则：
- 原始 SRT / VTT 永久保留，绝不覆盖、绝不反向污染、绝不把纠错产物冒充原始 ASR 输出。
- 纯内存规则与纯函数转换，不新增 SQLite Schema、不引入外部依赖、不调用 LLM、不做模糊匹配。
- 严格保留原始字幕编号、时间戳、字幕块顺序、UTF-8 BOM、原始换行符（LF/CRLF）及 VTT 元数据块；
  仅在字幕正文行内执行确定性替换；无规则命中时输出与原文逐字节一致。
- 采用单轮全局最长匹配优先（non-overlapping longest-match-first）策略：
  解决短词/长词冲突与重叠冲突，禁止无边界英文子串误替换（如 AI 误入 CHAIN），
  且保证重复执行完全确定且幂等。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Literal, Mapping, Sequence

MatchMode = Literal["exact", "word", "literal"]

_MODE_PRIORITY: dict[MatchMode, int] = {
    "exact": 0,
    "word": 1,
    "literal": 2,
}

# 兼容 SRT（00:01:25,200 --> 00:01:30,800）与 VTT（01:25.200 --> 01:30.800 align:start）
_TIMING_LINE_RE = re.compile(
    r"^(?:\d{1,2}:)?\d{2}:\d{2}[,.]\d{3}\s*-->\s*(?:\d{1,2}:)?\d{2}:\d{2}[,.]\d{3}(?:\s+.*)?$"
)
_ASCII_WORD_CHAR_RE = re.compile(r"[A-Za-z0-9_]")
_CJK_CHAR_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


@dataclass(frozen=True)
class GlossaryRule:
    """单条确定性术语纠错规则（纯内存配置）。"""

    source: str
    target: str
    enabled: bool = True
    case_sensitive: bool = False
    match_mode: MatchMode = "word"
    rule_id: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("GlossaryRule.source 必须为非空字符串")
        if not isinstance(self.target, str):
            raise ValueError("GlossaryRule.target 必须为字符串")
        if "\n" in self.source or "\r" in self.source:
            raise ValueError("GlossaryRule.source 不允许包含换行符")
        if "\n" in self.target or "\r" in self.target:
            raise ValueError("GlossaryRule.target 不允许包含换行符")
        if not isinstance(self.enabled, bool):
            raise ValueError("GlossaryRule.enabled 必须为布尔值")
        if not isinstance(self.case_sensitive, bool):
            raise ValueError("GlossaryRule.case_sensitive 必须为布尔值")
        if self.match_mode not in _MODE_PRIORITY:
            raise ValueError(
                f"不支持的 match_mode: {self.match_mode!r}（仅支持 'exact' / 'word' / 'literal'）"
            )
        if not isinstance(self.rule_id, str):
            raise ValueError("GlossaryRule.rule_id 必须为字符串")


@dataclass(frozen=True)
class ReplacementRecord:
    """单次成功术语替换的只读审计记录。"""

    subtitle_index: str
    source: str
    target: str
    rule_id: str
    rule_source: str
    match_mode: MatchMode


@dataclass(frozen=True)
class GlossaryCorrectionResult:
    """独立于原始字幕的纠错产物（与原始 ASR 文本明确分离）。"""

    original_text: str
    corrected_text: str
    replacements: tuple[ReplacementRecord, ...]
    glossary_fingerprint: str
    is_corrected: bool

    @property
    def replacement_count(self) -> int:
        return len(self.replacements)


@dataclass(frozen=True)
class _CompiledRule:
    rule: GlossaryRule
    order_index: int
    pattern: re.Pattern[str] | None


def _default_match_mode_for_source(source: str) -> MatchMode:
    """根据术语字符特征自动选择安全默认模式：含中文选 literal，其余选 word。"""
    if _CJK_CHAR_RE.search(source):
        return "literal"
    return "word"


def _compile_rule_pattern(rule: GlossaryRule) -> re.Pattern[str] | None:
    if rule.match_mode == "exact":
        return None
    flags = 0 if rule.case_sensitive else re.IGNORECASE
    escaped = re.escape(rule.source)
    if rule.match_mode == "literal":
        return re.compile(escaped, flags)

    # word 模式：使用 ASCII 词字符边界 (?<![A-Za-z0-9_]) ... (?![A-Za-z0-9_])
    # 既防止将 AI 误匹配进 CHAIN / AIOps，也兼容中英混排（如“使用AI工具”、“学Fast API教程”）及 C++ / Node.js 等符号术语
    left_boundary = r"(?<![A-Za-z0-9_])"
    right_boundary = r"(?![A-Za-z0-9_])"
    return re.compile(f"{left_boundary}{escaped}{right_boundary}", flags)


class SrtGlossary:
    """纯内存 SRT 术语表（不可变规则快照 + 确定性指纹）。"""

    def __init__(self, rules: Sequence[GlossaryRule] = ()):
        normalized: list[GlossaryRule] = []
        used_ids: set[str] = set()
        for idx, r in enumerate(rules, start=1):
            if not isinstance(r, GlossaryRule):
                raise TypeError(f"规则必须是 GlossaryRule 实例，实际为 {type(r).__name__}")
            rid = r.rule_id.strip() or f"rule_{idx:03d}"
            if rid in used_ids:
                raise ValueError(f"存在重复的 rule_id: {rid!r}")
            used_ids.add(rid)
            normalized.append(
                GlossaryRule(
                    source=r.source,
                    target=r.target,
                    enabled=r.enabled,
                    case_sensitive=r.case_sensitive,
                    match_mode=r.match_mode,
                    rule_id=rid,
                )
            )

        self._rules: tuple[GlossaryRule, ...] = tuple(normalized)

        # 预编译所有启用规则，并按 (-len(source), mode_priority, declaration_order) 固定排序
        enabled_compiled: list[_CompiledRule] = []
        for order_idx, rule in enumerate(self._rules):
            if not rule.enabled:
                continue
            enabled_compiled.append(
                _CompiledRule(
                    rule=rule,
                    order_index=order_idx,
                    pattern=_compile_rule_pattern(rule),
                )
            )
        enabled_compiled.sort(
            key=lambda c: (-len(c.rule.source), _MODE_PRIORITY[c.rule.match_mode], c.order_index)
        )
        self._exact_rules: tuple[_CompiledRule, ...] = tuple(
            c for c in enabled_compiled if c.rule.match_mode == "exact"
        )
        self._inline_rules: tuple[_CompiledRule, ...] = tuple(
            c for c in enabled_compiled if c.rule.match_mode != "exact"
        )

    @property
    def rules(self) -> tuple[GlossaryRule, ...]:
        return self._rules

    @property
    def enabled_rules(self) -> tuple[GlossaryRule, ...]:
        return tuple(r for r in self._rules if r.enabled)

    @property
    def has_enabled_rules(self) -> bool:
        return bool(self._exact_rules or self._inline_rules)

    @classmethod
    def from_rules(cls, rules: Sequence[GlossaryRule]) -> "SrtGlossary":
        return cls(rules)

    @classmethod
    def from_mapping(
        cls,
        mapping: Mapping[str, str],
        *,
        case_sensitive: bool = False,
        match_mode: MatchMode | None = None,
    ) -> "SrtGlossary":
        rules: list[GlossaryRule] = []
        for idx, (src, dst) in enumerate(mapping.items(), start=1):
            mode = match_mode if match_mode is not None else _default_match_mode_for_source(src)
            rules.append(
                GlossaryRule(
                    source=src,
                    target=dst,
                    enabled=True,
                    case_sensitive=case_sensitive,
                    match_mode=mode,
                    rule_id=f"rule_{idx:03d}",
                )
            )
        return cls(rules)

    def fingerprint(self) -> str:
        """计算启用规则集合的确定性 SHA-256 指纹（用于 Checkpoint 缓存失效判断）。"""
        payload = [
            {
                "rule_id": r.rule_id,
                "source": r.source,
                "target": r.target,
                "case_sensitive": r.case_sensitive,
                "match_mode": r.match_mode,
            }
            for r in self._rules
            if r.enabled
        ]
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def apply_to_line(self, line_content: str, *, subtitle_index: str) -> tuple[str, list[ReplacementRecord]]:
        """对单行字幕正文执行单轮、全局最长匹配优先、非重叠的确定性替换。"""
        if not line_content or not self.has_enabled_rules:
            return line_content, []

        # 1) exact 模式：完整正文匹配（最高优先级）
        for compiled in self._exact_rules:
            r = compiled.rule
            matched = (
                line_content == r.source
                if r.case_sensitive
                else line_content.lower() == r.source.lower()
            )
            if matched:
                if line_content == r.target:
                    # 已是目标规范写法：幂等无操作，同时阻止更短规则二次拆改
                    return line_content, []
                return r.target, [
                    ReplacementRecord(
                        subtitle_index=subtitle_index,
                        source=line_content,
                        target=r.target,
                        rule_id=r.rule_id,
                        rule_source=r.source,
                        match_mode=r.match_mode,
                    )
                ]

        if not self._inline_rules:
            return line_content, []

        # 2) word / literal 模式：收集所有候选命中，按全局最长优先 + 起始位置 + 模式优先级 + 声明顺序择优
        # 每个候选：(start, end, compiled_rule, matched_text)
        candidates: list[tuple[int, int, _CompiledRule, str]] = []
        for compiled in self._inline_rules:
            assert compiled.pattern is not None
            for m in compiled.pattern.finditer(line_content):
                start, end = m.start(), m.end()
                if end > start:
                    candidates.append((start, end, compiled, m.group(0)))

        if not candidates:
            return line_content, []

        # 全局最长匹配优先；同长度按靠左优先，再按 mode 优先级（word < literal）与声明顺序
        candidates.sort(
            key=lambda item: (
                -(item[1] - item[0]),
                item[0],
                _MODE_PRIORITY[item[2].rule.match_mode],
                item[2].order_index,
            )
        )

        # 贪心选取互不重叠的区间（包含已符合 target 的占位保护，避免短词破坏已规范化的长词）
        selected: list[tuple[int, int, _CompiledRule, str]] = []
        for cand in candidates:
            c_start, c_end = cand[0], cand[1]
            if any(not (c_end <= s_start or c_start >= s_end) for s_start, s_end, _, _ in selected):
                continue
            selected.append(cand)

        selected.sort(key=lambda item: item[0])

        out_parts: list[str] = []
        records: list[ReplacementRecord] = []
        cursor = 0
        for start, end, compiled, matched_text in selected:
            r = compiled.rule
            out_parts.append(line_content[cursor:start])
            if matched_text == r.target:
                # 已与目标完全一致：原样保留，不记重复替换记录
                out_parts.append(matched_text)
            else:
                out_parts.append(r.target)
                records.append(
                    ReplacementRecord(
                        subtitle_index=subtitle_index,
                        source=matched_text,
                        target=r.target,
                        rule_id=r.rule_id,
                        rule_source=r.source,
                        match_mode=r.match_mode,
                    )
                )
            cursor = end
        out_parts.append(line_content[cursor:])

        if not records:
            return line_content, []
        return "".join(out_parts), records


def _split_line_ending(line: str) -> tuple[str, str]:
    if line.endswith("\r\n"):
        return line[:-2], "\r\n"
    if line.endswith("\n"):
        return line[:-1], "\n"
    if line.endswith("\r"):
        return line[:-1], "\r"
    return line, ""


def apply_srt_glossary(
    transcript_text: str,
    glossary: SrtGlossary | Sequence[GlossaryRule] | None,
) -> GlossaryCorrectionResult:
    """对 SRT / VTT 或纯文本逐字稿执行只读内存术语纠错，返回独立纠错产物。

    - 绝不修改传入原文或任何磁盘文件。
    - 严格保留字幕编号、时间戳、块顺序、UTF-8 BOM、原始换行符及 VTT 元数据块。
    - 无规则命中时，corrected_text 与 original_text 逐字符完全一致且 is_corrected=False。
    """
    if glossary is None:
        return GlossaryCorrectionResult(
            original_text=transcript_text,
            corrected_text=transcript_text,
            replacements=(),
            glossary_fingerprint="",
            is_corrected=False,
        )

    gl = glossary if isinstance(glossary, SrtGlossary) else SrtGlossary(glossary)
    fp = gl.fingerprint()

    if not transcript_text or not gl.has_enabled_rules:
        return GlossaryCorrectionResult(
            original_text=transcript_text,
            corrected_text=transcript_text,
            replacements=(),
            glossary_fingerprint=fp,
            is_corrected=False,
        )

    raw_lines = transcript_text.splitlines(keepends=True)
    stripped_lines = [_split_line_ending(ln)[0].lstrip("\ufeff").strip() for ln in raw_lines]
    is_timed_subtitle = any(_TIMING_LINE_RE.match(s) for s in stripped_lines)

    out_lines: list[str] = []
    all_records: list[ReplacementRecord] = []

    if not is_timed_subtitle:
        # 纯文本逐字稿降级：逐行纠错并保留原始空行与换行符
        text_idx = 0
        for raw_ln in raw_lines:
            content, nl = _split_line_ending(raw_ln)
            if not content.strip():
                out_lines.append(raw_ln)
                continue
            text_idx += 1
            # 若首行含 UTF-8 BOM，仅对正文部分做替换并保留 BOM
            bom = "\ufeff" if content.startswith("\ufeff") else ""
            body = content[len(bom):]
            new_body, recs = gl.apply_to_line(body, subtitle_index=str(text_idx))
            all_records.extend(recs)
            out_lines.append(f"{bom}{new_body}{nl}" if recs else raw_ln)
    else:
        # 标准 SRT / VTT 状态机：仅在字幕正文行执行替换，100% 保护编号、时间戳与 VTT 头/注释/样式块
        state: Literal["outside", "skip_vtt_meta", "in_cue_body"] = "outside"
        pending_cue_id = ""
        current_subtitle_index = ""
        cue_seq = 0
        total_lines = len(raw_lines)

        for i, raw_ln in enumerate(raw_lines):
            content, nl = _split_line_ending(raw_ln)
            stripped = stripped_lines[i]
            next_stripped = stripped_lines[i + 1] if i + 1 < total_lines else ""

            if stripped == "":
                state = "outside"
                pending_cue_id = ""
                out_lines.append(raw_ln)
                continue

            if state == "skip_vtt_meta":
                out_lines.append(raw_ln)
                continue

            if state == "outside":
                upper = stripped.upper()
                if upper == "WEBVTT" or upper.startswith("WEBVTT ") or upper.startswith("WEBVTT\t"):
                    state = "skip_vtt_meta"
                    out_lines.append(raw_ln)
                    continue
                if stripped in ("NOTE", "STYLE", "REGION") or stripped.startswith("NOTE ") or stripped.startswith("NOTE\t"):
                    state = "skip_vtt_meta"
                    out_lines.append(raw_ln)
                    continue
                if _TIMING_LINE_RE.match(stripped):
                    cue_seq += 1
                    current_subtitle_index = pending_cue_id or str(cue_seq)
                    pending_cue_id = ""
                    state = "in_cue_body"
                    out_lines.append(raw_ln)
                    continue
                if next_stripped and _TIMING_LINE_RE.match(next_stripped):
                    # SRT 字幕序号行或 VTT cue 标识行：原样保留，绝不纠错
                    pending_cue_id = stripped
                    out_lines.append(raw_ln)
                    continue
                # 其余非字幕正文结构行（如 VTT 头部属性）：原样保留
                out_lines.append(raw_ln)
                continue

            # state == "in_cue_body"
            # 容错处理：若非规范 SRT 缺失空行直接进入下一条时间轴或序号+时间轴
            if _TIMING_LINE_RE.match(stripped):
                cue_seq += 1
                current_subtitle_index = str(cue_seq)
                out_lines.append(raw_ln)
                continue
            if stripped.isdigit() and next_stripped and _TIMING_LINE_RE.match(next_stripped):
                pending_cue_id = stripped
                state = "outside"
                out_lines.append(raw_ln)
                continue

            new_content, recs = gl.apply_to_line(content, subtitle_index=current_subtitle_index)
            all_records.extend(recs)
            out_lines.append(f"{new_content}{nl}" if recs else raw_ln)

    if not all_records:
        return GlossaryCorrectionResult(
            original_text=transcript_text,
            corrected_text=transcript_text,
            replacements=(),
            glossary_fingerprint=fp,
            is_corrected=False,
        )

    return GlossaryCorrectionResult(
        original_text=transcript_text,
        corrected_text="".join(out_lines),
        replacements=tuple(all_records),
        glossary_fingerprint=fp,
        is_corrected=True,
    )
