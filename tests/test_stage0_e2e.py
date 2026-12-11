"""Batch 0-F：Stage 0 全流程端到端隔离验证（覆盖 16 项核心可靠性链路，绝不触碰真实个人数据）。"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

from peaktome.ai.checkpoint import checkpoint_path
from peaktome.config import Config
from peaktome.media import ytdlp
from peaktome.pipeline import (
    run_backup,
    run_failures,
    run_import,
    run_incremental,
    run_moc,
    run_recover_restore,
    run_restore,
    run_retry,
    run_verify_backup,
)
from peaktome.storage import (
    IncompleteRestoreError,
    init_db,
    restore_journal_path,
)


def _isolated_env(tmp_path: Path) -> dict[str, str]:
    env = dict(os.environ)
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["PEAKTOME_DATA_DIR"] = str(tmp_path)
    env["PEAKTOME_ARCHIVE_DIR"] = str(tmp_path / "archive")
    env["PEAKTOME_VAULT_DIR"] = str(tmp_path / "vault")
    env["PEAKTOME_DB_PATH"] = str(tmp_path / "archive" / "sync_state.db")
    env["TIKTOK_DOWNLOAD_DIR"] = str(tmp_path / "douyin_vol")
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


class _Stage0Provider:
    name = "stage0-mock"
    moc_model = "mock-moc"

    def __init__(self, *, fail_once_for: str | None = None):
        self.fail_once_for = fail_once_for
        self.failed_once = False
        self.chunk_calls = 0
        self.moc_inputs: list[str] = []

    def structured_json(self, messages, *, temperature=0.2):
        user_msg = messages[-1]["content"]
        if self.fail_once_for and self.fail_once_for in user_msg and not self.failed_once:
            self.failed_once = True
            raise RuntimeError("模拟瞬时 AI 失败")

        # 区分长视频 chunk 提取 / 中间汇总 与最终笔记生成
        if '"chunk_summary"' in messages[0]["content"]:
            self.chunk_calls += 1
            return {
                "chunk_summary": f"分段摘要-{self.chunk_calls}",
                "time_range": "00:00:00 - 00:05:00",
                "source_blocks": "#1-#5",
                "key_concepts": [f"概念-{self.chunk_calls}"],
                "core_points": [f"核心点-{self.chunk_calls}"],
                "key_facts": [f"事实-{self.chunk_calls}"],
                "actionable_steps_or_code": [f"步骤-{self.chunk_calls}"],
                "examples": [],
                "uncertainties": [],
                "candidate_tags": ["RAG", "Map-Reduce"],
            }

        return {
            "category": "AI与大模型",
            "tags": ["RAG", "Stage0"],
            "one_line_takeaway": "端到端核心结论",
            "core_points": ["要点一", "要点二"],
            "actionable_steps_or_code": "执行步骤示例",
            "structured_notes": "这是结构化知识正文。" + ("补充细节。" * 40),
            "further_study": ["延伸问题一"],
        }

    def chat(self, messages, *, temperature=0.2, response_format=None, model=None):
        user_msg = messages[-1]["content"]
        self.moc_inputs.append(user_msg)
        return "## 专题总览\n\n整合自多篇视频笔记的系统化指南。"


class _FakeTranscriber:
    def transcribe(self, media_path: Path, *, language: str, out_dir: Path) -> Path:
        out = out_dir / f"{media_path.stem}.srt"
        out.write_text(
            "1\n00:00:01,000 --> 00:00:05,000\n"
            "这是本地抖音视频的语音转写内容，涵盖 RAG 检索增强生成与知识管理实践，字数足够满足密度检测要求。\n",
            encoding="utf-8",
        )
        return out


def test_stage0_full_end_to_end_workflow(tmp_path, monkeypatch):
    """覆盖流程 1-15：URL 导入、本地目录导入、去重、身份识别、字幕/ASR、短/长视频提取、
    Obsidian 保护、MOC、失败重试、备份、校验、隔离恢复与中断后 recover-restore。
    """
    cfg = Config(
        data_dir=tmp_path,
        archive_dir=tmp_path / "archive",
        vault_dir=tmp_path / "vault",
        db_path=tmp_path / "archive" / "sync_state.db",
        # 调低长视频阈值以便在毫秒级测试真实 Map-Reduce 路径
        note_direct_max_chars=600,
        note_chunk_max_chars=350,
        note_reduce_max_chars=1200,
        note_max_input_tokens=4000,
        note_output_reserve_tokens=512,
    )

    # --- 流程 1 & 3：手动 URL 导入（YouTube）+ 重复去重 ---
    def _fake_extract_info(url, *, flat=False, **kwargs):
        vid = "ytShort0001" if "ytShort0001" in url else "ytLong00002"
        return {
            "id": vid,
            "title": "短视频RAG教程" if vid == "ytShort0001" else "长视频RAG架构深度课",
            "uploader": "TechAuthor",
            "channel": "TechChannel",
            "webpage_url": url,
            "upload_date": "20261201",
            "duration": 180 if vid == "ytShort0001" else 3600,
        }

    def _fake_download_subtitles(url, dest_dir, *, platform_id, platform=None, langs=None, **kwargs):
        # 双分支验证 F-11：ytLong00002 有官方字幕（跳过音频下载）；ytShort0001 无官方字幕（按需下载音频 + ASR）
        if platform_id == "ytShort0001":
            return None
        pdir = dest_dir / (platform or "youtube")
        pdir.mkdir(parents=True, exist_ok=True)
        srt = pdir / f"{platform_id}.zh-CN.srt"
        # 构造触发长视频 Map-Reduce 的多段 SRT
        blocks = [
            f"{i}\n00:{i:02d}:00,000 --> 00:{i:02d}:30,000\n第 {i} 段长视频课程讲解 RAG 召回、重排与评估体系，包含大量工程细节。\n"
            for i in range(1, 20)
        ]
        srt.write_text("\n".join(blocks), encoding="utf-8")
        return srt

    downloaded_ids: list[str] = []

    def _fake_download_media(url, dest_dir, *, audio_only=True, platform=None, platform_id=None, **kwargs):
        downloaded_ids.append(str(platform_id))
        pdir = dest_dir / (platform or "youtube")
        pdir.mkdir(parents=True, exist_ok=True)
        p = pdir / f"{platform_id}.audio.m4a"
        p.write_bytes(b"fake-audio")
        return p

    monkeypatch.setattr(ytdlp, "extract_info", _fake_extract_info)
    monkeypatch.setattr(ytdlp, "download_subtitles", _fake_download_subtitles)
    monkeypatch.setattr(ytdlp, "download_media", _fake_download_media)

    assert run_import(cfg, "youtube", "https://www.youtube.com/watch?v=ytShort0001") == 1
    assert run_import(cfg, "youtube", "https://www.youtube.com/watch?v=ytShort0001") == 0  # 去重
    assert run_import(cfg, "youtube", "https://www.youtube.com/watch?v=ytLong00002") == 1

    # --- 流程 5, 6, 7, 8, 11：YouTube 增量（含长视频 Map-Reduce + 失败一次重试） ---
    provider = _Stage0Provider(fail_once_for="短视频RAG教程")
    stats_yt1 = run_incremental(cfg, platform="youtube", source=None, limit=10, provider=provider, transcriber=_FakeTranscriber())
    assert stats_yt1["transcribed"] == 2
    assert stats_yt1["notes"] == 1  # 短视频故意失败一次，长视频成功
    assert provider.chunk_calls >= 2  # 确认走了长视频 Map-Reduce 分段提取

    # 长视频 Checkpoint 在 SQLite commit 后已自动清理
    cp_long = checkpoint_path(cfg.archive_dir / "analysis_cache", "youtube", "ytLong00002")
    assert not cp_long.exists()

    # 检查失败记录 -> retry -> 再次执行成功
    fails = run_failures(cfg)
    assert len(fails) == 1 and fails[0]["platform_id"] == "ytShort0001"
    assert run_retry(cfg, platform="youtube", stage="note") == 1
    stats_yt2 = run_incremental(cfg, platform="youtube", source=None, limit=10, provider=provider, transcriber=_FakeTranscriber())
    assert stats_yt2["notes"] == 1
    assert run_failures(cfg) == []

    # 确认 F-11 双分支：无官方字幕的 ytShort0001 按需下载到 audio_path；有官方字幕的 ytLong00002 跳过音频下载
    conn = sqlite3.connect(str(cfg.db_path))
    conn.row_factory = sqlite3.Row
    yt_rows = {r["platform_id"]: dict(r) for r in conn.execute("SELECT * FROM items WHERE platform='youtube'")}
    conn.close()
    assert downloaded_ids == ["ytShort0001"]
    assert yt_rows["ytShort0001"]["video_path"] == ""
    assert yt_rows["ytShort0001"]["audio_path"].endswith("ytShort0001.audio.m4a")
    assert yt_rows["ytLong00002"]["video_path"] == ""
    assert yt_rows["ytLong00002"]["audio_path"] == ""
    long_note_path = Path(yt_rows["ytLong00002"]["note_path"])
    assert long_note_path.exists()
    assert "[!info]" in long_note_path.read_text(encoding="utf-8")

    # --- 流程 2 & 3：抖音本地目录导入 + ASR + 去重 ---
    dy_dir = tmp_path / "douyin_vol"
    dy_dir.mkdir()
    (dy_dir / "2026-12-01 10.00.00-视频-作者A-抖音RAG笔记 #RAG_7704620780851563899.mp4").write_bytes(b"mp4-data")
    stats_dy1 = run_incremental(cfg, platform="douyin", source=str(dy_dir), limit=10, provider=provider, transcriber=_FakeTranscriber())
    assert stats_dy1["collected"] == 1
    assert stats_dy1["transcribed"] == 1
    assert stats_dy1["notes"] == 1

    # 重复扫描本地目录：0 新增
    stats_dy2 = run_incremental(cfg, platform="douyin", source=str(dy_dir), limit=10, provider=provider, transcriber=_FakeTranscriber())
    assert stats_dy2["collected"] == 0

    # --- 流程 4 & 9：内容身份识别（移动重命名笔记）+ Obsidian 人工批注与 manual_lock 保护 ---
    short_note_path = Path(yt_rows["ytShort0001"]["note_path"])
    moved_note = cfg.vault_dir / "00-Inbox-待复核" / "我手工重命名的笔记.md"
    moved_note.parent.mkdir(parents=True, exist_ok=True)
    moved_note.write_text(
        short_note_path.read_text(encoding="utf-8") + "\n## 我的个人思考\nMANUAL_USER_NOTE_PRESERVED\n",
        encoding="utf-8",
    )
    short_note_path.unlink()

    # 重置 note_status 并带 --update-ai-zone 重跑：应定位到移动后的笔记并保留手工区
    conn = init_db(cfg.db_path)
    conn.execute("UPDATE items SET note_status='pending' WHERE platform='youtube' AND platform_id='ytShort0001'")
    conn.commit()
    conn.close()
    stats_upd = run_incremental(cfg, platform="youtube", source=None, limit=5, allow_update=True, provider=provider, transcriber=_FakeTranscriber())
    assert stats_upd["notes"] == 1
    assert not short_note_path.exists()  # 未重复创建新文件
    assert "MANUAL_USER_NOTE_PRESERVED" in moved_note.read_text(encoding="utf-8")

    # 加上 manual_lock: true 后再次刷新：必须跳过且原样保留
    locked_text = moved_note.read_text(encoding="utf-8").replace("manual_lock: false", "manual_lock: true")
    moved_note.write_text(locked_text, encoding="utf-8")
    conn = init_db(cfg.db_path)
    conn.execute("UPDATE items SET note_status='pending' WHERE platform='youtube' AND platform_id='ytShort0001'")
    conn.commit()
    conn.close()
    stats_locked = run_incremental(cfg, platform="youtube", source=None, limit=5, allow_update=True, provider=provider, transcriber=_FakeTranscriber())
    assert stats_locked["notes"] == 0
    assert moved_note.read_text(encoding="utf-8") == locked_text

    # --- 流程 10：MOC 更新（3 篇 RAG 笔记合并，无截断） ---
    moc_path = run_moc(cfg, "RAG", min_notes=3, provider=provider)
    assert moc_path is not None and moc_path.exists()
    assert "MANUAL_USER_NOTE_PRESERVED" in provider.moc_inputs[-1]

    # --- 流程 12 & 13：数据库备份与验证 ---
    bak = run_backup(cfg)
    assert bak.backup_path.exists() and bak.meta_path.exists()
    ver = run_verify_backup(bak.backup_path)
    assert ver.metadata_verified is True
    assert ver.item_count == 3

    # --- 流程 14：隔离数据库恢复（dry-run 不改库 + --yes 正式恢复） ---
    conn = init_db(cfg.db_path)
    conn.execute("DELETE FROM items WHERE platform_id='ytLong00002'")
    conn.commit()
    conn.close()

    dry = run_restore(cfg, bak.backup_path, confirm=False)
    assert dry.applied is False
    conn = sqlite3.connect(str(cfg.db_path))
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 2
    conn.close()

    applied = run_restore(cfg, bak.backup_path, confirm=True)
    assert applied.applied is True
    assert applied.verified_item_count == 3
    conn = sqlite3.connect(str(cfg.db_path))
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 3
    conn.close()

    # --- 流程 15：模拟中断后的 Restore Journal 阻断 + recover-restore 安全回滚 ---
    jpath = restore_journal_path(cfg.db_path)
    jpath.write_text(
        json.dumps(
            {
                "journal_version": 2,
                "stage": "prepared",
                "target_db": str(cfg.db_path.resolve()),
                "prev_db": str(cfg.db_path.parent / ".peaktome_prev_e2e.db"),
                "prev_wal": str(cfg.db_path.parent / ".peaktome_prev_e2e.db-wal"),
                "prev_shm": str(cfg.db_path.parent / ".peaktome_prev_e2e.db-shm"),
                "staged_db": str(cfg.db_path.parent / ".peaktome_restore_e2e.db"),
                "had_existing_db": True,
                "had_existing_wal": False,
                "had_existing_shm": False,
                "original_db_was_healthy": True,
                "original_item_count": 3,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    # 存在未完成 Journal 时，普通 DB 打开必须被阻断
    try:
        init_db(cfg.db_path)
        raise AssertionError("未完成 Journal 应阻断 init_db")
    except IncompleteRestoreError:
        pass

    rec = run_recover_restore(cfg)
    assert rec is not None and rec["action"] == "rolled_back"
    assert not jpath.exists()
    conn = init_db(cfg.db_path)
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 3
    conn.close()


def test_stage0_cli_help_and_error_messages_subprocess(tmp_path):
    """流程 16：真实子进程验证 CLI --help 与错误提示（严格隔离在 tmp_path）。"""
    env = _isolated_env(tmp_path)

    p_help = subprocess.run(
        [sys.executable, "-m", "peaktome", "--help"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, check=False,
    )
    assert p_help.returncode == 0
    for cmd in ("incremental", "import", "add", "backup", "verify-backup", "restore", "recover-restore", "moc", "retry", "failures"):
        assert cmd in p_help.stdout

    # 校验不存在的备份文件应返回非 0 退出码与清晰中文错误提示
    p_bad_vfy = subprocess.run(
        [sys.executable, "-m", "peaktome", "verify-backup", str(tmp_path / "missing.db")],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, check=False,
    )
    assert p_bad_vfy.returncode != 0
    assert "校验失败" in p_bad_vfy.stderr

    # 无未完成 Journal 时执行 recover-restore 应幂等退出 0
    p_rec = subprocess.run(
        [sys.executable, "-m", "peaktome", "recover-restore"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, check=False,
    )
    assert p_rec.returncode == 0
    assert "未检测到" in p_rec.stdout
