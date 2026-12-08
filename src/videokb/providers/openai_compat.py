"""OpenAI 兼容 Provider：覆盖 DeepSeek / Gemini / Claude(经代理) / Ollama / Moonshot 等。

本 Provider 负责把 OpenAI SDK 的供应商异常转换为供应商无关的内部异常（Provider*）。
"""
from __future__ import annotations

import json
import re
from typing import Any

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AuthenticationError,
    OpenAI,
    RateLimitError,
)

from .base import (
    AIProvider,
    ProviderAuthError,
    ProviderBadRequestError,
    ProviderConfigError,
    ProviderRateLimitError,
    ProviderRequestError,
    ProviderSchemaError,
    ProviderTimeoutError,
    ProviderTransientError,
    register_provider,
)

DEFAULT_JSON_RESPONSE_FORMAT: dict[str, Any] = {"type": "json_object"}

_LEADING_OPEN_THINK_TOKEN_RE = re.compile(r"<think(?=$|[\s/>])", re.IGNORECASE)
_LEADING_CLOSE_THINK_TOKEN_RE = re.compile(r"</think(?=$|[\s/>])", re.IGNORECASE)
_EXACT_OPEN_THINK_RE = re.compile(r"<think>", re.IGNORECASE)
_EXACT_CLOSE_THINK_RE = re.compile(r"</think>", re.IGNORECASE)


def strip_leading_think_block(text: str) -> str:
    """严格清理明确位于输出开头的前导 <think>...</think> 推理块。

    规则：
    - 若输出（忽略前导 UTF-8 BOM 与空白字符后）不以 <think / </think 标签开头，原样返回，
      绝不全局删除正文 Markdown / JSON 中出现的 <think> 文本。
    - 仅接受明确且唯一的精确前导 <think>...</think> 块。
    - 未闭合、畸形标签（如 <think attr> / <think/> / <think）、前导孤立 </think>、
      块内嵌套 <think>、紧随其后的重复 <think> 或孤立 </think>、以及清理后正文为空，
      一律 fail-closed 抛出 ProviderSchemaError，绝不猜测或伪造输出。
    """
    if not text:
        return text

    stripped = text.lstrip("\ufeff \t\r\n")
    if not stripped:
        return text

    # 前导孤立闭合标签 -> fail-closed
    if _LEADING_CLOSE_THINK_TOKEN_RE.match(stripped):
        raise ProviderSchemaError("模型输出开头存在孤立或畸形的 </think> 闭合标签")

    # 非前导 <think> 标签 -> 原样保留，绝不触碰正文
    if not _LEADING_OPEN_THINK_TOKEN_RE.match(stripped):
        return text

    # 必须是精确的 <think> 起始标签（拒绝 <think attr>、<think >、<think/>、截断的 <think 等）
    open_match = _EXACT_OPEN_THINK_RE.match(stripped)
    if open_match is None:
        raise ProviderSchemaError("模型输出开头存在畸形 <think> 起始标签")

    after_open = stripped[open_match.end():]
    close_match = _EXACT_CLOSE_THINK_RE.search(after_open)
    if close_match is None:
        raise ProviderSchemaError("模型输出包含未闭合的前导 <think> 推理块")

    inner = after_open[:close_match.start()]
    if _LEADING_OPEN_THINK_TOKEN_RE.search(inner) or _LEADING_CLOSE_THINK_TOKEN_RE.search(inner):
        raise ProviderSchemaError("模型输出的前导 <think> 推理块包含嵌套或畸形 think 标签")

    remainder = after_open[close_match.end():]
    if not remainder.strip():
        raise ProviderSchemaError("模型输出仅包含前导 <think> 推理块，缺少有效正文")

    # 检查紧随闭合标签后的正文开头是否存在重复 <think> 或孤立 </think>
    rem_stripped = remainder.lstrip(" \t\r\n")
    if _LEADING_OPEN_THINK_TOKEN_RE.match(rem_stripped) or _LEADING_CLOSE_THINK_TOKEN_RE.match(rem_stripped):
        raise ProviderSchemaError("模型输出在前导 <think> 块后仍存在重复或孤立的 think 标签")

    # 仅移除紧随 </think> 的前导空行或同行水平空白，保留正文首行原有缩进（如代码块）
    if re.match(r"^[ \t]*\r?\n", remainder):
        return re.sub(r"^(?:[ \t]*\r?\n)+", "", remainder)
    return remainder.lstrip(" \t")


