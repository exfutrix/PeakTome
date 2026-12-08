"""AI 结构化 JSON 输出确定性校验与规整器（fail-closed，零外部依赖）。"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from videokb.providers.base import ProviderSchemaError

DEFAULT_FALLBACK_CATEGORY = "其他学习资料"
DEFAULT_ACTIONABLE_PLACEHOLDER = "本视频未涉及具体实操步骤或代码"

INTERMEDIATE_CONTENT_LIST_KEYS = (
    "key_concepts",
    "core_points",
    "key_facts",
    "actionable_steps_or_code",
    "examples",
    "uncertainties",
)

INTERMEDIATE_ALL_LIST_KEYS = INTERMEDIATE_CONTENT_LIST_KEYS + ("candidate_tags",)

_DISALLOWED_LIST_ITEM_TYPES = (bool, dict, list, tuple, set)


def _clean_scalar_list(
    raw: Any,
    *,
    field_name: str,
    allow_single_str: bool = False,
    strip_leading_hash: bool = False,
) -> list[str]:
    """校验并清洗字符串列表字段，绝不允许把字符串按单字符拆分。"""
    if raw is None:
        return []
    if allow_single_str and isinstance(raw, str):
        text = raw.strip()
        if strip_leading_hash:
            text = text.lstrip("#").strip()
        return [text] if text else []
    if not isinstance(raw, list):
        expected = "list 或 str" if allow_single_str else "list"
        raise ProviderSchemaError(
            f"字段 {field_name} 期望 {expected}，实际为 {type(raw).__name__}"
        )

    cleaned: list[str] = []
    for idx, item in enumerate(raw):
        if item is None:
            continue
        if isinstance(item, _DISALLOWED_LIST_ITEM_TYPES):
            raise ProviderSchemaError(
                f"字段 {field_name}[{idx}] 期望标量文本，实际为 {type(item).__name__}"
            )
        if not isinstance(item, (str, int, float)):
            raise ProviderSchemaError(
                f"字段 {field_name}[{idx}] 类型无效: {type(item).__name__}"
            )
        text = str(item).strip()
        if strip_leading_hash:
            text = text.lstrip("#").strip()
        if text:
            cleaned.append(text)
    return cleaned


def _require_non_empty_str(data: dict[str, Any], field_name: str) -> str:
    if field_name not in data or data[field_name] is None:
        raise ProviderSchemaError(f"缺少必填字段 {field_name}")
    val = data[field_name]
    if not isinstance(val, str):
        raise ProviderSchemaError(
            f"字段 {field_name} 期望 str，实际为 {type(val).__name__}"
        )
    cleaned = val.strip()
    if not cleaned:
        raise ProviderSchemaError(f"必填字段 {field_name} 不能为空白")
    return cleaned


def _optional_str(data: dict[str, Any], field_name: str, *, default: str = "") -> str:
    val = data.get(field_name)
    if val is None:
        return default
    if not isinstance(val, str):
        raise ProviderSchemaError(
            f"字段 {field_name} 期望 str，实际为 {type(val).__name__}"
        )
    cleaned = val.strip()
    return cleaned if cleaned else default


def validate_final_note_payload(
    data: Any,
    *,
    allowed_categories: Iterable[str] | None = None,
) -> dict[str, Any]:
    """校验并规整 Direct / Reduce-Final 最终笔记 JSON 载荷。

    硬失败（抛 ProviderSchemaError）：
    - 非 dict 或空 dict；
    - one_line_takeaway / structured_notes 缺失、非 str 或纯空白；
    - core_points 缺失、非 list（防止 str 被逐字拆分）、清洗后为空或含非标量元素；
    - category / actionable_steps_or_code 非 None 且非 str；
    - further_study / tags 非 None 且非 list，或含非标量元素。

    软规整：
    - category 缺失、空白或不在允许列表中时回退到 DEFAULT_FALLBACK_CATEGORY；
    - actionable_steps_or_code 缺失或空白时回退默认占位文案；
    - further_study / tags 缺失时默认 []，并清理空白与前导 #。
    """
    if not isinstance(data, dict) or not data:
        raise ProviderSchemaError("最终笔记输出必须为非空 JSON 对象")

    one_line_takeaway = _require_non_empty_str(data, "one_line_takeaway")
    structured_notes = _require_non_empty_str(data, "structured_notes")

    if "core_points" not in data or data["core_points"] is None:
        raise ProviderSchemaError("缺少必填字段 core_points")
    core_points = _clean_scalar_list(data["core_points"], field_name="core_points")
    if not core_points:
        raise ProviderSchemaError("必填字段 core_points 清洗后为空")

    raw_cat = data.get("category")
    if raw_cat is not None and not isinstance(raw_cat, str):
        raise ProviderSchemaError(
            f"字段 category 期望 str，实际为 {type(raw_cat).__name__}"
        )
    category = (raw_cat or "").strip()
    if allowed_categories is not None:
        allowed_set = set(allowed_categories)
        if not category or category not in allowed_set:
            category = DEFAULT_FALLBACK_CATEGORY
    elif not category:
        category = DEFAULT_FALLBACK_CATEGORY

    actionable_steps_or_code = _optional_str(
        data,
        "actionable_steps_or_code",
        default=DEFAULT_ACTIONABLE_PLACEHOLDER,
    )
    further_study = _clean_scalar_list(data.get("further_study"), field_name="further_study")
    tags = _clean_scalar_list(
        data.get("tags"),
        field_name="tags",
        strip_leading_hash=True,
    )

    return {
        "category": category,
        "tags": tags,
        "one_line_takeaway": one_line_takeaway,
        "core_points": core_points,
        "actionable_steps_or_code": actionable_steps_or_code,
        "structured_notes": structured_notes,
        "further_study": further_study,
    }


def validate_intermediate_payload(
    data: Any,
    *,
    fallback_time_range: str = "",
    fallback_blocks: str = "",
) -> dict[str, Any]:
    """校验并规整 Map / Reduce-Intermediate 分段提取 JSON 载荷。

    硬失败（抛 ProviderSchemaError）：
    - 非 dict 或空 dict；
    - chunk_summary / time_range / source_blocks 非 None 且非 str；
    - 列表字段非 None 且非 list/str，或含非标量元素；
    - 规整后 chunk_summary 与全部 6 个核心内容列表均为空（拒绝空壳中间结果）。
    """
    if not isinstance(data, dict) or not data:
        raise ProviderSchemaError("分段中间输出必须为非空 JSON 对象")

    chunk_summary = _optional_str(data, "chunk_summary", default="")
    time_range = _optional_str(data, "time_range", default=fallback_time_range.strip())
    source_blocks = _optional_str(data, "source_blocks", default=fallback_blocks.strip())

    norm: dict[str, Any] = {
        "chunk_summary": chunk_summary,
        "time_range": time_range,
        "source_blocks": source_blocks,
    }
    for key in INTERMEDIATE_ALL_LIST_KEYS:
        norm[key] = _clean_scalar_list(
            data.get(key),
            field_name=key,
            allow_single_str=True,
            strip_leading_hash=(key == "candidate_tags"),
        )

    has_substance = bool(chunk_summary) or any(
        bool(norm[k]) for k in INTERMEDIATE_CONTENT_LIST_KEYS
    )
    if not has_substance:
        raise ProviderSchemaError(
            "分段中间输出为空壳（chunk_summary 与全部核心内容列表均为空）"
        )

    compact: dict[str, Any] = {}
    for k, v in norm.items():
        if isinstance(v, str):
            if v:
                compact[k] = v
        elif isinstance(v, list):
            if v:
                compact[k] = v
    return compact
