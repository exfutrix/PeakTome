"""向量存储单元测试：内存 Qdrant + Mock Embedding，不依赖真实网络/模型。"""
from __future__ import annotations

import pytest

qdrant_client = pytest.importorskip("qdrant_client")
from qdrant_client import QdrantClient

from peaktome.rag.vector_store import VectorStore, chunk_text, extract_video_timestamp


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
        window=40,
        overlap=5,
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


def test_extract_video_timestamp_bracket_and_hms():
    assert extract_video_timestamp("讲解 [02:15] 核心概念") == "02:15"
    assert extract_video_timestamp("从 00:02:15 开始说明") == "00:02:15"
    assert extract_video_timestamp("没有任何时间点的正文") is None


def test_extract_video_timestamp_skips_datetime_prefers_bracket():
    text = "发布时间：2026-12-01 10:00:00\n正文 [06:38] 核心观点"
    assert extract_video_timestamp(text) == "06:38"


def test_extract_video_timestamp_skips_duration_returns_none():
    assert extract_video_timestamp("视频时长 12:30，无时间戳正文") is None
    assert extract_video_timestamp("时长：12:30 概述") is None
    assert extract_video_timestamp("duration 12:30 overview") is None


def test_extract_video_timestamp_skips_slash_datetime():
    text = "更新于 2026/12/01 10:00 后继续讲解，无方括号时间点"
    assert extract_video_timestamp(text) is None


def test_extract_video_timestamp_skips_labeled_clock_without_date():
    """无日期的「更新时间 10:00:00」不得当成视频内时间点。"""
    assert extract_video_timestamp("更新时间 10:00:00") is None
    assert extract_video_timestamp("发布时间：10:00:00，尚无正文时间戳") is None
    assert extract_video_timestamp("修改时间 10:00 摘要") is None


def test_extract_video_timestamp_prefers_last_bracket_in_chunk():
    """同一分块多个方括号时取最后一个（重叠窗口常把上一段标记带在开头）。"""
    text = "上一段收尾 [01:00]\n本段核心观点 [06:38] 需要个性化方案"
    assert extract_video_timestamp(text) == "06:38"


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


def test_reindex_fewer_chunks_deletes_stale_points(store: VectorStore):
    """同一文档分块变少时，旧多余 chunk 必须被清理。"""
    long_text = ("RAG 检索增强生成。" * 30)  # window=40 → 多块
    n1 = store.upsert_document(
        platform="youtube",
        platform_id="vid_shrink",
        text=long_text,
        metadata={"title": "长文", "note_path": "/tmp/long.md"},
    )
    assert n1 >= 3
    assert store.count() == n1

    short_text = "RAG 短文。"
    n2 = store.upsert_document(
        platform="youtube",
        platform_id="vid_shrink",
        text=short_text,
        metadata={"title": "短文", "note_path": "/tmp/short.md"},
    )
    assert n2 == 1
    assert store.count() == 1
    hits = store.search("RAG", top_k=5)
    assert all(h.platform_id == "vid_shrink" for h in hits)
    assert all(h.chunk_idx == 0 for h in hits)


def test_upsert_stores_video_timestamp_from_body(store: VectorStore):
    store.upsert_document(
        platform="youtube",
        platform_id="ts001",
        text="开场后在 [02:15] 讲解检索增强生成 RAG。",
        metadata={"title": "带时间戳", "note_path": "D:/vault/ts.md", "publish_time": "2026-12-01"},
    )
    hits = store.search("RAG 检索", top_k=1)
    assert len(hits) == 1
    assert hits[0].video_timestamp == "02:15"
    # 不得用 publish_time 冒充视频内时间点
    assert hits[0].video_timestamp != hits[0].publish_time


def test_upsert_null_video_timestamp_when_absent(store: VectorStore):
    store.upsert_document(
        platform="youtube",
        platform_id="nts001",
        text="检索增强生成 RAG 没有视频内时间点。",
        metadata={"title": "无时间戳", "note_path": "D:/vault/nts.md", "publish_time": "2026-12-01"},
    )
    hits = store.search("RAG", top_k=1)
    assert len(hits) == 1
    assert hits[0].video_timestamp is None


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