def _extract_retry_after(exc: Exception) -> float | None:
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None)
    if not headers:
        return None
    val = headers.get("retry-after") or headers.get("Retry-After")
    if val is None:
        return None
    try:
        secs = float(val)
        return secs if secs >= 0 else None
    except (TypeError, ValueError):
        return None


@register_provider
class OpenAICompatProvider(AIProvider):
    name = "openai_compat"

    def __init__(self, *, base_url: str, api_key: str, model: str, moc_model: str | None = None, **_: Any):
        if not api_key:
            raise ProviderConfigError("未配置 LLM_API_KEY，请在 .env 中填写大模型 API Key。")
        # 固定 SDK max_retries=0，所有重试统一由应用层受控管理，避免双层重试与成本统计失真
        self._client = OpenAI(api_key=api_key, base_url=base_url, timeout=120.0, max_retries=0)
        self.sdk_max_retries = 0
        self.model = model
        self.moc_model = moc_model or model

    def chat(self, messages, *, temperature=0.2, response_format=None, model=None) -> str:
        kwargs: dict[str, Any] = {"model": model or self.model, "messages": messages, "temperature": temperature}
        if response_format is not None:
            kwargs["response_format"] = response_format
        try:
            resp = self._client.chat.completions.create(**kwargs)
        except AuthenticationError as e:
            raise ProviderAuthError(str(e)) from e
        except RateLimitError as e:
            raise ProviderRateLimitError(str(e), retry_after=_extract_retry_after(e)) from e
        except APITimeoutError as e:
            raise ProviderTimeoutError(str(e)) from e
        except APIConnectionError as e:
            raise ProviderTransientError(str(e)) from e
        except APIStatusError as e:
            code = getattr(e, "status_code", None)
            if code in (401, 402, 403):
                raise ProviderAuthError(str(e)) from e
            if code == 429:
                raise ProviderRateLimitError(str(e), retry_after=_extract_retry_after(e)) from e
            if code in (408, 409) or (isinstance(code, int) and code >= 500):
                raise ProviderTransientError(str(e)) from e
            if isinstance(code, int) and 400 <= code < 500:
                raise ProviderBadRequestError(str(e)) from e
            raise ProviderRequestError(str(e)) from e
        except Exception as e:
            raise ProviderRequestError(str(e)) from e
        choices = getattr(resp, "choices", None)
        if not choices or isinstance(choices, (str, bytes)):
            raise ProviderSchemaError("模型返回空 choices 列表")
        try:
            first_choice = choices[0]
        except (IndexError, KeyError, TypeError) as e:
            raise ProviderSchemaError(f"模型返回 choices 结构无效: {e}") from e
        message = getattr(first_choice, "message", None)
        if message is None:
            raise ProviderSchemaError("模型返回 choices[0] 缺少 message 字段")
        raw_content = getattr(message, "content", None)
        if raw_content is None:
            content = ""
        elif isinstance(raw_content, str):
            content = raw_content
        else:
            raise ProviderSchemaError(f"模型返回 message.content 类型无效: {type(raw_content).__name__}")
        return strip_leading_think_block(content)

    def structured_json(self, messages, *, temperature=0.2) -> dict:
        raw = self.chat(messages, temperature=temperature, response_format=DEFAULT_JSON_RESPONSE_FORMAT)
        if not raw.strip():
            raise ProviderSchemaError("结构化 JSON 解析失败: 模型返回空响应")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as e:
            # 兜底：用 json_repair 修复 LLM 偶发的非法 JSON（依赖可选）
            try:
                from json_repair import repair_json
                parsed = json.loads(repair_json(raw))
            except Exception as repair_err:
                raise ProviderSchemaError(f"结构化 JSON 解析失败: {repair_err}") from e
        if not isinstance(parsed, dict):
            raise ProviderSchemaError(f"结构化输出期望 JSON 对象，实际为 {type(parsed).__name__}")
        return parsed
