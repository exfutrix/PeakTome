"""电脑端剪贴板监听（peaktome watch）：复制即自动识别、去重、静默处理与轻量桌面通知。"""
from __future__ import annotations

import logging
import queue
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from peaktome.config import Config, load_config
from peaktome.console import ConsoleBackend, ConsoleHub, query_items_by_status
from peaktome.doctor import run_doctor
from peaktome.local_server import DEFAULT_LOCAL_PORT, LocalIngestServer
from peaktome.pipeline import (
    normalize_subtitles_to_srt,
    run_add,
    run_backup,
    run_ingest_payload,
    run_incremental,
)
from peaktome.utils.clipboard import read_clipboard_text
from peaktome.utils.log import redact_secrets
from peaktome.utils.notify import send_desktop_notification
from peaktome.utils.share_url import (
    canonicalize_url_key,
    extract_supported_urls,
    extract_video_identity_hint,
    match_supported_platform,
)

log = logging.getLogger(__name__)

NOTIFY_TITLE = "PeakTome"
MSG_STARTED = "PeakTome 已收到视频，正在后台处理..."


@dataclass(frozen=True)
class WatchTask:
    """统一由单进程串行消费的监听任务（来自剪贴板或 127.0.0.1 HTTP 接收口）。"""

    source: str
    url: str
    payload: dict[str, Any] | None = None


def _short_reason(text: str, max_len: int = 80) -> str:
    cleaned = redact_secrets(str(text or "")).strip()
    cleaned = " ".join(cleaned.replace("\r", " ").replace("\n", " ").split())
    if not cleaned:
        return "未知错误"
    if len(cleaned) > max_len:
        return cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def is_url_completed_in_db(db_path: Path, url: str) -> tuple[bool, str]:
    """只读检查 SQLite 数据库中该链接对应视频是否已完成转写与笔记生成。

    返回 `(is_done, title)`；库不存在、查询失败或未完成均返回 `(False, "")`。
    """
    if not db_path.exists() or not db_path.is_file():
        return False, ""
    hint = extract_video_identity_hint(url)
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=3.0)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error as e:
        log.debug("watch 只读连接数据库失败: %s", e)
        return False, ""

    try:
        row = None
        if hint is not None:
            row = conn.execute(
                "SELECT title, asr_status, note_status FROM items WHERE platform=? AND platform_id=?",
                hint,
            ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT title, asr_status, note_status FROM items WHERE url=?",
                (url,),
            ).fetchone()
        if row is not None and row["asr_status"] == "done" and row["note_status"] == "done":
            return True, str(row["title"] or "").strip()
        return False, ""
    except sqlite3.Error as e:
        log.debug("watch 数据库去重查询异常: %s", e)
        return False, ""
    finally:
        conn.close()


def _format_summary(stats: dict[str, int]) -> str:
    return (
        f"监听已停止。本次会话统计："
        f"检测到 {stats['detected']} 条，"
        f"成功生成笔记 {stats['processed']} 篇，"
        f"跳过重复 {stats['skipped_duplicate']} 条，"
        f"失败 {stats['failed']} 条"
        + (f"，干跑预览 {stats['dry_run']} 条" if stats["dry_run"] else "")
    )


