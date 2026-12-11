"""向量存储单元测试：内存 Qdrant + Mock Embedding，不依赖真实网络/模型。"""
from __future__ import annotations

import pytest

qdrant_client = pytest.importorskip("qdrant_client")
from qdrant_client import QdrantClient

from peaktome.rag.vector_store import VectorStore, chunk_text


VECTOR_SIZE = 8


def _mock_embed(texts: list[str]) -> list[list[float]]:
    """确定性伪向量：按主题关键词投影，保证 RAG 查询更接近 RAG 文档。"""
    topics = ("rag", "检索", "增强", "红烧肉", "五花肉", "炖", "大模型", "知识库")
    out: list[list[float]] = []
    for t in texts:
        low = t.lower()
        vec = [0.0] * VECTOR_SIZE
        for i, key in enumerate(topics):
            if key in low:
                vec[i % VECTOR_SIZE] += 1.0
        # 轻微字符噪声，避免全零
        for i, ch in enumerate(t.encode("utf-8")[:VECTOR_SIZE]):
            vec[i] += (ch % 7) / 100.0
        norm = sum(v * v for v in vec) ** 0.5 or 1.0
        out.append([v / norm for v in vec])
    return out


@pytest.fixture
def store() -> VectorStore:
    client = QdrantClient(":memory:")
    return VectorStore(
        client=client,
        collection_name="peaktome_test",
        embed_fn=_mock_embed,
        vector_size=VECTOR_SIZE,
    )


def test_chunk_text_fixed_window():
    text = "一二三四五六七八九十" * 10  # 100 chars
    chunks = chunk_text(text, window=30, overlap=5)
    assert len(chunks) >= 3
    assert all(len(c) <= 30 for c in chunks)
    # 重叠：后一块开头应出现在前一块末尾附近
    assert chunks[1][:5] in chunks[0]


def test_chunk_text_short_returns_single():
    assert chunk_text("短文本", window=100, overlap=10) == ["短文本"]


def test_upsert_idempotent_by_platform_id_and_chunk_idx(store: VectorStore):
    text = "RAG 检索增强生成。" * 20
    n1 = store.upsert_document(
        platform="youtube",
        platform_id="vid1",
        text=text,
        metadata={"title": "入门", "note_path": "/tmp/a.md"},
    )
    n2 = store.upsert_document(
        platform="youtube",
        platform_id="vid1",
        text=text,
        metadata={"title": "入门", "note_path": "/tmp/a.md"},
    )
    assert n1 > 0
    assert n2 == n1
    # 幂等：点数不应翻倍
    assert store.count() == n1


def test_search_topk_and_metadata(store: VectorStore):
    store.upsert_document(
        platform="youtube",
        platform_id="rag001",
        text="检索增强生成 RAG 把外部知识库接入大模型，提升事实准确性。",
        metadata={"title": "RAG 入门", "note_path": "D:/vault/rag.md"},
    )
    store.upsert_document(
        platform="bilibili",
        platform_id="cook99",
        text="红烧肉的家常做法：五花肉焯水后加冰糖上色慢炖。",
        metadata={"title": "红烧肉", "note_path": "D:/vault/cook.md"},
    )

    hits = store.search("什么是 RAG 检索增强", top_k=2)
    assert len(hits) >= 1
    top = hits[0]
    assert top.platform == "youtube"
    assert top.platform_id == "rag001"
    assert top.title == "RAG 入门"
    assert top.note_path == "D:/vault/rag.md"
    assert top.chunk_idx >= 0
    assert top.score > 0
    assert "RAG" in top.text or "检索" in top.text
