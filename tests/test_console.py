"""控制台（SSE 事件中心 / Host-Origin 跨站拦截 / 白名单配置 / 状态筛选）单元与集成测试。"""
from __future__ import annotations

import http.client
import json
from pathlib import Path
from typing import Any

from peaktome.config import Config
from peaktome.console import (
    ConsoleBackend,
    ConsoleHub,
    mask_api_key,
    query_items_by_status,
    update_env_file,
)
from peaktome.local_server import LocalIngestServer, _is_local_host, _is_same_origin
from peaktome.storage.db import init_db


def _cfg(tmp_path: Path) -> Config:
    return Config(
        data_dir=tmp_path,
        archive_dir=tmp_path / "archive",
        vault_dir=tmp_path / "vault",
        db_path=tmp_path / "sync_state.db",
        ai_provider="openai_compat",
        llm_api_key="sk-" + "realsecret123456",
        llm_base_url="https://api.example.com/v1",
        llm_model="deepseek-chat",
    )


def _backend(tmp_path: Path, cfg: Config | None = None, hub: ConsoleHub | None = None) -> ConsoleBackend:
    cfg = cfg or _cfg(tmp_path)
    hub = hub or ConsoleHub()
    env = tmp_path / ".env"
    return ConsoleBackend(
        hub=hub,
        get_cfg=lambda: cfg,
        env_path=env,
        list_items=lambda status: query_items_by_status(cfg.db_path, status),
        run_doctor_action=lambda: {"overall_status": "PASS"},
        run_backup_action=lambda: {"ok": True, "backup_path": "/tmp/x.db"},
        trigger_sync_douyin=lambda: {"queued": True},
        retry_task=lambda p, i: True,
        get_queue_status=lambda: {"detected": 0, "processed": 0, "failed": 0},
    )