def run_watch(
    cfg: Config,
    *,
    interval: float = 1.0,
    dry_run: bool = False,
    notify: bool = True,
    port: int = DEFAULT_LOCAL_PORT,
    enable_server: bool = True,
    clipboard_reader: Callable[[], str | None] = read_clipboard_text,
    notifier: Callable[..., bool] = send_desktop_notification,
    add_handler: Callable[..., dict[str, Any]] = run_add,
    ingest_handler: Callable[..., dict[str, Any]] = run_ingest_payload,
    sleep_fn: Callable[[float], None] = time.sleep,
    out_fn: Callable[[str], None] = print,
    max_polls: int | None = None,
    config_loader: Callable[[], Config] = load_config,
    hub: ConsoleHub | None = None,
    task_queue: queue.Queue[WatchTask] | None = None,
) -> dict[str, int]:
    """持续监听系统剪贴板与本地 127.0.0.1 HTTP 接收口，单进程串行处理视频链接。

    - 启动时读取一次当前剪贴板作为基线，绝不处理启动前已存在的旧链接；
    - 剪贴板与 HTTP 接收口任务统一进入线程安全 `queue.Queue`，主线程串行消费避免 SQLite 写冲突；
    - 内存 + SQLite 双重去重，已完成视频静默跳过不刷屏弹窗；
    - 单条视频处理异常完全隔离，记录脱敏错误并发送失败通知后继续监听；
    - 支持 Ctrl+C（KeyboardInterrupt）优雅退出，自动关闭 HTTP 端口并输出本次会话统计。
    """
    if interval <= 0:
        raise ValueError(f"--interval 必须大于 0，实际为 {interval}")
    if not isinstance(port, int) or isinstance(port, bool) or not (0 <= port <= 65535):
        raise ValueError(f"--port 必须为 0-65535 之间的整数，实际为 {port!r}")

    stats = {
        "detected": 0,
        "processed": 0,
        "skipped_duplicate": 0,
        "failed": 0,
        "dry_run": 0,
    }
    seen_keys: set[str] = set()
    work_queue: queue.Queue[WatchTask] = task_queue if task_queue is not None else queue.Queue()

    # 控制台：SSE 事件中心 + 日志桥接（out_fn 同时推送到 hub）
    if hub is None:
        hub = ConsoleHub()
    _raw_out = out_fn

    def _log(msg: str) -> None:
        _raw_out(msg)
        hub.publish({"type": "log", "ts": time.strftime("%H:%M:%S"), "msg": msg})

    out_fn = _log  # type: ignore[assignment]

    env_path = Path.cwd() / ".env"

    def _list_items(status: str) -> list[dict[str, Any]]:
        return query_items_by_status(config_loader().db_path, status)

    def _run_doctor_action() -> dict[str, Any]:
        c = config_loader()
        try:
            return run_doctor(c, env_file=env_path if env_path.exists() else None).to_dict()
        except Exception as e:
            return {"overall_status": "UNKNOWN", "error": redact_secrets(str(e))[:200]}

    def _run_backup_action() -> dict[str, Any]:
        c = config_loader()
        try:
            res = run_backup(c)
            return {"ok": True, "backup_path": str(res.backup_path)}
        except Exception as e:
            return {"ok": False, "error": redact_secrets(str(e))[:200]}

    def _trigger_sync_douyin() -> dict[str, Any]:
        def _run() -> None:
            c = config_loader()
            hub.publish({"type": "log", "ts": time.strftime("%H:%M:%S"), "msg": "[维护] 抖音本地目录同步开始"})
            try:
                st = run_incremental(c, platform="douyin", limit=50)
                hub.publish({"type": "log", "ts": time.strftime("%H:%M:%S"), "msg": f"[维护] 抖音同步完成 {st}"})
            except Exception as e:
                hub.publish({"type": "log", "ts": time.strftime("%H:%M:%S"), "msg": f"[维护] 抖音同步失败 {redact_secrets(str(e))[:160]}"})

        threading.Thread(target=_run, name="peaktome-sync-douyin", daemon=True).start()
        return {"queued": True}

    def _retry_task(platform: str, platform_id: str) -> bool:
        c = config_loader()
        if not c.db_path.exists():
            return False
        conn = sqlite3.connect(str(c.db_path))
        try:
            cur = conn.execute(
                "UPDATE items SET "
                "asr_status=CASE WHEN asr_status='failed' THEN 'pending' ELSE asr_status END, "
                "note_status=CASE WHEN note_status='failed' THEN 'pending' ELSE note_status END, "
                "error='' WHERE platform=? AND platform_id=?",
                (platform, platform_id),
            )
            conn.commit()
            ok = cur.rowcount > 0
            row = conn.execute("SELECT url FROM items WHERE platform=? AND platform_id=?", (platform, platform_id)).fetchone()
            url = row[0] if row else ""
            if ok and url:
                work_queue.put(WatchTask(source="retry", url=url))
            return ok
        finally:
            conn.close()

    def _get_queue_status() -> dict[str, Any]:
        # 只返回队列统计，绝不在此运行全套 doctor（doctor 结果走 ConsoleBackend 的内存缓存）
        return {"detected": stats["detected"], "processed": stats["processed"], "failed": stats["failed"]}

    backend = ConsoleBackend(
        hub=hub,
        get_cfg=config_loader,
        env_path=env_path,
        list_items=_list_items,
        run_doctor_action=_run_doctor_action,
        run_backup_action=_run_backup_action,
        trigger_sync_douyin=_trigger_sync_douyin,
        retry_task=_retry_task,
        get_queue_status=_get_queue_status,
    )

    server: LocalIngestServer | None = None
    if enable_server:
        def _enqueue_http_payload(payload: dict[str, Any]) -> None:
            work_queue.put(WatchTask(source="http", url=str(payload["url"]), payload=payload))

        server = LocalIngestServer(on_ingest=_enqueue_http_payload, port=port, backend=backend)
        server.start()

    # 启动防误触：记录初始剪贴板基线，不触发处理
    try:
        last_raw = clipboard_reader()
    except Exception as e:
        log.debug("初始化读取剪贴板失败: %s", e)
        last_raw = None

    mode_desc = "dry-run（仅检测不处理）" if dry_run else "自动处理模式"
    notify_desc = "开启" if notify else "关闭"
    server_desc = f"http://127.0.0.1:{server.port}" if server is not None else "已关闭"
    out_fn(
        f"PeakTome 监听已启动（{mode_desc} | 轮询间隔 {interval:g}s | 桌面通知：{notify_desc} | "
        f"本地接收口：{server_desc} | 按 Ctrl+C 退出）"
    )
    # 启动时打印脱敏配置摘要（ASR 引擎 + Cookie 状态），帮助用户发现"改完配置忘记重启"的问题
    try:
        _boot_cfg = config_loader()
        if _boot_cfg.ytdlp_cookies_from_browser:
            _cookie_state = f"browser:{_boot_cfg.ytdlp_cookies_from_browser}"
        elif _boot_cfg.ytdlp_cookiefile:
            _cookie_state = f"file:已配置({Path(_boot_cfg.ytdlp_cookiefile).name})"
        else:
            _cookie_state = "未配置"
        _cert_state = "跳过证书校验" if _boot_cfg.ytdlp_no_check_certificate else "校验证书"
        out_fn(
            f"配置摘要：ASR 引擎={_boot_cfg.asr_engine} | Cookies={_cookie_state} | TLS={_cert_state}"
        )
    except Exception as _e:  # 摘要打印失败不影响监听启动
        log.debug("启动配置摘要打印失败: %s", _e)

    def _consume_task(task: WatchTask) -> None:
        # 每条任务前重新读取最新 .env 配置（LLM_API_KEY / ASR_ENGINE 等热更新，无需重启 watch）
        task_cfg = config_loader()
        url = task.url
        url_key = canonicalize_url_key(url)
        # 剪贴板防抖去重仅对剪贴板来源生效，绝不拦截 http/插件/控制台的显式投递
        if task.source == "clipboard" and url_key in seen_keys:
            stats["skipped_duplicate"] += 1
            out_fn(f"[跳过] 剪贴板本次会话已处理过：{url}")
            return

        done_in_db, existing_title = is_url_completed_in_db(task_cfg.db_path, url)
        if done_in_db:
            if task.source == "clipboard":
                seen_keys.add(url_key)
            stats["skipped_duplicate"] += 1
            label = f"《{existing_title}》" if existing_title else url
            out_fn(f"[跳过] 知识库中已完成：{label}")
            return

        stats["detected"] += 1
        if task.source == "clipboard":
            seen_keys.add(url_key)

        if dry_run:
            stats["dry_run"] += 1
            if task.source == "http" and task.payload is not None:
                srt_preview = normalize_subtitles_to_srt(
                    subtitles_srt=task.payload.get("subtitles_srt"),
                    subtitles=task.payload.get("subtitles"),
                )
                has_media = bool(task.payload.get("media_url"))
                if srt_preview:
                    sub_info = f"含有效字幕 {len(srt_preview)} 字符"
                elif has_media:
                    sub_info = "含媒体直链"
                else:
                    sub_info = "未附带有效字幕或媒体直链"
                out_fn(f"[dry-run] 检测到新视频链接（浏览器直投，{sub_info}）：{url}")
            else:
                out_fn(f"[dry-run] 检测到新视频链接（剪贴板）：{url}")
            return

        if task.source == "http" and task.payload is not None:
            raw_srt = task.payload.get("subtitles_srt")
            raw_list = task.payload.get("subtitles")
            valid_srt = normalize_subtitles_to_srt(subtitles_srt=raw_srt, subtitles=raw_list)
            has_media = bool(task.payload.get("media_url"))
            plat = str(task.payload.get("platform") or "").strip() or "unknown"
            if valid_srt:
                out_fn(f"[HTTP直投] 收到字幕（{len(valid_srt)} 字符），跳过 yt-dlp 直接生成笔记：{url}")
            elif has_media:
                out_fn(f"[HTTP直投] 收到媒体直链（{plat}），跳过平台解析直接拉流转写：{url}")
            else:
                has_raw = bool(
                    (isinstance(raw_srt, str) and raw_srt.strip())
                    or (isinstance(raw_list, list) and len(raw_list) > 0)
                )
                reason = "附带字幕未通过有效正文校验" if has_raw else "扩展未附带字幕"
                out_fn(f"[HTTP直投] 未收到有效字幕（原因：{reason}），回退至标准流程：{url}")
        else:
            out_fn(f"[处理中] {url}")
        notifier(NOTIFY_TITLE, MSG_STARTED, enabled=notify)

        outcome: dict[str, Any] = {}
        try:
            if task.payload is not None:
                res = ingest_handler(task_cfg, task.payload, _outcome=outcome)
            else:
                res = add_handler(
                    task_cfg,
                    url,
                    queue_only=False,
                    limit=1,
                    _outcome=outcome,
                )
        except Exception as e:
            stats["failed"] += 1
            reason = _short_reason(str(e))
            out_fn(f"[失败] {url} -> {reason}")
            notifier(NOTIFY_TITLE, f"PeakTome 处理失败：{reason}", enabled=notify)
            return

        if (
            outcome.get("asr_failed", 0) > 0
            or outcome.get("note_failed", 0) > 0
            or outcome.get("aborted")
        ):
            stats["failed"] += 1
            reason = "转写或笔记生成失败，请运行 peaktome failures 查看"
            out_fn(f"[失败] {url} -> {reason}")
            notifier(NOTIFY_TITLE, f"PeakTome 处理失败：{reason}", enabled=notify)
            return

        notes_count = int(res.get("notes", 0))
        if notes_count > 0:
            stats["processed"] += 1
            titles = res.get("titles") or []
            fallback_title = str((task.payload or {}).get("title") or "").strip()
            title = (
                str(titles[0]).strip()
                if titles and str(titles[0]).strip()
                else (fallback_title or url)
            )
            out_fn(f"[完成] 已生成笔记：《{title}》")
            notifier(NOTIFY_TITLE, f"PeakTome 笔记已生成：《{title}》", enabled=notify)
        else:
            stats["skipped_duplicate"] += 1
            out_fn(f"[跳过] 知识库中已存在或无需新增笔记：{url}")

    def _drain_queue() -> None:
        while True:
            try:
                task = work_queue.get_nowait()
            except queue.Empty:
                break
            try:
                _consume_task(task)
            finally:
                work_queue.task_done()

    polls = 0
    try:
        while True:
            if max_polls is not None and polls >= max_polls:
                break
            polls += 1

            try:
                current_raw = clipboard_reader()
            except Exception as e:
                log.debug("轮询读取剪贴板异常: %s", e)
                current_raw = None

            if current_raw and current_raw != last_raw:
                last_raw = current_raw
                ignore_platforms = config_loader().clipboard_ignore_platforms
                for url in extract_supported_urls(current_raw):
                    if match_supported_platform(url) in ignore_platforms:
                        continue  # 静默忽略，不抢跑不污染去重
                    work_queue.put(WatchTask(source="clipboard", url=url))

            _drain_queue()

            if max_polls is not None and polls >= max_polls:
                break
            sleep_fn(interval)
    except KeyboardInterrupt:
        pass
    finally:
        if server is not None:
            server.stop()

    out_fn(_format_summary(stats))
    return stats
