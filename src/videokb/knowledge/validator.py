"""确定性、只读的 Obsidian Markdown 笔记验证器。

复用 videokb.knowledge.obsidian 既有 frontmatter 边界与 AI-SYNC 校验规则：
- 严格只读：绝不修改、修复、覆盖或删除任何文件，绝不读写 SQLite。
- 默认适配真实混合 Obsidian Vault（managed_only）：默认排除隐藏目录（如 .obsidian/.trash/.git）、
  拒绝跟随符号链接与越界路径、显式跳过普通手工笔记、对已设 manual_lock: true 的托管笔记缺失 AI-SYNC 降级为 warning。
- 支持显式 strict_all 模式对 Vault 内所有非排除 Markdown 执行严格校验。
- 兼容合法历史笔记（含旧 douyin_id 格式、UTF-8 BOM、CRLF、YAML 自动解析的 date/datetime、空 tags 等）。
"""
from __future__ import annotations

import datetime as dt
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Collection, Literal

import yaml

from videokb.models.enums import Platform

from .obsidian import (
    AI_END,
    AI_START,
    _AI_SYNC_TOKEN_RE,
    _FRONTMATTER_RE,
    _validate_ai_sync_markers,
)

ValidationMode = Literal["managed_only", "strict_all"]
ValidationStatus = Literal["ok", "error", "skipped"]

KNOWN_PLATFORMS: frozenset[str] = frozenset({p.value for p in Platform} | {"moc"})
_INVALID_IDENTITY_CHARS_RE = re.compile(r"[\x00-\x1f\x7f/\\]")
_BOOL_STRINGS = frozenset({"true", "false"})
_TOP_LEVEL_IDENTITY_LINE_RE = re.compile(r"^(platform|platform_id|douyin_id)[ \t]*:[ \t]*(.*)$")
_INLINE_COMMENT_RE = re.compile(r"[ \t]+#")


@dataclass(frozen=True)
class NoteValidationIssue:
    """单条确定性校验问题记录。"""

    path: Path | None
    code: str
    message: str
    severity: Literal["error", "warning"] = "error"
    related_paths: tuple[Path, ...] = ()


@dataclass(frozen=True)
class NoteValidationResult:
    """单篇 Markdown 笔记的只读校验结果。"""

    path: Path | None
    identity: tuple[str, str] | None
    is_legacy_format: bool
    issues: tuple[NoteValidationIssue, ...]
    status: ValidationStatus = "ok"
    skipped_reason: str | None = None

    @property
    def skipped(self) -> bool:
        return self.status == "skipped"

    @property
    def ok(self) -> bool:
        return not self.skipped and not any(i.severity == "error" for i in self.issues)

    @property
    def errors(self) -> tuple[NoteValidationIssue, ...]:
        return tuple(i for i in self.issues if i.severity == "error")

    @property
    def warnings(self) -> tuple[NoteValidationIssue, ...]:
        return tuple(i for i in self.issues if i.severity == "warning")


@dataclass(frozen=True)
class VaultValidationReport:
    """整个 Vault 目录的确定性只读校验汇总。"""

    vault_dir: Path
    checked_files: int
    results: tuple[NoteValidationResult, ...]
    identity_conflicts: tuple[NoteValidationIssue, ...]
    vault_errors: tuple[NoteValidationIssue, ...] = ()
    vault_warnings: tuple[NoteValidationIssue, ...] = ()
    mode: ValidationMode = "managed_only"

    @property
    def validated_files(self) -> int:
        return sum(1 for r in self.results if not r.skipped)

    @property
    def skipped_files(self) -> int:
        return sum(1 for r in self.results if r.skipped)

    @property
    def validated_results(self) -> tuple[NoteValidationResult, ...]:
        return tuple(r for r in self.results if not r.skipped)

    @property
    def skipped_results(self) -> tuple[NoteValidationResult, ...]:
        return tuple(r for r in self.results if r.skipped)

    @property
    def all_issues(self) -> tuple[NoteValidationIssue, ...]:
        items: list[NoteValidationIssue] = list(self.vault_errors)
        items.extend(self.vault_warnings)
        for res in self.results:
            items.extend(res.issues)
        items.extend(self.identity_conflicts)
        return tuple(items)

    @property
    def errors(self) -> tuple[NoteValidationIssue, ...]:
        return tuple(i for i in self.all_issues if i.severity == "error")

    @property
    def warnings(self) -> tuple[NoteValidationIssue, ...]:
        return tuple(i for i in self.all_issues if i.severity == "warning")

    @property
    def ok(self) -> bool:
        return not self.errors


