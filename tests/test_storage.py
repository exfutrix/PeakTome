from peaktome.storage import init_db, upsert_item


def test_upsert_item_idempotent(tmp_path):
    conn = init_db(tmp_path / "t.db")
    assert upsert_item(conn, {"platform": "youtube", "platform_id": "vid1", "title": "hello", "video_path": "/tmp/a.mp4"}) is True
    assert upsert_item(conn, {"platform": "youtube", "platform_id": "vid1", "title": ""}) is False
    row = conn.execute("SELECT * FROM items WHERE platform='youtube' AND platform_id='vid1'").fetchone()
    assert row["title"] == "hello"
    assert row["video_path"] == "/tmp/a.mp4"
    conn.close()


def test_platform_scoped_dedup(tmp_path):
    conn = init_db(tmp_path / "t.db")
    assert upsert_item(conn, {"platform": "douyin", "platform_id": "123"}) is True
    assert upsert_item(conn, {"platform": "bilibili", "platform_id": "123"}) is True
    assert conn.execute("SELECT COUNT(*) c FROM items").fetchone()["c"] == 2
    conn.close()


def test_init_db_sets_busy_timeout(tmp_path):
    conn = init_db(tmp_path / "t.db")
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    conn.close()


def test_init_db_keeps_wal(tmp_path):
    conn = init_db(tmp_path / "t.db")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    conn.close()
