"""仅绑定 127.0.0.1 的零依赖本地 HTTP 接收口（GET /api/health, POST /api/ingest）。"""
from __future__ import annotations

import ipaddress
import json
import logging
import queue
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from peaktome import __version__
from peaktome.console import INDEX_HTML, ConsoleBackend
from peaktome.utils.log import redact_secrets
from peaktome.utils.share_url import match_supported_platform

log = logging.getLogger(__name__)

DEFAULT_LOCAL_HOST = "127.0.0.1"
DEFAULT_LOCAL_PORT = 17865
MAX_INGEST_BODY_BYTES = 10 * 1024 * 1024  # 10 MB

_ALLOWED_ORIGIN_PREFIXES = (
    "chrome-extension://",
    "moz-extension://",
    "edge-extension://",
    "http://127.0.0.1",
    "http://localhost",
)

_ALLOWED_MEDIA_HEADERS: dict[str, str] = {
    "referer": "Referer",
    "user-agent": "User-Agent",
    "origin": "Origin",
}

_BLOCKED_MEDIA_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".lan",
)


def is_public_ip_address(ip_str: str) -> bool:
    """判断 IP 字面量是否为公网地址（拒绝回环、内网、链路本地、多播与保留段）。"""
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return bool(ip_obj.is_global)


def validate_media_url(raw_url: Any) -> tuple[str | None, str]:
    """校验 media_url 必须为公网 http/https 链接，防 SSRF 与非法协议。"""
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None, "字段 media_url 必须为非空字符串"
    url = raw_url.strip()
    if any(ch in url for ch in ("\r", "\n", "\x00")):
        return None, "字段 media_url 包含非法控制字符"
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None, "字段 media_url 格式无效"

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return None, f"字段 media_url 仅允许 http/https 协议，已拒绝 {scheme or 'unknown'}"

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return None, "字段 media_url 缺少有效主机名"
    if host == "localhost" or any(host.endswith(suf) for suf in _BLOCKED_MEDIA_HOST_SUFFIXES):
        return None, "字段 media_url 禁止访问本机或内网域名"

    try:
        ip_obj = ipaddress.ip_address(host)
        if not ip_obj.is_global:
            return None, "字段 media_url 禁止访问回环或内网 IP 地址"
    except ValueError:
        # 非常规无点单标签主机名（如内网主机名 "intranet"）一并拒绝
        if "." not in host:
            return None, "字段 media_url 必须使用公网域名"

    return url, ""


def sanitize_media_headers(raw_headers: Any) -> tuple[dict[str, str] | None, str]:
    """仅白名单放行安全媒体请求头（Referer / User-Agent / Origin），忽略其余任意头。"""
    if raw_headers is None:
        return {}, ""
    if not isinstance(raw_headers, dict):
        return None, "字段 media_headers 必须为 JSON 对象"
    cleaned: dict[str, str] = {}
    for k, v in raw_headers.items():
        if not isinstance(k, str):
            continue
        canonical = _ALLOWED_MEDIA_HEADERS.get(k.strip().lower())
        if canonical is None or v is None:
            continue
        if not isinstance(v, str):
            continue
        val = v.replace("\r", "").replace("\n", "").strip()
        if val:
            cleaned[canonical] = val[:512]
    return cleaned, ""


def is_allowed_cors_origin(origin: str | None) -> bool:
    """仅允许浏览器扩展与本机回环源跨域访问，拒绝第三方网页。"""
    if not origin:
        return False
    low = origin.strip().lower()
    return any(low.startswith(prefix) for prefix in _ALLOWED_ORIGIN_PREFIXES)


def validate_ingest_request(data: Any) -> tuple[dict[str, Any] | None, str]:
    """校验 POST /api/ingest 请求体；通过返回 (规范载荷, '')，否则返回 (None, 错误原因)。"""
    if not isinstance(data, dict):
        return None, "请求体必须为 JSON 对象"

    raw_url = data.get("url")
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None, "缺少必填字段 url"
    url = raw_url.strip()
    platform = match_supported_platform(url)
    if platform is None:
        return None, f"不支持的视频平台链接: {redact_secrets(url)[:80]}"

    for str_field in ("title", "author", "description", "publish_time", "subtitles_srt"):
        val = data.get(str_field)
        if val is not None and not isinstance(val, str):
            return None, f"字段 {str_field} 必须为字符串"

    duration = data.get("duration")
    if duration is not None:
        if isinstance(duration, bool) or not isinstance(duration, (int, float)) or duration < 0:
            return None, "字段 duration 必须为非负数字"

    subtitles = data.get("subtitles")
    if subtitles is not None and not isinstance(subtitles, list):
        return None, "字段 subtitles 必须为数组"

    cleaned: dict[str, Any] = {"url": url, "platform": platform}
    if data.get("media_url") is not None:
        raw_media = data.get("media_url")
        if isinstance(raw_media, str) and not raw_media.strip():
            pass
        else:
            media_url, media_err = validate_media_url(raw_media)
            if media_url is None:
                return None, media_err
            cleaned["media_url"] = media_url

    if "media_headers" in data and data["media_headers"] is not None:
        safe_headers, hdr_err = sanitize_media_headers(data["media_headers"])
        if safe_headers is None:
            return None, hdr_err
        if safe_headers:
            cleaned["media_headers"] = safe_headers

    for key in ("title", "author", "description", "publish_time", "duration", "subtitles_srt", "subtitles"):
        if key in data and data[key] is not None:
            cleaned[key] = data[key]
    return cleaned, ""


