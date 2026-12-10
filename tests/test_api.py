"""FastAPI 服务层接口测试（使用临时 SQLite 测试库，不污染真实 sync_state.db）。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    import api.server as server

    # 指向临时 SQLite，固定测试 API Key
    db: Path = tmp_path / "test_sync.db"
    monkeypatch.setattr(server, "DB_PATH", db)
    monkeypatch.setattr(server, "API_KEY", "test-api-key")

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
            "D:/vault/01-AI与大模型/RAG入门_vid123.md", "done", "done",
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
