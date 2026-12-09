"""Goal 4 子批次 A：127.0.0.1 本地 HTTP 接收口、字幕直投路径与 watch 队列串行消费单元测试。"""
from __future__ import annotations

import http.client
import json
import queue
import socket
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from peaktome import __version__
from peaktome.config import Config
from peaktome.local_server import LocalIngestServer, is_allowed_cors_origin, validate_ingest_request
from peaktome.pipeline import normalize_subtitles_to_srt, run_ingest_payload
from peaktome.watch import WatchTask, run_watch


def _cfg(tmp_path: Path) -> Config:
    return Config(
        data_dir=tmp_path,
        archive_dir=tmp_path / "archive",
        vault_dir=tmp_path / "vault",
        db_path=tmp_path / "sync_state.db",
    )


def _request(
    port: int,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | str | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
    try:
        req_headers = dict(headers or {})
        raw: bytes | None = None
        if isinstance(body, dict):
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json; charset=utf-8")
        elif isinstance(body, str):
            raw = body.encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json; charset=utf-8")
        conn.request(method, path, body=raw, headers=req_headers)
        resp = conn.getresponse()
        resp_body = resp.read().decode("utf-8")
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, resp_body
    finally:
        conn.close()


# ---- 1. HTTP 接收口健康检查、CORS、参数校验与端口关闭清理 ----

def test_local_server_health_cors_ingest_validation_and_clean_shutdown():
    received: list[dict[str, Any]] = []
    srv = LocalIngestServer(on_ingest=received.append, port=0)
    srv.start()
    port = srv.port
    assert port > 0

    try:
        # 1) GET /api/health + 安全扩展 Origin CORS
        ext_origin = "chrome-extension://abcdefghijklmnop"
        status, headers, body = _request(port, "GET", "/api/health", headers={"Origin": ext_origin})
        assert status == 200
        assert headers.get("access-control-allow-origin") == ext_origin
        assert json.loads(body) == {"status": "ok", "service": "peaktome", "version": __version__}

        # 2) 第三方恶意网站 Origin 不返回 CORS 允许头
        status_evil, headers_evil, _ = _request(
            port, "GET", "/api/health", headers={"Origin": "https://evil.example.com"}
        )
        assert status_evil == 200
        assert "access-control-allow-origin" not in headers_evil
        assert is_allowed_cors_origin("https://evil.example.com") is False

        # 3) OPTIONS 预检请求
        status_opt, headers_opt, _ = _request(
            port, "OPTIONS", "/api/ingest", headers={"Origin": ext_origin}
        )
        assert status_opt == 204
        assert "POST" in headers_opt.get("access-control-allow-methods", "")

        # 4) 合法 POST /api/ingest 立即返回 202 并异步入队
        payload = {
            "url": "https://youtu.be/DIq0g3bZ7Bk",
            "title": "测试 YouTube 视频",
            "author": "TestAuthor",
            "duration": 180,
            "subtitles_srt": "1\n00:00:00,000 --> 00:00:05,000\n这是浏览器提取的字幕正文内容。\n",
        }
        status_ok, _, body_ok = _request(
            port, "POST", "/api/ingest", body=payload, headers={"Origin": ext_origin}
        )
        assert status_ok == 202
        data_ok = json.loads(body_ok)
        assert data_ok["status"] == "accepted"
        assert data_ok["queued"] is True
        assert data_ok["platform"] == "youtube"
        assert data_ok["has_subtitles"] is True
        assert len(received) == 1
        assert received[0]["url"] == "https://youtu.be/DIq0g3bZ7Bk"

        # 5) 非法参数拦截（缺 url、不支持平台、坏 JSON、错误类型、404）
        s_bad1, _, _ = _request(port, "POST", "/api/ingest", body={"title": "no url"})
        assert s_bad1 == 400
        s_bad2, _, _ = _request(port, "POST", "/api/ingest", body={"url": "https://example.com/123"})
        assert s_bad2 == 400
        s_bad3, _, _ = _request(port, "POST", "/api/ingest", body="{bad json")
        assert s_bad3 == 400
        s_bad4, _, _ = _request(
            port, "POST", "/api/ingest", body={"url": "https://youtu.be/DIq0g3bZ7Bk", "duration": -5}
        )
        assert s_bad4 == 400
        s_404, _, _ = _request(port, "GET", "/api/unknown")
        assert s_404 == 404
    finally:
        srv.stop()

    # 停止后端口必须已关闭释放
    with pytest.raises(OSError):
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            pass


def test_local_server_rejects_non_loopback_host_and_bad_port():
    with pytest.raises(ValueError, match="127.0.0.1"):
        LocalIngestServer(on_ingest=lambda _: None, host="0.0.0.0")
    with pytest.raises(ValueError, match="无效端口号"):
        LocalIngestServer(on_ingest=lambda _: None, port=70000)

    cleaned, err = validate_ingest_request({"url": "https://youtu.be/DIq0g3bZ7Bk", "subtitles": "not-a-list"})
    assert cleaned is None and "数组" in err


# ---- 2. 字幕直投链路（跳过下载与 ASR）与无字幕自动回退 ----

def test_subtitle_direct_ingest_skips_download_and_asr_and_generates_v2_note(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)

    # 若意外触发 yt-dlp / get_adapter / run_add，立即报错以证明直投路径 0 下载、0 ASR、0 yt-dlp
    import peaktome.media.ytdlp as ytdlp_mod
    import peaktome.pipeline as pl

    monkeypatch.setattr(pl, "run_add", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not call run_add")))
    monkeypatch.setattr(pl, "get_adapter", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not call get_adapter")))
    monkeypatch.setattr(ytdlp_mod, "extract_info", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not call yt-dlp extract_info")))
    monkeypatch.setattr(ytdlp_mod, "download_media", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not call yt-dlp download_media")))
    monkeypatch.setattr(ytdlp_mod, "download_subtitles", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not call yt-dlp download_subtitles")))

    class _MockProvider:
        name = "mock"
        model = "mock-v2"

        def structured_json(self, messages, *, temperature=0.2):
            return {
                "category": "AI工具与Agent",
                "tags": ["YouTube", "Super Agent"],
                "core_conclusion": "通过浏览器直投字幕直接生成精华笔记 [00:02]。",
                "structured_notes": "## 核心做法\n\n**浏览器字幕直投**跳过下载与 ASR [00:02]。",
                "timeline": ["[00:02] 核心机制演示"],
                "uncertainties": [],
                "further_study": ["扩展如何支持更多平台？"],
            }

    payload = {
        "url": "https://youtu.be/DIq0g3bZ7Bk",
        "title": "Browser Direct Subtitle Video",
        "author": "CreatorA",
        "description": "视频简介测试",
        "duration": 120,
        "subtitles": [
            {"start": 0.0, "end": 4.5, "text": "大家好，今天讲解本地知识引擎架构设计。"},
            {"start": 4.5, "end": 9.0, "text": "通过浏览器扩展直投字幕可以彻底跳过反机器人下载。"},
        ],
    }

    res = run_ingest_payload(cfg, payload, provider=_MockProvider())
    assert res["platform"] == "youtube"
    assert res["imported"] == 1
    assert res["notes"] == 1
    assert res["direct_subtitles"] is True

    # 验证 SRT 已落盘且 Obsidian v2 笔记已写入（含合法标签和可点击 YouTube 时间戳链接）
    srt_file = cfg.archive_dir / "transcripts" / "youtube" / "DIq0g3bZ7Bk.srt"
    assert srt_file.exists()
    assert "00:00:00,000 --> 00:00:04,500" in srt_file.read_text(encoding="utf-8")

    md_files = list(cfg.vault_dir.rglob("*.md"))
    assert len(md_files) == 1
    md_text = md_files[0].read_text(encoding="utf-8")
    assert "> [!abstract] 核心结论" in md_text
    assert "Super-Agent" in md_text
    assert "[00:02](https://www.youtube.com/watch?v=DIq0g3bZ7Bk&t=2s)" in md_text

    # SQLite 状态为 asr_status='done', note_status='done'
    conn = sqlite3.connect(str(cfg.db_path))
    row = conn.execute(
        "SELECT asr_status, note_status, subtitle_path, transcript_path FROM items "
        "WHERE platform='youtube' AND platform_id='DIq0g3bZ7Bk'"
    ).fetchone()
    conn.close()
    assert row[0] == "done"
    assert row[1] == "done"
    assert row[2] == str(srt_file)
    assert row[3] == str(srt_file)

    # 再次投递同一视频：SQLite 已完成，直接跳过不重复生成笔记
    res_dup = run_ingest_payload(cfg, payload, provider=_MockProvider())
    assert res_dup["notes"] == 0
    assert res_dup["imported"] == 0


def test_ingest_without_valid_subtitles_falls_back_to_run_add(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    import peaktome.pipeline as pl

    called_urls: list[str] = []

    def _fake_run_add(c, url, **kwargs):
        called_urls.append(url)
        return {"platform": "bilibili", "imported": 1, "matched": 1, "titles": ["B站视频"], "notes": 1}

    monkeypatch.setattr(pl, "run_add", _fake_run_add)

    # (a) 未传字幕 -> 回退 run_add
    res1 = run_ingest_payload(cfg, {"url": "https://www.bilibili.com/video/BV1kr4h6fExw/"})
    assert res1["notes"] == 1

    # (b) 传空壳 SRT（仅时间轴无正文）-> Wave 0-C 拒绝，自动回退 run_add
    assert normalize_subtitles_to_srt("1\n00:00:00,000 --> 00:00:02,000\n   \n") == ""
    res2 = run_ingest_payload(
        cfg,
        {
            "url": "https://www.bilibili.com/video/BV1kr4h6fExw/",
            "subtitles_srt": "1\n00:00:00,000 --> 00:00:02,000\n   \n",
        },
    )
    assert res2["notes"] == 1
    assert len(called_urls) == 2


# ---- 3. watch.py 队列串行消费（HTTP + 剪贴板混合）----

def test_watch_consumes_http_and_clipboard_tasks_serially_with_dedup(tmp_path):
    cfg = _cfg(tmp_path)
    q: queue.Queue[WatchTask] = queue.Queue()
    # 模拟 HTTP 接收口提前投递一条带字幕的 YouTube 任务
    q.put(
        WatchTask(
            source="http",
            url="https://youtu.be/DIq0g3bZ7Bk",
            payload={
                "url": "https://youtu.be/DIq0g3bZ7Bk",
                "title": "YT 字幕直投",
                "subtitles_srt": "1\n00:00:00,000 --> 00:00:05,000\n测试字幕\n",
            },
        )
    )

    # 剪贴板随后也复制了同一条 YouTube 链接（应被内存去重跳过）以及一条新 B 站链接
    clip_seq = iter(
        [
            "",
            "https://www.youtube.com/watch?v=DIq0g3bZ7Bk&si=dup",
            "https://www.bilibili.com/video/BV1kr4h6fExw/",
        ]
    )

    def _clip():
        return next(clip_seq, "")

    order: list[str] = []

    def _mock_ingest(c, payload, *, _outcome=None):
        order.append(f"ingest:{payload['url']}")
        return {"platform": "youtube", "imported": 1, "matched": 1, "titles": ["YT 字幕直投"], "notes": 1}

    def _mock_add(c, url, *, queue_only=False, limit=1, _outcome=None):
        order.append(f"add:{url}")
        return {"platform": "bilibili", "imported": 1, "matched": 1, "titles": ["B站新视频"], "notes": 1}

    stats = run_watch(
        cfg,
        interval=0.05,
        enable_server=False,
        clipboard_reader=_clip,
        notifier=lambda *a, **kw: True,
        add_handler=_mock_add,
        ingest_handler=_mock_ingest,
        sleep_fn=lambda _: None,
        out_fn=lambda _: None,
        max_polls=2,
        task_queue=q,
    )

    assert order == [
        "ingest:https://youtu.be/DIq0g3bZ7Bk",
        "add:https://www.youtube.com/watch?v=DIq0g3bZ7Bk&si=dup",
        "add:https://www.bilibili.com/video/BV1kr4h6fExw/",
    ]
    assert stats["processed"] == 3
    assert stats["skipped_duplicate"] == 0


def test_watch_http_direct_ingest_observability_logs(tmp_path):
    cfg = _cfg(tmp_path)
    q: queue.Queue[WatchTask] = queue.Queue()
    # 1) 带有效字幕的 HTTP 直投任务
    q.put(
        WatchTask(
            source="http",
            url="https://youtu.be/KRPaYW5KEO8",
            payload={
                "url": "https://youtu.be/KRPaYW5KEO8",
                "title": "With Subtitles",
                "subtitles_srt": "1\n00:00:00,000 --> 00:00:05,000\n有效直投字幕内容。\n",
            },
        )
    )
    # 2) 未附带字幕的 HTTP 任务
    q.put(
        WatchTask(
            source="http",
            url="https://youtu.be/NOSUBVID001",
            payload={"url": "https://youtu.be/NOSUBVID001", "title": "No Subtitles"},
        )
    )
    # 3) 附带空壳字幕的 HTTP 任务
    q.put(
        WatchTask(
            source="http",
            url="https://youtu.be/EMPTYSUB002",
            payload={
                "url": "https://youtu.be/EMPTYSUB002",
                "subtitles_srt": "1\n00:00:00,000 --> 00:00:02,000\n   \n",
            },
        )
    )

    logs: list[str] = []

    def _mock_ingest(c, payload, *, _outcome=None):
        return {"platform": "youtube", "imported": 1, "matched": 1, "titles": [payload.get("title") or "T"], "notes": 1}

    stats = run_watch(
        cfg,
        interval=0.05,
        enable_server=False,
        clipboard_reader=lambda: "",
        notifier=lambda *a, **kw: True,
        ingest_handler=_mock_ingest,
        sleep_fn=lambda _: None,
        out_fn=logs.append,
        max_polls=1,
        task_queue=q,
    )

    assert stats["processed"] == 3
    joined = "\n".join(logs)
    assert "[HTTP直投] 收到字幕（" in joined
    assert "跳过 yt-dlp 直接生成笔记" in joined
    assert "[HTTP直投] 未收到有效字幕（原因：扩展未附带字幕），回退至标准流程" in joined
    assert "[HTTP直投] 未收到有效字幕（原因：附带字幕未通过有效正文校验），回退至标准流程" in joined


# ---- 4. Goal 5 子批次 A：media_url SSRF 防护、白名单头、流式拉流转写与抖音/TikTok 去重 ----

def test_media_url_ssrf_and_headers_whitelist_validation():
    from peaktome.local_server import sanitize_media_headers, validate_media_url

    # 拒绝非法协议与本机/内网地址
    blocked_urls = [
        "",
        "file:///etc/passwd",
        "blob:https://www.douyin.com/1234-5678",
        "data:video/mp4;base64,AAAA",
        "ftp://cdn.example.com/video.mp4",
        "http://127.0.0.1:17865/api/health",
        "http://localhost/secret",
        "http://192.168.1.10/video.mp4",
        "http://10.0.0.5/video.mp4",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/video.mp4",
        "http://intranet/video.mp4",
    ]
    for bad in blocked_urls:
        url, err = validate_media_url(bad)
        assert url is None and err, f"Expected rejection for {bad}"

    # 放行公网 https/http 链接
    ok_url, ok_err = validate_media_url("https://v26-web.douyinvod.com/abc/video.mp4?expires=123")
    assert ok_url == "https://v26-web.douyinvod.com/abc/video.mp4?expires=123"
    assert ok_err == ""

    # media_headers 仅白名单放行 Referer / User-Agent / Origin
    cleaned_hdrs, hdr_err = sanitize_media_headers(
        {
            "referer": "https://www.douyin.com/",
            "User-Agent": "Mozilla/5.0",
            "origin": "https://www.douyin.com",
            "Authorization": "Bearer secret",
            "X-Custom-Evil": "drop-me",
            "Host": "127.0.0.1",
        }
    )
    assert hdr_err == ""
    assert cleaned_hdrs == {
        "Referer": "https://www.douyin.com/",
        "User-Agent": "Mozilla/5.0",
        "Origin": "https://www.douyin.com",
    }

    # HTTP 接收口验证：合法 media_url 返回 202 且 has_media_url=True，非法返回 400
    received: list[dict[str, Any]] = []
    srv = LocalIngestServer(on_ingest=received.append, port=0)
    srv.start()
    try:
        st_ok, _, body_ok = _request(
            srv.port,
            "POST",
            "/api/ingest",
            body={
                "url": "https://www.douyin.com/video/7123456789012345678",
                "media_url": "https://v26-web.douyinvod.com/stream.mp4",
                "media_headers": {"Referer": "https://www.douyin.com/"},
            },
        )
        assert st_ok == 202
        ack = json.loads(body_ok)
        assert ack["has_media_url"] is True
        assert ack["platform"] == "douyin"

        st_bad, _, _ = _request(
            srv.port,
            "POST",
            "/api/ingest",
            body={
                "url": "https://www.douyin.com/video/7123456789012345678",
                "media_url": "blob:https://www.douyin.com/abc",
            },
        )
        assert st_bad == 400
    finally:
        srv.stop()


def test_media_url_direct_ingest_streams_transcribes_and_dedups_douyin_aweme_id(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    import urllib.request
    import peaktome.pipeline as pl
    from peaktome.storage import init_db, upsert_item

    # 封死 run_add / get_adapter，证明媒体直链路径绝不走平台解析或 yt-dlp
    monkeypatch.setattr(pl, "run_add", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not call run_add")))
    monkeypatch.setattr(pl, "get_adapter", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not call get_adapter")))

    # Mock urllib.request.build_opener 返回模拟流式响应
    open_calls: list[dict[str, Any]] = []

    class _FakeHeaders:
        def __init__(self, d):
            self._d = {k.lower(): v for k, v in d.items()}

        def get(self, key, default=None):
            return self._d.get(key.lower(), default)

    class _FakeResp:
        def __init__(self):
            self.headers = _FakeHeaders({"Content-Length": "16"})
            self._buf = b"FAKE_MP4_STREAM!"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, size=-1):
            if size < 0:
                data, self._buf = self._buf, b""
                return data
            data, self._buf = self._buf[:size], self._buf[size:]
            return data

    class _FakeOpener:
        def open(self, req, timeout=None):
            open_calls.append({"url": req.full_url, "headers": dict(req.headers)})
            return _FakeResp()

    monkeypatch.setattr(pl, "build_opener", lambda *a, **kw: _FakeOpener())
    monkeypatch.setattr(pl, "_extract_audio_with_ffmpeg", lambda media_path, audio_out, **kw: media_path)

    class _FakeTranscriber:
        def transcribe(self, media_path, *, language="auto", out_dir):
            assert media_path.is_file() and media_path.stat().st_size == 16
            out = Path(out_dir) / "transcribed.srt"
            out.write_text(
                "1\n00:00:00,000 --> 00:00:05,000\n这是抖音网页版媒体直链转写出的有效正文。\n",
                encoding="utf-8",
            )
            return out

    class _MockProvider:
        name = "mock"
        model = "mock-v2"

        def structured_json(self, messages, *, temperature=0.2):
            return {
                "category": "AI工具与Agent",
                "tags": ["抖音", "Media Direct"],
                "core_conclusion": "通过抖音网页版媒体直链直接转写并生成笔记。",
                "structured_notes": "## 核心做法\n\n本地流式拉流后直接转写。",
                "timeline": ["[00:00] 媒体直链转写"],
                "uncertainties": [],
                "further_study": [],
            }

    # 1) 抖音浮层播放 URL（?modal_id=<aweme_id>）走媒体直链成功生成笔记
    aweme_id = "7123456789012345678"
    payload = {
        "url": f"https://www.douyin.com/discover?modal_id={aweme_id}",
        "title": "抖音直链测试视频",
        "author": "抖音博主",
        "media_url": "https://v26-web.douyinvod.com/stream.mp4?sig=xyz",
        "media_headers": {"Referer": "https://www.douyin.com/", "Authorization": "drop"},
    }
    res = run_ingest_payload(cfg, payload, provider=_MockProvider(), transcriber=_FakeTranscriber())
    assert res["platform"] == "douyin"
    assert res["direct_media"] is True
    assert res["transcribed"] == 1
    assert res["notes"] == 1
    assert len(open_calls) == 1
    assert open_calls[0]["headers"] == {"Referer": "https://www.douyin.com/"}

    # 验证 SQLite 主键与本地目录同步完全一致：(platform='douyin', platform_id=aweme_id)
    conn = sqlite3.connect(str(cfg.db_path))
    row = conn.execute(
        "SELECT asr_status, note_status, title FROM items WHERE platform='douyin' AND platform_id=?",
        (aweme_id,),
    ).fetchone()
    conn.close()
    assert row == ("done", "done", "抖音直链测试视频")

    # 2) 与本地目录同步已有记录自动去重：再次通过标准 /video/<aweme_id> 直投必须 0 拉流、0 ASR、0 笔记
    open_calls.clear()
    payload_dup = {
        **payload,
        "url": f"https://www.douyin.com/video/{aweme_id}",
    }
    res_dup = run_ingest_payload(cfg, payload_dup, provider=_MockProvider(), transcriber=_FakeTranscriber())
    assert res_dup["notes"] == 0
    assert res_dup["imported"] == 0
    assert open_calls == []

    # 3) TikTok 媒体直链也可正常处理且 watch 日志不泄露签名参数
    q: queue.Queue[WatchTask] = queue.Queue()
    q.put(
        WatchTask(
            source="http",
            url="https://www.tiktok.com/@creator/video/7300000000000000001",
            payload={
                "url": "https://www.tiktok.com/@creator/video/7300000000000000001",
                "platform": "tiktok",
                "title": "TikTok Demo",
                "media_url": "https://v16-webapp.tiktok.com/video.mp4?x-signature=TOPSECRET999",
            },
        )
    )
    logs: list[str] = []
    run_watch(
        cfg,
        interval=0.05,
        enable_server=False,
        clipboard_reader=lambda: "",
        notifier=lambda *a, **kw: True,
        ingest_handler=lambda c, p, *, _outcome=None: {"platform": "tiktok", "imported": 1, "matched": 1, "titles": ["TikTok Demo"], "notes": 1},
        sleep_fn=lambda _: None,
        out_fn=logs.append,
        max_polls=1,
        task_queue=q,
    )
    joined = "\n".join(logs)
    assert "[HTTP直投] 收到媒体直链（tiktok），跳过平台解析直接拉流转写" in joined
    assert "TOPSECRET999" not in joined


def test_media_url_redirect_ssrf_interception():
    import urllib.request

    from peaktome.pipeline import _SafeMediaRedirectHandler

    handler = _SafeMediaRedirectHandler(max_redirects=5)
    req = urllib.request.Request("https://v26-web.douyinvod.com/stream.mp4")
    with pytest.raises(ValueError, match="重定向目标被拒绝"):
        handler.redirect_request(req, None, 302, "Found", None, "http://127.0.0.1:8080/x")
    with pytest.raises(ValueError, match="重定向目标被拒绝"):
        handler.redirect_request(req, None, 302, "Found", None, "http://169.254.169.254/latest/meta-data/")
    with pytest.raises(ValueError, match="重定向目标被拒绝"):
        handler.redirect_request(req, None, 302, "Found", None, "http://192.168.1.10/video.mp4")


def test_media_url_redirect_max_hops_limit():
    import urllib.request

    from peaktome.pipeline import _SafeMediaRedirectHandler

    handler = _SafeMediaRedirectHandler(max_redirects=3)
    req = urllib.request.Request("https://v26-web.douyinvod.com/stream.mp4")
    for i in range(3):
        handler.redirect_request(req, None, 302, "Found", None, f"https://v26-web.douyinvod.com/hop{i}.mp4")
    with pytest.raises(ValueError, match="重定向次数超过上限"):
        handler.redirect_request(req, None, 302, "Found", None, "https://v26-web.douyinvod.com/hop4.mp4")




def test_silent_connection_error_classification():
    from peaktome.local_server import is_silent_connection_error

    assert is_silent_connection_error(ConnectionAbortedError()) is True
    assert is_silent_connection_error(ConnectionResetError()) is True
    assert is_silent_connection_error(BrokenPipeError()) is True
    assert is_silent_connection_error(TimeoutError()) is False
    assert is_silent_connection_error(ValueError("boom")) is False
    assert is_silent_connection_error(None) is False



def test_youtube_media_url_direct_ingest_and_dedup(tmp_path, monkeypatch):
    import peaktome.pipeline as pl

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(pl, "run_add", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not call run_add")))

    class _Headers:
        def get(self, key, default=None):
            return "16" if key.lower() == "content-length" else default

    class _Resp:
        headers = _Headers()
        _buf = b"FAKE_AUDIO_STREAM"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, size=-1):
            data, self._buf = self._buf, b""
            return data

    class _Opener:
        def open(self, req, timeout=None):
            return _Resp()

    monkeypatch.setattr(pl, "build_opener", lambda *a, **kw: _Opener())
    monkeypatch.setattr(pl, "_extract_audio_with_ffmpeg", lambda media_path, audio_out, **kw: media_path)

    class _Transcriber:
        def transcribe(self, media_path, *, language="auto", out_dir):
            out = Path(out_dir) / "t.srt"
            out.write_text("1\n00:00:00,000 --> 00:00:03,000\nYouTube 音频流直投转写正文。\n", encoding="utf-8")
            return out

    class _Provider:
        name = "mock"
        model = "mock-v2"

        def structured_json(self, messages, *, temperature=0.2):
            return {
                "category": "AI工具与Agent",
                "tags": ["YouTube", "Media Direct"],
                "core_conclusion": "通过 YouTube 音频流直投转写并生成笔记。",
                "structured_notes": "## 核心做法\n\n本地流式拉流后直接转写。",
                "timeline": ["[00:00] 音频直投转写"],
                "uncertainties": [],
                "further_study": [],
            }

    video_id = "dQw4w9WgXcQ"
    payload = {
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "title": "YouTube 无字幕直投",
        "media_url": "https://rr1---sn.googlevideo.com/videoplayback?id=o-AbC&mime=audio/mp4&signature=SIG",
        "media_headers": {"Referer": "https://www.youtube.com/"},
    }
    res = run_ingest_payload(cfg, payload, provider=_Provider(), transcriber=_Transcriber())
    assert res["platform"] == "youtube"
    assert res["direct_media"] is True
    assert res["notes"] == 1

    conn = sqlite3.connect(str(cfg.db_path))
    row = conn.execute("SELECT asr_status, note_status FROM items WHERE platform='youtube' AND platform_id=?", (video_id,)).fetchone()
    conn.close()
    assert row == ("done", "done")

    # 去重：再次投递同一 YouTube 视频 → 0 拉流 0 笔记
    res_dup = run_ingest_payload(cfg, payload, provider=_Provider(), transcriber=_Transcriber())
    assert res_dup["notes"] == 0
    assert res_dup["imported"] == 0
