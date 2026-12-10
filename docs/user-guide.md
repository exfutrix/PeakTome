# PeakTome 使用流程详解

> 本文件面向用户与开发者，说明 **PeakTome**（本地优先视频知识引擎；为保持向后兼容，Python 包名、导入路径与 CLI 命令保留为 `peaktome`）的实际功能、数据边界、CLI 用法与维护方式。
> 配套文档：[README.md](../README.md) · [README_EN.md](../README_EN.md) · [architecture.md](architecture.md) · [SECURITY.md](../SECURITY.md)

---

## 1. 项目概述

**一句话**：把抖音 / YouTube / Bilibili 上的视频，自动转化为结构化的 Obsidian 学习笔记，并支持跨视频专题整合。

**核心能力**：
1. 多平台采集（抖音 / YouTube / Bilibili，可按接口扩展）。
2. 视频 → 逐字稿（官方字幕优先，已有 `.srt` 复用，缺则 ASR 转写；支持可选的内存态 SRT Glossary 术语纠偏）。
3. 逐字稿 → AI 结构化笔记（一句话结论 / 核心观点 / 实操步骤与代码 / 延伸问题；长视频自动分段 Map-Reduce 并支持断点恢复；YouTube / Bilibili 自动核验时间戳并生成 Obsidian 兼容深链接）。
4. 跨视频专题整合（MOC，无损读取完整笔记并在超预算时分批层级汇总，逐条溯源）。
5. 本地优先与诚实数据边界：视频、逐字稿、笔记与数据库**文件**均保存在本地；但**默认配置下**，转写音频会发往剪映云（`ASR_ENGINE=jianying`），逐字稿会发往所配置的 LLM API（`LLM_BASE_URL`）。如需纯离线运行，可配置 `ASR_ENGINE=whisper-cpp` + 本地 Ollama（详见第 12 节与 [SECURITY.md](../SECURITY.md)）。
6. 防覆盖与只读校验：`manual_lock` + AI-SYNC 区块隔离 + Windows 保留文件名保护，不覆盖用户手工批注；提供只读确定性 Note Validator 与只读 `peaktome doctor` 诊断。
7. SQLite 在线备份与安全恢复：内置 `backup` / `verify-backup` / `restore` / `recover-restore`。

**技术栈**：Python 3.11+、SQLite（WAL 模式）、OpenAI 兼容 API（`openai` + `json-repair` + `PyYAML`）、`yt-dlp`（可选下载/字幕）、`videocaptioner`（可选外部 CLI ASR，GPL-3.0）、Obsidian（Markdown 知识库）。

---

## 2. 目录结构

```text
PeakTome/
├── README.md  README_EN.md          # 中英文项目介绍
├── LICENSE  CONTRIBUTING.md  CODE_OF_CONDUCT.md  SECURITY.md  CHANGELOG.md
├── .gitignore  .env.example         # .env.example 是占位符模板
├── pyproject.toml                   # 包元数据 + 依赖分组 + pytest 配置
├── .github/
│   ├── ISSUE_TEMPLATE/              # bug_report.yml / feature_request.yml
│   ├── PULL_REQUEST_TEMPLATE.md
│   └── workflows/ci.yml             # 双平台 CI（Ubuntu + Windows × Python 3.11/3.12）
├── src/
│   └── peaktome/                     # 核心 Python 包（保持 peaktome 兼容命名）
│       ├── __main__.py              # python -m peaktome 入口
│       ├── config.py                # 配置加载（跨平台默认值）
│       ├── doctor.py                # 只读环境/配置/数据库/Obsidian 诊断
│       ├── pipeline.py              # 编排器 + 管理操作
│       ├── models/                  # 统一数据模型（enums.py / video.py）
│       ├── adapters/                # 平台适配器（base/douyin/youtube/bilibili/example/_ytdlp）
│       ├── providers/               # AI Provider（base/openai_compat/example）
│       ├── transcription/           # 转写（base/videocaptioner/strategy）+ 内存 SRT Glossary（glossary.py）
│       ├── ai/                      # 笔记生成 + 分段 Map-Reduce + Checkpoint（checkpoint.py）+ 时间戳（timestamps.py）+ MOC（moc.py）
│       ├── knowledge/               # Vault 安全边界（vault_scan.py）+ Obsidian 防覆盖写入（obsidian.py）+ 只读 Note Validator（validator.py）
│       ├── storage/                 # SQLite 持久化（db.py）+ 在线备份/安全恢复（backup.py）+ 迁移（migrations.py）
│       ├── media/                   # yt-dlp 封装（ytdlp.py）
│       ├── ui/                      # CLI（cli.py，19 个子命令）
│       └── utils/                   # 日志脱敏（log.py）+ 路径安全与保留名防护（paths.py）
├── tests/                           # pytest 自动化测试套件
├── docs/                            # 本文档 / architecture.md / release-plan.md
└── scripts/                         # secret_scan.py（发布前敏感信息扫描）
```

