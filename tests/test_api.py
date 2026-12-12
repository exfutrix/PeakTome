"""FastAPI 服务层接口测试（使用临时 SQLite 测试库，不污染真实 sync_state.db）。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import List

import pytest
from fastapi.testclient import TestClient


class _FakeHit:
    def __init__(self, **kwargs):
        self.platform = kwargs.get("platform", "youtube")
        self.platform_id = kwargs.get("platform_id", "vid123")
        self.chunk_idx = kwargs.get("chunk_idx", 0)
        self.text = kwargs.get("text", "RAG 片段")
        self.score = kwargs.get("score", 0.91)
        self.title = kwargs.get("title", "RAG 检索增强生成入门")
        self.note_path = kwargs.get("note_path", "")
        self.publish_time = kwargs.get("publish_time", "2026-12-01 10:00:00")


class _FakeVectorStore:
    def __init__(self, hits: List[_FakeHit] | None = None, *, fail: bool = False):
        self._hits = hits or []
        self.fail = fail
        self.upsert_calls = 0

    def search(self, query: str, top_k: int = 5):
        if self.fail:
            raise ConnectionError("qdrant unavailable")
        return self._hits[:top_k]

    def upsert_document(self, **kwargs) -> int:
        if self.fail:
            raise ConnectionError("qdrant unavailable")
        self.upsert_calls += 1
        return 2

    def count(self) -> int:
        return self.upsert_calls * 2


@pytest.fixture
def client(tmp_path, monkeypatch):
    import api.server as server

    # 指向临时 SQLite，固定测试 API Key
    db: Path = tmp_path / "test_sync.db"
    note = tmp_path / "RAG入门_vid123.md"
    note.write_text(
        "# RAG 入门\n\n检索增强生成把外部知识库接入大模型。\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(server, "DB_PATH", db)
    monkeypatch.setattr(server, "API_KEY", "test-api-key")
    # 默认不连真实 Qdrant；向量相关用例自行覆盖 _get_vector_store
    server._VECTOR_STORE = None
    server._VECTOR_STORE_INIT_ERROR = None
    server._VECTOR_STORE_FAIL_UNTIL = 0.0
    monkeypatch.setattr(
        server,
        "_get_vector_store",
        lambda: (_ for _ in ()).throw(ConnectionError("qdrant stubbed unavailable")),
    )

    # 用真实 init_db 建表 + 种子一条数据
    conn = server.init_db(db)
    conn.execute(
        "INSERT INTO items (platform, platform_id, title, author, description, url, "
        "publish_time, source_type, tags_json, note_path, asr_status, note_status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "youtube", "vid123", "RAG 检索增强生成入门", "某UP主",
            "本视频讲解 RAG 检索增强生成的核心概念与落地。", "https://youtube.com/watch?v=vid123",
            "2026-12-01 10:00:00", "favorite", json.dumps(["RAG", "LLM"]),
            str(note), "done", "done",
        ),
    )
    conn.commit()
    conn.close()

    with TestClient(server.app) as c:
        yield c


def test_health(client, tmp_path):
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["sqlite"]["connected"] is True
    assert body["sqlite"]["file_exists"] is True
    assert body["sqlite"]["path"] == str(tmp_path / "test_sync.db")


def test_search_requires_api_key(client):
    r = client.post("/api/v1/search", json={"query": "RAG", "top_k": 5})
    assert r.status_code == 401


def test_search_with_key(client):
    r = client.post(
        "/api/v1/search",
        json={"query": "RAG", "top_k": 5},
        headers={"X-API-Key": "test-api-key"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["elapsed_ms"] >= 0
    assert len(body["items"]) >= 1
    item = body["items"][0]
    assert item["video_id"] == "youtube:vid123"
    assert item["title"] == "RAG 检索增强生成入门"
    assert "RAG" in item["snippet"]
    assert item["score"] > 0


def test_search_query_too_long(client):
    r = client.post(
        "/api/v1/search",
        json={"query": "x" * 201, "top_k": 5},
        headers={"X-API-Key": "test-api-key"},
    )
    assert r.status_code == 422  # Pydantic 长度校验


def test_ingest_validation_error_400(client, monkeypatch):
    import api.server as server

    def _boom(cfg, payload):
        raise ValueError("无法识别链接的平台: xxx")

    monkeypatch.setattr(server, "run_ingest_payload", _boom)
    r = client.post(
        "/api/v1/ingest",
        json={"url": "https://example.com/video/1"},
        headers={"X-API-Key": "test-api-key"},
    )
    assert r.status_code == 400


def test_ingest_internal_error_500(client, monkeypatch):
    import api.server as server

    def _boom(cfg, payload):
        raise RuntimeError("internal boom")

    monkeypatch.setattr(server, "run_ingest_payload", _boom)
    r = client.post(
        "/api/v1/ingest",
        json={"url": "https://www.youtube.com/watch?v=abc"},
        headers={"X-API-Key": "test-api-key"},
    )
    assert r.status_code == 500


def test_ingest_success_maps_fields(client, monkeypatch):
    import api.server as server

    def _ok(cfg, payload):
        return {"platform": "youtube", "titles": ["RAG 检索增强生成入门"], "imported": 1, "matched": 1, "notes": 1}

    monkeypatch.setattr(server, "run_ingest_payload", _ok)
    r = client.post(
        "/api/v1/ingest",
        json={"url": "https://www.youtube.com/watch?v=vid123", "tags": ["新增"]},
        headers={"X-API-Key": "test-api-key"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["task_id"] == "youtube:vid123"
    assert body["title"] == "RAG 检索增强生成入门"
    assert body["source_type"] == "favorite"
    assert body["status"] == "completed"
    assert "RAG入门_vid123.md" in body["markdown_path"]
    assert body["elapsed_ms"] >= 0


def test_search_mode_vector(client, monkeypatch):
    import api.server as server

    fake = _FakeVectorStore(
        [_FakeHit(text="RAG 检索增强生成的核心概念", score=0.95)]
    )
    monkeypatch.setattr(server, "_get_vector_store", lambda: fake)

    r = client.post(
        "/api/v1/search",
        json={"query": "什么是 RAG", "top_k": 5, "mode": "vector"},
        headers={"X-API-Key": "test-api-key"},
    )
    assert r.status_code == 200
    body = r.json()
    assert len(body["items"]) >= 1
    assert body["items"][0]["video_id"] == "youtube:vid123"
    assert body["items"][0]["score"] > 0
    assert "RAG" in body["items"][0]["snippet"]


def test_search_mode_hybrid(client, monkeypatch):
    import api.server as server

    fake = _FakeVectorStore(
        [_FakeHit(platform="youtube", platform_id="vid123", score=0.88)]
    )
    monkeypatch.setattr(server, "_get_vector_store", lambda: fake)

    r = client.post(
        "/api/v1/search",
        json={"query": "RAG", "top_k": 5, "mode": "hybrid"},
        headers={"X-API-Key": "test-api-key"},
    )
    assert r.status_code == 200
    body = r.json()
    assert len(body["items"]) >= 1
    ids = {it["video_id"] for it in body["items"]}
    assert "youtube:vid123" in ids


def test_search_vector_degrades_when_qdrant_down(client, monkeypatch):
    import api.server as server

    monkeypatch.setattr(
        server, "_get_vector_store", lambda: (_ for _ in ()).throw(ConnectionError("down"))
    )

    r = client.post(
        "/api/v1/search",
        json={"query": "RAG", "top_k": 5, "mode": "vector"},
        headers={"X-API-Key": "test-api-key"},
    )
    assert r.status_code == 200
    body = r.json()
    assert len(body["items"]) >= 1
    assert body["items"][0]["video_id"] == "youtube:vid123"


def test_search_hybrid_degrades_when_qdrant_down(client, monkeypatch):
    import api.server as server

    fake = _FakeVectorStore(fail=True)
    monkeypatch.setattr(server, "_get_vector_store", lambda: fake)

    r = client.post(
        "/api/v1/search",
        json={"query": "RAG", "top_k": 5, "mode": "hybrid"},
        headers={"X-API-Key": "test-api-key"},
    )
    assert r.status_code == 200
    assert len(r.json()["items"]) >= 1


def test_rag_reindex_requires_api_key(client):
    r = client.post("/api/v1/rag/reindex", json={})
    assert r.status_code == 401


def test_rag_reindex_indexes_notes(client, monkeypatch):
    import api.server as server

    fake = _FakeVectorStore()
    monkeypatch.setattr(server, "_get_vector_store", lambda: fake)

    r = client.post(
        "/api/v1/rag/reindex",
        json={},
        headers={"X-API-Key": "test-api-key"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["indexed_docs"] >= 1
    assert body["indexed_chunks"] >= 1
    assert fake.upsert_calls >= 1
