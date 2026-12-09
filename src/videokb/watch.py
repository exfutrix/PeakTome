"""电脑端剪贴板监听（videokb watch）：复制即自动识别、去重、静默处理与轻量桌面通知。"""
from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable

from videokb.config import Config
from videokb.pipeline import run_add
from videokb.utils.clipboard import read_clipboard_text
from videokb.utils.log import redact_secrets
from videokb.utils.notify import send_desktop_notification
from videokb.utils.share_url import (
    canonicalize_url_key,
    extract_supported_urls,
    extract_video_identity_hint,
)

log = logging.getLogger(__name__)

NOTIFY_TITLE = "KnowReel"
MSG_STARTED = "KnowReel 已收到视频，正在后台处理..."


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
    clipboard_reader: Callable[[], str | None] = read_clipboard_text,
    notifier: Callable[..., bool] = send_desktop_notification,
    add_handler: Callable[..., dict[str, Any]] = run_add,
    sleep_fn: Callable[[float], None] = time.sleep,
    out_fn: Callable[[str], None] = print,
    max_polls: int | None = None,
) -> dict[str, int]:
    """持续监听系统剪贴板，自动识别并处理新复制的视频链接。

    - 启动时读取一次当前剪贴板作为基线，绝不处理启动前已存在的旧链接；
    - 内存 + SQLite 双重去重，已完成视频静默跳过不刷屏弹窗；
    - 单条视频处理异常完全隔离，记录脱敏错误并发送失败通知后继续监听；
    - 支持 Ctrl+C（KeyboardInterrupt）优雅退出并输出本次会话统计。
    """
    if interval <= 0:
        raise ValueError(f"--interval 必须大于 0，实际为 {interval}")

    stats = {
        "detected": 0,
        "processed": 0,
        "skipped_duplicate": 0,
        "failed": 0,
        "dry_run": 0,
    }
    seen_keys: set[str] = set()

    # 启动防误触：记录初始剪贴板基线，不触发处理
    try:
        last_raw = clipboard_reader()
    except Exception as e:
        log.debug("初始化读取剪贴板失败: %s", e)
        last_raw = None

    mode_desc = "dry-run（仅检测不处理）" if dry_run else "自动处理模式"
    notify_desc = "开启" if notify else "关闭"
    out_fn(
        f"KnowReel 剪贴板监听已启动（{mode_desc} | 轮询间隔 {interval:g}s | 桌面通知：{notify_desc} | 按 Ctrl+C 退出）"
    )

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
                urls = extract_supported_urls(current_raw)
                for url in urls:
                    url_key = canonicalize_url_key(url)
                    if url_key in seen_keys:
                        stats["skipped_duplicate"] += 1
                        out_fn(f"[跳过] 本次会话已处理过：{url}")
                        continue

                    done_in_db, existing_title = is_url_completed_in_db(cfg.db_path, url)
                    if done_in_db:
                        seen_keys.add(url_key)
                        stats["skipped_duplicate"] += 1
                        label = f"《{existing_title}》" if existing_title else url
                        out_fn(f"[跳过] 知识库中已完成：{label}")
                        continue

                    stats["detected"] += 1
                    seen_keys.add(url_key)

                    if dry_run:
                        stats["dry_run"] += 1
                        out_fn(f"[dry-run] 检测到新视频链接：{url}")
                        continue

                    out_fn(f"[处理中] {url}")
                    notifier(NOTIFY_TITLE, MSG_STARTED, enabled=notify)

                    outcome: dict[str, Any] = {}
                    try:
                        res = add_handler(
                            cfg,
                            url,
                            queue_only=False,
                            limit=1,
                            _outcome=outcome,
                        )
                    except Exception as e:
                        stats["failed"] += 1
                        reason = _short_reason(str(e))
                        out_fn(f"[失败] {url} -> {reason}")
                        notifier(NOTIFY_TITLE, f"KnowReel 处理失败：{reason}", enabled=notify)
                        continue

                    if (
                        outcome.get("asr_failed", 0) > 0
                        or outcome.get("note_failed", 0) > 0
                        or outcome.get("aborted")
                    ):
                        stats["failed"] += 1
                        reason = "转写或笔记生成失败，请运行 videokb failures 查看"
                        out_fn(f"[失败] {url} -> {reason}")
                        notifier(NOTIFY_TITLE, f"KnowReel 处理失败：{reason}", enabled=notify)
                        continue

                    notes_count = int(res.get("notes", 0))
                    if notes_count > 0:
                        stats["processed"] += 1
                        titles = res.get("titles") or []
                        title = str(titles[0]).strip() if titles and str(titles[0]).strip() else url
                        out_fn(f"[完成] 已生成笔记：《{title}》")
                        notifier(NOTIFY_TITLE, f"KnowReel 笔记已生成：《{title}》", enabled=notify)
                    else:
                        # 例如短链解析后发现库中已存在且已完成
                        stats["skipped_duplicate"] += 1
                        out_fn(f"[跳过] 知识库中已存在或无需新增笔记：{url}")

            if max_polls is not None and polls >= max_polls:
                break
            sleep_fn(interval)
    except KeyboardInterrupt:
        pass

    out_fn(_format_summary(stats))
    return stats