**本地部署目录（gitignore，不入仓库）**：`ObsidianVault/`（知识库）、`archive/`（逐字稿/媒体/数据库/备份）、`analysis_cache/`（分段 Checkpoint）、`tools/`（TikTokDownloader/ffmpeg）、`.env`（真实密钥）。

---

## 3. 环境与配置（.env）

**加载优先级**：系统环境变量 > 显式传入的 `.env` > 当前目录 `.env` > 内置默认值（`load_dotenv_file` 使用 `os.environ.setdefault`，不会覆盖已设置的系统环境变量）。

**常用配置项**（新旧变量名均支持，旧名括号内为兼容别名；完整列表见 [.env.example](../.env.example)）：

| 变量 | 含义 | 默认值 |
|---|---|---|
| `PEAKTOME_DATA_DIR`（`DOUYIN_KB_ROOT`） | 数据根目录 | 按 OS（Windows: `%LOCALAPPDATA%/peaktome`；macOS: `~/Library/Application Support/peaktome`；Linux: `~/.local/share/peaktome`） |
| `PEAKTOME_VAULT_DIR`（`OBSIDIAN_VAULT_DIR`） | Obsidian 知识库目录 | `<data>/ObsidianVault` |
| `PEAKTOME_ARCHIVE_DIR`（`DOUYIN_ARCHIVE_DIR`） | 归档目录（逐字稿/媒体/数据库/备份） | `<data>/archive` |
| `PEAKTOME_DB_PATH`（`SYNC_DB_PATH`） | SQLite 库路径 | `<archive>/sync_state.db` |
| `TIKTOK_DOWNLOAD_DIR` | 抖音本地下载目录（TikTokDownloader 输出路径） | `./tools/TikTokDownloader/Volume` |
| `AI_PROVIDER` | AI 供应商 | `openai_compat` |
| `LLM_API_KEY` | 模型 API Key（必填） | 无 |
| `LLM_BASE_URL` | API 地址 | `https://api.deepseek.com/v1` |
| `LLM_MODEL` | 笔记模型 | `deepseek-chat` |
| `MOC_LLM_MODEL` | MOC 模型 | 同 `LLM_MODEL` |
| `ASR_ENGINE` | 转写引擎 | `bijian` |
| `ASR_FALLBACK_ENGINES` | ASR 失败自动兜底序列（逗号分隔；`none` 关闭） | 自动内置兜底 |
| `NOTE_*` | 长视频分段 Map-Reduce 预算与成本护栏（见 `.env.example`） | 安全内置默认值 |

**ASR 引擎可选值**（通过外部 `videocaptioner` CLI 子进程调用）：`bijian`（必剪云）、`jianying`（剪映云，免费、中英文）、`whisper-api`、`whisper-cpp`。**无 faster-whisper**。中英文走 `jianying`/`bijian`；其他语言走 `whisper-api`/`whisper-cpp`（带 `--language`）。

---

