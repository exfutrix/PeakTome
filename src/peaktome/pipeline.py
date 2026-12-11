"""编排器：采集 → 转写 → AI 笔记 → 写入 Obsidian，平台无关增量流水线 + 管理操作。"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import tempfile
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from peaktome.adapters import get_adapter
from peaktome.adapters._ytdlp import YtDlpAdapterBase
from peaktome.ai.checkpoint import checkpoint_path, clear_checkpoint
from peaktome.ai.moc import collect_topic_notes, synthesize_moc
from peaktome.ai.notes import (
    EmptyTranscriptError,
    LongVideoConfig,
    extract_plain_transcript_text,
    generate_note,
    validate_transcript_text,
)
from peaktome.config import Config
from peaktome.knowledge import (
    build_identity_map,
    check_note_write_eligibility,
    is_symlink_or_junction,
    sanitize_filename,
    validate_vault_note_target,
    write_note_safely,
)
from peaktome.utils import (
    extract_video_identity_hint,
    match_supported_platform,
    platform_scoped_dir,
    redact_secrets,
    safe_identity_stem,
)
from peaktome.models import Platform, SourceType, VideoRecord
from peaktome.providers import get_provider
from peaktome.providers.base import ProviderAuthError, ProviderRateLimitError
from peaktome.storage import (
    BackupResult,
    BackupVerification,
    DatabaseMaintenanceLock,
    RestoreResult,
    assert_no_incomplete_restore,
    backup_database,
    init_db,
    recover_incomplete_restore,
    restore_database,
    upsert_item,
    verify_backup,
)
from peaktome.transcription.strategy import obtain_transcript
from peaktome.transcription.videocaptioner import VideoCaptionerTranscriber

log = logging.getLogger(__name__)


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def _record_to_item(r: VideoRecord) -> dict:
    return {
        "platform": r.platform.value,
        "platform_id": r.platform_id,
        "title": r.title,
        "author": r.author,
        "channel": r.channel,
        "description": r.description,
        "url": r.url,
        "publish_time": r.publish_time,
        "duration": r.duration,
        "language": r.language,
        "source_type": r.source_type.value,
        "collection_name": r.collection_name,
        "video_path": r.video_path,
        "subtitle_path": r.subtitle_path,
        "audio_path": r.audio_path,
        "transcript_path": r.transcript_path,
        "note_path": r.note_path,
        "tags_json": json.dumps(r.tags, ensure_ascii=False),
        "needs_visual": int(r.needs_visual),
    }


def _row_to_record(row) -> VideoRecord:
    try:
        st = SourceType(row["source_type"])
    except (ValueError, KeyError):
        st = SourceType.FAVORITE
    try:
        tags = json.loads(row["tags_json"] or "[]")
    except Exception:
        tags = []
    return VideoRecord(
        platform=Platform(row["platform"]),
        platform_id=row["platform_id"],
        title=row["title"] or "",
        author=row["author"] or "",
        channel=row["channel"] or "",
        description=row["description"] or "",
        url=row["url"] or "",
        publish_time=row["publish_time"] or "",
        duration=row["duration"] or 0,
        language=row["language"] or "auto",
        source_type=st,
        collection_name=row["collection_name"] or "",
        video_path=row["video_path"] or "",
        subtitle_path=row["subtitle_path"] or "",
        audio_path=row["audio_path"] or "",
        transcript_path=row["transcript_path"] or "",
        note_path=row["note_path"] or "",
        category=row["category"] or "",
        tags=tags,
        needs_visual=bool(row["needs_visual"]),
    )


def _check_transcript_density(text: str) -> bool:
    cleaned = re.sub(r"\s+", "", extract_plain_transcript_text(text))
    return len(cleaned) < 80


def _make_provider(cfg: Config, provider=None):
    return provider or get_provider(
        cfg.ai_provider, base_url=cfg.llm_base_url, api_key=cfg.llm_api_key,
        model=cfg.llm_model, moc_model=cfg.moc_llm_model,
    )


def _configure_adapter(adapter, cfg: Config):
    if isinstance(adapter, YtDlpAdapterBase):
        if cfg.ytdlp_cookies_from_browser and not adapter.cookies_from_browser:
            adapter.cookies_from_browser = cfg.ytdlp_cookies_from_browser
        if cfg.ytdlp_cookiefile and not adapter.cookiefile:
            adapter.cookiefile = cfg.ytdlp_cookiefile
        if cfg.ytdlp_no_check_certificate and not adapter.no_check_certificate:
            adapter.no_check_certificate = True
        if cfg.ytdlp_sleep_interval and not adapter.sleep_interval:
            adapter.sleep_interval = cfg.ytdlp_sleep_interval
        if cfg.ytdlp_max_sleep_interval and not adapter.max_sleep_interval:
            adapter.max_sleep_interval = cfg.ytdlp_max_sleep_interval
        if cfg.ytdlp_sleep_subtitles and not adapter.sleep_interval_subtitles:
            adapter.sleep_interval_subtitles = cfg.ytdlp_sleep_subtitles
    return adapter


def _build_long_video_config(cfg: Config) -> LongVideoConfig:
    return LongVideoConfig(
        direct_max_chars=cfg.note_direct_max_chars,
        chunk_max_chars=cfg.note_chunk_max_chars,
        reduce_max_chars=cfg.note_reduce_max_chars,
        max_input_tokens=cfg.note_max_input_tokens,
        output_reserve_tokens=cfg.note_output_reserve_tokens,
        model_context_window=cfg.note_model_context_window,
        overlap_blocks=cfg.note_chunk_overlap_blocks,
        chunk_retries=cfg.note_chunk_retries,
        rate_limit_retries=cfg.note_rate_limit_retries,
        max_reduce_fanin=cfg.note_max_reduce_fanin,
        max_reduce_depth=cfg.note_max_reduce_depth,
        max_chunks=cfg.note_max_chunks,
        max_llm_calls=cfg.note_max_llm_calls,
        max_estimated_total_input_tokens=cfg.note_max_estimated_total_input_tokens,
    )


class MocWriteSkippedError(RuntimeError):
    """MOC 笔记因锁定、标记异常或身份冲突被安全跳过时抛出，避免误报成功。"""

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        path: Path | None = None,
        paths: list[Path] | None = None,
    ):
        super().__init__(message)
        self.reason = reason
        self.path = path
        self.paths = list(paths or ([path] if path is not None else []))


def _skip_write_error_message(write_result: str) -> str:
    if write_result == "skipped_exists":
        return "跳过写入(skipped_exists): 已存在同身份笔记未覆盖；确认仅刷新 AI 区请运行 incremental --update-ai-zone"
    if write_result == "skipped_locked":
        return "跳过写入(skipped_locked): 笔记已设 manual_lock: true，已跳过保护人工内容"
    if write_result == "skipped_no_markers":
        return "跳过写入(skipped_no_markers): 笔记缺少 AI-SYNC 标记，未覆盖人工正文"
    if write_result == "skipped_invalid_markers":
        return "跳过写入(skipped_invalid_markers): 笔记 AI-SYNC 标记异常（缺失单侧、重复、倒序或畸形），未覆盖人工正文"
    if write_result == "skipped_unsafe_path":
        return "跳过写入(skipped_unsafe_path): 目标笔记路径位于隐藏目录、符号链接或 Vault 根目录之外，已安全拒绝写入"
    if write_result == "skipped_identity_mismatch":
        return "跳过写入(skipped_identity_mismatch): 目标路径已有其他视频的笔记（platform/platform_id 不匹配），已安全拒绝覆盖"
    if write_result == "skipped_invalid_identity":
        return "跳过写入(skipped_invalid_identity): 目标笔记缺少合法 Frontmatter 身份或身份存在冲突/损坏，已安全拒绝覆盖"
    return f"跳过写入: {write_result}"


def _default_note_filename(item: VideoRecord) -> str:
    safe_title = sanitize_filename(item.title)
    raw_suffix = item.platform_id[-6:] if item.platform_id else "id"
    safe_suffix = sanitize_filename(raw_suffix, max_len=16).replace(" ", "_")
    return f"{safe_title}_{safe_suffix}.md"


def _precheck_item_write_eligibility(
    cfg: Config,
    item: VideoRecord,
    existing: list[Path],
    *,
    allow_update: bool,
) -> tuple[bool, str]:
    """在任何付费 LLM 调用前执行目标笔记写入资格预检（不修改文件，不删除 Checkpoint）。

    即使 identity_map 中未命中已有笔记，也会检查历史 note_path 及按默认命名规则计算出的
    候选目标路径（含路径安全、文件存在性、manual_lock、身份一致性、AI-SYNC 标记与更新权限）。
    """
    if len(existing) > 1:
        return False, f"身份冲突：发现 {len(existing)} 个同身份笔记"

    if len(existing) == 1:
        elig = check_note_write_eligibility(
            existing[0],
            vault_dir=cfg.vault_dir,
            expected_platform=item.platform.value,
            expected_platform_id=item.platform_id,
            allow_update_ai_zone=allow_update,
        )
        if elig != "ok":
            return False, _skip_write_error_message(elig)
        return True, ""

    # identity_map 未命中：若历史 note_path 已存在实体文件（如 Frontmatter 损坏/缺失/加锁），仍需预检拦截
    if item.note_path:
        hist_path = Path(item.note_path)
        if hist_path.exists() or is_symlink_or_junction(hist_path):
            elig = check_note_write_eligibility(
                hist_path,
                vault_dir=cfg.vault_dir,
                expected_platform=item.platform.value,
                expected_platform_id=item.platform_id,
                allow_update_ai_zone=allow_update,
            )
            if elig != "ok":
                return False, _skip_write_error_message(elig)

    filename = _default_note_filename(item)
    cat_dirs = cfg.category_dirs or {}

    # 若条目已知分类，直接检验该分类对应的精确目标路径
    if item.category:
        pred_folder = cat_dirs.get(item.category, "00-Inbox-待复核")
        pred_path = cfg.vault_dir / pred_folder / filename
        ok, reason = validate_vault_note_target(cfg.vault_dir, pred_path)
        if not ok:
            return False, f"不安全的目标写入路径（{reason}），已安全拒绝写入"
        elig = check_note_write_eligibility(
            pred_path,
            vault_dir=cfg.vault_dir,
            expected_platform=item.platform.value,
            expected_platform_id=item.platform_id,
            allow_update_ai_zone=allow_update,
        )
        if elig != "ok":
            return False, _skip_write_error_message(elig)
        return True, ""

    # 条目尚未分类：检查全部候选分类目录
    candidate_folders = list(dict.fromkeys([*cat_dirs.values(), "00-Inbox-待复核"]))
    any_safe_folder = False
    first_unsafe_reason = ""
    for folder in candidate_folders:
        cand_path = cfg.vault_dir / folder / filename
        path_ok, path_reason = validate_vault_note_target(cfg.vault_dir, cand_path)
        if path_ok:
            any_safe_folder = True
            if cand_path.exists() or is_symlink_or_junction(cand_path):
                elig = check_note_write_eligibility(
                    cand_path,
                    vault_dir=cfg.vault_dir,
                    expected_platform=item.platform.value,
                    expected_platform_id=item.platform_id,
                    allow_update_ai_zone=allow_update,
                )
                if elig != "ok":
                    return False, _skip_write_error_message(elig)
        else:
            if not first_unsafe_reason:
                first_unsafe_reason = path_reason
            # 若目标自身已存在且位于不安全路径（如同名 symlink），直接拒绝
            if is_symlink_or_junction(cand_path):
                return False, _skip_write_error_message("skipped_unsafe_path")

    if not any_safe_folder:
        return False, f"不安全的目标写入路径（{first_unsafe_reason or '无合法分类目录'}），已安全拒绝写入"
    return True, ""


def _analyze_pending(
    conn,
    cfg: Config,
    platform: str,
    limit: int,
    allow_update: bool,
    provider,
    priority_ids: list[str] | None = None,
    only_ids: list[str] | None = None,
    glossary=None,
    _outcome: dict | None = None,
) -> int:
    """对 asr_status='done' 且 note_status='pending' 的条目生成笔记。返回生成数。

    逐条提交；单条失败只标记该条 note_status='failed'（错误经脱敏）并继续，
    认证/额度类错误（401/402/403）则中止本轮剩余循环；429 限流仅标记该条继续。
    priority_ids 指定的条目优先处理；only_ids 若传入则严格限定仅处理该集合内的条目。
    """
    if _outcome is not None:
        _outcome.update({"succeeded": 0, "failed": 0, "aborted": False})
    if limit <= 0:
        return 0
    scoped_ids: list[str] | None = None
    if only_ids is not None:
        scoped_ids = list(dict.fromkeys(only_ids))
        if not scoped_ids:
            return 0
    count = 0
    failed = 0
    abort = False
    long_cfg = _build_long_video_config(cfg)
    cache_dir = cfg.archive_dir / "analysis_cache"
    # 一次性扫描 vault，建立 (platform, platform_id) → 笔记路径 的稳定身份映射
    identity_map = build_identity_map(cfg.vault_dir)
    q = "SELECT * FROM items WHERE platform=? AND asr_status='done' AND note_status='pending'"
    params: list = [platform]
    if scoped_ids is not None:
        ph_only = ",".join("?" for _ in scoped_ids)
        q += f" AND platform_id IN ({ph_only})"
        params += scoped_ids
    if priority_ids:
        ph = ",".join("?" for _ in priority_ids)
        q += f" ORDER BY CASE WHEN platform_id IN ({ph}) THEN 0 ELSE 1 END, rowid"
        params += list(priority_ids)
    else:
        q += " ORDER BY rowid"
    q += " LIMIT ?"
    params.append(limit)
    rows = conn.execute(q, params).fetchall()
    for row in rows:
        item = _row_to_record(row)
        cp_file = checkpoint_path(cache_dir, item.platform.value, item.platform_id)
        try:
            # 历史 note_path 安全检查（fail-closed）：若数据库中已记录的 note_path 指向隐藏目录、
            # 符号链接/Junction 或 Vault 外部路径，立即拒绝写入且绝不自动改写历史 note_path。
            if item.note_path:
                hist_ok, hist_reason = validate_vault_note_target(cfg.vault_dir, Path(item.note_path))
                if not hist_ok:
                    conn.execute(
                        "UPDATE items SET note_status='failed', error=?, updated_at=? WHERE platform=? AND platform_id=?",
                        (
                            redact_secrets(f"不安全的历史 note_path（{hist_reason}），已安全拒绝写入且保留原记录")[:200],
                            _now(),
                            platform,
                            item.platform_id,
                        ),
                    )
                    conn.commit()
                    failed += 1
                    continue

            # 付费 LLM 调用前先执行目标笔记写入资格预检（含身份冲突、manual_lock、已存在、身份一致性、标记与路径安全）
            existing = identity_map.get((item.platform.value, item.platform_id), [])
            pre_ok, pre_err = _precheck_item_write_eligibility(cfg, item, existing, allow_update=allow_update)
            if not pre_ok:
                conn.execute(
                    "UPDATE items SET note_status='failed', error=?, updated_at=? WHERE platform=? AND platform_id=?",
                    (redact_secrets(pre_err)[:200], _now(), platform, item.platform_id),
                )
                conn.commit()
                failed += 1
                continue

            # 逐字稿存在性与有效内容 fail-closed 检查：缺失、空文件或仅含时间轴时绝不调用 LLM
            if not item.transcript_path or not Path(item.transcript_path).is_file():
                conn.execute(
                    "UPDATE items SET note_status='failed', error=?, updated_at=? WHERE platform=? AND platform_id=?",
                    (
                        "逐字稿文件缺失或不可读，已跳过 AI 生成；请重新转写后重试",
                        _now(),
                        platform,
                        item.platform_id,
                    ),
                )
                conn.commit()
                failed += 1
                continue
            transcript_text = Path(item.transcript_path).read_text(encoding="utf-8", errors="ignore")
            t_ok, t_reason = validate_transcript_text(transcript_text)
            if not t_ok:
                conn.execute(
                    "UPDATE items SET note_status='failed', error=?, updated_at=? WHERE platform=? AND platform_id=?",
                    (
                        redact_secrets(f"逐字稿内容无效（{t_reason}），已跳过 AI 生成；请修复或重新转写后重试")[:200],
                        _now(),
                        platform,
                        item.platform_id,
                    ),
                )
                conn.commit()
                failed += 1
                continue

            data = generate_note(
                item,
                transcript_text,
                provider,
                category_dirs=cfg.category_dirs,
                long_video_cfg=long_cfg,
                checkpoint_file=cp_file,
                glossary=glossary,
            )

            # 写入前再次确定最终路径并执行权威复检（防御 TOCTOU 与动态分类目录不安全配置）
            if len(existing) == 1:
                note_path = existing[0]
            else:
                note_path = cfg.vault_dir / data["folder"] / _default_note_filename(item)

            # 写入前独立 Vault 边界校验，确保绝不写入隐藏目录、符号链接或 Vault 外部
            target_ok, target_reason = validate_vault_note_target(cfg.vault_dir, note_path)
            if not target_ok:
                conn.execute(
                    "UPDATE items SET note_status='failed', error=?, updated_at=? WHERE platform=? AND platform_id=?",
                    (
                        redact_secrets(f"不安全的目标写入路径（{target_reason}），已安全拒绝写入")[:200],
                        _now(),
                        platform,
                        item.platform_id,
                    ),
                )
                conn.commit()
                failed += 1
                continue

            write_result = write_note_safely(
                note_path,
                frontmatter={
                    "platform": item.platform.value,
                    "platform_id": item.platform_id,
                    "title": item.title,
                    "author": item.author,
                    "source_type": item.source_type.value,
                    "collection": item.collection_name,
                    "source_url": item.url,
                    "publish_time": item.publish_time,
                    "category": data["category"],
                    "needs_visual": item.needs_visual,
                    "tags": data["tags"],
                },
                ai_block_markdown=data["ai_block"],
                allow_update_ai_zone=allow_update,
                vault_dir=cfg.vault_dir,
            )
            if write_result in ("created", "updated_ai_zone"):
                conn.execute(
                    "UPDATE items SET note_path=?, note_status='done', category=?, tags_json=?, error='', updated_at=? WHERE platform=? AND platform_id=?",
                    (str(note_path), data["category"], json.dumps(data["tags"], ensure_ascii=False), _now(), platform, item.platform_id),
                )
                conn.commit()
                count += 1
                # 仅在 SQLite commit 成功后自动清理 Checkpoint；清理失败绝不影响已提交的 done 状态
                try:
                    clear_checkpoint(cp_file)
                except OSError as cleanup_err:
                    log.warning("Checkpoint 清理失败（不影响已提交状态）: %s (%s)", cp_file.name, cleanup_err)
            else:
                # 跳过写入（manual_lock / 已存在 / 缺标记）：不得标记 done，保留 Checkpoint 供后续恢复
                conn.execute(
                    "UPDATE items SET note_status='failed', error=?, updated_at=? WHERE platform=? AND platform_id=?",
                    (_skip_write_error_message(write_result)[:200], _now(), platform, item.platform_id),
                )
                conn.commit()
                failed += 1
        except ProviderRateLimitError as e:
            # 限流：应用层已退避重试仍失败则仅标记该条，保留已完成分段缓存
            failed += 1
            try:
                conn.rollback()
            except Exception:
                pass
            conn.execute(
                "UPDATE items SET note_status='failed', error=?, updated_at=? WHERE platform=? AND platform_id=?",
                (redact_secrets(f"限流: {e}")[:200], _now(), platform, item.platform_id),
            )
            conn.commit()
        except Exception as e:
            # 认证/额度错误中止本轮；其他异常（含分段失败、汇总失败、SQLite commit 失败）只标记该条并继续
            failed += 1
            if isinstance(e, ProviderAuthError):
                abort = True
            try:
                conn.rollback()
            except Exception:
                pass
            try:
                conn.execute(
                    "UPDATE items SET note_status='failed', error=?, updated_at=? WHERE platform=? AND platform_id=?",
                    (redact_secrets(str(e))[:200], _now(), platform, item.platform_id),
                )
                conn.commit()
            except Exception as db_err:
                log.warning("记录失败状态时 SQLite 写入异常: %s", db_err)
        if abort:
            break
    if _outcome is not None:
        _outcome.update({"succeeded": count, "failed": failed, "aborted": abort})
    return count


def run_incremental(cfg: Config, *, platform: str = "douyin", source: str | None = None,
                    limit: int = 15, allow_update: bool = False,
                    provider=None, transcriber=None, adapter=None,
                    priority_ids: list[str] | None = None,
                    only_ids: list[str] | None = None,
                    glossary=None,
                    _outcome: dict | None = None) -> dict:
    transcript_dir = cfg.archive_dir / "transcripts"
    media_dir = cfg.archive_dir / "media"
    stats = {"collected": 0, "transcribed": 0, "notes": 0}
    asr_failed = 0
    if _outcome is not None:
        _outcome.update({"asr_failed": 0, "note_failed": 0, "aborted": False})

    scoped_ids: list[str] | None = None
    if only_ids is not None:
        scoped_ids = [pid for pid in dict.fromkeys(only_ids) if pid]

    with DatabaseMaintenanceLock(cfg.db_path, operation="incremental", mode="shared"):
        assert_no_incomplete_restore(cfg.db_path)
        if scoped_ids is not None and not scoped_ids:
            # only_ids=[] 明确表示处理零条记录，绝不退化为全队列扫描或产生任何副作用
            return stats
        adapter = _configure_adapter(adapter or get_adapter(platform), cfg)
        transcriber = transcriber or VideoCaptionerTranscriber(
            engine=cfg.asr_engine,
            fallback_engines=cfg.asr_fallback_engines,
        )
        provider = _make_provider(cfg, provider)
        conn = init_db(cfg.db_path)
        try:
            # 1) 采集 + 入库（幂等去重）；传入 only_ids 且无显式 source 时跳过全量采集避免引入无关队列项
            if scoped_ids is None or source is not None:
                scoped_set = set(scoped_ids) if scoped_ids is not None else None
                for r in adapter.collect(source):
                    if scoped_set is not None and r.platform_id not in scoped_set:
                        continue
                    if upsert_item(conn, _record_to_item(r)):
                        stats["collected"] += 1

            # 2) 下载 + 转写待处理项（逐条提交；only_ids 严格隔离，priority_ids 优先）
            if limit <= 0:
                asr_rows = []
            else:
                q = "SELECT * FROM items WHERE platform=? AND asr_status='pending'"
                params: list = [platform]
                if scoped_ids is not None:
                    ph_only = ",".join("?" for _ in scoped_ids)
                    q += f" AND platform_id IN ({ph_only})"
                    params += scoped_ids
                if priority_ids:
                    ph = ",".join("?" for _ in priority_ids)
                    q += f" ORDER BY CASE WHEN platform_id IN ({ph}) THEN 0 ELSE 1 END, rowid"
                    params += list(priority_ids)
                else:
                    q += " ORDER BY rowid"
                q += " LIMIT ?"
                params.append(limit)
                asr_rows = conn.execute(q, params).fetchall()
            for row in asr_rows:
                item = _row_to_record(row)
                try:
                    def _fetch_media_on_demand() -> VideoRecord:
                        nonlocal item
                        item = adapter.download(item, media_dir)
                        conn.execute(
                            "UPDATE items SET video_path=?, audio_path=?, updated_at=? WHERE platform=? AND platform_id=?",
                            (item.video_path, item.audio_path, _now(), platform, item.platform_id),
                        )
                        # 下载路径落盘后立即提交释放 SQLite 写锁，避免跨越耗时 ASR 子进程持锁
                        conn.commit()
                        return item

                    tp = obtain_transcript(
                        item,
                        adapter=adapter,
                        transcriber=transcriber,
                        out_dir=transcript_dir,
                        media_fetcher=_fetch_media_on_demand,
                    )
                    transcript_text = tp.read_text(encoding="utf-8", errors="ignore")
                    transcript_ok, transcript_reason = validate_transcript_text(transcript_text)
                    if not transcript_ok:
                        raise EmptyTranscriptError(f"转写结果校验失败: {transcript_reason}")
                    nv = int(_check_transcript_density(transcript_text))
                    conn.execute(
                        "UPDATE items SET subtitle_path=?, transcript_path=?, asr_status='done', needs_visual=?, error='', updated_at=? WHERE platform=? AND platform_id=?",
                        (item.subtitle_path, str(tp), nv, _now(), platform, item.platform_id),
                    )
                    conn.commit()
                    stats["transcribed"] += 1
                except Exception as e:
                    asr_failed += 1
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    conn.execute(
                        "UPDATE items SET asr_status='failed', error=?, updated_at=? WHERE platform=? AND platform_id=?",
                        (redact_secrets(str(e))[:200], _now(), platform, item.platform_id),
                    )
                    conn.commit()

            # 3) AI 笔记
            note_outcome: dict = {}
            stats["notes"] = _analyze_pending(
                conn, cfg, platform, limit, allow_update, provider,
                priority_ids=priority_ids, only_ids=scoped_ids, glossary=glossary, _outcome=note_outcome,
            )
            if _outcome is not None:
                _outcome.update({
                    "asr_failed": asr_failed,
                    "note_failed": int(note_outcome.get("failed", 0)),
                    "aborted": bool(note_outcome.get("aborted", False)),
                })
            conn.commit()
        finally:
            conn.close()
    return stats


def run_import(cfg: Config, platform: str, url: str) -> int:
    """手动导入视频/列表链接（YouTube/Bilibili 用）。返回新增条数。"""
    adapter = _configure_adapter(get_adapter(platform), cfg)
    added = 0
    with DatabaseMaintenanceLock(cfg.db_path, operation="import", mode="shared"):
        conn = init_db(cfg.db_path)
        try:
            for r in adapter.collect(url):
                if upsert_item(conn, _record_to_item(r)):
                    added += 1
        finally:
            conn.close()
    return added


def detect_platform(url: str) -> str:
    """按链接域名自动识别平台。"""
    u = url.lower()
    if "youtube.com" in u or "youtu.be" in u:
        return "youtube"
    if "bilibili.com" in u or "b23.tv" in u:
        return "bilibili"
    if "douyin.com" in u or "iesdouyin.com" in u:
        return "douyin"
    if "tiktok.com" in u:
        return "tiktok"
    raise ValueError(f"无法识别链接的平台: {url}")


def run_add(cfg: Config, url: str, *, queue_only: bool = False, limit: int = 10,
            provider=None, transcriber=None, glossary=None,
            _outcome: dict | None = None) -> dict:
    """一键导入：按域名自动识别平台，仅严格处理本次 URL 命中的条目，绝不触碰历史队列。"""
    if _outcome is not None:
        _outcome.update({"asr_failed": 0, "note_failed": 0, "aborted": False})
    platform = detect_platform(url)
    adapter = _configure_adapter(get_adapter(platform), cfg)
    newly_added = 0
    target_ids: list[str] = []
    target_titles: list[str] = []
    seen_ids: set[str] = set()
    with DatabaseMaintenanceLock(cfg.db_path, operation="add", mode="shared"):
        conn = init_db(cfg.db_path)
        try:
            for r in adapter.collect(url):
                pid = (r.platform_id or "").strip()
                if not pid:
                    continue
                if upsert_item(conn, _record_to_item(r)):
                    newly_added += 1
                if pid not in seen_ids:
                    seen_ids.add(pid)
                    target_ids.append(pid)
                    target_titles.append((r.title or "").strip())
            conn.commit()
        finally:
            conn.close()
    if queue_only or not target_ids or limit <= 0:
        return {
            "platform": platform,
            "imported": newly_added,
            "matched": len(target_ids),
            "titles": target_titles,
            "collected": 0,
            "transcribed": 0,
            "notes": 0,
        }
    effective_limit = min(limit, len(target_ids))
    stats = run_incremental(
        cfg,
        platform=platform,
        source=None,
        limit=effective_limit,
        only_ids=target_ids,
        priority_ids=target_ids,
        provider=provider,
        transcriber=transcriber,
        adapter=adapter,
        glossary=glossary,
        _outcome=_outcome,
    )
    return {
        "platform": platform,
        "imported": newly_added,
        "matched": len(target_ids),
        "titles": target_titles,
        **stats,
    }


def _format_srt_timestamp_ms(ms: int) -> str:
    ms = max(0, int(ms))
    hours, rem = divmod(ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1_000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def normalize_subtitles_to_srt(
    subtitles_srt: str | None = None,
    subtitles: list[dict] | None = None,
) -> str:
    """将浏览器直投的 SRT 字符串或时间戳字幕数组规范化为标准 SRT 文本。

    仅返回通过 Wave 0-C `validate_transcript_text` 有效正文校验的 SRT；无效或空壳返回空串。
    """
    if isinstance(subtitles_srt, str) and subtitles_srt.strip():
        normalized = subtitles_srt.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip() + "\n"
        ok, _ = validate_transcript_text(normalized)
        if ok:
            return normalized

    if isinstance(subtitles, list) and subtitles:
        blocks: list[str] = []
        cue_no = 0
        for entry in subtitles:
            if not isinstance(entry, dict):
                continue
            raw_text = str(entry.get("text") or "").replace("\r\n", "\n").replace("\r", "\n").strip()
            if not raw_text:
                continue
            if entry.get("start_ms") is not None:
                start_ms = int(float(entry["start_ms"]))
            elif entry.get("start") is not None:
                start_ms = int(round(float(entry["start"]) * 1000))
            else:
                start_ms = 0

            if entry.get("end_ms") is not None:
                end_ms = int(float(entry["end_ms"]))
            elif entry.get("end") is not None:
                end_ms = int(round(float(entry["end"]) * 1000))
            elif entry.get("dur") is not None:
                end_ms = start_ms + int(round(float(entry["dur"]) * 1000))
            elif entry.get("duration") is not None:
                end_ms = start_ms + int(round(float(entry["duration"]) * 1000))
            else:
                end_ms = start_ms + 2000

            if end_ms < start_ms:
                end_ms = start_ms + 1000
            cue_no += 1
            blocks.append(
                f"{cue_no}\n"
                f"{_format_srt_timestamp_ms(start_ms)} --> {_format_srt_timestamp_ms(end_ms)}\n"
                f"{raw_text}"
            )
        if blocks:
            candidate = "\n\n".join(blocks) + "\n"
            ok, _ = validate_transcript_text(candidate)
            if ok:
                return candidate
    return ""


def _atomic_write_text(path: Path, text: str) -> None:
    import os

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".sub_tmp_", suffix=".srt.tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = -1
            f.write(text)
            f.flush()
        os.replace(tmp_name, path)
        tmp_name = ""
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_name:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


_MAX_DIRECT_MEDIA_BYTES = 300 * 1024 * 1024  # 300 MB 单文件流式保护上限


class _SafeMediaRedirectHandler(HTTPRedirectHandler):
    """媒体直链重定向守卫：逐跳 SSRF 复检 + 最大重定向次数限制。"""

    def __init__(self, *, max_redirects: int = 5):
        super().__init__()
        self._max_redirects = max_redirects
        self._hops = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        from peaktome.local_server import validate_media_url

        self._hops += 1
        if self._hops > self._max_redirects:
            raise ValueError(f"媒体直链重定向次数超过上限（{self._max_redirects} 次）")
        valid_new, new_err = validate_media_url(newurl)
        if valid_new is None:
            raise ValueError(f"媒体重定向目标被拒绝: {redact_secrets(new_err)}")
        return super().redirect_request(req, fp, code, msg, headers, valid_new)


def _download_media_url_to_file(
    media_url: str,
    headers: dict[str, str],
    dest_path: Path,
    *,
    max_bytes: int = _MAX_DIRECT_MEDIA_BYTES,
    timeout: float = 120.0,
    max_redirects: int = 5,
) -> Path:
    """使用标准库 urllib 安全流式拉取公网媒体直链至临时文件（逐跳 SSRF 复检 + 最大体积保护）。"""
    from peaktome.local_server import sanitize_media_headers, validate_media_url

    valid_url, url_err = validate_media_url(media_url)
    if valid_url is None:
        raise ValueError(url_err)
    safe_headers, hdr_err = sanitize_media_headers(headers)
    if safe_headers is None:
        raise ValueError(hdr_err)

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_name(dest_path.name + ".part")
    opener = build_opener(_SafeMediaRedirectHandler(max_redirects=max_redirects))
    req = Request(valid_url, headers=safe_headers, method="GET")
    downloaded = 0
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw_cl = resp.headers.get("Content-Length")
            if raw_cl and str(raw_cl).isdigit() and int(raw_cl) > max_bytes:
                raise ValueError(f"媒体文件体积超出上限（>{max_bytes // (1024 * 1024)} MB）")
            with tmp_path.open("wb") as f:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    downloaded += len(chunk)
                    if downloaded > max_bytes:
                        raise ValueError(f"媒体流下载体积超出上限（>{max_bytes // (1024 * 1024)} MB）")
                    f.write(chunk)
    except (HTTPError, URLError) as e:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise RuntimeError(redact_secrets(f"媒体直链下载失败: {e}")) from e
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise

    if downloaded <= 0 or not tmp_path.is_file() or tmp_path.stat().st_size <= 0:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise RuntimeError("媒体直链下载结果为空文件（0 字节）")
    tmp_path.replace(dest_path)
    return dest_path


def _extract_audio_with_ffmpeg(media_path: Path, audio_out_path: Path, *, timeout: int = 300) -> Path:
    """若系统存在 ffmpeg，将临时视频流提取为轻量 m4a 音频供 ASR 使用；否则直接返回原媒体路径。"""
    import shutil
    import subprocess

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return media_path
    cmd = [
        ffmpeg,
        "-y",
        "-i",
        str(media_path),
        "-vn",
        "-acodec",
        "aac",
        "-b:a",
        "128k",
        str(audio_out_path),
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        check=False,
        timeout=timeout,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode == 0 and audio_out_path.is_file() and audio_out_path.stat().st_size > 0:
        return audio_out_path
    return media_path


def _resolve_ingest_identity(url: str, platform: str) -> str:
    import hashlib

    hint = extract_video_identity_hint(url)
    if hint is not None and hint[0] == platform:
        return hint[1]
    return "web_" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:12]


def run_ingest_payload(
    cfg: Config,
    payload: dict,
    *,
    provider=None,
    transcriber=None,
    glossary=None,
    _outcome: dict | None = None,
) -> dict:
    """处理本地接收口投递的视频载荷（三级优先级）：
    1. 带有效字幕 -> 字幕直投（跳过下载与 ASR，直接生成 v2 笔记）
    2. 无有效字幕但带合法 media_url -> 流式拉流 -> ffmpeg 提音频 -> ASR -> Wave 0-C -> v2 笔记
    3. 两者皆无 -> 回退标准 run_add(url) 流程
    """
    from peaktome.local_server import sanitize_media_headers, validate_media_url

    if _outcome is not None:
        _outcome.update({"asr_failed": 0, "note_failed": 0, "aborted": False})

    if not isinstance(payload, dict):
        raise ValueError("ingest 载荷必须为 JSON 对象")
    url = str(payload.get("url") or "").strip()
    if not url:
        raise ValueError("ingest 载荷缺少必填字段 url")

    platform = match_supported_platform(url) or detect_platform(url)
    srt_text = normalize_subtitles_to_srt(
        subtitles_srt=payload.get("subtitles_srt"),
        subtitles=payload.get("subtitles"),
    )

    raw_media_url = payload.get("media_url")
    valid_media_url: str | None = None
    safe_media_headers: dict[str, str] = {}
    if isinstance(raw_media_url, str) and raw_media_url.strip():
        valid_media_url, m_err = validate_media_url(raw_media_url)
        if valid_media_url is None:
            raise ValueError(m_err)
        hdrs, h_err = sanitize_media_headers(payload.get("media_headers"))
        if hdrs is None:
            raise ValueError(h_err)
        safe_media_headers = hdrs

    # 优先级 3：既无有效字幕也无合法 media_url -> 回退现有 run_add(url) 标准流程
    if not srt_text and not valid_media_url:
        return run_add(
            cfg,
            url,
            queue_only=False,
            limit=1,
            provider=provider,
            transcriber=transcriber,
            glossary=glossary,
            _outcome=_outcome,
        )

    platform_id = _resolve_ingest_identity(url, platform)
    title = str(payload.get("title") or "").strip() or f"{platform}_{platform_id}"
    author = str(payload.get("author") or "").strip()
    description = str(payload.get("description") or "").strip()
    publish_time = str(payload.get("publish_time") or "").strip()
    raw_duration = payload.get("duration")
    try:
        duration = (
            max(0, int(float(raw_duration)))
            if raw_duration is not None and str(raw_duration).strip() != ""
            else 0
        )
    except (TypeError, ValueError):
        duration = 0

    transcript_dir = platform_scoped_dir(cfg.archive_dir / "transcripts", platform)
    srt_path = transcript_dir / f"{safe_identity_stem(platform, platform_id)}.srt"
    used_direct_subtitles = bool(srt_text)
    used_direct_media = False

    # 前置快速去重：若该 (platform, platform_id) 已在 SQLite 中完成（例如抖音本地目录已同步同 aweme_id），
    # 直接跳过，避免不必要的网络拉流、ASR 或 LLM 调用。
    with DatabaseMaintenanceLock(cfg.db_path, operation="ingest_check", mode="shared"):
        assert_no_incomplete_restore(cfg.db_path)
        conn_check = init_db(cfg.db_path)
        try:
            existing = conn_check.execute(
                "SELECT title, note_status FROM items WHERE platform=? AND platform_id=?",
                (platform, platform_id),
            ).fetchone()
            if existing is not None and existing["note_status"] == "done":
                return {
                    "platform": platform,
                    "imported": 0,
                    "matched": 1,
                    "titles": [str(existing["title"] or title)],
                    "collected": 0,
                    "transcribed": 0,
                    "notes": 0,
                    "direct_subtitles": used_direct_subtitles,
                    "direct_media": bool(valid_media_url and not used_direct_subtitles),
                }
        finally:
            conn_check.close()

    # 优先级 2：媒体直链直投（不持 SQLite 写锁执行网络流式下载、ffmpeg 提音频与 ASR，异常自动清理临时目录）
    if not srt_text and valid_media_url:
        used_direct_media = True
        resolved_transcriber = transcriber or VideoCaptionerTranscriber(
            engine=cfg.asr_engine,
            fallback_engines=cfg.asr_fallback_engines,
        )
        with tempfile.TemporaryDirectory(prefix="peaktome_media_") as tmp_dir:
            tmp_root = Path(tmp_dir)
            raw_media_file = tmp_root / f"{safe_identity_stem(platform, platform_id)}.mp4"
            _download_media_url_to_file(valid_media_url, safe_media_headers, raw_media_file)
            audio_target = tmp_root / f"{safe_identity_stem(platform, platform_id)}.audio.m4a"
            asr_input = _extract_audio_with_ffmpeg(raw_media_file, audio_target)
            produced_srt = resolved_transcriber.transcribe(asr_input, language="auto", out_dir=tmp_root)
            if not produced_srt or not Path(produced_srt).is_file():
                raise EmptyTranscriptError("媒体直链转写未生成有效字幕文件")
            srt_text = Path(produced_srt).read_text(encoding="utf-8", errors="ignore")
            ok_t, reason_t = validate_transcript_text(srt_text)
            if not ok_t:
                raise EmptyTranscriptError(f"媒体直链转写结果校验失败: {reason_t}")

    _atomic_write_text(srt_path, srt_text)
    nv = int(_check_transcript_density(srt_text))

    with DatabaseMaintenanceLock(cfg.db_path, operation="ingest", mode="shared"):
        assert_no_incomplete_restore(cfg.db_path)
        conn = init_db(cfg.db_path)
        try:
            rec = VideoRecord(
                platform=Platform(platform),
                platform_id=platform_id,
                title=title,
                author=author,
                description=description,
                url=url,
                publish_time=publish_time,
                duration=duration,
                source_type=SourceType.MANUAL,
                subtitle_path=str(srt_path) if used_direct_subtitles else "",
                transcript_path=str(srt_path),
                needs_visual=bool(nv),
            )
            is_new = upsert_item(conn, _record_to_item(rec))
            conn.execute(
                """
                UPDATE items
                SET title = CASE WHEN ? != '' THEN ? ELSE title END,
                    author = CASE WHEN ? != '' THEN ? ELSE author END,
                    description = CASE WHEN ? != '' THEN ? ELSE description END,
                    publish_time = CASE WHEN ? != '' THEN ? ELSE publish_time END,
                    duration = CASE WHEN ? > 0 THEN ? ELSE duration END,
                    subtitle_path = CASE WHEN ? != '' THEN ? ELSE subtitle_path END,
                    transcript_path = ?,
                    asr_status = 'done',
                    note_status = CASE WHEN note_status = 'done' THEN 'done' ELSE 'pending' END,
                    needs_visual = ?,
                    error = '',
                    updated_at = ?
                WHERE platform = ? AND platform_id = ?
                """,
                (
                    title, title,
                    author, author,
                    description, description,
                    publish_time, publish_time,
                    duration, duration,
                    str(srt_path) if used_direct_subtitles else "",
                    str(srt_path) if used_direct_subtitles else "",
                    str(srt_path),
                    nv,
                    _now(),
                    platform,
                    platform_id,
                ),
            )
            conn.commit()

            note_outcome: dict = {}
            resolved_provider = _make_provider(cfg, provider)
            notes_count = _analyze_pending(
                conn,
                cfg,
                platform,
                limit=1,
                allow_update=False,
                provider=resolved_provider,
                only_ids=[platform_id],
                glossary=glossary,
                _outcome=note_outcome,
            )
            if _outcome is not None:
                _outcome.update(
                    {
                        "asr_failed": 0,
                        "note_failed": int(note_outcome.get("failed", 0)),
                        "aborted": bool(note_outcome.get("aborted", False)),
                    }
                )
            conn.commit()
        finally:
            conn.close()

    return {
        "platform": platform,
        "imported": int(is_new),
        "matched": 1,
        "titles": [title],
        "collected": 0,
        "transcribed": 1 if used_direct_media else 0,
        "notes": notes_count,
        "direct_subtitles": used_direct_subtitles,
        "direct_media": used_direct_media,
    }


def run_topics(cfg: Config, min_notes: int = 3) -> list[tuple[str, int]]:
    """统计 SQLite 中各标签命中笔记数，返回按降序排列的可汇总专题。"""
    with DatabaseMaintenanceLock(cfg.db_path, operation="topics", mode="shared"):
        conn = init_db(cfg.db_path)
        counts: dict[str, int] = {}
        try:
            for row in conn.execute("SELECT tags_json FROM items WHERE tags_json != '' AND tags_json != '[]'"):
                try:
                    tags = json.loads(row["tags_json"] or "[]")
                except Exception:
                    continue
                for t in tags:
                    t = str(t).lstrip("#").strip()
                    if t in ("视频知识库", "MOC", "专题汇总"):
                        continue
                    counts[t] = counts.get(t, 0) + 1
            result = [(t, c) for t, c in counts.items() if c >= min_notes]
            result.sort(key=lambda x: (-x[1], x[0]))
            return result
        finally:
            conn.close()


def run_search(cfg: Config, keyword: str | None = None, *, platform: str | None = None,
               category: str | None = None, tag: str | None = None, author: str | None = None) -> list[dict]:
    """按关键词/平台/分类/标签/作者检索知识库条目。"""
    with DatabaseMaintenanceLock(cfg.db_path, operation="search", mode="shared"):
        conn = init_db(cfg.db_path)
        try:
            q = "SELECT platform, platform_id, title, author, category, tags_json, asr_status, note_status, url FROM items WHERE 1=1"
            params: list = []
            if platform:
                q += " AND platform=?"
                params.append(platform)
            if category:
                q += " AND category=?"
                params.append(category)
            if author:
                q += " AND author LIKE ?"
                params.append(f"%{author}%")
            if keyword:
                q += " AND (title LIKE ? OR author LIKE ?)"
                params += [f"%{keyword}%", f"%{keyword}%"]
            if tag:
                q += " AND tags_json LIKE ?"
                params.append(f'%"{tag}"%')
            q += " ORDER BY platform, platform_id"
            return [dict(r) for r in conn.execute(q, params).fetchall()]
        finally:
            conn.close()


def run_show(cfg: Config, platform: str, platform_id: str) -> dict | None:
    """查看单条记录的元数据 + 笔记 AI 摘要预览。"""
    with DatabaseMaintenanceLock(cfg.db_path, operation="show", mode="shared"):
        conn = init_db(cfg.db_path)
        try:
            row = conn.execute("SELECT * FROM items WHERE platform=? AND platform_id=?", (platform, platform_id)).fetchone()
        finally:
            conn.close()
    if not row:
        return None
    d = dict(row)
    note_path = d.get("note_path") or ""
    if note_path:
        p = Path(note_path)
        path_ok, _ = validate_vault_note_target(cfg.vault_dir, p)
        if path_ok and p.exists() and p.is_file():
            text = p.read_text(encoding="utf-8", errors="ignore")
            m = re.search(r"<!-- AI-SYNC-START -->(.*?)<!-- AI-SYNC-END -->", text, re.DOTALL)
            d["note_preview"] = (m.group(1).strip() if m else text)[:1600]
        else:
            d["note_preview"] = ""
    else:
        d["note_preview"] = ""
    return d


def run_reanalyze(
    cfg: Config,
    platform: str,
    platform_id: str | None = None,
    provider=None,
    limit: int = 10,
    glossary=None,
    *,
    _outcome: dict | None = None,
) -> int:
    """受控重置目标条目的 note_status 并重新生成 AI 摘要（单条或按 limit 限制的前 N 条）；仅清理目标条目的旧分段缓存。"""
    if _outcome is not None:
        _outcome.update({"succeeded": 0, "failed": 0, "aborted": False})
    if limit <= 0:
        return 0
    cache_dir = cfg.archive_dir / "analysis_cache"
    with DatabaseMaintenanceLock(cfg.db_path, operation="reanalyze", mode="shared"):
        assert_no_incomplete_restore(cfg.db_path)
        provider = _make_provider(cfg, provider)
        conn = init_db(cfg.db_path)
        try:
            if platform_id is not None:
                row = conn.execute(
                    "SELECT platform_id FROM items WHERE platform=? AND platform_id=? AND asr_status='done'",
                    (platform, platform_id),
                ).fetchone()
                if row is None:
                    return 0
                target_ids = [platform_id]
                conn.execute(
                    "UPDATE items SET note_status='pending', error='', updated_at=? "
                    "WHERE platform=? AND platform_id=? AND asr_status='done'",
                    (_now(), platform, platform_id),
                )
            else:
                rows = conn.execute(
                    "SELECT platform_id FROM items WHERE platform=? AND asr_status='done' ORDER BY rowid LIMIT ?",
                    (platform, limit),
                ).fetchall()
                target_ids = [r["platform_id"] for r in rows]
                if not target_ids:
                    return 0
                ph = ",".join("?" for _ in target_ids)
                conn.execute(
                    f"UPDATE items SET note_status='pending', error='', updated_at=? "
                    f"WHERE platform=? AND platform_id IN ({ph})",
                    [_now(), platform, *target_ids],
                )
            conn.commit()
            for pid in target_ids:
                try:
                    clear_checkpoint(checkpoint_path(cache_dir, platform, pid))
                except OSError as e:
                    log.warning("reanalyze 清理旧缓存失败: %s/%s (%s)", platform, pid, e)
            return _analyze_pending(
                conn,
                cfg,
                platform,
                limit=len(target_ids),
                allow_update=True,
                provider=provider,
                only_ids=target_ids,
                glossary=glossary,
                _outcome=_outcome,
            )
        finally:
            conn.close()


def run_retry(cfg: Config, platform: str | None = None, stage: str = "all", limit: int = 10) -> int:
    """将失败条目重置为待处理（asr / note / all），清空旧 error。返回重置条数。"""
    total = 0
    with DatabaseMaintenanceLock(cfg.db_path, operation="retry", mode="shared"):
        conn = init_db(cfg.db_path)
        try:
            def _reset(col: str) -> None:
                nonlocal total
                q = (f"UPDATE items SET {col}='pending', error='', updated_at=? WHERE rowid IN "
                     f"(SELECT rowid FROM items WHERE {col}='failed'")
                params: list = [_now()]
                if platform:
                    q += " AND platform=?"
                    params.append(platform)
                q += " LIMIT ?)"
                params.append(limit)
                cur = conn.execute(q, params)
                total += cur.rowcount
                conn.commit()
            if stage in ("asr", "all"):
                _reset("asr_status")
            if stage in ("note", "all"):
                _reset("note_status")
            return total
        finally:
            conn.close()


def run_failures(cfg: Config) -> list[dict]:
    """列出失败记录（asr 失败 / 笔记失败 / 有错误信息）。"""
    with DatabaseMaintenanceLock(cfg.db_path, operation="failures", mode="shared"):
        conn = init_db(cfg.db_path)
        try:
            rows = conn.execute(
                "SELECT platform, platform_id, title, asr_status, note_status, error FROM items "
                "WHERE asr_status='failed' OR note_status='failed' OR error != '' ORDER BY platform, platform_id"
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def run_moc(cfg: Config, topic: str, *, min_notes: int = 3, provider=None) -> Path | None:
    provider = _make_provider(cfg, provider)
    notes = collect_topic_notes(cfg.vault_dir, topic, min_notes=min_notes)
    if not notes:
        return None

    moc_id = f"moc_{topic.strip().lower()}"
    identity_map = build_identity_map(cfg.vault_dir)
    existing = identity_map.get(("moc", moc_id), [])
    if len(existing) > 1:
        raise MocWriteSkippedError(
            f"MOC 身份冲突：发现 {len(existing)} 个同身份 MOC 笔记({moc_id})，已安全拒绝覆盖",
            reason="identity_conflict",
            path=existing[0],
            paths=existing,
        )
    if len(existing) == 1:
        moc_path = existing[0]
    else:
        moc_path = cfg.vault_dir / "99-专题汇总-MOC" / f"MOC-{sanitize_filename(topic)}系统化学习指南.md"

    moc_ok, moc_reason = validate_vault_note_target(cfg.vault_dir, moc_path)
    if not moc_ok:
        raise MocWriteSkippedError(
            f"MOC 目标路径不安全（{moc_reason}），已安全拒绝写入 ({moc_path})",
            reason="unsafe_note_path",
            path=moc_path,
        )

    # 付费 LLM 汇总前先做精确目标路径写入资格预检（manual_lock / 身份一致性 / AI-SYNC 标记）
    moc_elig = check_note_write_eligibility(
        moc_path,
        vault_dir=cfg.vault_dir,
        expected_platform="moc",
        expected_platform_id=moc_id,
        allow_update_ai_zone=True,
    )
    if moc_elig != "ok":
        raise MocWriteSkippedError(
            f"MOC {_skip_write_error_message(moc_elig)} ({moc_path})",
            reason=moc_elig,
            path=moc_path,
        )

    body = synthesize_moc(topic, notes, provider)
    write_result = write_note_safely(
        moc_path,
        frontmatter={
            "platform": "moc",
            "platform_id": moc_id,
            "title": f"{topic} 系统化学习指南（基于 {len(notes)} 条视频笔记汇总）",
            "author": "AI 专题整合",
            "source_type": "moc_synthesis",
            "collection": topic,
            "source_url": "",
            "publish_time": dt.date.today().isoformat(),
            "category": "专题汇总",
            "needs_visual": False,
            "tags": ["MOC", "专题汇总", topic],
        },
        ai_block_markdown=body,
        allow_update_ai_zone=True,
        vault_dir=cfg.vault_dir,
    )
    if write_result not in ("created", "updated_ai_zone"):
        raise MocWriteSkippedError(
            f"MOC {_skip_write_error_message(write_result)} ({moc_path})",
            reason=write_result,
            path=moc_path,
        )
    return moc_path


def run_list(cfg: Config, platform: str | None = None) -> list[dict]:
    with DatabaseMaintenanceLock(cfg.db_path, operation="list", mode="shared"):
        conn = init_db(cfg.db_path)
        try:
            if platform:
                rows = conn.execute(
                    "SELECT platform, platform_id, title, asr_status, note_status, category FROM items WHERE platform=? ORDER BY platform_id", (platform,)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT platform, platform_id, title, asr_status, note_status, category FROM items ORDER BY platform, platform_id"
                ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def run_backup(cfg: Config, *, output_path: Path | None = None, overwrite: bool = False) -> BackupResult:
    """执行 SQLite Online Backup（默认输出到 archive/backups）。"""
    return backup_database(
        cfg.db_path,
        dest_path=output_path,
        backups_dir=cfg.archive_dir / "backups",
        overwrite=overwrite,
    )


def run_verify_backup(backup_path: Path) -> BackupVerification:
    """校验 SQLite 备份文件完整性、SHA-256 与 Schema 兼容性。"""
    return verify_backup(backup_path)


def run_restore(cfg: Config, backup_path: Path, *, confirm: bool = False) -> RestoreResult:
    """验证并安全恢复 SQLite 数据库（confirm=False 时仅执行只读预检）。"""
    return restore_database(
        backup_path,
        cfg.db_path,
        safety_backup_dir=cfg.archive_dir / "backups",
        confirm=confirm,
    )


def run_recover_restore(cfg: Config) -> dict | None:
    """仅处理未完成的 Restore Journal（回滚至原状态或完成已验证收尾，绝不应用任何新备份）。"""
    return recover_incomplete_restore(cfg.db_path)


def run_selftest() -> str:
    with tempfile.TemporaryDirectory(prefix="peaktome_test_") as tmp:
        t = Path(tmp)
        test_db = t / "t.db"
        with DatabaseMaintenanceLock(test_db, operation="selftest", mode="shared"):
            conn = init_db(test_db)
            try:
                assert upsert_item(conn, {"platform": "youtube", "platform_id": "vid1", "title": "RAG"}) is True
                assert upsert_item(conn, {"platform": "youtube", "platform_id": "vid1", "title": "RAG"}) is False
                note = t / "n.md"
                fm = {"platform": "youtube", "platform_id": "vid1", "title": "RAG", "tags": ["RAG"]}
                assert write_note_safely(note, fm, "初始 AI 摘要", vault_dir=t) == "created"
                note.write_text(note.read_text(encoding="utf-8") + "\n我的手工批注\n", encoding="utf-8")
                assert write_note_safely(note, fm, "更新后 AI 摘要", allow_update_ai_zone=True, vault_dir=t) == "updated_ai_zone"
                assert "我的手工批注" in note.read_text(encoding="utf-8")
                note.write_text(note.read_text(encoding="utf-8").replace("manual_lock: false", "manual_lock: true"), encoding="utf-8")
                assert write_note_safely(note, fm, "试图覆盖", allow_update_ai_zone=True, vault_dir=t) == "skipped_locked"
            finally:
                conn.close()
    return "SELF-TEST PASSED: SQLite 去重、AI-SYNC 区块隔离与 manual_lock 防覆盖全部通过"
