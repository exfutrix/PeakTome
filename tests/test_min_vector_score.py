"""向量最低置信度阈值：线上 search/ask 过滤低分噪声（全程 Mock）。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


class _Hit:
    def __init__(self, **kwargs):
        self.platform = kwargs.get("platform", "youtube")
        self.platform_id = kwargs.get("platform_id", "low")
        self.chunk_idx = kwargs.get("chunk_idx", 0)
        self.text = kwargs.get("text", "噪声片段")
        self.score = kwargs.get("score", 0.4)
        self.title = kwargs.get("title", "噪声")
        self.note_path = kwargs.get("note_path", "/tmp/n.md")
        self.publish_time = kwargs.get("publish_time", "2026-01-01")
        self.video_timestamp = kwargs.get("video_timestamp", None)


class _Store:
    def __init__(self, hits):
        self._hits = hits

    def search(self, query: str, top_k: int = 5):
        return self._hits[:top_k]


@pytest.fixture
def client(tmp_path, monkeypatch):
    import api.server as server

    db: Path = tmp_path / "t.db"
    monkeypatch.setattr(server, "DB_PATH", db)
    monkeypatch.setattr(server, "API_KEY", "test-api-key")
    server._VECTOR_STORE = None
    server._VECTOR_STORE_INIT_ERROR = None
    server._VECTOR_STORE_FAIL_UNTIL = 0.0
    monkeypatch.setattr(server, "_min_vector_score", lambda: 0.55)

    conn = server.init_db(db)
    conn.execute(
        "INSERT INTO items (platform, platform_id, title, author, description, url, "
        "publish_time, source_type, tags_json, note_path, asr_status, note_status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "youtube",
            "keep",
            "高相关 RAG",
            "a",
            "RAG 检索增强",
            "https://x",
            "2026-01-01",
            "favorite",
            json.dumps(["RAG"]),
            str(tmp_path / "a.md"),
            "done",
            "done",
        ),
    )
    conn.commit()
    conn.close()

    with TestClient(server.app) as c:
        yield c


def test_settings_exposes_peaktome_min_vector_score():
    from api.server import APISettings

    s = APISettings()
    assert hasattr(s, "peaktome_min_vector_score")
    assert s.peaktome_min_vector_score == pytest.approx(0.55, abs=0.06)


def test_search_vector_filters_below_min_score(client, monkeypatch):
    import api.server as server

    store = _Store(
        [
            _Hit(platform_id="low", score=0.42, text="弱相关噪声"),
            _Hit(platform_id="keep", score=0.91, text="RAG 核心概念", title="高相关 RAG"),
        ]
    )
    monkeypatch.setattr(server, "_get_vector_store", lambda: store)

    r = client.post(
        "/api/v1/search",
        json={"query": "RAG", "top_k": 5, "mode": "vector"},
        headers={"X-API-Key": "test-api-key"},
    )
    assert r.status_code == 200
    ids = [it["video_id"] for it in r.json()["items"]]
    assert "youtube:keep" in ids
    assert "youtube:low" not in ids


def test_ask_vector_recall_filters_below_min_score(client, monkeypatch):
    import api.server as server

    store = _Store(
        [
            _Hit(platform_id="low", score=0.37, text="无关噪声 [01:00]"),
            _Hit(
                platform_id="keep",
                score=0.88,
                text="在 [02:15] 讲解 RAG 核心概念",
                title="高相关 RAG",
                video_timestamp="02:15",
            ),
        ]
    )
    monkeypatch.setattr(server, "_get_vector_store", lambda: store)
    monkeypatch.setattr(
        server,
        "_get_reranker",
        lambda: type("R", (), {"rerank": lambda self, q, texts, top_k=5: [(i, 1.0 - i * 0.01) for i in range(min(top_k, len(texts)))] })(),
    )
    monkeypatch.setattr(
        server,
        "_get_ask_llm",
        lambda: type("L", (), {"chat": lambda self, *a, **k: "根据引用，RAG 是检索增强生成。"})(),
    )

    r = client.post(
        "/api/v1/ask",
        json={"query": "什么是 RAG", "top_k": 3},
        headers={"X-API-Key": "test-api-key"},
    )
    assert r.status_code == 200
    cites = r.json()["citations"]
    assert cites
    assert all(c["video_id"] != "youtube:low" for c in cites)