## 4. 数据流与状态机

```text
平台适配器（collect 采集 / download 下载 / fetch_subtitles 字幕）
        │  统一 VideoRecord
        ▼
SQLite items 表（按 platform+platform_id 幂等去重）
        │
        ▼
下载（无本地媒体时）→ 转写（官方字幕 → 已有 .srt → ASR）
        │  （可选）内存态 SRT Glossary 术语纠偏
        ▼
AI 分析（generate_note 单视频 / 时间戳核验深链接 / synthesize_moc 专题）
        │
        ▼
Obsidian 笔记（防覆盖写入 + 只读 Note Validator）
```

**状态机（两段式，断点续跑）**：
- `asr_status`：`pending` → `done` / `failed`
- `note_status`：`pending` → `done` / `failed`

**幂等去重**：`upsert_item` 按 `(platform, platform_id)` 主键；已存在只补全空字段、不重置状态、不重复插入。媒体与逐字稿归档路径按稳定平台身份隔离，且 `audio_path` 与 `video_path` 严格区分。

---

## 5. 统一数据模型

### 5.1 VideoRecord 字段

```text
platform       平台枚举（douyin/youtube/bilibili）
platform_id    平台唯一 ID（抖音19位数字 / YT 11位 / B站 BV号）
title          标题
author         作者昵称
channel        频道/UP主标识
description    简介
url            原始链接
publish_time   发布时间
duration       时长（秒）
language       转写语言（ISO 639-1 或 auto）
source_type    来源（favorite/like/subscription/channel/search/manual）
collection_name 收藏夹/播放列表名
video_path     本地视频路径
subtitle_path  官方字幕路径
audio_path     音频路径
transcript_path 逐字稿路径
note_path      笔记路径
status         状态（pending/downloaded/transcribed/analyzed/failed）
category       一级分类
tags           标签列表
needs_visual   低口播密度标记（0/1）
error          失败原因
```

### 5.2 items 表（SQLite）

主键 `(platform, platform_id)`，Schema 版本 `user_version = 0`。字段与 `VideoRecord` 对应，状态拆为 `asr_status` + `note_status`，标签存 `tags_json`（JSON 数组字符串）。

---

## 6. CLI 命令完整参考（19 个子命令）

**入口**：`python -m peaktome <命令>`（或安装后直接 `peaktome <命令>`；未 editable 安装时需将 `PYTHONPATH` 指向 `src/`）。

### 6.1 incremental —— 增量全流程
采集 → 下载 → 转写 → 生成笔记。**最常用命令。**

```bash
python -m peaktome incremental --platform douyin --limit 25
python -m peaktome incremental --platform youtube --limit 5
python -m peaktome incremental --platform bilibili --limit 5
# 可选 --source <链接/目录>：指定采集源（YouTube/Bilibili 链接，或抖音本地目录）
# 可选 --update-ai-zone：允许刷新未加锁笔记的 AI 区块
```

输出：`增量完成：新增采集 X，转写 Y，生成笔记 Z`

### 6.2 import —— 手动导入链接（YouTube / Bilibili，仅入库）
```bash
python -m peaktome import "https://www.youtube.com/watch?v=dQw4w9WgXcQ" --platform youtube
python -m peaktome import "https://www.bilibili.com/video/BV1xx411c7mD" --platform bilibili
```

### 6.3 add —— 一键识别导入并处理（YouTube / Bilibili）
自动识别 YouTube / Bilibili 链接并导入处理（抖音不支持 URL 导入，需使用本地目录导入）。

```bash
python -m peaktome add "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
python -m peaktome add "https://www.bilibili.com/video/BV1xx411c7mD" --queue-only
python -m peaktome add "https://www.youtube.com/playlist?list=PL_EXAMPLE" --limit 5
```

### 6.4 list —— 列出条目
```bash
python -m peaktome list
python -m peaktome list --platform youtube
```

