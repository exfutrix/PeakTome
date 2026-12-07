"""OpenAI 兼容 Provider：覆盖 DeepSeek / Gemini / Claude(经代理) / Ollama / Moonshot 等。

本 Provider 负责把 OpenAI SDK 的供应商异常转换为供应商无关的内部异常（Provider*）。
"""
from __future__ import annotations

import json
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
    ProviderRateLimitError,
    ProviderRequestError,
    ProviderSchemaError,
    ProviderTimeoutError,
    ProviderTransientError,
    register_provider,
)

DEFAULT_JSON_RESPONSE_FORMAT: dict[str, Any] = {"type": "json_object"}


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
            raise RuntimeError("未配置 LLM_API_KEY，请在 .env 中填写大模型 API Key。")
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
        return resp.choices[0].message.content or ""

    def structured_json(self, messages, *, temperature=0.2) -> dict:
        raw = self.chat(messages, temperature=temperature, response_format=DEFAULT_JSON_RESPONSE_FORMAT)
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
