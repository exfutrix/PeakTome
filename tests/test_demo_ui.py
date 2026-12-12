"""极简演示前端：FastAPI 挂载静态页（无浏览器、无构建链）。"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    import api.server as server

    monkeypatch.setattr(server, "DB_PATH", tmp_path / "ui.db")
    monkeypatch.setattr(server, "API_KEY", "test-api-key")
    server.init_db(server.DB_PATH)
    with TestClient(server.app) as c:
        yield c


def test_ui_page_served_as_html(client):
    r = client.get("/ui")
    assert r.status_code == 200
    assert "text/html" in r.headers.get("content-type", "")
    body = r.text
    assert "PeakTome" in body
    assert "/api/v1/ask" in body or "ask" in body.lower()
    assert "X-API-Key" in body or "apiKey" in body or "api-key" in body.lower()
    assert "citation" in body.lower() or "引用" in body or "来源" in body


def test_ui_static_file_exists():
    path = Path(__file__).resolve().parent.parent / "api" / "static" / "ui.html"
    assert path.is_file()
    text = path.read_text(encoding="utf-8")
    assert "video_timestamp" in text or "时间" in text