### 6.5 search —— 检索
```bash
python -m peaktome search 记忆                       # 关键词（标题/作者）
python -m peaktome search --platform youtube --category AI工具与Agent
python -m peaktome search --tag RAG
python -m peaktome search --author 示例作者
```

### 6.6 show —— 查看单条元数据 + AI 摘要预览
```bash
python -m peaktome show 7000000000000000001 --platform douyin
```

### 6.7 reanalyze —— 重新生成 AI 摘要
自动清理旧的长视频分段 Checkpoint 缓存并重新生成（默认 `--limit 10` 防止误操作刷爆余额）。

```bash
python -m peaktome reanalyze 7000000000000000001 --platform douyin   # 单条
python -m peaktome reanalyze --platform douyin --limit 5             # 整平台（asr 已完成者）
```

### 6.8 failures —— 查看失败记录
```bash
python -m peaktome failures
```

### 6.9 retry —— 重置失败记录为待处理
```bash
python -m peaktome retry
python -m peaktome retry --platform youtube --stage asr --limit 10
python -m peaktome retry --stage note --limit 5
```

### 6.10 topics —— 统计并推荐可汇总专题
```bash
python -m peaktome topics
python -m peaktome topics --min-notes 3
```

### 6.11 moc —— 跨视频专题汇总
```bash
python -m peaktome moc RAG --min-notes 3
```

### 6.12 backup —— 在线一致性备份
使用 SQLite Online Backup API 创建单文件备份与 `.meta.json`（默认不自动删旧备份）。

```bash
python -m peaktome backup
python -m peaktome backup --output /path/to/custom_backup.db --overwrite
```

### 6.13 verify-backup —— 只读校验备份
独立验证 SQLite 完整性、Schema 兼容性与 SHA-256。

```bash
python -m peaktome verify-backup archive/backups/sync_state_YYYYMMDD_HHMMSS.db
```

### 6.14 restore —— 预检或执行安全恢复
不传 `--yes` 仅执行只读预检，绝不修改正式数据库；传 `--yes` 时先建安全备份并写入 Restore Journal 再恢复。

```bash
python -m peaktome restore archive/backups/sync_state_YYYYMMDD_HHMMSS.db
python -m peaktome restore archive/backups/sync_state_YYYYMMDD_HHMMSS.db --yes
```

### 6.15 recover-restore —— 回滚或收尾未完成的恢复事务
若 `restore --yes` 中途异常中断，仅执行安全回滚或收尾清理（不应用任何新备份）。

```bash
python -m peaktome recover-restore
```

### 6.16 doctor —— 只读环境诊断
严格只读检查运行环境、配置、目录、SQLite（`mode=ro&immutable=1`）与 Obsidian 状态，不创建文件、不写 WAL/SHM、不读笔记正文、不输出密钥值。退出码：`0`（PASS/WARN）、`1`（FAIL）、`2`（UNKNOWN）。

```bash
python -m peaktome doctor
python -m peaktome doctor --json
```

### 6.17 selftest —— 本地自检
```bash
python -m peaktome selftest      # 本地自检（不调用外部 API）
```

### 6.18 migrate —— 旧库迁移
```bash
python -m peaktome migrate       # 旧库迁移（videos → items，幂等）
```

### 6.19 watch —— 常驻监听（剪贴板 + 本地接收口 / 控制台）
常驻监听：剪贴板 + 本地 `127.0.0.1:17865` 接收口与控制台。

```bash
python -m peaktome watch                      # 默认：剪贴板 + 本地 17865 接收口
python -m peaktome watch --interval 1.0       # 剪贴板轮询间隔（秒）
python -m peaktome watch --dry-run            # 只识别不处理
python -m peaktome watch --no-notify          # 关闭桌面通知
python -m peaktome watch --port 17865         # 本地 HTTP 接收口端口
python -m peaktome watch --no-server          # 不启动本地 HTTP 接收口
```

