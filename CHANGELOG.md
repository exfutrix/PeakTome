# Changelog

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.0.0/) 与[语义化版本](https://semver.org/lang/zh-CN/)。

## [Unreleased]

### Changed
- README（中英）重写：控制台、浏览器插件与故障排查前置。

## [1.0.0] - 2026-12-10

### Added
- **本地 Web 控制台（SSE）**：`peaktome watch` 内置 `127.0.0.1:17865` 单页控制台，提供实时队列与脱敏日志（SSE 推送 + 心跳 + 断线重连）、链接投递、白名单配置中心（API Key 只写不回显）、按处理中/失败/已完成筛选与一键维护（体检 / 备份 / 抖音同步）；状态灯使用缓存结果，不在页面加载时同步跑全套 `doctor`。
- **浏览器扩展（`browser-extension/`）**：Chrome/Edge 手动加载；YouTube 有字幕时直投现成字幕，无字幕时捕获浏览器音频流直投转写，绕过 yt-dlp 机器人校验；兼容 YouTube SPA 导航与 `range` 分片参数清洗。
- **笔记回链与间隔复习**：新笔记确定性写入 Frontmatter `moc: "[[专题索引]]"`、正文 `专题：[[...]]` 与 `next_review`（生成日 + 7 天）；可选生成 `## 复习自测` 折叠问答（低密度视频自动省略）。
- **长视频分段 Map-Reduce 处理**：支持按字符与估算 Token 预算自动分段、逐段提炼与层级归约，内置成本护栏（`NOTE_*` 配置项）及可断点续跑的 Checkpoint 缓存。
- **SQLite 在线备份与安全恢复**：新增 `backup`、`verify-backup`、`restore`、`recover-restore` 四个子命令，基于 SQLite Online Backup API、跨平台内核文件锁（Windows `LockFileEx` / POSIX `flock`）、SHA-256 元数据校验、恢复前安全副本与 Restore Journal 实现崩溃可恢复的数据库运维。
- **更多管理 CLI 子命令**：补齐 `add`、`retry`、`topics`、`doctor` 及上述备份恢复命令，CLI 子命令扩展至 19 个。
- **只读确定性 Note Validator（`peaktome.knowledge.validator`）**：只读校验 Markdown Frontmatter、平台身份冲突与 AI-SYNC 区块边界；`validate_vault()` 默认以 `managed_only` 模式适配真实混合内容 Obsidian Vault，自动跳过隐藏目录（`.obsidian` / `.trash` / `.git` 等），拒绝符号链接与越界路径，并在 `manual_lock: true` 时对缺失 AI-SYNC 标记降级为 warning。
- **只读环境诊断（`peaktome doctor`）**：新增 `peaktome doctor [--json]`，只读检查运行环境、配置、目录、SQLite（`mode=ro&immutable=1`，先检 Restore Journal 与非空 WAL）和 Obsidian 状态，提供稳定退出码（`0`/`1`/`2`），绝不输出密钥/Token/Cookie 值。
- **可校验视频时间戳深链接（`peaktome.ai.timestamps`）**：基于真实解析的 SRT/VTT 字幕区间 `[start_sec, end_sec]` 核验时间戳，为 YouTube 与 Bilibili 生成 Obsidian 兼容跳转链接；不支持平台与未核验时间戳保持纯文本，跳过代码块与已有链接，严格幂等且不改写原始 `.srt`。
- **内存态 SRT 术语表（`peaktome.transcription.glossary`）**：新增确定性、非模糊、单遍最长优先非重叠匹配的纯内存术语纠偏（支持 `exact` / `word` / `literal`），字节级保留 BOM、换行符、字幕时间轴与 VTT 元数据，不落盘改写 `.srt`，并参与长视频 Checkpoint 指纹计算。
- **双平台 CI 矩阵**：`.github/workflows/ci.yml` 覆盖 `ubuntu-latest` 与 `windows-latest` × Python `3.11` / `3.12`，自动执行 `pytest -ra`、`python -m peaktome selftest` 与 `python scripts/secret_scan.py`。
- **Stage 0 端到端可靠性验证套件与 Stage 1 Early A/B/C 自动化测试**，全程在隔离临时目录运行，不触碰真实个人数据或外部付费 API。

### Fixed & Hardened
- **剪贴板 / 插件去重隔离**：剪贴板会话去重仅作用于剪贴板来源，`/api/ingest`（插件/控制台）显式投递不再被误跳过；仅跳过真正 `completed` 的任务，`failed` 任务可重新入队。
- **本地 HTTP 服务连接重置静默**：浏览器主动断开（如 Windows WinError 10053）不再打印 Traceback。
- **采集与 AI Provider 可靠性**：修复核心采集边界（明确抖音仅支持本地目录导入、拒绝抖音 URL 直传），加固 OpenAI 兼容 Provider 重试/超时逻辑，并对输出开头 `<think>...</think>` 推理块实施严格 fail-closed 剥离（阻断未闭合或畸形标签被 `json_repair` 误修复）。
- **Obsidian 防覆盖与写入安全**：改用 `PyYAML` 安全序列化 YAML Frontmatter，增强 BOM/CRLF 兼容、原子写入故障保护、平台身份映射与完整 Windows 保留设备名防护（含 `CON`/`PRN`/`AUX`/`NUL`、`COM1`–`COM9`、`LPT1`–`LPT9` 及上标 `COM¹`–`COM³`、`LPT¹`–`LPT³`）。
- **MOC 专题汇总可靠性**：修复损坏 YAML 笔记的标签正则兜底解析；移除静默的 2500/3200 字截断限制，改为无损读取完整笔记并在超出 Token 预算时自动分批层级汇总。
- **路径隔离与媒体字段分离**：按稳定平台身份隔离媒体与逐字稿归档路径；分离 `audio_path` 与 `video_path` 写入并补充只读审计辅助函数。
- **公开发布准备与安全加固**：扩展 `.gitignore`（覆盖 SQLite WAL/SHM/Journal、备份/恢复锁与临时产物、`analysis_cache/`、更多音频格式及常见 Cookie 文件），增强 `scripts/secret_scan.py`（新增 `github_pat_`、PEM 私钥头等检测），替换测试与文档中的公开抖音样例为纯合成占位符，并同步中英文文档与第三方许可证说明（核实 `videocaptioner` 为 GPL-3.0 外部 CLI 可选依赖）。
- **Stage 1 Early C.4 — Linux CI 备份并发测试竞态修复（`041d8bb`）**：使用 `backup_database(..., _sync_hook=...)` 在 `after_replace_backup_db` 建立确定性暂停点与跨平台管道握手，消除 `test_h25_t6_cleanup_concurrent_with_real_slow_backup_subprocess` 在高速磁盘下的时序竞态，实现 `ubuntu-latest` + `windows-latest` × Python `3.11` / `3.12` 四组双平台 CI 全绿。
- **PeakTome 品牌迁移与文档收口（`ae4d924`）**：对外品牌、仓库链接与克隆说明统一迁移为 **PeakTome**（`exfutrix/PeakTome`），明确保留 `peaktome` Python 包名、CLI 命令与环境变量向后兼容，并明示 Note Validator 与 SRT Glossary 当前为 Python API 入口。
- **Vault 扫描边界统一加固（`0f97d8b`）**：新增共享只读 `peaktome.knowledge.vault_scan` 模块，统一 `build_identity_map`、`collect_topic_notes`、`validate_vault`、`run_show` 与写入前校验，排除 Vault 内隐藏目录（`.trash`/`.obsidian`/`.git` 等）、跳过文件/目录符号链接与 Windows NTFS Junction（Python 3.12+），并对不安全的历史 `note_path` 执行 fail-closed 拦截。
- **Breaking Python API Change — `write_note_safely` 强制必填 `vault_dir`（`2ea1cf2`）**：`write_note_safely()` 的 `vault_dir` 变更为必填 keyword-only 参数（`*, vault_dir: Path`），省略或传入 `None`/空字符串将在任何目录创建或文件写入前抛出 `TypeError`/`ValueError`，不再退化为仅检叶子文件的弱校验；越界或隐藏目录目标统一返回 `'skipped_unsafe_path'`。
- **Stage 1 Early Batch 2.2 可靠性收口**：
  - Obsidian 原子写临时文件后缀由 `.md` 改为 `.md.tmp`（防止异常崩溃残留触发 `identity_conflict`）；刷新 AI-SYNC 区块前严格验证已有 Frontmatter 身份（兼容合法历史 `douyin_id`，拒绝缺失/损坏/冲突/跨视频覆写）；
  - `run_reanalyze` 严格按 `--limit` 或指定单 ID 受控重置状态与清理对应 Checkpoint，绝不影响无关条目；
  - 逐字稿文件缺失、空白或仅含时间轴/格式标记时 fail-closed 拒绝调用 LLM（新增 `EmptyTranscriptError`）；在单视频与 MOC 付费 LLM 调用前执行目标笔记写入资格预检（保留最终写入权威复检防御 TOCTOU，且跳过写入时保留 Checkpoint）；
  - `run_incremental` 在下载完成后立即 `commit` 释放 SQLite 写锁再进入 ASR，并在 `_analyze_pending` 与 `run_incremental` 写事务循环前 `.fetchall()` 物化查询游标；
  - 增强 `utils/log.py`（`redact_secrets`）覆盖 JSON 引号密钥、`Authorization: Bearer/Basic`、URL 凭据、GitHub/HuggingFace/Slack Token 与 PEM 私钥块；CLI 对可预期用户/Provider/可选依赖/文件系统/SQLite 错误输出脱敏提示并返回非零退出码（批量部分失败亦返回 `1`，绝不使用宽泛 `except Exception` 掩盖程序 Bug）。

## [0.1.0] - 2026-12-07
### Added
- 模块化重构：单文件胶水脚本拆分为 11 个模块包（`models`/`config`/`storage`/`adapters`/`providers`/`transcription`/`ai`/`knowledge`/`media`/`ui`/`utils`）。
- 统一数据模型 `VideoRecord` + 多平台 `items` 表（以 `(platform, platform_id)` 为主键）。
- 三个平台适配器：抖音（TikTokDownloader 本地扫描）、YouTube / Bilibili（`yt-dlp`）。
- 转写层：官方字幕优先 → 已有 `.srt` → ASR 回退（`bijian`/`jianying`/`whisper-api`/`whisper-cpp`）。
- AI 处理层：单视频结构化笔记 + 跨视频 MOC 专题整合（严格溯源、来源双链）。
- 初始命令行：`incremental` / `import` / `list` / `search` / `show` / `reanalyze` / `failures` / `moc` / `migrate` / `selftest`。
- 防覆盖写入：`manual_lock` + `<!-- AI-SYNC-START/END -->` 区块隔离。
- 初始 `pytest` 单元测试与跨平台配置（Windows / macOS / Linux，无硬编码盘符路径）。