def _validate_mode(mode: str) -> ValidationMode:
    if mode not in ("managed_only", "strict_all"):
        raise ValueError(f"不支持的校验模式: {mode!r}（仅支持 'managed_only' 或 'strict_all'）")
    return mode


def _is_bool_compatible(value: Any) -> bool:
    if isinstance(value, bool):
        return True
    if isinstance(value, str) and value.strip().lower() in _BOOL_STRINGS:
        return True
    return False


def _is_manual_lock_enabled(fm: dict[str, Any]) -> bool:
    val = fm.get("manual_lock")
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() == "true"
    return False


def _is_scalar_text_like(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    return isinstance(value, (str, int, float))


def _is_date_or_text_like(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    return isinstance(value, (str, int, dt.date, dt.datetime))


def _is_within_root(candidate: Path, resolved_root: Path) -> bool:
    try:
        resolved_candidate = candidate.resolve(strict=False)
        return resolved_candidate.is_relative_to(resolved_root)
    except (OSError, ValueError):
        return False


def _normalize_exclude_dirs(exclude_dirs: Collection[str] | None) -> tuple[frozenset[str], tuple[str, ...]]:
    """规范化用户排除目录列表，区分为单段目录名与多段相对路径前缀。"""
    if not exclude_dirs:
        return frozenset(), ()
    names: set[str] = set()
    prefixes: list[str] = []
    for raw in exclude_dirs:
        norm = str(raw).replace("\\", "/").strip().strip("/")
        if not norm or norm in (".", ".."):
            continue
        if "/" in norm:
            prefixes.append(norm)
        else:
            names.add(norm)
    return frozenset(names), tuple(sorted(set(prefixes)))


def _is_excluded_rel_dir(
    rel_parts: tuple[str, ...],
    exclude_names: frozenset[str],
    exclude_prefixes: tuple[str, ...],
) -> bool:
    """仅基于 Vault 内部相对目录组件判断是否排除，绝不误伤目录名中间含点号的普通目录。"""
    if not rel_parts:
        return False
    if any(part.startswith(".") for part in rel_parts):
        return True
    if exclude_names and any(part in exclude_names for part in rel_parts):
        return True
    if exclude_prefixes:
        rel_posix = "/".join(rel_parts)
        for prefix in exclude_prefixes:
            if rel_posix == prefix or rel_posix.startswith(prefix + "/"):
                return True
    return False


def _validate_platform_field(
    raw: Any,
    *,
    path: Path | None,
    allowed_platforms: frozenset[str],
) -> tuple[str, NoteValidationIssue | None]:
    if raw is None:
        return "", NoteValidationIssue(
            path=path,
            code="invalid_platform",
            message="必要字段 platform 缺失或为空",
        )
    if not isinstance(raw, str):
        return "", NoteValidationIssue(
            path=path,
            code="invalid_platform",
            message=f"字段 platform 必须为字符串，实际为 {type(raw).__name__}",
        )
    val = raw.strip()
    if not val:
        return "", NoteValidationIssue(
            path=path,
            code="invalid_platform",
            message="字段 platform 不能为空字符串",
        )
    if _INVALID_IDENTITY_CHARS_RE.search(val) or val in (".", ".."):
        return "", NoteValidationIssue(
            path=path,
            code="invalid_platform",
            message=f"字段 platform 包含非法字符: {val!r}",
        )
    if val not in allowed_platforms:
        allowed_str = ", ".join(sorted(allowed_platforms))
        return "", NoteValidationIssue(
            path=path,
            code="invalid_platform",
            message=f"未知或不支持的 platform 值 {val!r}（允许值: {allowed_str}）",
        )
    return val, None


def _validate_id_field(
    raw: Any,
    field_name: str,
    *,
    path: Path | None,
) -> tuple[str, NoteValidationIssue | None]:
    if raw is None:
        return "", NoteValidationIssue(
            path=path,
            code="invalid_platform_id",
            message=f"必要字段 {field_name} 缺失或为空",
        )
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        return "", NoteValidationIssue(
            path=path,
            code="invalid_platform_id",
            message=f"字段 {field_name} 必须为非空字符串或整数，实际为 {type(raw).__name__}",
        )
    val = str(raw).strip()
    if not val:
        return "", NoteValidationIssue(
            path=path,
            code="invalid_platform_id",
            message=f"字段 {field_name} 不能为空",
        )
    if _INVALID_IDENTITY_CHARS_RE.search(val) or val in (".", ".."):
        return "", NoteValidationIssue(
            path=path,
            code="invalid_platform_id",
            message=f"字段 {field_name} 包含路径分隔符或控制字符: {val!r}",
        )
    return val, None


def _parse_yaml_inline_scalar(raw_val: str) -> str | int | None:
    """保守解析损坏 YAML 顶层单行身份值，正确处理引号与行内注释，拒绝歧义语法。"""
    s = raw_val.strip()
    if not s or s.startswith("#"):
        return None
    if s[0] in ("[", "{", "|", ">", "&", "*", "!"):
        return None

    # 1) 单引号标量：处理 '' 转义，闭合引号后只允许空白或行内 # 注释
    if s[0] == "'":
        i = 1
        chars: list[str] = []
        closed = False
        while i < len(s):
            if s[i] == "'":
                if i + 1 < len(s) and s[i + 1] == "'":
                    chars.append("'")
                    i += 2
                    continue
                closed = True
                i += 1
                break
            chars.append(s[i])
            i += 1
        if not closed:
            return None
        tail = s[i:].strip()
        if tail and not tail.startswith("#"):
            return None
        return "".join(chars)

    # 2) 双引号标量：处理反斜杠转义，闭合引号后只允许空白或行内 # 注释
    if s[0] == '"':
        i = 1
        escaped = False
        closed = False
        while i < len(s):
            ch = s[i]
            if escaped:
                escaped = False
                i += 1
                continue
            if ch == "\\":
                escaped = True
                i += 1
                continue
            if ch == '"':
                closed = True
                i += 1
                break
            i += 1
        if not closed:
            return None
        tail = s[i:].strip()
        if tail and not tail.startswith("#"):
            return None
        try:
            val = yaml.safe_load(s[:i])
        except yaml.YAMLError:
            return None
        return val if isinstance(val, str) else None

    # 3) 无引号标量：按 YAML 规则剥离空白后的行内 # 注释，再以 yaml.safe_load 解析单个标量
    comment_match = _INLINE_COMMENT_RE.search(s)
    if comment_match is not None:
        s = s[:comment_match.start()].strip()
    if not s:
        return None
    try:
        val = yaml.safe_load(s)
    except yaml.YAMLError:
        return None
    if isinstance(val, bool) or not isinstance(val, (str, int)):
        return None
    return val


def _extract_fallback_identity_from_frontmatter(
    fm_raw: str,
    *,
    allowed_platforms: frozenset[str],
) -> tuple[tuple[str, str] | None, bool]:
    """在 YAML 损坏时极其保守地提取顶层、无缩进且合法的 VideoKB 身份。

    规则：
    - 仅匹配列 0 开始的无缩进顶层键（platform / platform_id / douyin_id），忽略整行注释与所有缩进嵌套键。
    - 同一身份键若重复出现，视为歧义直接放弃，不猜测。
    - 正确剥离行内 YAML 注释并校验 platform 与 platform_id 合法性；非法身份绝不返回。
    """
    extracted: dict[str, str | int | None] = {}
    seen_keys: set[str] = set()
    for line in fm_raw.splitlines():
        if not line or line[0] in (" ", "\t", "#"):
            continue
        m = _TOP_LEVEL_IDENTITY_LINE_RE.match(line)
        if not m:
            continue
        key, raw_val = m.group(1), m.group(2)
        if key in seen_keys:
            # 顶层重复定义同一身份键，存在歧义，拒绝推断
            return None, False
        seen_keys.add(key)
        extracted[key] = _parse_yaml_inline_scalar(raw_val)

    if "platform" in seen_keys or "platform_id" in seen_keys:
        platform_val, p_err = _validate_platform_field(
            extracted.get("platform"),
            path=None,
            allowed_platforms=allowed_platforms,
        )
        if p_err is not None:
            return None, False
        pid_val, pid_err = _validate_id_field(
            extracted.get("platform_id"),
            "platform_id",
            path=None,
        )
        if pid_err is not None:
            return None, False
        return (platform_val, pid_val), False

    if "douyin_id" in seen_keys:
        did_val, did_err = _validate_id_field(
            extracted.get("douyin_id"),
            "douyin_id",
            path=None,
        )
        if did_err is not None:
            return None, False
        return ("douyin", did_val), True

    return None, False


def _has_videokb_identity_fields(fm: dict[str, Any], allowed_platforms: frozenset[str]) -> bool:
    """判断已解析的 YAML Frontmatter 是否具备 VideoKB 托管身份字段。

    注意：普通手工笔记不能仅因存在 manual_lock 等非身份字段被识别为托管笔记。
    """
    if "platform_id" in fm or "douyin_id" in fm:
        return True
    platform_val = fm.get("platform")
    if isinstance(platform_val, str) and platform_val.strip() in allowed_platforms:
        return True
    return False


def _validate_frontmatter_types(
    fm: dict[str, Any],
    *,
    path: Path | None,
) -> list[NoteValidationIssue]:
    """校验当前项目约定的 YAML 字段类型，兼容合法历史笔记。"""
    issues: list[NoteValidationIssue] = []

    if "title" in fm and fm["title"] is not None:
        v = fm["title"]
        if isinstance(v, bool) or not isinstance(v, (str, int, float, dt.date, dt.datetime)):
            issues.append(
                NoteValidationIssue(
                    path=path,
                    code="invalid_field_type",
                    message=f"字段 title 必须为标量文本，实际为 {type(v).__name__}",
                )
            )

    for key in ("author", "source_type", "collection", "category"):
        if key in fm and fm[key] is not None and not _is_scalar_text_like(fm[key]):
            issues.append(
                NoteValidationIssue(
                    path=path,
                    code="invalid_field_type",
                    message=f"字段 {key} 必须为标量字符串，实际为 {type(fm[key]).__name__}",
                )
            )

    if "source_url" in fm and fm["source_url"] is not None:
        if not isinstance(fm["source_url"], str):
            issues.append(
                NoteValidationIssue(
                    path=path,
                    code="invalid_field_type",
                    message=f"字段 source_url 必须为字符串，实际为 {type(fm['source_url']).__name__}",
                )
            )

    for key in ("publish_time", "synced_at"):
        if key in fm and fm[key] is not None and not _is_date_or_text_like(fm[key]):
            issues.append(
                NoteValidationIssue(
                    path=path,
                    code="invalid_field_type",
                    message=f"字段 {key} 必须为日期或字符串，实际为 {type(fm[key]).__name__}",
                )
            )

    if "manual_lock" in fm:
        if not _is_bool_compatible(fm["manual_lock"]):
            issues.append(
                NoteValidationIssue(
                    path=path,
                    code="invalid_field_type",
                    message=f"字段 manual_lock 必须为布尔值 (true/false)，实际为 {fm['manual_lock']!r}",
                )
            )

    if "needs_visual" in fm and fm["needs_visual"] is not None:
        if not _is_bool_compatible(fm["needs_visual"]):
            issues.append(
                NoteValidationIssue(
                    path=path,
                    code="invalid_field_type",
                    message=f"字段 needs_visual 必须为布尔值 (true/false)，实际为 {fm['needs_visual']!r}",
                )
            )

    if "tags" in fm and fm["tags"] is not None:
        tags_val = fm["tags"]
        if isinstance(tags_val, list):
            for idx, item in enumerate(tags_val):
                if item is None or isinstance(item, (dict, list)):
                    issues.append(
                        NoteValidationIssue(
                            path=path,
                            code="invalid_field_type",
                            message=f"字段 tags 第 {idx + 1} 项必须为标量值，实际为 {type(item).__name__}",
                        )
                    )
                    break
        elif not isinstance(tags_val, str):
            issues.append(
                NoteValidationIssue(
                    path=path,
                    code="invalid_field_type",
                    message=f"字段 tags 必须为列表或字符串，实际为 {type(tags_val).__name__}",
                )
            )

    return issues


def _validate_ai_sync_section(
    md_text: str,
    *,
    path: Path | None,
    require_markers: bool,
    missing_severity: Literal["error", "warning"] = "error",
) -> list[NoteValidationIssue]:
    """复用 obsidian._validate_ai_sync_markers 校验 AI-SYNC 标记完整性、唯一性与顺序。"""
    status, _start_idx, _end_idx = _validate_ai_sync_markers(md_text)
    if status == "ok":
        return []
    if status == "skipped_no_markers":
        if not require_markers:
            return []
        if missing_severity == "warning":
            msg = f"已启用 manual_lock: true 的托管笔记缺少 AI-SYNC 区块标记（需要 {AI_START} / {AI_END}，已降级为警告）"
        else:
            msg = f"缺少 AI-SYNC 区块标记（需要恰好 1 对 {AI_START} / {AI_END}）"
        return [
            NoteValidationIssue(
                path=path,
                code="ai_sync_markers_missing",
                message=msg,
                severity=missing_severity,
            )
        ]

    start_count = md_text.count(AI_START)
    end_count = md_text.count(AI_END)
    token_count = len(_AI_SYNC_TOKEN_RE.findall(md_text))
    start_idx = md_text.find(AI_START)
    end_idx = md_text.find(AI_END)

    if start_count == 1 and end_count == 1 and token_count == 2 and end_idx <= start_idx:
        reason = "AI-SYNC 标记顺序倒置（AI-SYNC-END 出现在 AI-SYNC-START 之前）"
    elif start_count > 1 or end_count > 1:
        reason = f"AI-SYNC 标记不唯一（START 出现 {start_count} 次，END 出现 {end_count} 次）"
    elif (start_count == 1 and end_count == 0) or (start_count == 0 and end_count == 1):
        reason = f"AI-SYNC 标记不完整（START 出现 {start_count} 次，END 出现 {end_count} 次）"
    else:
        reason = f"存在畸形或未闭合的 AI-SYNC 注释标记（合法 START={start_count}，END={end_count}，标记词元总数={token_count}）"

    return [
        NoteValidationIssue(
            path=path,
            code="ai_sync_markers_invalid",
            message=reason,
            severity="error",
        )
    ]


def _make_result(
    *,
    path: Path | None,
    identity: tuple[str, str] | None,
    is_legacy_format: bool,
    issues: list[NoteValidationIssue],
) -> NoteValidationResult:
    has_err = any(i.severity == "error" for i in issues)
    return NoteValidationResult(
        path=path,
        identity=identity,
        is_legacy_format=is_legacy_format,
        issues=tuple(issues),
        status="error" if has_err else "ok",
        skipped_reason=None,
    )


def _make_skipped(
    *,
    path: Path | None,
    reason: str,
    issues: tuple[NoteValidationIssue, ...] = (),
) -> NoteValidationResult:
    return NoteValidationResult(
        path=path,
        identity=None,
        is_legacy_format=False,
        issues=issues,
        status="skipped",
        skipped_reason=reason,
    )


def validate_note_text(
    md_text: str,
    *,
    path: Path | None = None,
    allowed_platforms: Collection[str] | None = None,
    require_ai_sync_markers: bool = True,
    mode: ValidationMode = "strict_all",
) -> NoteValidationResult:
    """确定性校验单篇 Markdown 笔记文本（纯函数、只读、无副作用）。

    mode:
    - 'strict_all'（单篇校验默认，保持向后兼容）：执行完整严格校验。
    - 'managed_only'：仅对可识别 VideoKB 身份的托管笔记执行完整校验；普通手工笔记返回 status='skipped'。
    """
    resolved_mode = _validate_mode(mode)
    allowed = frozenset(allowed_platforms) if allowed_platforms is not None else KNOWN_PLATFORMS
    issues: list[NoteValidationIssue] = []
    identity: tuple[str, str] | None = None
    is_legacy = False

    fm_match = _FRONTMATTER_RE.match(md_text)
    if fm_match is None:
        if resolved_mode == "managed_only":
            return _make_skipped(path=path, reason="unmanaged_note")
        issues.append(
            NoteValidationIssue(
                path=path,
                code="frontmatter_missing",
                message="缺少有效的 YAML Frontmatter 区块（需以 --- 开头并闭合）",
            )
        )
        issues.extend(_validate_ai_sync_section(md_text, path=path, require_markers=require_ai_sync_markers))
        return _make_result(path=path, identity=None, is_legacy_format=False, issues=issues)

    fm_raw = fm_match.group(1)
    try:
        fm = yaml.safe_load(fm_raw)
    except yaml.YAMLError as e:
        fb_identity, fb_legacy = _extract_fallback_identity_from_frontmatter(
            fm_raw,
            allowed_platforms=allowed,
        )
        if resolved_mode == "managed_only" and fb_identity is None:
            return _make_skipped(path=path, reason="unmanaged_note")
        issues.append(
            NoteValidationIssue(
                path=path,
                code="frontmatter_yaml_invalid",
                message=f"YAML Frontmatter 语法损坏，无法解析: {e}",
            )
        )
        issues.extend(_validate_ai_sync_section(md_text, path=path, require_markers=require_ai_sync_markers))
        return _make_result(path=path, identity=fb_identity, is_legacy_format=fb_legacy, issues=issues)

    if not isinstance(fm, dict):
        if resolved_mode == "managed_only":
            return _make_skipped(path=path, reason="unmanaged_note")
        issues.append(
            NoteValidationIssue(
                path=path,
                code="frontmatter_not_mapping",
                message=f"YAML Frontmatter 必须为键值映射（mapping），实际为 {type(fm).__name__}",
            )
        )
        issues.extend(_validate_ai_sync_section(md_text, path=path, require_markers=require_ai_sync_markers))
        return _make_result(path=path, identity=None, is_legacy_format=False, issues=issues)

    if resolved_mode == "managed_only" and not _has_videokb_identity_fields(fm, allowed):
        return _make_skipped(path=path, reason="unmanaged_note")

    # 身份字段校验：优先 platform + platform_id，兼容旧 douyin_id
    has_new_keys = "platform" in fm or "platform_id" in fm
    if has_new_keys:
        platform_val, p_err = _validate_platform_field(
            fm.get("platform"),
            path=path,
            allowed_platforms=allowed,
        )
        if p_err is not None:
            issues.append(p_err)
        pid_val, pid_err = _validate_id_field(
            fm.get("platform_id"),
            "platform_id",
            path=path,
        )
        if pid_err is not None:
            issues.append(pid_err)
        if platform_val and pid_val:
            identity = (platform_val, pid_val)
    elif "douyin_id" in fm:
        is_legacy = True
        did_val, did_err = _validate_id_field(
            fm.get("douyin_id"),
            "douyin_id",
            path=path,
        )
        if did_err is not None:
            issues.append(did_err)
        else:
            identity = ("douyin", did_val)
    else:
        issues.append(
            NoteValidationIssue(
                path=path,
                code="identity_missing",
                message="缺少必要身份字段（需要 platform + platform_id，或兼容旧格式的 douyin_id）",
            )
        )

    issues.extend(_validate_frontmatter_types(fm, path=path))

    # 仅对“具备有效 VideoKB 身份 且 manual_lock: true”的笔记将缺失 AI-SYNC 标记降级为 warning；畸形标记仍为 error
    missing_severity: Literal["error", "warning"] = (
        "warning" if (identity is not None and _is_manual_lock_enabled(fm)) else "error"
    )
    issues.extend(
        _validate_ai_sync_section(
            md_text,
            path=path,
            require_markers=require_ai_sync_markers,
            missing_severity=missing_severity,
        )
    )

    return _make_result(path=path, identity=identity, is_legacy_format=is_legacy, issues=issues)


def validate_note_file(
    note_path: Path,
    *,
    allowed_platforms: Collection[str] | None = None,
    require_ai_sync_markers: bool = True,
    mode: ValidationMode = "strict_all",
    vault_root: Path | None = None,
) -> NoteValidationResult:
    """严格只读校验磁盘上的单篇 Markdown 笔记文件（绝不跟随文件符号链接，拒绝越出 vault_root 的路径）。"""
    resolved_mode = _validate_mode(mode)
    p = Path(note_path)

    # 先检查符号链接，绝不读取目标文件内容
    if p.is_symlink():
        outside_hint = ""
        if vault_root is not None and not _is_within_root(p, Path(vault_root).resolve()):
            outside_hint = "（目标位于 Vault 根目录之外，已拒绝读取）"
        return _make_skipped(
            path=p,
            reason="symlink",
            issues=(
                NoteValidationIssue(
                    path=p,
                    code="symlink_skipped",
                    message=f"已跳过 Markdown 文件符号链接{outside_hint}: {p}",
                    severity="warning",
                ),
            ),
        )

    if vault_root is not None:
        resolved_root = Path(vault_root).resolve()
        if not _is_within_root(p, resolved_root):
            return _make_result(
                path=p,
                identity=None,
                is_legacy_format=False,
                issues=[
                    NoteValidationIssue(
                        path=p,
                        code="path_outside_vault",
                        message=f"文件路径解析后越出 Vault 根目录，已拒绝读取: {p}",
                        severity="error",
                    )
                ],
            )

    if not p.exists() or not p.is_file():
        return _make_result(
            path=p,
            identity=None,
            is_legacy_format=False,
            issues=[
                NoteValidationIssue(
                    path=p,
                    code="file_not_found",
                    message=f"笔记文件不存在或不是常规文件: {p}",
                )
            ],
        )

    try:
        raw_bytes = p.read_bytes()
    except OSError as e:
        return _make_result(
            path=p,
            identity=None,
            is_legacy_format=False,
            issues=[
                NoteValidationIssue(
                    path=p,
                    code="file_read_error",
                    message=f"读取笔记文件失败: {e}",
                )
            ],
        )

    try:
        md_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as e:
        return _make_result(
            path=p,
            identity=None,
            is_legacy_format=False,
            issues=[
                NoteValidationIssue(
                    path=p,
                    code="invalid_encoding",
                    message=f"笔记文件不是有效的 UTF-8 编码: {e}",
                )
            ],
        )

    return validate_note_text(
        md_text,
        path=p,
        allowed_platforms=allowed_platforms,
        require_ai_sync_markers=require_ai_sync_markers,
        mode=resolved_mode,
    )


def validate_vault(
    vault_dir: Path,
    *,
    allowed_platforms: Collection[str] | None = None,
    require_ai_sync_markers: bool = True,
    mode: ValidationMode = "managed_only",
    exclude_dirs: Collection[str] | None = None,
) -> VaultValidationReport:
    """严格只读扫描整个 Vault 目录，检查笔记及跨文件身份冲突。

    默认行为：
    - mode='managed_only'：仅完整校验可识别 VideoKB 身份的笔记，普通手工笔记以 skipped 语义跳过。
    - 默认排除所有以 '.' 开头的 Vault 内相对目录（如 .obsidian/.trash/.git），支持 exclude_dirs 追加排除。
    - 绝不递归跟随目录符号链接，绝不读取文件符号链接及 resolve 后越出 Vault 根目录的路径。
    """
    resolved_mode = _validate_mode(mode)
    vdir = Path(vault_dir)
    if not vdir.exists() or not vdir.is_dir():
        return VaultValidationReport(
            vault_dir=vdir,
            checked_files=0,
            results=(),
            identity_conflicts=(),
            vault_errors=(
                NoteValidationIssue(
                    path=vdir,
                    code="vault_not_found",
                    message=f"Vault 目录不存在或不是目录: {vdir}",
                ),
            ),
            mode=resolved_mode,
        )

    resolved_vault = vdir.resolve()
    exclude_names, exclude_prefixes = _normalize_exclude_dirs(exclude_dirs)
    vault_errors: list[NoteValidationIssue] = []
    vault_warnings: list[NoteValidationIssue] = []
    candidate_files: list[Path] = []

    for dirpath, dirnames, filenames in os.walk(vdir, topdown=True, followlinks=False):
        current_dir = Path(dirpath)
        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            sub_dir = current_dir / dname
            rel_parts = sub_dir.relative_to(vdir).parts
            if _is_excluded_rel_dir(rel_parts, exclude_names, exclude_prefixes):
                continue
            if sub_dir.is_symlink():
                vault_warnings.append(
                    NoteValidationIssue(
                        path=sub_dir,
                        code="symlink_dir_skipped",
                        message=f"已跳过目录符号链接（不递归跟随）: {sub_dir}",
                        severity="warning",
                    )
                )
                continue
            if not _is_within_root(sub_dir, resolved_vault):
                vault_errors.append(
                    NoteValidationIssue(
                        path=sub_dir,
                        code="path_outside_vault",
                        message=f"目录解析后越出 Vault 根目录，已拒绝扫描: {sub_dir}",
                        severity="error",
                    )
                )
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            if not fname.lower().endswith(".md"):
                continue
            candidate_files.append(current_dir / fname)

    candidate_files.sort(key=lambda p: p.relative_to(vdir).as_posix())

    results: list[NoteValidationResult] = []
    identity_buckets: dict[tuple[str, str], list[Path]] = {}
    for md in candidate_files:
        res = validate_note_file(
            md,
            allowed_platforms=allowed_platforms,
            require_ai_sync_markers=require_ai_sync_markers,
            mode=resolved_mode,
            vault_root=resolved_vault,
        )
        results.append(res)
        if not res.skipped and res.identity is not None:
            identity_buckets.setdefault(res.identity, []).append(md)

    conflicts: list[NoteValidationIssue] = []
    for (platform, platform_id) in sorted(identity_buckets):
        paths = identity_buckets[(platform, platform_id)]
        if len(paths) > 1:
            joined = ", ".join(p.relative_to(vdir).as_posix() for p in paths)
            conflicts.append(
                NoteValidationIssue(
                    path=paths[0],
                    code="identity_conflict",
                    message=f"文件身份冲突 ({platform}/{platform_id})：在 {len(paths)} 个文件中重复出现 [{joined}]",
                    related_paths=tuple(paths),
                )
            )

    return VaultValidationReport(
        vault_dir=vdir,
        checked_files=len(candidate_files),
        results=tuple(results),
        identity_conflicts=tuple(conflicts),
        vault_errors=tuple(vault_errors),
        vault_warnings=tuple(vault_warnings),
        mode=resolved_mode,
    )