启动后：
- **控制台**：浏览器打开 http://127.0.0.1:17865，即可投递链接、看实时队列与日志、改配置、做维护（详见 6.20）。
- **浏览器插件**：仓库 `browser-extension/`，Chrome/Edge 开发者模式手动加载，可直投字幕/音频流，绕过 YouTube 机器人校验（详见 6.20）。

### 6.20 控制台与浏览器插件（`watch` 启动后可用）

**控制台（http://127.0.0.1:17865）**

| 板块 | 能做什么 |
|---|---|
| **总览与投递** | 顶部粘贴链接直接投递（抖音 / YouTube / Bilibili）；状态灯显示体检结果，点击可重新体检 |
| **实时队列与日志** | 实时看当前任务走到哪一步（拉流 → 提音频 → ASR → 生成笔记）；失败的任务点一下就能重试 |
| **配置中心** | 表单改 `.env`：LLM Key、模型、ASR 引擎、Obsidian Vault 路径、抖音同步目录；Key 只写不回显，保存时打码显示 |
| **状态与维护** | 按处理中 / 失败 / 已完成筛选视频，点击直达 Obsidian 笔记；一键备份、一键体检、同步抖音本地目录 |

控制台只绑定本机（127.0.0.1），修改配置、同步、重试等操作会校验 Host 与 Origin，防止别的网页跨站调用；状态灯使用缓存结果，不会在页面加载时同步跑全套 `doctor`。

**浏览器插件（`browser-extension/`）**

YouTube 经常对下载工具报 `Sign in to confirm you're not a bot`。插件走另一条路：你在浏览器里正常播放视频，插件把**现成字幕**直接发给本地服务；没有字幕的视频，插件把浏览器里正在播的**音频流**直投进来转写，全程不走 yt-dlp，也就不会触发机器人校验。

安装（Chrome / Edge，未上架应用商店，需手动加载）：

1. 打开 `chrome://extensions`（Edge 是 `edge://extensions`），打开右上角**开发者模式**。
2. 点**加载已解压的扩展程序**，选择仓库里的 `browser-extension/` 目录。
3. 先在终端启动 `peaktome watch`，再打开一个 YouTube / B 站 / 抖音 / TikTok 视频页，点插件图标 → **收进 PeakTome**。

插件只向 `http://127.0.0.1/*` 发请求，不上传任何数据到第三方。

---

## 7. 三平台使用流程

### 7.1 抖音（DouyinAdapter）
采集靠外部工具 TikTokDownloader（不 fork、不内置）。**抖音不支持 URL 直接导入。**

1. 运行 TikTokDownloader，配置本地抖音 Cookie（存其本地 `settings.json`）。
2. 选择收藏夹/点赞，下载视频到 `TIKTOK_DOWNLOAD_DIR`。
3. 运行 `incremental --platform douyin`：本地扫描目录 → 解析文件名（日期-作者-标题-话题-19位ID）→ 转写 → 笔记。
4. 抖音无官方字幕，一律走 ASR。

**文件名格式**（解析依据）：`<YYYY-MM-DD HH.MM.SS>-视频-<作者>-<标题> #<话题>_<19位ID>.mp4`

### 7.2 YouTube（YouTubeAdapter）
基于 `yt-dlp`。

1. `import <链接> --platform youtube`（或一键 `add <链接>`），支持单视频、公开播放列表与公开频道。
2. `incremental --platform youtube`：下载音频（`bestaudio`）→ 官方字幕（`--write-subs` / `--write-auto-subs`）→ 无字幕则 ASR → 笔记（自动生成经字幕核验的时间戳深链接）。
3. 公开内容无需登录；私人数据（订阅/历史/私人播放列表）需 OAuth/Cookie（当前未内置自动登录）。

### 7.3 Bilibili（BilibiliAdapter）
基于 `yt-dlp`，与 YouTube 共用基类。

