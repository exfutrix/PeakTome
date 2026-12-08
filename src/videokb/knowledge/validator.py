"""确定性、只读的 Obsidian Markdown 笔记验证器。

复用 videokb.knowledge.obsidian 既有 frontmatter/身份解析与 AI-SYNC 校验规则：
- 严格只读：绝不修改、修复、覆盖或删除任何文件，绝不读写 SQLite。
- 兼容合法历史笔记（含旧 douyin_id 格式、UTF-8 BOM、CRLF、YAML 自动解析的 date/datetime、空 tags 等）。
- 所有问题均返回结构化的文件路径、错误类别码与可读原因。
"""
from __future__ import annotations

import datetime as dt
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
    parse_frontmatter_identity,
)

KNOWN_PLATFORMS: frozenset[str] = frozenset({p.value for p in Platform} | {"moc"})
_INVALID_IDENTITY_CHARS_RE = re.compile(r"[\x00-\x1f\x7f/\\]")
_BOOL_STRINGS = frozenset({"true", "false"})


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

    @property
    def ok(self) -> bool:
        return not any(i.severity == "error" for i in self.issues)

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

    @property
    def all_issues(self) -> tuple[NoteValidationIssue, ...]:
        items: list[NoteValidationIssue] = list(self.vault_errors)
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


def _is_bool_compatible(value: Any) -> bool:
    if isinstance(value, bool):
        return True
    if isinstance(value, str) and value.strip().lower() in _BOOL_STRINGS:
        return True
    return False


def _is_scalar_text_like(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    return isinstance(value, (str, int, float))


def _is_date_or_text_like(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    return isinstance(value, (str, int, dt.date, dt.datetime))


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
) -> list[NoteValidationIssue]:
    """复用 obsidian._validate_ai_sync_markers 校验 AI-SYNC 标记完整性、唯一性与顺序。"""
    status, _start_idx, _end_idx = _validate_ai_sync_markers(md_text)
    if status == "ok":
        return []
    if status == "skipped_no_markers":
        if not require_markers:
            return []
        return [
            NoteValidationIssue(
                path=path,
                code="ai_sync_markers_missing",
                message=f"缺少 AI-SYNC 区块标记（需要恰好 1 对 {AI_START} / {AI_END}）",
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
        )
    ]


def validate_note_text(
    md_text: str,
    *,
    path: Path | None = None,
    allowed_platforms: Collection[str] | None = None,
    require_ai_sync_markers: bool = True,
) -> NoteValidationResult:
    """确定性校验单篇 Markdown 笔记文本（纯函数、只读、无副作用）。"""
    allowed = frozenset(allowed_platforms) if allowed_platforms is not None else KNOWN_PLATFORMS
    issues: list[NoteValidationIssue] = []
    identity: tuple[str, str] | None = None
    is_legacy = False

    fm_match = _FRONTMATTER_RE.match(md_text)
    if fm_match is None:
        issues.append(
            NoteValidationIssue(
                path=path,
                code="frontmatter_missing",
                message="缺少有效的 YAML Frontmatter 区块（需以 --- 开头并闭合）",
            )
        )
        issues.extend(_validate_ai_sync_section(md_text, path=path, require_markers=require_ai_sync_markers))
        return NoteValidationResult(path=path, identity=None, is_legacy_format=False, issues=tuple(issues))

    try:
        fm = yaml.safe_load(fm_match.group(1))
    except yaml.YAMLError as e:
        issues.append(
            NoteValidationIssue(
                path=path,
                code="frontmatter_yaml_invalid",
                message=f"YAML Frontmatter 语法损坏，无法解析: {e}",
            )
        )
        # 复用既有正则兜底提取身份，确保 Vault 级重复身份检测仍可工作
        fb_p, fb_pid = parse_frontmatter_identity(md_text)
        if fb_p and fb_pid:
            identity = (fb_p, fb_pid)
        issues.extend(_validate_ai_sync_section(md_text, path=path, require_markers=require_ai_sync_markers))
        return NoteValidationResult(path=path, identity=identity, is_legacy_format=False, issues=tuple(issues))

    if not isinstance(fm, dict):
        issues.append(
            NoteValidationIssue(
                path=path,
                code="frontmatter_not_mapping",
                message=f"YAML Frontmatter 必须为键值映射（mapping），实际为 {type(fm).__name__}",
            )
        )
        issues.extend(_validate_ai_sync_section(md_text, path=path, require_markers=require_ai_sync_markers))
        return NoteValidationResult(path=path, identity=None, is_legacy_format=False, issues=tuple(issues))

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
    issues.extend(_validate_ai_sync_section(md_text, path=path, require_markers=require_ai_sync_markers))

    return NoteValidationResult(
        path=path,
        identity=identity,
        is_legacy_format=is_legacy,
        issues=tuple(issues),
    )


def validate_note_file(
    note_path: Path,
    *,
    allowed_platforms: Collection[str] | None = None,
    require_ai_sync_markers: bool = True,
) -> NoteValidationResult:
    """严格只读校验磁盘上的单篇 Markdown 笔记文件。"""
    p = Path(note_path)
    if not p.exists() or not p.is_file():
        return NoteValidationResult(
            path=p,
            identity=None,
            is_legacy_format=False,
            issues=(
                NoteValidationIssue(
                    path=p,
                    code="file_not_found",
                    message=f"笔记文件不存在或不是常规文件: {p}",
                ),
            ),
        )
    try:
        raw_bytes = p.read_bytes()
    except OSError as e:
        return NoteValidationResult(
            path=p,
            identity=None,
            is_legacy_format=False,
            issues=(
                NoteValidationIssue(
                    path=p,
                    code="file_read_error",
                    message=f"读取笔记文件失败: {e}",
                ),
            ),
        )
    try:
        md_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as e:
        return NoteValidationResult(
            path=p,
            identity=None,
            is_legacy_format=False,
            issues=(
                NoteValidationIssue(
                    path=p,
                    code="invalid_encoding",
                    message=f"笔记文件不是有效的 UTF-8 编码: {e}",
                ),
            ),
        )

    return validate_note_text(
        md_text,
        path=p,
        allowed_platforms=allowed_platforms,
        require_ai_sync_markers=require_ai_sync_markers,
    )


def validate_vault(
    vault_dir: Path,
    *,
    allowed_platforms: Collection[str] | None = None,
    require_ai_sync_markers: bool = True,
) -> VaultValidationReport:
    """严格只读扫描整个 Vault 目录，检查每篇笔记及跨文件身份冲突。"""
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
        )

    md_files = sorted(
        (p for p in vdir.rglob("*.md") if p.is_file()),
        key=lambda p: p.relative_to(vdir).as_posix(),
    )

    results: list[NoteValidationResult] = []
    identity_buckets: dict[tuple[str, str], list[Path]] = {}
    for md in md_files:
        res = validate_note_file(
            md,
            allowed_platforms=allowed_platforms,
            require_ai_sync_markers=require_ai_sync_markers,
        )
        results.append(res)
        if res.identity is not None:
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
        checked_files=len(md_files),
        results=tuple(results),
        identity_conflicts=tuple(conflicts),
    )
