"""Goal 3 子批次 B：peaktome watch 剪贴板监听、双重去重、错误隔离与 CLI 单元测试。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from peaktome.config import Config
from peaktome.media.ytdlp import MediaDownloadError
from peaktome.storage import init_db, upsert_item
from peaktome import cli
from peaktome.watch import MSG_STARTED, run_watch


def _cfg(tmp_path: Path) -> Config:
    return Config(
        data_dir=tmp_path,
        archive_dir=tmp_path / "archive",
        vault_dir=tmp_path / "vault",
        db_path=tmp_path / "sync_state.db",
    )


def _seq_reader(values: list[str | None]):
    it = iter(values)
    last = values[-1] if values else None

    def _read() -> str | None:
        nonlocal last
        try:
            last = next(it)
        except StopIteration:
            pass
        return last

    return _read


def test_watch_ignores_initial_clipboard_and_processes_new_share_text(tmp_path):
    cfg = _cfg(tmp_path)
    # 初始剪贴板已包含旧链接，启动后绝不能触发处理；随后用户复制了带文案的新 B 站链接
    reader = _seq_reader(
        [
            "https://youtu.be/OLDVIDEO123",
            "https://youtu.be/OLDVIDEO123",
            "【DeepSeek Super Agent 解析】 https://www.bilibili.com/video/BV1kr4h6fExw/?vd_source=123 复制打开！",
        ]
    )
    add_calls: list[str] = []
    notifications: list[tuple[str, str, bool]] = []
    logs: list[str] = []

    def _mock_add(c, url, *, queue_only=False, limit=1, _outcome=None):
        add_calls.append(url)
        return {
            "platform": "bilibili",
            "imported": 1,
            "matched": 1,
            "titles": ["DeepSeek Super Agent 解析"],
            "notes": 1,
        }

    def _mock_notify(title, message, *, enabled=True):
        notifications.append((title, message, enabled))
        return enabled

    stats = run_watch(
        cfg,
        interval=0.1,
        dry_run=False,
        notify=True,
        clipboard_reader=reader,
        notifier=_mock_notify,
        add_handler=_mock_add,
        sleep_fn=lambda _: None,
        out_fn=logs.append,
        max_polls=2,
    )

    assert add_calls == ["https://www.bilibili.com/video/BV1kr4h6fExw/?vd_source=123"]
    assert stats == {
        "detected": 1,
        "processed": 1,
        "skipped_duplicate": 0,
        "failed": 0,
        "dry_run": 0,
    }
    assert notifications == [
        ("PeakTome", MSG_STARTED, True),
        ("PeakTome", "PeakTome 笔记已生成：《DeepSeek Super Agent 解析》", True),
    ]


def test_watch_memory_and_db_double_deduplication_without_notification_spam(tmp_path):
    cfg = _cfg(tmp_path)
    # 预先在 SQLite 中写入一条已完成的 B 站视频
    conn = init_db(cfg.db_path)
    upsert_item(
        conn,
        {
            "platform": "bilibili",
            "platform_id": "BV1DONE00001",
            "title": "已完成的老视频",
            "url": "https://www.bilibili.com/video/BV1DONE00001/",
            "asr_status": "done",
            "note_status": "done",
        },
    )
    conn.close()

    # 剪贴板序列：
    # 0) 初始为空
    # 1) 复制库中已完成视频（应被 DB 去重直接跳过，0 调用、0 弹窗）
    # 2) 复制一条新 YouTube 视频（正常处理）
    # 3) 复制同一条 YouTube 视频但带不同追踪参数（应被内存去重跳过，0 调用、0 弹窗）
    reader = _seq_reader(
        [
            "",
            "https://www.bilibili.com/video/BV1DONE00001/?vd_source=aaa",
            "https://youtu.be/NEWVIDEO001?si=111",
            "https://www.youtube.com/watch?v=NEWVIDEO001&si=222",
        ]
    )
    add_calls: list[str] = []
    notifications: list[str] = []

    def _mock_add(c, url, *, queue_only=False, limit=1, _outcome=None):
        add_calls.append(url)
        return {"platform": "youtube", "imported": 1, "matched": 1, "titles": ["新视频"], "notes": 1}

    stats = run_watch(
        cfg,
        interval=0.1,
        clipboard_reader=reader,
        notifier=lambda t, m, *, enabled=True: (notifications.append(m), True)[1],
        add_handler=_mock_add,
        config_loader=lambda: cfg,
        sleep_fn=lambda _: None,
        out_fn=lambda _: None,
        max_polls=3,
    )

    assert add_calls == ["https://youtu.be/NEWVIDEO001?si=111"]
    assert stats["processed"] == 1
    assert stats["skipped_duplicate"] == 2
    assert len(notifications) == 2  # 仅新视频有开始+完成两次通知，重复项绝不刷屏


def test_watch_error_isolation_continues_listening_after_failure(tmp_path):
    cfg = _cfg(tmp_path)
    reader = _seq_reader(
        [
            "",
            "https://youtu.be/FAILVID0001",
            "https://youtu.be/GOODVID0002",
        ]
    )
    notifications: list[str] = []
    logs: list[str] = []

    def _mock_add(c, url, *, queue_only=False, limit=1, _outcome=None):
        if "FAILVID0001" in url:
            raise MediaDownloadError("下载失败 sk-" + "abcdef1234567890abcd")
        return {"platform": "youtube", "imported": 1, "matched": 1, "titles": ["第二条成功"], "notes": 1}

    stats = run_watch(
        cfg,
        interval=0.1,
        clipboard_reader=reader,
        notifier=lambda t, m, *, enabled=True: (notifications.append(m), True)[1],
        add_handler=_mock_add,
        sleep_fn=lambda _: None,
        out_fn=logs.append,
        max_polls=2,
    )

    assert stats["failed"] == 1
    assert stats["processed"] == 1
    # 失败通知必须脱敏且未中断后续监听
    fail_notifs = [m for m in notifications if m.startswith("PeakTome 处理失败：")]
    assert len(fail_notifs) == 1
    assert "abcdef1234567890abcd" not in fail_notifs[0]
    assert "***" in fail_notifs[0]
    assert "PeakTome 笔记已生成：《第二条成功》" in notifications


def test_watch_dry_run_and_keyboard_interrupt_graceful_exit(tmp_path):
    cfg = _cfg(tmp_path)
    reader = _seq_reader(
        [
            None,
            "推荐：https://b23.tv/abcXYZ1！",
        ]
    )
    add_called = {"n": 0}
    logs: list[str] = []

    def _never_add(*args, **kwargs):
        add_called["n"] += 1
        raise AssertionError("dry-run must not call add_handler")

    def _interrupt_after_first_sleep(_secs: float):
        raise KeyboardInterrupt()

    stats = run_watch(
        cfg,
        interval=0.5,
        dry_run=True,
        notify=False,
        clipboard_reader=reader,
        notifier=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("dry-run must not notify")),
        add_handler=_never_add,
        sleep_fn=_interrupt_after_first_sleep,
        out_fn=logs.append,
    )

    assert add_called["n"] == 0
    assert stats["detected"] == 1
    assert stats["dry_run"] == 1
    assert any("监听已停止" in line for line in logs)


def test_cli_watch_command_wires_flags_and_rejects_invalid_interval(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(cli, "load_config", lambda: cfg)

    captured: dict[str, Any] = {}

    def _fake_run_watch(c, *, interval=1.0, dry_run=False, notify=True, port=17865, enable_server=True):
        captured["interval"] = interval
        captured["dry_run"] = dry_run
        captured["notify"] = notify
        captured["port"] = port
        captured["enable_server"] = enable_server
        return {"detected": 0, "processed": 0, "skipped_duplicate": 0, "failed": 0, "dry_run": 0}

    monkeypatch.setattr(cli, "run_watch", _fake_run_watch)
    rc = cli.main(["watch", "--interval", "2.5", "--dry-run", "--no-notify", "--port", "18000", "--no-server"])
    assert rc == 0
    assert captured == {
        "interval": 2.5,
        "dry_run": True,
        "notify": False,
        "port": 18000,
        "enable_server": False,
    }

    # 非法 --interval <= 0 应由 CLI 捕获 ValueError 并返回退出码 1
    monkeypatch.setattr(cli, "run_watch", run_watch)
    rc_bad = cli.main(["watch", "--interval", "0"])
    assert rc_bad == 1
    assert "必须大于 0" in capsys.readouterr().err


def test_watch_hot_reloads_config_per_task(tmp_path):
    """每条队列任务消费前应重新读取最新 .env 配置（热加载），无需重启 watch。"""
    cfg = _cfg(tmp_path)
    init_db(cfg.db_path)
    reader = _seq_reader(["", "https://youtu.be/HOTRELOAD01"])

    reloaded: list[bool] = []
    captured: list[Config] = []

    fresh_cfg = Config(
        data_dir=cfg.data_dir,
        archive_dir=cfg.archive_dir,
        vault_dir=cfg.vault_dir,
        db_path=cfg.db_path,
        llm_api_key="sk-" + "hotreloadfresh",
    )

    def _config_loader() -> Config:
        reloaded.append(True)
        return fresh_cfg

    def _mock_add(c, url, *, queue_only=False, limit=1, _outcome=None):
        captured.append(c)
        return {"platform": "youtube", "imported": 1, "matched": 1, "titles": ["热加载"], "notes": 1}

    stats = run_watch(
        cfg,
        interval=0.1,
        clipboard_reader=reader,
        notifier=lambda *a, **kw: True,
        add_handler=_mock_add,
        config_loader=_config_loader,
        sleep_fn=lambda _: None,
        out_fn=lambda _: None,
        max_polls=2,
    )
    assert reloaded
    assert captured and captured[0] is fresh_cfg
    assert stats["processed"] == 1



def test_http_ingest_not_skipped_after_clipboard_failure(tmp_path):
    import queue

    from peaktome.watch import WatchTask

    cfg = _cfg(tmp_path)
    init_db(cfg.db_path)
    q = queue.Queue()
    q.put(WatchTask(source="clipboard", url="https://youtu.be/ABC"))
    q.put(WatchTask(source="http", url="https://youtu.be/ABC", payload={"platform": "youtube", "url": "https://youtu.be/ABC"}))

    add_calls = []
    ingest_calls = []

    def _mock_add(c, url, *, queue_only=False, limit=1, _outcome=None):
        add_calls.append(url)
        return {"platform": "youtube", "imported": 0, "matched": 1, "titles": ["x"], "notes": 0}

    def _mock_ingest(c, payload, _outcome=None):
        ingest_calls.append(payload["url"])
        return {"platform": "youtube", "imported": 0, "matched": 1, "titles": ["x"], "notes": 0}

    run_watch(
        cfg,
        interval=0.1,
        clipboard_reader=_seq_reader([None]),
        notifier=lambda *a, **kw: True,
        add_handler=_mock_add,
        ingest_handler=_mock_ingest,
        config_loader=lambda: cfg,
        task_queue=q,
        sleep_fn=lambda _: None,
        out_fn=lambda _: None,
        max_polls=1,
    )
    # 剪贴板失败后，http 显式投递仍被处理（不被 seen_keys 跳过）
    assert add_calls == ["https://youtu.be/ABC"]
    assert ingest_calls == ["https://youtu.be/ABC"]


def test_clipboard_ignores_configured_platforms(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.clipboard_ignore_platforms = ("youtube",)
    init_db(cfg.db_path)

    calls = []

    def _mock_add(c, url, *, queue_only=False, limit=1, _outcome=None):
        calls.append(url)
        return {"platform": "youtube", "imported": 1, "matched": 1, "titles": ["x"], "notes": 1}

    stats = run_watch(
        cfg,
        interval=0.1,
        clipboard_reader=_seq_reader(["", "https://www.youtube.com/watch?v=ABC"]),
        notifier=lambda *a, **kw: True,
        add_handler=_mock_add,
        config_loader=lambda: cfg,
        sleep_fn=lambda _: None,
        out_fn=lambda _: None,
        max_polls=2,
    )
    # 油管链接被剪贴板忽略，不入队不触发
    assert calls == []
    assert stats["detected"] == 0



def test_watch_startup_prints_sanitized_config_summary(tmp_path):
    cfg = _cfg(tmp_path)
    cfg.asr_engine = "jianying"
    cfg.ytdlp_cookies_from_browser = "firefox"
    out_lines = []
    run_watch(
        cfg,
        interval=0.1,
        enable_server=False,
        config_loader=lambda: cfg,
        clipboard_reader=lambda: "",
        notifier=lambda *a, **kw: True,
        add_handler=lambda *a, **kw: {"platform": "x", "imported": 0, "matched": 0, "titles": [], "notes": 0},
        sleep_fn=lambda _: None,
        out_fn=lambda m: out_lines.append(m),
        max_polls=1,
    )
    summary = next((l for l in out_lines if "配置摘要" in l), "")
    assert summary, "未打印配置摘要"
    assert "ASR 引擎=jianying" in summary
    assert "browser:firefox" in summary
    assert "TLS=校验证书" in summary