1. `import <链接> --platform bilibili`（或一键 `add <链接>`）。
2. `incremental --platform bilibili`（自动生成经字幕核验的时间戳深链接，支持分P参数保留）。
3. 公开视频/公开列表无需登录；点赞/稍后再看/私人收藏夹需 Cookie（当前未内置自动登录）；搜索接口易受 412 风控，直链通常不受影响。

---

## 8. 专题汇总（MOC）、时间戳深链接与 SRT Glossary

### 8.1 专题汇总（MOC）
- **触发**：`moc <主题> --min-notes N`。优先匹配 Frontmatter `tags`（支持 PyYAML 解析与损坏 YAML 的正则兜底），再匹配文件名与完整笔记正文，命中数 ≥ `min_notes` 才生成。
- **篇数上限与无损正文汇总**：`collect_topic_notes()` 默认最多选取 `max_notes=35` 篇命中笔记（按标签 → 文件名 → 正文优先级排序）；对选中的每篇笔记均**无损读取完整正文**（去除 Frontmatter 与 AI-SYNC 标记，保留人工批注，不做固定字数截断），并在总输入超过估算 Token 预算（默认 48000 tokens）时自动分批提炼再层级合并，确保全部入选笔记均被纳入综合。
- **输出**：`ObsidianVault/99-专题汇总-MOC/MOC-<主题>系统化学习指南.md`。
- **五段式结构**：一、核心概念与原理 → 二、主流方案与工具对比 → 三、工程落地步骤与关键参数 → 四、常见踩坑与避坑清单 → 五、进阶研究路线图。
- **严格溯源**：每条结论附 `[[原笔记名]]` 双链，不编造。

### 8.2 可校验时间戳深链接（`peaktome.ai.timestamps`）
- 笔记生成后，若原始字幕文件（`.srt` / `.vtt`）可读，会按解析出的真实字幕区间 `[start_sec, end_sec]`（结合视频时长边界）核验 AI 笔记中的时间戳。
- 仅对通过核验且平台受支持（YouTube / Bilibili）的时间戳转换为 Obsidian 兼容的标准 Markdown 链接（如 `[01:25](https://www.youtube.com/watch?v=...&t=85s)`）。
- 跳过代码块、行内代码、已有链接、Obsidian 双链与 HTML 注释；严格幂等；抖音、MOC、未知平台与未通过核验的时间戳保持纯文本；原始 `.srt` 不被修改。

### 8.3 内存态 SRT 术语表（`peaktome.transcription.glossary`）
- 面向调用方/流水线提供可选 `SrtGlossary` 纠偏能力，修正 ASR 常见专业术语误识别（如 `Lang Chain` → `LangChain`）。
- 纯内存执行、确定性匹配（支持 `exact` / `word` / `literal`，无模糊匹配，单遍最长优先非重叠替换），字节级保留原字幕 BOM、换行符、序号、时间轴与 VTT 元数据，不写回 `.srt`，且不改变时间戳核验时间线。
- 启用有效规则时，自动将术语表指纹纳入长视频分段 Checkpoint 指纹（规则变更自动失效旧缓存）。
- **当前入口与边界**：仅通过 Python API 的 `glossary` 参数传入（`generate_note` / `run_incremental` / `run_add` / `run_reanalyze`）；**尚无 `--glossary` CLI 参数，尚无持久化配置或术语表文件加载器**。

---

## 9. 防覆盖机制与只读 Note Validator

