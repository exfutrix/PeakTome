"""AI Provider 抽象基类与注册机制。"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any


class ProviderError(Exception):
    """AI Provider 通用异常基类（供应商无关）。"""


class ProviderAuthError(ProviderError):
    """认证失败 / 额度不足（如 401/402/403）。"""


class ProviderRateLimitError(ProviderError):
    """请求限流（如 429）。"""


class ProviderRequestError(ProviderError):
    """普通请求失败（网络 / 服务端错误等）。"""


class ProviderTimeoutError(ProviderError):
    """请求超时。"""


class AIProvider(ABC):
    name: str = ""

    @abstractmethod
    def chat(self, messages: list[dict[str, Any]], *, temperature: float = 0.2, response_format: Any = None, model: str | None = None) -> str:
        """通用对话，返回文本；model 可覆盖默认模型（如 MOC 专用模型）。"""

    @abstractmethod
    def structured_json(self, messages: list[dict[str, Any]], *, temperature: float = 0.2) -> dict:
        """强制结构化 JSON 输出（笔记生成/MOC 用），内部做 JSON 修复与重试。"""


_PROVIDERS: dict[str, type[AIProvider]] = {}


def register_provider(cls):
    _PROVIDERS[cls.name] = cls
    return cls


def get_provider(name: str, **kw) -> AIProvider:
    cls = _PROVIDERS.get(name)
    if cls is None:
        raise ValueError(f"未注册的 AI Provider: {name}")
    return cls(**kw)
