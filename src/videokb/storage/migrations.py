"""旧 schema（videos 表，aweme_id 主键）→ 新 schema（items 表，platform+platform_id）。"""
from __future__ import annotations

from contextlib import ExitStack
import sqlite3
from pathlib import Path

from .backup import (
    DatabaseMaintenanceLock,
    _same_path,
    assert_no_incomplete_restore,
)
from .db import init_db, is_audio_only_path, upsert_item


def migrate_old_videos(old_db_path: Path, new_db_path: Path) -> int:
    """把旧 videos 表逐行迁入新 items 表（platform='douyin', platform_id=aweme_id）。

    幂等：已存在同 (platform, platform_id) 的行不会重复插入。
    全程受维护锁与 Restore Journal 前置守卫保护，返回处理的记录数。
    """
    with ExitStack() as stack:
        stack.enter_context(DatabaseMaintenanceLock(new_db_path, operation="migrate", mode="exclusive"))
        if not _same_path(old_db_path, new_db_path):
            stack.enter_context(DatabaseMaintenanceLock(old_db_path, operation="migrate_src", mode="shared"))

        assert_no_incomplete_restore(old_db_path)
        assert_no_incomplete_restore(new_db_path)

        if not old_db_path.exists():
            return 0

        old = sqlite3.connect(str(old_db_path), timeout=5.0)
        old.row_factory = sqlite3.Row
        try:
            old.execute("PRAGMA busy_timeout=5000;")
            rows = old.execute("SELECT * FROM videos").fetchall()
        except sqlite3.OperationalError:
            return 0
        finally:
            old.close()

        conn = init_db(new_db_path)
        count = 0
        try:
            for r in rows:
                raw_media = r["video_path"] or ""
                upsert_item(conn, {
                    "platform": "douyin",
                    "platform_id": r["aweme_id"],
                    "title": r["title"] or "",
                    "author": r["author"] or "",
                    "url": r["share_url"] or "",
                    "publish_time": r["publish_time"] or "",
                    "source_type": r["source_type"] or "favorite",
                    "collection_name": r["collection_name"] or "",
                    "video_path": "" if is_audio_only_path(raw_media) else raw_media,
                    "audio_path": raw_media if is_audio_only_path(raw_media) else "",
                    "transcript_path": r["transcript_path"] or "",
                    "note_path": r["note_path"] or "",
                    "asr_status": r["asr_status"] or "pending",
                    "note_status": r["note_status"] or "pending",
                    "category": r["category"] or "",
                    "tags_json": r["tags_json"] or "[]",
                    "needs_visual": r["needs_visual"] or 0,
                })
                count += 1
        finally:
            conn.close()
        return count