- 每篇笔记含 YAML Frontmatter（`PyYAML` 安全序列化）与 `manual_lock` 字段（`false`/`true`）。
- 正文分两块：`<!-- AI-SYNC-START -->...<!-- AI-SYNC-END -->` 内的 AI 区块，及外部的“我的批注与实践记录”人工区。
- **Vault 扫描与目标边界**（`peaktome.knowledge.vault_scan`）：`build_identity_map`、`collect_topic_notes`、`validate_vault`、`run_show` 与写入前检查统一排除 Vault 内隐藏目录（`.trash`/`.obsidian`/`.git` 等），拒绝文件/目录符号链接与 Windows NTFS Junction（Python 3.12+），并阻止越出 Vault 根目录或历史不安全 `note_path` 的读写。
- **写入规则**（`write_note_safely(..., *, vault_dir: Path)`）：
  - **强制 `vault_dir` 契约**：调用方必须通过 keyword-only 参数 `vault_dir` 显式传入 Vault 根目录，省略或 `None`/空串将在任何文件操作前抛出 `TypeError`/`ValueError`；目标越界、位于隐藏目录或命中符号链接/NTFS Junction 时返回 `'skipped_unsafe_path'`；
  - 文件不存在 → 使用 `.md.tmp` 临时文件原子写入创建完整文档（含 Windows 保留设备名防护，含 `COM¹`–`COM³`、`LPT¹`–`LPT³`）；
  - 存在且 `manual_lock=true` → 绝对跳过（`'skipped_locked'`）；
  - 存在且未开 `--update-ai-zone` → 跳过（`'skipped_exists'`）；
  - 开 `--update-ai-zone` 且未加锁 → 先严格校验已有笔记 Frontmatter 身份（支持合法历史 `douyin_id`）与目标一致（不匹配返回 `'skipped_identity_mismatch'`，缺失/损坏/冲突返回 `'skipped_invalid_identity'`），再仅替换 AI-SYNC 区块，保留 YAML 人工字段与批注区；单视频与 MOC 流水线在付费 LLM 调用前即执行相同资格预检，跳过写入时保留 Checkpoint。
- **只读 Note Validator**（`peaktome.knowledge.validator`）：提供 `validate_note_text()`、`validate_note_file()` 与 `validate_vault()`，只读检测 Frontmatter 合法性、身份冲突与 AI-SYNC 标记完整性；`validate_vault()` 默认以 `managed_only` 模式扫描真实混合 Vault，自动跳过 `.obsidian` / `.trash` / `.git` 等隐藏目录，拒绝符号链接与越界路径。**当前入口与边界**：仅通过 Python API 使用，**尚无 `peaktome validate` CLI 子命令**。

---

## 10. 扩展接口

### 10.1 PlatformAdapter（新增平台）
实现 `adapters/base.py` 的 `PlatformAdapter`，用 `@register_adapter` 注册。需实现：

```python
extract_id(url) -> str                    # 链接 → 平台唯一 ID
fetch_metadata(platform_id) -> VideoRecord
collect(source, source_type) -> list[VideoRecord]
download(item, dest_dir) -> VideoRecord
fetch_subtitles(item, dest_dir) -> Path | None
```

参考 `src/peaktome/adapters/example.py` 与 `src/peaktome/adapters/youtube.py`（yt-dlp 基类）。

### 10.2 AIProvider（新增模型供应商）
实现 `providers/base.py` 的 `AIProvider`，用 `@register_provider` 注册。需实现 `chat` 与 `structured_json`。参考 `src/peaktome/providers/openai_compat.py` 与 `src/peaktome/providers/example.py`。

### 10.3 Transcriber（新增转写引擎）
实现 `transcription/base.py` 的 `Transcriber`，用 `@register_transcriber` 注册。参考 `src/peaktome/transcription/videocaptioner.py`。

---

## 11. 测试、自检与 CI

- **全量自动化测试**：`pytest -ra`（覆盖模型、去重、迁移、防覆盖、Windows 保留名、Provider `<think>` fail-closed 解析、长视频 Map-Reduce 与断点恢复、SQLite 备份与崩溃恢复、MOC 无损层级汇总、路径隔离、Note Validator、只读 `doctor`、时间戳深链接与 SRT Glossary；全部在隔离临时目录运行，不触碰真实个人数据或付费 API）。
- **内置自检**：`python -m peaktome selftest`（临时目录验证去重 + AI-SYNC 隔离 + `manual_lock` 防覆盖，不调 API）。
- **只读诊断**：`python -m peaktome doctor`（检查本机实际运行环境与数据库只读状态）。
- **双平台 CI**：`.github/workflows/ci.yml` 在 `push`（`main`）与 `pull_request` 上运行 `ubuntu-latest` 与 `windows-latest` × Python `3.11` / `3.12` 矩阵，依次执行 `pytest -ra`、`python -m peaktome selftest` 和 `python scripts/secret_scan.py`。

