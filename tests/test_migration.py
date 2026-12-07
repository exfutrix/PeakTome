import sqlite3
from pathlib import Path

from videokb.storage import migrate_old_videos


def _make_old_db(path: Path):
    conn = sqlite3.connect(str(path))
    conn.execute(
        """
        CREATE TABLE videos (
            aweme_id TEXT PRIMARY KEY, title TEXT DEFAULT '', author TEXT DEFAULT '',
            source_type TEXT DEFAULT 'favorite', collection_name TEXT DEFAULT '',
            share_url TEXT DEFAULT '', publish_time TEXT DEFAULT '',
            video_path TEXT DEFAULT '', transcript_path TEXT DEFAULT '',
            note_path TEXT DEFAULT '', asr_status TEXT DEFAULT 'pending',
            note_status TEXT DEFAULT 'pending', needs_visual INTEGER DEFAULT 0,
            category TEXT DEFAULT '', tags_json TEXT DEFAULT '[]',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.execute(
        "INSERT INTO videos (aweme_id, title, author, asr_status, note_status, category) VALUES (?,?,?,?,?,?)",
        ("7704620780851563810", "Vibe知识大赏", "阿泽学长", "done", "done", "其他学习资料"),
    )
    conn.commit()
    conn.close()


def test_migrate_and_idempotent(tmp_path):
    old = tmp_path / "old.db"
    new = tmp_path / "new.db"
    _make_old_db(old)

    assert migrate_old_videos(old, new) == 1

    conn = sqlite3.connect(str(new))
    row = conn.execute("SELECT * FROM items").fetchone()
    assert row[0] == "douyin"
    assert row[1] == "7704620780851563810"
    assert row[2] == "Vibe知识大赏"
    conn.close()

    # 幂等：再跑一次不新增行
    assert migrate_old_videos(old, new) == 1
    conn = sqlite3.connect(str(new))
    assert conn.execute("SELECT COUNT(*) c FROM items").fetchone()[0] == 1
    conn.close()
