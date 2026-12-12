"""可注入的轻量 Rerank 重排器。

默认优先尝试 fastembed TextCrossEncoder；不可用时降级为按原序截断的 IdentityReranker。
测试可注入自定义 Reranker，避免下载权重。
"""
from __future__ import annotations

import logging
from typing import Optional, Protocol, runtime_checkable

from peaktome.utils.log import redact_secrets

log = logging.getLogger(__name__)

DEFAULT_RERANK_MODEL = "Xenova/ms-marco-MiniLM-L-6-v2"


@runtime_checkable
class Reranker(Protocol):
    def rerank(self, query: str, texts: list[str], top_k: int = 5) -> list[tuple[int, float]]:
        """返回 [(原下标, 分数), ...]，按分数降序，长度 ≤ top_k。"""


class IdentityReranker:
    """无模型降级：保持原召回顺序，分数按位次递减。"""

    def rerank(self, query: str, texts: list[str], top_k: int = 5) -> list[tuple[int, float]]:
        n = min(max(top_k, 0), len(texts))
        return [(i, float(n - i)) for i in range(n)]


class FastEmbedReranker:
    """基于 fastembed TextCrossEncoder 的交叉编码器重排。"""

    def __init__(self, model_name: str = DEFAULT_RERANK_MODEL) -> None:
        from fastembed.rerank.cross_encoder import TextCrossEncoder

        self._model = TextCrossEncoder(model_name=model_name)

    def rerank(self, query: str, texts: list[str], top_k: int = 5) -> list[tuple[int, float]]:
        if not texts or top_k <= 0:
            return []
        scores = list(self._model.rerank(query, texts))
        ranked = sorted(enumerate(scores), key=lambda x: float(x[1]), reverse=True)
        return [(i, float(s)) for i, s in ranked[:top_k]]


def make_reranker(model_name: str = DEFAULT_RERANK_MODEL) -> Reranker:
    """尝试加载 fastembed 重排模型；失败则降级 Identity。"""
    try:
        return FastEmbedReranker(model_name=model_name)
    except Exception as e:
        log.warning("reranker unavailable, fallback to identity: %s", redact_secrets(str(e)))
        return IdentityReranker()


_RERANKER: Optional[Reranker] = None


def get_default_reranker(model_name: str = DEFAULT_RERANK_MODEL) -> Reranker:
    global _RERANKER
    if _RERANKER is None:
        _RERANKER = make_reranker(model_name)
    return _RERANKER
