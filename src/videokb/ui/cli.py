"""命令行入口。"""
from __future__ import annotations

import argparse
import json
import sys

from videokb.config import load_config
from videokb.pipeline import (
    run_add,
    run_failures,
    run_import,
    run_incremental,
    run_list,
    run_moc,
    run_reanalyze,
    run_retry,
    run_search,
    run_selftest,
    run_show,
    run_topics,
)
from videokb.storage import migrate_old_videos


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="videokb", description="多平台 AI 视频知识库")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_inc = sub.add_parser("incremental", help="增量全流程：采集 → 转写 → AI 笔记")
    p_inc.add_argument("--platform", default="douyin", help="平台：douyin / youtube / bilibili")
    p_inc.add_argument("--limit", type=int, default=15, help="单次处理上限")
    p_inc.add_argument("--source", default=None, help="采集源（播放列表/频道链接，或抖音本地目录）")
    p_inc.add_argument("--update-ai-zone", action="store_true", help="允许刷新未加锁笔记的 AI 区块")

    p_imp = sub.add_parser("import", help="手动导入视频/列表链接（YouTube/Bilibili）")
    p_imp.add_argument("url")
    p_imp.add_argument("--platform", default="youtube", help="平台：youtube / bilibili")

    p_add = sub.add_parser("add", help="一键导入：自动识别平台并立即处理")
    p_add.add_argument("url")
    p_add.add_argument("--queue-only", action="store_true", help="仅入库，不立即处理")
    p_add.add_argument("--limit", type=int, default=10)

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
    sub.add_parser("migrate", help="旧库迁移（videos → items，幂等）")

    args = parser.parse_args(argv)
    cfg = load_config()

    if args.cmd == "selftest":
        print(run_selftest())
        return 0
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
            print(f"未找到：{args.platform} / {args.platform_id}")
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
        n = run_reanalyze(cfg, args.platform, platform_id=args.platform_id, limit=args.limit)
        print(f"重新生成完成：{n} 条")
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
        result = run_add(cfg, args.url, queue_only=args.queue_only, limit=args.limit)
        print(f"已导入 {result['imported']} 条（平台 {result['platform']}）；生成笔记 {result.get('notes', 0)} 篇")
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
        stats = run_incremental(cfg, platform=args.platform, source=args.source, limit=args.limit, allow_update=args.update_ai_zone)
        print(f"增量完成：新增采集 {stats['collected']}，转写 {stats['transcribed']}，生成笔记 {stats['notes']}")
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
