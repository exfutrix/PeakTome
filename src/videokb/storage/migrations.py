"""旧 schema（videos 表，aweme_id 主键）→ 新 schema（items 表，platform+platform_id）。"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from .db import init_db, upsert_item


def migrate_old_videos(old_db_path: Path, new_db_path: Path) -> int:
    """把旧 videos 表逐行迁入新 items 表（platform='douyin', platform_id=aweme_id）。

    幂等：已存在同 (platform, platform_id) 的行不会重复插入。
    返回处理的记录数。
    """
    if not old_db_path.exists():
        return 0

    old = sqlite3.connect(str(old_db_path))
    old.row_factory = sqlite3.Row
    try:
        rows = old.execute("SELECT * FROM videos").fetchall()
    except sqlite3.OperationalError:
        return 0
    finally:
        old.close()

    conn = init_db(new_db_path)
    count = 0
    try:
        for r in rows:
            upsert_item(conn, {
                "platform": "douyin",
                "platform_id": r["aweme_id"],
                "title": r["title"] or "",
                "author": r["author"] or "",
                "url": r["share_url"] or "",
                "publish_time": r["publish_time"] or "",
                "source_type": r["source_type"] or "favorite",
                "collection_name": r["collection_name"] or "",
                "video_path": r["video_path"] or "",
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