---

## 12. 安全、隐私与许可证

- **数据边界（默认配置）**：视频/音频/逐字稿/笔记/数据库文件存本机；`ASR_ENGINE=jianying/bijian` 会上传音频至云端转写；生成笔记与 MOC 会将逐字稿/笔记发送至 `LLM_BASE_URL` 所指 API。纯离线模式请切换 `ASR_ENGINE=whisper-cpp` + 本地 Ollama。
- **敏感信息**：API Key / Cookie / Token / 私钥 / 密码 / 手机号 / 邮箱 / 个人数据一律不得入库；`.gitignore` 已覆盖 `.env`、Cookie 文件、SQLite 及其 WAL/SHM/Journal、备份恢复锁与临时产物、`analysis_cache/`、媒体与字幕文件。
- **发布前扫描**：`python scripts/secret_scan.py`（尊重 `.gitignore`，检测常见 API Key、`gh*`/`github_pat_` Token、PEM 私钥头、Cookie/Token 键值与本地绝对路径）。
- **日志脱敏**：`utils/log.py` 的 `redact_secrets` 过滤敏感值。
- **许可证**：
  - 核心代码：**MIT**（`openai` Apache-2.0、`json-repair` MIT、`PyYAML` MIT）。
  - `yt-dlp`：Unlicense（可选 `[download]`）。
  - `videocaptioner`：**GPL-3.0**（可选 `[asr]`，仓库不内置、不分发源码或二进制，仅以独立外部 CLI 子进程调用，不在进程内 `import`）。
  - `TikTokDownloader`：GPL-3.0（外部工具，不内置、不分发）。
  - `ffmpeg`：LGPL/GPL（外部二进制，不分发，用户自行安装）。

---

## 13. 故障排查

| 现象 | 原因/解决 |
|---|---|
| `未注册的平台适配器` | `--platform` 参数拼写错误（应为 `douyin` / `youtube` / `bilibili`） |
| `未配置 LLM_API_KEY` | `.env` 未填 `LLM_API_KEY` |
| `抖音适配器暂不支持 URL 直接导入` | 请先用 TikTokDownloader 下载到本地目录后运行 `incremental --platform douyin` |
| `检测到未完成的恢复事务` | 上次 `restore --yes` 异常中断；关闭其他进程后运行 `python -m peaktome recover-restore` |
| `数据库维护锁冲突` / `无法获取独占访问` | 停止其他 PeakTome（`peaktome`）进程并关闭打开 `sync_state.db` 的外部 SQLite 工具 |
| `转写失败` | ASR 引擎不支持该语言或上游限流；长视频可试 `jianying` 或本地 `whisper-cpp` |
| `HTTP 412`（B 站搜索） | 搜索接口风控，改用直链 `import` / `add` |
| 抖音作者名被截断 | 文件名中作者昵称含连字符 `-` 的已知上游格式歧义 |
| 控制台中文乱码 | Windows 下设置 `PYTHONUTF8=1`、`PYTHONIOENCODING=utf-8` 或 `chcp 65001` |

---

## 14. 成本控制

- ASR（`jianying`/`bijian`）：免费云端转写（需留意隐私边界）；`whisper-cpp` 为纯本地免费。
- LLM：仅笔记生成与 MOC 调用付费；长视频分段通过 `NOTE_MAX_CHUNKS`、`NOTE_MAX_LLM_CALLS`、`NOTE_MAX_ESTIMATED_TOTAL_INPUT_TOKENS` 护栏控制成本上限。
- 控制手段：`--limit N` 限制单次处理条数；`MOC_LLM_MODEL` 可单独指定更经济的汇总模型。