def _is_local_host(host: str | None) -> bool:
    """Host 头仅允许 127.0.0.1 / localhost / ::1（含端口）。"""
    if not host:
        return False
    h = host.split(":", 1)[0].strip().lower()
    return h in ("127.0.0.1", "localhost", "::1")


def _is_same_origin(origin: str | None) -> bool:
    """Origin 若存在，必须为本机回环源（拦截恶意网页跨站请求）；无 Origin 时放行（依赖 Host 校验）。"""
    if not origin:
        return True
    try:
        parts = urlsplit(origin.strip())
        host = (parts.hostname or "").lower()
        return host in ("127.0.0.1", "localhost", "::1")
    except Exception:
        return False


def is_silent_connection_error(err: BaseException | None) -> bool:
    """浏览器/客户端主动断开的连接错误（如 Windows WinError 10053）应静默忽略，不打印 Traceback。"""
    return isinstance(err, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError))


class _ReuseAddrThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class LocalIngestServer:
    """后台守护线程运行的 127.0.0.1 HTTP 接收口，将校验通过的请求异步入队。"""

    def __init__(
        self,
        *,
        on_ingest: Callable[[dict[str, Any]], None],
        port: int = DEFAULT_LOCAL_PORT,
        host: str = DEFAULT_LOCAL_HOST,
        backend: ConsoleBackend | None = None,
    ):
        if host != DEFAULT_LOCAL_HOST:
            raise ValueError(f"安全限制：本地接收口仅允许绑定 {DEFAULT_LOCAL_HOST}，禁止绑定 {host!r}")
        if not isinstance(port, int) or isinstance(port, bool) or not (0 <= port <= 65535):
            raise ValueError(f"无效端口号: {port!r}（范围 0-65535）")
        self._on_ingest = on_ingest
        self._backend = backend
        self._host = host
        self._requested_port = port
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        if self._httpd is not None:
            return int(self._httpd.server_address[1])
        return self._requested_port

    @property
    def base_url(self) -> str:
        return f"http://{self._host}:{self.port}"

    def start(self) -> None:
        if self._httpd is not None:
            return

        on_ingest = self._on_ingest
        backend = self._backend

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                log.debug("local_server: " + format, *args)

            def handle_error(self, request, client_address):
                if is_silent_connection_error(sys.exc_info()[1]):
                    return  # 浏览器主动断开（如 Windows WinError 10053），静默忽略
                super().handle_error(request, client_address)

            def _send_cors_headers(self) -> None:
                origin = self.headers.get("Origin")
                if is_allowed_cors_origin(origin):
                    self.send_header("Access-Control-Allow-Origin", origin.strip())
                    self.send_header("Vary", "Origin")
                    self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                    self.send_header("Access-Control-Allow-Headers", "Content-Type")
                    self.send_header("Access-Control-Allow-Private-Network", "true")

            def _send_json(self, status_code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status_code)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_OPTIONS(self) -> None:  # noqa: N802
                self.send_response(204)
                self._send_cors_headers()
                self.send_header("Content-Length", "0")
                self.end_headers()

            def _require_local(self) -> bool:
                """写操作/触发类接口的跨站防护：校验 Host + Origin（若存在）。"""
                if not _is_local_host(self.headers.get("Host")):
                    self._send_json(403, {"error": "forbidden_host"})
                    return False
                if not _is_same_origin(self.headers.get("Origin")):
                    self._send_json(403, {"error": "forbidden_origin"})
                    return False
                return True

            def _read_json_body(self, max_bytes: int) -> tuple[dict[str, Any] | None, str]:
                raw_len = self.headers.get("Content-Length")
                try:
                    content_len = int(raw_len) if raw_len is not None else 0
                except ValueError:
                    return None, "invalid_content_length"
                if content_len <= 0:
                    return None, "empty_body"
                if content_len > max_bytes:
                    return None, "payload_too_large"
                raw_body = self.rfile.read(content_len)
                try:
                    parsed = json.loads(raw_body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    return None, "invalid_json"
                if not isinstance(parsed, dict):
                    return None, "not_object"
                return parsed, ""

            def _handle_sse(self, backend: ConsoleBackend) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                sub = backend.hub.subscribe()
                try:
                    snap = json.dumps({"type": "snapshot", "events": backend.hub.snapshot()}, ensure_ascii=False)
                    self.wfile.write(f"data: {snap}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    while True:
                        try:
                            ev = sub.get(timeout=15.0)
                        except queue.Empty:
                            self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                            continue
                        self.wfile.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8"))
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    backend.hub.unsubscribe(sub)

            def _handle_console_post(self, path: str) -> None:
                if backend is None:
                    self._send_json(503, {"error": "console_disabled"})
                    return
                if not self._require_local():
                    return
                if path == "/api/config":
                    body, err = self._read_json_body(64 * 1024)
                    if body is None:
                        self._send_json(400, {"error": err})
                        return
                    self._send_json(200, backend.set_config(body))
                    return
                if path.startswith("/api/tasks/") and path.endswith("/retry"):
                    query = urlsplit(self.path).query
                    platform = (parse_qs(query).get("platform") or [""])[0]
                    task_id = path[len("/api/tasks/"):-len("/retry")]
                    ok = backend.retry(platform, task_id)
                    self._send_json(200, {"retried": ok, "platform": platform, "platform_id": task_id})
                    return
                if path == "/api/actions/doctor":
                    self._send_json(200, backend.run_doctor())
                    return
                if path == "/api/actions/backup":
                    self._send_json(200, backend.run_backup())
                    return
                if path == "/api/actions/sync-douyin":
                    self._send_json(202, backend.sync_douyin())
                    return
                self._send_json(404, {"error": "not_found"})

            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]
                if path == "/api/health":
                    self._send_json(
                        200,
                        {
                            "status": "ok",
                            "service": "peaktome",
                            "version": __version__,
                        },
                    )
                    return
                if path == "/":
                    if backend is None:
                        self._send_json(503, {"error": "console_disabled"})
                        return
                    raw = INDEX_HTML.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if path == "/api/events":
                    if backend is None:
                        self._send_json(503, {"error": "console_disabled"})
                        return
                    self._handle_sse(backend)
                    return
                if path == "/api/status":
                    if backend is None:
                        self._send_json(503, {"error": "console_disabled"})
                        return
                    self._send_json(200, backend.status())
                    return
                if path == "/api/config":
                    if backend is None:
                        self._send_json(503, {"error": "console_disabled"})
                        return
                    self._send_json(200, backend.get_config())
                    return
                if path == "/api/items":
                    if backend is None:
                        self._send_json(503, {"error": "console_disabled"})
                        return
                    query = urlsplit(self.path).query
                    status = (parse_qs(query).get("status") or ["processing"])[0]
                    self._send_json(200, {"items": backend.list_items(status)})
                    return
                self._send_json(404, {"error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]
                if path != "/api/ingest":
                    self._handle_console_post(path)
                    return

                if not _is_local_host(self.headers.get("Host")):
                    self._send_json(403, {"error": "forbidden_host"})
                    return

                raw_len = self.headers.get("Content-Length")
                try:
                    content_len = int(raw_len) if raw_len is not None else 0
                except ValueError:
                    self._send_json(400, {"error": "invalid_content_length"})
                    return
                if content_len <= 0:
                    self._send_json(400, {"error": "empty_body"})
                    return
                if content_len > MAX_INGEST_BODY_BYTES:
                    self._send_json(413, {"error": "payload_too_large"})
                    return

                raw_body = self.rfile.read(content_len)
                try:
                    parsed = json.loads(raw_body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._send_json(400, {"error": "invalid_json"})
                    return

                cleaned, err = validate_ingest_request(parsed)
                if cleaned is None:
                    self._send_json(400, {"error": err})
                    return

                try:
                    on_ingest(cleaned)
                except Exception as e:
                    self._send_json(500, {"error": redact_secrets(str(e))[:120]})
                    return

                has_subs = bool(
                    (isinstance(cleaned.get("subtitles_srt"), str) and cleaned["subtitles_srt"].strip())
                    or (isinstance(cleaned.get("subtitles"), list) and len(cleaned["subtitles"]) > 0)
                )
                has_media = bool(cleaned.get("media_url"))
                self._send_json(
                    202,
                    {
                        "status": "accepted",
                        "queued": True,
                        "platform": cleaned["platform"],
                        "has_subtitles": has_subs,
                        "has_media_url": has_media,
                    },
                )

        self._httpd = _ReuseAddrThreadingHTTPServer((self._host, self._requested_port), _Handler)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="peaktome-local-ingest",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        httpd = self._httpd
        thread = self._thread
        self._httpd = None
        self._thread = None
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:
                pass
            try:
                httpd.server_close()
            except Exception:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
