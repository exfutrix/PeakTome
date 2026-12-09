"""命令行入口。"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from peaktome.ai.checkpoint import CheckpointIOError
from peaktome.config import load_config
from peaktome.doctor import format_doctor_json, format_doctor_text, run_doctor
from peaktome.media.ytdlp import MediaDownloadError, MissingOptionalDependencyError
from peaktome.pipeline import (
    MocWriteSkippedError,
    run_add,
    run_backup,
    run_failures,
    run_import,
    run_incremental,
    run_list,
    run_moc,
    run_reanalyze,
    run_recover_restore,
    run_restore,
    run_retry,
    run_search,
    run_selftest,
    run_show,
    run_topics,
    run_verify_backup,
)
from peaktome.providers.base import ProviderError
from peaktome.storage import (
    BackupError,
    BackupMetadataError,
    RestoreError,
    migrate_old_videos,
)
from peaktome.utils.log import redact_secrets
from peaktome.watch import run_watch

_EXPECTED_CLI_ERRORS = (
    RestoreError,
    BackupError,
    BackupMetadataError,
    MocWriteSkippedError,
    ProviderError,
    CheckpointIOError,
    MediaDownloadError,
    MissingOptionalDependencyError,
    ValueError,
    OSError,
    sqlite3.Error,
)


def _print_cli_error(prefix: str, exc: BaseException) -> None:
    print(f"{prefix}：{redact_secrets(str(exc))}", file=sys.stderr)


def main(argv=None) -> int:
    # 入口启用行缓冲，确保 watch 等长驻命令的日志实时刷新（重定向/管道下也不显得卡死）
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(line_buffering=True)
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(prog="peaktome", description="PeakTome · 本地优先多平台 AI 视频知识引擎")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_inc = sub.add_parser("incremental", help="增量全流程：采集 → 转写 → AI 笔记")
    p_inc.add_argument("--platform", default="douyin", help="平台：douyin / youtube / bilibili")
    p_inc.add_argument("--limit", type=int, default=15, help="单次处理上限")
    p_inc.add_argument("--source", default=None, help="采集源（播放列表/频道链接，或抖音本地目录）")
    p_inc.add_argument("--update-ai-zone", action="store_true", help="允许刷新未加锁笔记的 AI 区块")

    p_imp = sub.add_parser("import", help="手动导入视频/列表链接（YouTube/Bilibili）")
    p_imp.add_argument("url")
    p_imp.add_argument("--platform", default="youtube", help="平台：youtube / bilibili")

    p_add = sub.add_parser("add", help="一键导入：自动识别 YouTube/Bilibili 链接并立即处理（抖音需本地目录导入）")
    p_add.add_argument("url")
    p_add.add_argument("--queue-only", action="store_true", help="仅入库，不立即处理")
    p_add.add_argument("--limit", type=int, default=10)

    p_watch = sub.add_parser("watch", help="监听系统剪贴板与本地 127.0.0.1 接收口，自动处理视频链接")
    p_watch.add_argument("--interval", type=float, default=1.0, help="剪贴板轮询间隔秒数（默认 1.0）")
    p_watch.add_argument("--dry-run", action="store_true", help="仅检测并打印链接，不执行下载与 LLM 调用")
    p_watch.add_argument("--no-notify", action="store_true", help="关闭桌面通知")
    p_watch.add_argument("--port", type=int, default=17865, help="本地 HTTP 接收口端口（仅绑定 127.0.0.1，默认 17865）")
    p_watch.add_argument("--no-server", action="store_true", help="关闭本地 HTTP 接收口，仅监听剪贴板")

    p_list = sub.add_parser("list", help="列出知识库条目")
    p_list.add_argument("--platform", default=None, help="按平台筛选")

    p_search = sub.add_parser("search", help="按关键词/平台/分类/标签/作者检索")
    p_search.add_argument("keyword", nargs="?", default=None)
    p_search.add_argument("--platform", default=None)
    p_search.add_argument("--category", default=None)
    p_search.add_argument("--tag", default=None)
    p_search.add_argument("--author", default=None)

    p_show = sub.add_parser("show", help="查看单条元数据 + AI 摘要预览")
    p_show.add_argument("platform_id")
    p_show.add_argument("--platform", default="douyin")

    p_re = sub.add_parser("reanalyze", help="重新生成 AI 摘要（可指定单条或整平台）")
    p_re.add_argument("platform_id", nargs="?", default=None)
    p_re.add_argument("--platform", default="douyin")
    p_re.add_argument("--limit", type=int, default=10, help="单次上限，防止误操作刷爆余额")

    sub.add_parser("failures", help="列出失败记录")
    p_retry = sub.add_parser("retry", help="将失败条目重置为待处理以便重试")
    p_retry.add_argument("--platform", default=None)
    p_retry.add_argument("--stage", default="all", choices=["asr", "note", "all"])
    p_retry.add_argument("--limit", type=int, default=10)
    p_moc = sub.add_parser("moc", help="跨视频专题汇总")
    p_moc.add_argument("topic")
    p_moc.add_argument("--min-notes", type=int, default=3)
    p_topics = sub.add_parser("topics", help="统计并推荐可汇总的专题")
    p_topics.add_argument("--min-notes", type=int, default=3)
    sub.add_parser("selftest", help="本地自检（不调用外部 API）")
    p_doc = sub.add_parser("doctor", help="只读诊断运行环境、配置、目录、SQLite 与 Obsidian 状态")
    p_doc.add_argument("--json", action="store_true", dest="as_json", help="以机器可读 JSON 格式输出诊断报告")
    sub.add_parser("migrate", help="旧库迁移（videos → items，幂等）")

    p_bak = sub.add_parser("backup", help="使用 SQLite Online Backup API 创建一致性数据库备份")
    p_bak.add_argument("--output", default=None, help="自定义备份路径（文件或目录；默认 archive/backups/）")
    p_bak.add_argument("--overwrite", action="store_true", help="允许覆盖指定目标文件")

    p_vfy = sub.add_parser("verify-backup", help="校验备份文件完整性、SHA-256 与 Schema 兼容性")
    p_vfy.add_argument("backup_path", help="待校验的 .db 备份文件路径")

    p_res = sub.add_parser("restore", help="从已验证备份恢复数据库（不传 --yes 仅执行预检）")
    p_res.add_argument("backup_path", help="待恢复的 .db 备份文件路径")
    p_res.add_argument("--yes", action="store_true", help="显式确认执行正式恢复（请先停止其他 PeakTome 进程并关闭外部 SQLite 工具）")

    sub.add_parser("recover-restore", help="仅回滚或收尾未完成的数据库恢复事务（不应用任何新备份）")

    args = parser.parse_args(argv)

    # selftest 不依赖用户 .env，必须在配置加载前可达
    if args.cmd == "selftest":
        print(run_selftest())
        return 0

    # doctor 在 .env 损坏/非 UTF-8/不可读时自动降级跳过 .env 加载，确保诊断始终可达
    if args.cmd == "doctor":
        try:
            cfg = load_config()
        except (OSError, ValueError):
            cfg = load_config(load_dotenv=False)
        report = run_doctor(cfg, env_file=Path.cwd() / ".env")
        print(format_doctor_json(report) if args.as_json else format_doctor_text(report))
        return report.exit_code

    try:
        cfg = load_config()
    except _EXPECTED_CLI_ERRORS as e:
        _print_cli_error("配置加载失败", e)
        return 1
    if args.cmd == "backup":
        try:
            res = run_backup(cfg, output_path=Path(args.output) if args.output else None, overwrite=args.overwrite)
        except BackupMetadataError as e:
            _print_cli_error("警告", e)
            return 1
        except (BackupError, RestoreError, OSError, sqlite3.Error) as e:
            _print_cli_error("备份失败", e)
            return 1
        print(
            f"备份成功：{res.backup_path}\n"
            f"元数据：{res.meta_path}\n"
            f"记录数：{res.item_count} | SHA-256：{res.sha256[:16]}... | integrity_check：ok"
        )
        return 0
    if args.cmd == "verify-backup":
        try:
            ver = run_verify_backup(Path(args.backup_path))
        except (BackupError, OSError, sqlite3.Error) as e:
            _print_cli_error("校验失败", e)
            return 1
        meta_note = "已通过 SHA-256 校验" if ver.metadata_verified else "未找到 .meta.json（仅通过 SQLite 完整性与 Schema 校验）"
        print(
            f"校验通过：{ver.backup_path}\n"
            f"记录数：{ver.item_count} | user_version：{ver.user_version} | SHA-256：{ver.sha256[:16]}... | {meta_note}"
        )
        return 0
    if args.cmd == "restore":
        try:
            res = run_restore(cfg, Path(args.backup_path), confirm=args.yes)
        except (BackupError, RestoreError, OSError, sqlite3.Error) as e:
            _print_cli_error("恢复中止", e)
            return 1
        if not res.applied:
            print(
                f"恢复预检通过（未修改正式数据库）：{res.backup_path}\n"
                f"预计恢复记录数：{res.verified_item_count} | SHA-256：{res.sha256[:16]}...\n"
                f"确认执行恢复请追加 --yes 参数，并先停止其他正在运行的 PeakTome 进程。"
            )
            return 0
        print(
            f"恢复成功：{res.target_db_path}\n"
            f"已验证记录数：{res.verified_item_count} | 恢复前安全备份：{res.safety_backup_path or '无（原库不存在）'}\n"
            f"提示：ObsidianVault 现有笔记未被改动；后续增量同步将通过身份映射保护已有笔记。"
        )
        return 0
    if args.cmd == "recover-restore":
        try:
            rec = run_recover_restore(cfg)
        except (RestoreError, OSError, sqlite3.Error) as e:
            _print_cli_error("回滚中止", e)
            return 1
        if rec is None:
            print(f"未检测到未完成的恢复事务（无需回滚）：{cfg.db_path}")
            return 0
        action = rec.get("action")
        prev_stage = rec.get("previous_stage", "unknown")
        if action == "finalized_cleanup":
            print(
                f"已完成已验证恢复事务的收尾清理：{cfg.db_path}\n"
                f"原中断阶段：{prev_stage} | Restore Journal 已清理。"
            )
            return 0
        print(
            f"恢复事务已安全回滚至原数据库：{cfg.db_path}\n"
            f"原中断阶段：{prev_stage} | 原库完整性与 Schema 校验已通过，Restore Journal 已清理。"
        )
        return 0
    try:
        if args.cmd == "migrate":
            n = migrate_old_videos(cfg.db_path, cfg.db_path)
            print(f"迁移完成：处理 {n} 条记录（videos → items，幂等）")
            return 0
        if args.cmd == "list":
            for row in run_list(cfg, platform=args.platform):
                print(f"{row['platform']:8s} {row['platform_id']:20s} {row['asr_status']:9s} {row['note_status']:9s} {row['category'] or '-':12s} {row['title'][:40]}")
            return 0
        if args.cmd == "search":
            rows = run_search(cfg, args.keyword, platform=args.platform, category=args.category, tag=args.tag, author=args.author)
            print(f"命中 {len(rows)} 条：")
            for row in rows:
                print(f"{row['platform']:8s} {row['platform_id']:20s} {row['category'] or '-':12s} {row['author'][:12]:12s} {row['title'][:36]}")
            return 0
        if args.cmd == "show":
            d = run_show(cfg, args.platform, args.platform_id)
            if d is None:
                print(f"未找到：{args.platform} / {args.platform_id}", file=sys.stderr)
                return 1
            print(json.dumps({
                "platform": d["platform"], "platform_id": d["platform_id"],
                "title": d["title"], "author": d["author"],
                "category": d["category"], "tags": d.get("tags_json"),
                "url": d.get("url"), "publish_time": d.get("publish_time"),
                "asr_status": d["asr_status"], "note_status": d["note_status"],
                "transcript_path": d.get("transcript_path"), "note_path": d.get("note_path"),
            }, ensure_ascii=False, indent=2))
            if d.get("note_preview"):
                print("\n--- AI 摘要预览 ---")
                print(d["note_preview"])
            return 0
        if args.cmd == "reanalyze":
            outcome: dict = {}
            n = run_reanalyze(cfg, args.platform, platform_id=args.platform_id, limit=args.limit, _outcome=outcome)
            print(f"重新生成完成：{n} 条")
            if outcome.get("failed", 0) > 0 or outcome.get("aborted"):
                print(
                    f"警告：重新生成存在失败任务（失败 {outcome.get('failed', 0)} 条），请运行 peaktome failures 查看详情。",
                    file=sys.stderr,
                )
                return 1
            return 0
        if args.cmd == "retry":
            n = run_retry(cfg, platform=args.platform, stage=args.stage, limit=args.limit)
            print(f"已重置 {n} 条失败记录为待处理。")
            return 0
        if args.cmd == "failures":
            rows = run_failures(cfg)
            if not rows:
                print("无失败记录。")
            for row in rows:
                print(f"{row['platform']:8s} {row['platform_id']:20s} asr={row['asr_status']:9s} note={row['note_status']:9s} {row['error'][:60]}")
            return 0
        if args.cmd == "import":
            n = run_import(cfg, args.platform, args.url)
            print(f"导入完成：新增 {n} 条")
            return 0
        if args.cmd == "add":
            add_outcome: dict = {}
            result = run_add(cfg, args.url, queue_only=args.queue_only, limit=args.limit, _outcome=add_outcome)
            matched = result.get("matched", result["imported"])
            dup_note = f"（已存在 {matched - result['imported']} 条）" if matched > result["imported"] else ""
            print(f"已导入 {result['imported']} 条{dup_note}（平台 {result['platform']}）；生成笔记 {result.get('notes', 0)} 篇")
            if add_outcome.get("asr_failed", 0) > 0 or add_outcome.get("note_failed", 0) > 0 or add_outcome.get("aborted"):
                print(
                    f"警告：导入处理存在失败任务（转写失败 {add_outcome.get('asr_failed', 0)}，笔记失败 {add_outcome.get('note_failed', 0)}），请运行 peaktome failures 查看详情。",
                    file=sys.stderr,
                )
                return 1
            return 0
        if args.cmd == "watch":
            run_watch(
                cfg,
                interval=args.interval,
                dry_run=args.dry_run,
                notify=not args.no_notify,
                port=args.port,
                enable_server=not args.no_server,
            )
            return 0
        if args.cmd == "topics":
            rows = run_topics(cfg, min_notes=args.min_notes)
            if not rows:
                print("暂无达到阈值的专题。")
            for t, c in rows:
                print(f"{c:3d} 篇  {t}")
            return 0
        if args.cmd == "moc":
            path = run_moc(cfg, args.topic, min_notes=args.min_notes)
            if path is None:
                print(f"命中主题 [{args.topic}] 的笔记不足 {args.min_notes} 篇，未生成 MOC。")
            else:
                print(f"MOC 已生成：{path}")
            return 0
        if args.cmd == "incremental":
            inc_outcome: dict = {}
            stats = run_incremental(
                cfg,
                platform=args.platform,
                source=args.source,
                limit=args.limit,
                allow_update=args.update_ai_zone,
                _outcome=inc_outcome,
            )
            print(f"增量完成：新增采集 {stats['collected']}，转写 {stats['transcribed']}，生成笔记 {stats['notes']}")
            if inc_outcome.get("asr_failed", 0) > 0 or inc_outcome.get("note_failed", 0) > 0 or inc_outcome.get("aborted"):
                print(
                    f"警告：增量处理存在失败任务（转写失败 {inc_outcome.get('asr_failed', 0)}，笔记失败 {inc_outcome.get('note_failed', 0)}），请运行 peaktome failures 查看详情。",
                    file=sys.stderr,
                )
                return 1
            return 0
    except RestoreError as e:
        _print_cli_error("操作被拒绝", e)
        return 1
    except _EXPECTED_CLI_ERRORS as e:
        _print_cli_error("执行失败", e)
        return 1
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