def _request(port: int, method: str, path: str, *, body: Any = None, headers: dict[str, str] | None = None) -> tuple[int, str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
    try:
        h = dict(headers or {})
        raw: bytes | None = None
        if isinstance(body, dict):
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            h.setdefault("Content-Type", "application/json; charset=utf-8")
        elif isinstance(body, str):
            raw = body.encode("utf-8")
        conn.request(method, path, body=raw, headers=h)
        resp = conn.getresponse()
        return resp.status, resp.read().decode("utf-8")
    finally:
        conn.close()


# ---- 单元测试：事件中心 ----

def test_hub_publish_subscribe_snapshot():
    hub = ConsoleHub(max_events=5)
    sub = hub.subscribe()
    hub.publish({"type": "log", "ts": "00:00", "msg": "a"})
    hub.publish({"type": "log", "ts": "00:01", "msg": "b"})
    assert [e["msg"] for e in hub.snapshot()] == ["a", "b"]
    assert sub.get(timeout=1)["msg"] == "a"
    assert sub.get(timeout=1)["msg"] == "b"
    hub.unsubscribe(sub)


def test_hub_ring_buffer_evicts_oldest():
    hub = ConsoleHub(max_events=3)
    for i in range(5):
        hub.publish({"type": "log", "ts": "", "msg": str(i)})
    assert [e["msg"] for e in hub.snapshot()] == ["2", "3", "4"]


# ---- 单元测试：密钥打码 ----

def test_mask_api_key():
    assert mask_api_key("sk-" + "realsecret123456") == "sk-****3456"
    assert mask_api_key("") == ""
    assert mask_api_key("short") == "*****"


# ---- 单元测试：Host/Origin 校验 ----

def test_local_host_and_origin_validation():
    assert _is_local_host("127.0.0.1:17865") is True
    assert _is_local_host("localhost:17865") is True
    assert _is_local_host("evil.com") is False
    assert _is_local_host(None) is False
    assert _is_same_origin("http://127.0.0.1:17865") is True
    assert _is_same_origin("http://localhost") is True
    assert _is_same_origin("https://evil.com") is False
    assert _is_same_origin(None) is True


# ---- 单元测试：白名单配置（打码 + 不回显明文）----

def test_get_config_masks_secret_and_whitelist(tmp_path):
    backend = _backend(tmp_path)
    conf = backend.get_config()
    fields = {f["key"]: f for f in conf["fields"]}
    assert set(fields.keys()) == {
        "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL", "ASR_ENGINE",
        "ASR_FALLBACK_ENGINES", "CLIPBOARD_IGNORE_PLATFORMS", "OBSIDIAN_VAULT_DIR", "TIKTOK_DOWNLOAD_DIR",
        "YTDLP_COOKIES_FROM_BROWSER", "YTDLP_COOKIEFILE", "YTDLP_NO_CHECK_CERTIFICATE",
    }
    assert fields["LLM_API_KEY"]["value"] == "sk-****3456"
    assert fields["LLM_API_KEY"]["masked"] is True
    assert "realsecret123456" not in json.dumps(conf, ensure_ascii=False)


def test_set_config_masked_value_keeps_original(tmp_path):
    secret = "sk-" + "realsecret123456"
    env = tmp_path / ".env"
    env.write_text(f"LLM_API_KEY={secret}\nLLM_MODEL=old-model\n", encoding="utf-8")
    backend = _backend(tmp_path)
    backend._env_path = env
    res = backend.set_config({"LLM_API_KEY": "sk-****3456", "LLM_MODEL": "new-model"})
    assert res["saved"] is True
    content = env.read_text(encoding="utf-8")
    assert ("LLM_API_KEY=" + secret) in content  # 打码值不改原值
    assert "LLM_MODEL=new-model" in content


def test_update_env_file_preserves_and_adds(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# comment\nLLM_API_KEY=sk-old\nLLM_MODEL=old\nOTHER=keep\n", encoding="utf-8")
    applied = update_env_file(env, {"LLM_MODEL": "new", "LLM_BASE_URL": "https://x"})
    assert applied == {"LLM_MODEL", "LLM_BASE_URL"}
    content = env.read_text(encoding="utf-8")
    assert "# comment" in content
    assert "LLM_API_KEY=sk-old" in content
    assert "LLM_MODEL=new" in content
    assert "LLM_BASE_URL=https://x" in content
    assert "OTHER=keep" in content


# ---- 单元测试：状态筛选 ----

def test_query_items_by_status_filters(tmp_path):
    db = tmp_path / "sync_state.db"
    conn = init_db(db)
    conn.execute("INSERT INTO items (platform, platform_id, title, asr_status, note_status) VALUES ('youtube','a','完成','done','done')")
    conn.execute("INSERT INTO items (platform, platform_id, title, asr_status, note_status) VALUES ('youtube','b','失败','done','failed')")
    conn.execute("INSERT INTO items (platform, platform_id, title, asr_status, note_status) VALUES ('youtube','c','处理中','done','pending')")
    conn.commit()
    conn.close()

    assert [i["platform_id"] for i in query_items_by_status(db, "completed")] == ["a"]
    assert [i["platform_id"] for i in query_items_by_status(db, "failed")] == ["b"]
    assert [i["platform_id"] for i in query_items_by_status(db, "processing")] == ["c"]
    assert query_items_by_status(tmp_path / "nope.db", "failed") == []


# ---- 集成测试：HTTP 控制台端点 ----

def test_console_http_endpoints(tmp_path):
    backend = _backend(tmp_path)
    server = LocalIngestServer(on_ingest=lambda p: None, backend=backend, port=0)
    server.start()
    try:
        port = server.port
        # GET / 返回内嵌前端
        status, body = _request(port, "GET", "/")
        assert status == 200 and "<html" in body and "PeakTome" in body
        # GET /api/config 打码
        status, body = _request(port, "GET", "/api/config")
        assert status == 200
        assert "realsecret123456" not in body
        # 跨站 Origin POST → 403
        status, body = _request(port, "POST", "/api/config", body={"LLM_MODEL": "x"}, headers={"Origin": "https://evil.com"})
        assert status == 403
        assert json.loads(body)["error"] == "forbidden_origin"
        # 伪造 Host POST → 403
        status, body = _request(port, "POST", "/api/config", body={"LLM_MODEL": "x"}, headers={"Host": "evil.com"})
        assert status == 403
        assert json.loads(body)["error"] == "forbidden_host"
        # 同源 POST config → 200
        status, _ = _request(port, "POST", "/api/config", body={"LLM_MODEL": "deepseek-v3"}, headers={"Origin": "http://127.0.0.1"})
        assert status == 200
        # GET /api/items 状态筛选（backend mock 透传）
        status, body = _request(port, "GET", "/api/items?status=failed")
        assert status == 200
        assert json.loads(body)["items"] == []
    finally:
        server.stop()


def test_sse_endpoint_sends_snapshot(tmp_path):
    hub = ConsoleHub()
    hub.publish({"type": "log", "ts": "00:00", "msg": "hello"})
    backend = _backend(tmp_path, hub=hub)
    server = LocalIngestServer(on_ingest=lambda p: None, backend=backend, port=0)
    server.start()
    try:
        port = server.port
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
        conn.request("GET", "/api/events")
        resp = conn.getresponse()
        assert resp.status == 200
        assert resp.getheader("Content-Type", "").startswith("text/event-stream")
        line = resp.fp.readline().decode("utf-8").strip()
        assert line.startswith("data: ")
        data = json.loads(line[len("data: "):])
        assert data["type"] == "snapshot"
        assert any(e["msg"] == "hello" for e in data["events"])
        conn.close()
    finally:
        server.stop()


def test_status_uses_cached_doctor_unchecked_then_cached(tmp_path):
    hub = ConsoleHub()
    calls = {"n": 0}

    def _doctor_action():
        calls["n"] += 1
        return {"overall_status": "PASS", "exit_code": 0}

    backend = ConsoleBackend(
        hub=hub,
        get_cfg=lambda: _cfg(tmp_path),
        env_path=tmp_path / ".env",
        list_items=lambda s: [],
        run_doctor_action=_doctor_action,
        run_backup_action=lambda: {"ok": True},
        trigger_sync_douyin=lambda: {"queued": True},
        retry_task=lambda p, i: True,
        get_queue_status=lambda: {"detected": 1, "processed": 2, "failed": 0},
    )
    # 未体检：status 绝不跑 doctor，返回 unchecked
    st = backend.status()
    assert st["doctor"]["overall_status"] == "unchecked"
    assert st["doctor"]["checked_at"] is None
    assert calls["n"] == 0

    # 显式触发：缓存 + 广播 + 时间戳
    res = backend.run_doctor()
    assert res["overall_status"] == "PASS"
    assert calls["n"] == 1

    # 再次 status：走缓存，不再跑 doctor
    st2 = backend.status()
    assert st2["doctor"]["overall_status"] == "PASS"
    assert st2["doctor"]["checked_at"] is not None
    assert st2["health"] == "ok"
    assert calls["n"] == 1



def test_config_whitelist_includes_ytdlp_fields_and_restart_hint(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.ytdlp_cookies_from_browser = "firefox"
    cfg.ytdlp_no_check_certificate = True
    backend = _backend(tmp_path, cfg=cfg)

    conf = backend.get_config()
    fields = {f["key"]: f for f in conf["fields"]}
    assert "YTDLP_COOKIES_FROM_BROWSER" in fields
    assert "YTDLP_COOKIEFILE" in fields
    assert "YTDLP_NO_CHECK_CERTIFICATE" in fields
    # 三个字段均为结构性配置（hot=False）
    assert fields["YTDLP_COOKIES_FROM_BROWSER"]["hot"] is False
    assert fields["YTDLP_COOKIEFILE"]["hot"] is False
    assert fields["YTDLP_NO_CHECK_CERTIFICATE"]["hot"] is False
    assert fields["YTDLP_NO_CHECK_CERTIFICATE"]["value"] == "true"

    # 保存结构性配置 → 返回 restart（非 hot）
    res = backend.set_config({"YTDLP_COOKIES_FROM_BROWSER": "edge"})
    assert res["saved"] is True
    assert res["restart"] == ["YTDLP_COOKIES_FROM_BROWSER"]
    assert res["hot"] == []
