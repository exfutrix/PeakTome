"""SQLite 持久化：多平台 items 表 + 幂等 upsert。

保留已验证的两段式状态机（asr_status / note_status），
在此基础上增加 platform 维度，把 aweme_id 泛化为 platform_id。
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    platform        TEXT NOT NULL,
    platform_id     TEXT NOT NULL,
    title           TEXT DEFAULT '',
    author          TEXT DEFAULT '',
    channel         TEXT DEFAULT '',
    description     TEXT DEFAULT '',
    url             TEXT DEFAULT '',
    publish_time    TEXT DEFAULT '',
    duration        INTEGER DEFAULT 0,
    language        TEXT DEFAULT 'auto',
    source_type     TEXT DEFAULT 'favorite',
    collection_name TEXT DEFAULT '',
    video_path      TEXT DEFAULT '',
    subtitle_path   TEXT DEFAULT '',
    audio_path      TEXT DEFAULT '',
    transcript_path TEXT DEFAULT '',
    note_path       TEXT DEFAULT '',
    asr_status      TEXT DEFAULT 'pending',
    note_status     TEXT DEFAULT 'pending',
    category        TEXT DEFAULT '',
    tags_json       TEXT DEFAULT '[]',
    needs_visual    INTEGER DEFAULT 0,
    error           TEXT DEFAULT '',
    created_at      TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at      TEXT DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (platform, platform_id)
)
"""


REQUIRED_ITEMS_COLUMNS: tuple[str, ...] = (
    "platform",
    "platform_id",
    "title",
    "author",
    "channel",
    "description",
    "url",
    "publish_time",
    "duration",
    "language",
    "source_type",
    "collection_name",
    "video_path",
    "subtitle_path",
    "audio_path",
    "transcript_path",
    "note_path",
    "asr_status",
    "note_status",
    "category",
    "tags_json",
    "needs_visual",
    "error",
    "created_at",
    "updated_at",
)

SUPPORTED_USER_VERSION = 0


def init_db(db_path: Path, *, _allow_during_restore: bool = False) -> sqlite3.Connection:
    if not _allow_during_restore:
        from .backup import assert_no_incomplete_restore

        assert_no_incomplete_restore(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(SCHEMA)
    conn.commit()
    return conn


def upsert_item(conn: sqlite3.Connection, item: dict[str, Any]) -> bool:
    """按 (platform, platform_id) 幂等写入：已存在则仅补全空字段，不重置状态。返回是否新增。"""
    platform = item["platform"]
    platform_id = item["platform_id"]
    existing = conn.execute(
        "SELECT 1 FROM items WHERE platform = ? AND platform_id = ?",
        (platform, platform_id),
    ).fetchone()
    now = dt.datetime.now().isoformat(timespec="seconds")

    if existing:
        conn.execute(
            """
            UPDATE items
            SET title = CASE WHEN title = '' THEN ? ELSE title END,
                author = CASE WHEN author = '' THEN ? ELSE author END,
                url = CASE WHEN url = '' THEN ? ELSE url END,
                collection_name = CASE WHEN collection_name = '' THEN ? ELSE collection_name END,
                video_path = CASE WHEN video_path = '' THEN ? ELSE video_path END,
                audio_path = CASE WHEN audio_path = '' THEN ? ELSE audio_path END,
                updated_at = ?
            WHERE platform = ? AND platform_id = ?
            """,
            (
                item.get("title", ""),
                item.get("author", ""),
                item.get("url", ""),
                item.get("collection_name", ""),
                item.get("video_path", ""),
                item.get("audio_path", ""),
                now,
                platform,
                platform_id,
            ),
        )
        conn.commit()
        return False

    conn.execute(
        """
        INSERT INTO items (
            platform, platform_id, title, author, channel, description, url,
            publish_time, duration, language, source_type, collection_name,
            video_path, subtitle_path, audio_path, transcript_path, note_path,
            asr_status, note_status, category, tags_json, needs_visual, error,
            created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            platform,
            platform_id,
            item.get("title", ""),
            item.get("author", ""),
            item.get("channel", ""),
            item.get("description", ""),
            item.get("url", ""),
            item.get("publish_time", ""),
            item.get("duration", 0),
            item.get("language", "auto"),
            item.get("source_type", "favorite"),
            item.get("collection_name", ""),
            item.get("video_path", ""),
            item.get("subtitle_path", ""),
            item.get("audio_path", ""),
            item.get("transcript_path", ""),
            item.get("note_path", ""),
            item.get("asr_status", "pending"),
            item.get("note_status", "pending"),
            item.get("category", ""),
            item.get("tags_json", "[]"),
            item.get("needs_visual", 0),
            item.get("error", ""),
            now,
            now,
        ),
    )
    conn.commit()
    return True


_AUDIO_ONLY_SUFFIXES = frozenset({".mp3", ".m4a", ".wav", ".aac", ".flac", ".ogg", ".opus", ".wma"})


def is_audio_only_path(path_str: str) -> bool:
    """判断路径是否指向纯音频文件（含已知音频后缀或 .audio.<ext> 命名）。"""
    if not path_str:
        return False
    p = Path(path_str)
    if p.suffix.lower() in _AUDIO_ONLY_SUFFIXES:
        return True
    return p.stem.lower().endswith(".audio")


def detect_misplaced_audio_paths(db_path: Path) -> list[dict[str, str]]:
    """只读检测历史数据库中被误写入 video_path 的音频文件路径，绝不修改数据库。"""
    if not db_path.exists():
        return []
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT platform, platform_id, video_path, audio_path FROM items WHERE video_path != ''"
        ).fetchall()
        findings: list[dict[str, str]] = []
        for r in rows:
            vp = r["video_path"] or ""
            if is_audio_only_path(vp):
                findings.append(
                    {
                        "platform": r["platform"],
                        "platform_id": r["platform_id"],
                        "video_path": vp,
                        "audio_path": r["audio_path"] or "",
                    }
                )
        return findings
    finally:
        conn.close()
