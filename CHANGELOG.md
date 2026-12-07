# Changelog

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.0.0/) 与[语义化版本](https://semver.org/lang/zh-CN/)。

## [Unreleased]

## [0.1.0] - 2026-12-07
### Added
- 模块化重构：单文件胶水脚本拆分为 10 个模块包（models/config/storage/adapters/providers/transcription/ai/knowledge/media/ui/utils）。
- 统一数据模型 `VideoRecord` + 多平台 `items` 表（以 platform + platform_id 为主键）。
- 三个平台适配器：抖音（TikTokDownloader 本地扫描）、YouTube / Bilibili（yt-dlp）。
- 转写层：官方字幕优先 → 已有 .srt → ASR 回退（bijian/jianying/whisper-api/whisper-cpp）。
- AI 处理层：单视频结构化笔记 + 跨视频 MOC 专题整合（严格溯源、来源双链）。
- 命令行：incremental / import / list / search / show / reanalyze / failures / moc / migrate / selftest。
- 防覆盖写入：`manual_lock` + `<!-- AI-SYNC-START/END -->` 区块隔离。
- pytest 单元测试（23 个）+ 三平台端到端验证。
- 跨平台配置（Windows / macOS / Linux，无硬编码盘符路径）。
