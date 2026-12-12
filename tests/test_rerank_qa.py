"""Rerank / 溯源问答 / hybrid RRF / Qdrant 自动恢复测试（全程 Mock，不下载模型）。"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import List

import pytest
from fastapi.testclient import TestClient


class _FakeHit:
    def __init__(self, **kwargs):
        self.platform = kwargs.get("platform", "youtube")
        self.platform_id = kwargs.get("platform_id", "vid123")
        self.chunk_idx = kwargs.get("chunk_idx", 0)
        self.text = kwargs.get("text", "RAG 片段 [02:15]")
        self.score = kwargs.get("score", 0.91)
        self.title = kwargs.get("title", "RAG 检索增强生成入门")
        self.note_path = kwargs.get("note_path", "D:/vault/rag.md")
        self.publish_time = kwargs.get("publish_time", "2026-12-01 10:00:00")
        self.video_timestamp = kwargs.get("video_timestamp", "02:15")


class _FakeVectorStore:
    def __init__(self, hits: List[_FakeHit] | None = None, *, fail: bool = False):
        self._hits = hits or []
        self.fail = fail

    def search(self, query: str, top_k: int = 5):
        if self.fail:
            raise ConnectionError("qdrant unavailable")
        return self._hits[:top_k]


class _MockReranker:
    """把含特定关键词的片段抬到最前，便于断言精排生效。"""

    def rerank(self, query: str, texts: list[str], top_k: int = 5) -> list[tuple[int, float]]:
        scored = []
        for i, t in enumerate(texts):
            score = 0.9 if "核心概念" in t else 0.1 + i * 0.01
            scored.append((i, score))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:top_k]


class _MockLLM:
    def chat(self, messages, *, temperature=0.2, response_format=None, model=None) -> str:
        return "根据引用片段，RAG 是检索增强生成。"


@pytest.fixture
def client(tmp_path, monkeypatch):
    import api.server as server

    db: Path = tmp_path / "test_sync.db"
    note = tmp_path / "RAG入门_vid123.md"
    note.write_text(
        "# RAG 入门\n\n在 [02:15] 讲解检索增强生成的核心概念。\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(server, "DB_PATH", db)
    monkeypatch.setattr(server, "API_KEY", "test-api-key")
    server._VECTOR_STORE = None
    server._VECTOR_STORE_INIT_ERROR = None
    server._VECTOR_STORE_FAIL_UNTIL = 0.0
    monkeypatch.setattr(
        server,
        "_get_vector_store",
        lambda: (_ for _ in ()).throw(ConnectionError("qdrant stubbed unavailable")),
    )
    monkeypatch.setattr(server, "_get_reranker", lambda: _MockReranker())
    monkeypatch.setattr(server, "_get_ask_llm", lambda: _MockLLM())

    conn = server.init_db(db)
    conn.execute(
        "INSERT INTO items (platform, platform_id, title, author, description, url, "
        "publish_time, source_type, tags_json, note_path, asr_status, note_status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "youtube",
            "vid123",
            "RAG 检索增强生成入门",
            "某UP主",
            "本视频讲解 RAG 检索增强生成的核心概念与落地。",
            "https://youtube.com/watch?v=vid123",
            "2026-12-01 10:00:00",
            "favorite",
            json.dumps(["RAG", "LLM"]),
            str(note),
            "done",
            "done",
        ),
    )
    conn.commit()
    conn.close()

    with TestClient(server.app) as c:
        yield c


def test_merge_hybrid_uses_rrf_not_max_keyword():
    """关键词 1.0 不得机械压制向量高分文档；RRF 应按排名融合。"""
    from api.server import SearchItem, _merge_hybrid

    keyword = [
        SearchItem(
            video_id="youtube:kw_only",
            title="KW",
            snippet="关键词命中",
            timestamp="2026-01-01",
            score=1.0,
            note_path="/a.md",
            video_timestamp=None,
        ),
        SearchItem(
            video_id="youtube:both",
            title="Both",
            snippet="也在关键词里但排名第二",
            timestamp="2026-01-01",
            score=0.5,
            note_path="/b.md",
            video_timestamp="01:00",
        ),
    ]
    vector = [
        SearchItem(
            video_id="youtube:both",
            title="Both",
            snippet="向量侧高相关",
            timestamp="2026-01-01",
            score=0.95,
            note_path="/b.md",
            video_timestamp="01:00",
        ),
        SearchItem(
            video_id="youtube:vec_only",
            title="Vec",
            snippet="仅向量",
            timestamp="2026-01-01",
            score=0.8,
            note_path="/c.md",
            video_timestamp=None,
        ),
    ]
    merged = _merge_hybrid(keyword, vector, top_k=3)
    assert len(merged) == 3
    order = [m.video_id for m in merged]
    assert order[0] == "youtube:both"
    both = next(m for m in merged if m.video_id == "youtube:both")
    assert both.score < 1.0
    assert both.score > 0.01


def test_search_exposes_note_path_and_video_timestamp(client, monkeypatch):
    import api.server as server

    fake = _FakeVectorStore(
        [
            _FakeHit(
                text="在 [02:15] 讲解核心概念",
                note_path="D:/vault/rag.md",
                video_timestamp="02:15",
                score=0.95,
            )
        ]
    )
    monkeypatch.setattr(server, "_get_vector_store", lambda: fake)

    r = client.post(
        "/api/v1/search",
        json={"query": "RAG 核心", "top_k": 5, "mode": "vector"},
        headers={"X-API-Key": "test-api-key"},
    )
    assert r.status_code == 200
    item = r.json()["items"][0]
    assert item["note_path"] == "D:/vault/rag.md"
    assert item["video_timestamp"] == "02:15"


def test_ask_returns_answer_and_citations(client, monkeypatch):
    import api.server as server

    fake = _FakeVectorStore(
        [
            _FakeHit(
                text="无关片段",
                score=0.5,
                video_timestamp=None,
                note_path="D:/vault/other.md",
            ),
            _FakeHit(
                text="RAG 的核心概念是检索增强生成 [02:15]",
                score=0.7,
                video_timestamp="02:15",
                note_path="D:/vault/rag.md",
            ),
        ]
    )
    monkeypatch.setattr(server, "_get_vector_store", lambda: fake)

    r = client.post(
        "/api/v1/ask",
        json={"query": "什么是 RAG？", "top_k": 3},
        headers={"X-API-Key": "test-api-key"},
    )
    assert r.status_code == 200
    body = r.json()
    assert "RAG" in body["answer"] or "检索" in body["answer"]
    assert body["elapsed_ms"] >= 0
    assert isinstance(body["citations"], list)
    assert len(body["citations"]) >= 1
    cite = body["citations"][0]
    for key in ("video_id", "title", "note_path", "video_timestamp", "snippet", "score"):
        assert key in cite
    assert "核心概念" in cite["snippet"]
    assert cite["note_path"] == "D:/vault/rag.md"
    assert cite["video_timestamp"] == "02:15"


def test_ask_requires_api_key(client):
    r = client.post("/api/v1/ask", json={"query": "什么是 RAG？"})
    assert r.status_code == 401


def test_ask_uses_hybrid_before_rerank(client, monkeypatch):
    """Qdrant 可用时 ask 须先 hybrid（关键词 + 向量 RRF）再 Rerank，而非纯向量。"""
    import api.server as server

    # 向量侧只召回「烹饪」文档；关键词侧「RAG」会命中种子 youtube:vid123
    fake = _FakeVectorStore(
        [
            _FakeHit(
                platform="bilibili",
                platform_id="cook99",
                text="红烧肉家常做法 [03:00]",
                title="红烧肉",
                note_path="D:/vault/cook.md",
                video_timestamp="03:00",
                score=0.99,
            )
        ]
    )
    monkeypatch.setattr(server, "_get_vector_store", lambda: fake)

    seen_texts: list[str] = []

    class _CaptureReranker:
        def rerank(self, query: str, texts: list[str], top_k: int = 5):
            seen_texts.extend(texts)
            # 保持原序
            return [(i, float(len(texts) - i)) for i in range(min(top_k, len(texts)))]

    monkeypatch.setattr(server, "_get_reranker", lambda: _CaptureReranker())

    chunks = server._retrieve_chunks_for_ask("RAG", top_k=5)
    video_ids = {f"{getattr(c, 'platform', '')}:{getattr(c, 'platform_id', '')}" for c in chunks}
    # hybrid 后候选应同时覆盖关键词命中与向量命中（再交给 rerank）
    assert "youtube:vid123" in video_ids
    assert "bilibili:cook99" in video_ids
    # 进入 rerank 的文本也应包含两侧内容
    blob = "\n".join(seen_texts)
    assert "RAG" in blob or "检索" in blob or "核心" in blob
    assert "红烧肉" in blob


def test_qdrant_recovers_after_initial_failure(monkeypatch):
    """首次失败进入冷却后，恢复时应能再次连上（无永久锁死）。"""
    import api.server as server

    recovered = _FakeVectorStore([_FakeHit(text="恢复后的向量命中 RAG", score=0.99)])
    state = {"fail": True}

    def _connect():
        if state["fail"]:
            raise ConnectionError("qdrant down")
        return recovered

    server._VECTOR_STORE = None
    server._VECTOR_STORE_INIT_ERROR = None
    server._VECTOR_STORE_FAIL_UNTIL = 0.0
    server._VECTOR_STORE_COOLDOWN_SEC = 0.05
    monkeypatch.setattr(server, "_connect_vector_store", _connect)

    with pytest.raises(ConnectionError):
        server._get_vector_store()
    assert server._VECTOR_STORE_FAIL_UNTIL > time.monotonic()
    assert server._VECTOR_STORE_INIT_ERROR  # 有错误记录，但不得永久锁死

    # 冷却期内应直接拒绝
    with pytest.raises(ConnectionError):
        server._get_vector_store()

    # 冷却结束后（模拟时钟前进）且后端已恢复 → 自动切回
    state["fail"] = False
    server._VECTOR_STORE_FAIL_UNTIL = 0.0
    store = server._get_vector_store()
    assert store is recovered
    assert server._VECTOR_STORE_INIT_ERROR is None
