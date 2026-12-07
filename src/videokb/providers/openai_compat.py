"""OpenAI 兼容 Provider：覆盖 DeepSeek / Gemini / Claude(经代理) / Ollama / Moonshot 等。"""
from __future__ import annotations

import json
from typing import Any

from .base import AIProvider, register_provider


@register_provider
class OpenAICompatProvider(AIProvider):
    name = "openai_compat"

    def __init__(self, *, base_url: str, api_key: str, model: str, moc_model: str | None = None, **_: Any):
        if not api_key:
            raise RuntimeError("未配置 LLM_API_KEY，请在 .env 中填写大模型 API Key。")
        from openai import OpenAI

        self._client = OpenAI(api_key=api_key, base_url=base_url, timeout=120.0, max_retries=3)
        self.model = model
        self.moc_model = moc_model or model

    def chat(self, messages, *, temperature=0.2, response_format=None, model=None) -> str:
        kwargs: dict[str, Any] = {"model": model or self.model, "messages": messages, "temperature": temperature}
        if response_format is not None:
            kwargs["response_format"] = response_format
        resp = self._client.chat.completions.create(**kwargs)
        return resp.choices[0].message.content or ""

    def structured_json(self, messages, *, temperature=0.2) -> dict:
        raw = self.chat(messages, temperature=temperature, response_format={"type": "json_object"})
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            # 兜底：用 json_repair 修复 LLM 偶发的非法 JSON（依赖可选）
            try:
                from json_repair import repair_json
                return json.loads(repair_json(raw))
            except Exception:
                raise
