# VideoKB 使用流程详解（AI 可读版）

> 本文件是项目唯一权威的使用与维护文档，供人阅读、也供 AI 智能体理解与优化。
> 项目工作名：VideoKB（Python 包名 `videokb`）· 多平台 AI 视频知识库。

---

## 1. 项目概述

**一句话**：把抖音 / YouTube / Bilibili 上的视频，自动转化为结构化的 Obsidian 学习笔记，并支持跨视频专题整合。

**核心能力**：
1. 多平台采集（抖音 / YouTube / Bilibili，可扩展）。
2. 视频 → 逐字稿（官方字幕优先，缺则 ASR 转写）。
3. 逐字稿 → AI 结构化笔记（一句话结论 / 核心观点 / 实操步骤与代码 / 延伸问题）。
4. 跨视频专题整合（MOC，逐条溯源）。
5. 本地优先：视频、逐字稿、笔记、数据库全部在本地，不依赖云服务。
6. 防覆盖：不覆盖用户手工批注。

**技术栈**：Python 3.11+，SQLite，OpenAI 兼容 API，yt-dlp（下载/字幕），videocaptioner（ASR），Obsidian（Markdown 知识库）。

---

## 2. 目录结构

```text
videokb/
├── README.md  README_EN.md          # 中英文项目介绍
├── LICENSE  CONTRIBUTING.md  CODE_OF_CONDUCT.md  SECURITY.md  CHANGELOG.md
├── .gitignore  .env.example         # .env.example 是占位符模板
├── pyproject.toml                   # 包元数据 + 依赖分组 + pytest 配置
├── .github/
│   ├── ISSUE_TEMPLATE/              # bug_report.yml / feature_request.yml
│   ├── PULL_REQUEST_TEMPLATE.md
│   └── workflows/ci.yml             # pytest + 敏感信息扫描
├── src/videokb/                     # 核心包
│   ├── __main__.py                  # python -m videokb 入口
│   ├── config.py                    # 配置加载（跨平台默认值）
│   ├── pipeline.py                  # 编排器 + 管理操作
│   ├── models/                      # 统一数据模型（enums.py / video.py）
│   ├── adapters/                    # 平台适配器（base/douyin/youtube/bilibili/example/_ytdlp）
│   ├── providers/                   # AI Provider（base/openai_compat/example）
│   ├── transcription/               # 转写（base/videocaptioner/strategy）
│   ├── ai/                          # 笔记生成 + MOC（prompts/notes/moc）
│   ├── knowledge/                   # Obsidian 防覆盖写入（obsidian.py）
│   ├── storage/                     # SQLite + 迁移（db.py/migrations.py）
│   ├── media/                       # yt-dlp 封装（ytdlp.py）
│   ├── ui/                          # CLI（cli.py）
│   └── utils/                       # 日志脱敏（log.py）
├── tests/                           # pytest 单元测试
├── docs/                            # 设计文档 + 本文档
└── scripts/                         # secret_scan.py（发布前扫描）
```

**本地部署目录（gitignore，不入仓库）**：`ObsidianVault/`（知识库）、`archive/`（逐字稿/媒体/数据库）、`tools/`（TikTokDownloader/ffmpeg）、`.env`（真实密钥）。

---

## 3. 环境与配置（.env）

**加载优先级**：显式传入的 .env > 当前目录 .env > 环境变量 > 内置默认值。

**全部配置项**（新旧变量名均支持，旧名括号内为兼容别名）：

| 变量 | 含义 | 默认值 |
|---|---|---|
| `VIDEOKB_DATA_DIR`（`DOUYIN_KB_ROOT`） | 数据根目录 | 按 OS（Windows: %LOCALAPPDATA%/videokb；macOS: ~/Library/Application Support/videokb；Linux: ~/.local/share/videokb） |
| `VIDEOKB_VAULT_DIR`（`OBSIDIAN_VAULT_DIR`） | Obsidian 知识库目录 | <data>/ObsidianVault |
| `VIDEOKB_ARCHIVE_DIR`（`DOUYIN_ARCHIVE_DIR`） | 归档目录（逐字稿/媒体） | <data>/archive |
| `VIDEOKB_DB_PATH`（`SYNC_DB_PATH`） | SQLite 库路径 | <archive>/sync_state.db |
| `AI_PROVIDER` | AI 供应商 | openai_compat |
| `LLM_API_KEY` | 模型 API Key（必填） | 无 |
| `LLM_BASE_URL` | API 地址 | https://api.deepseek.com/v1 |
| `LLM_MODEL` | 笔记模型 | deepseek-chat |
| `MOC_LLM_MODEL` | MOC 模型 | 同 LLM_MODEL |
| `ASR_ENGINE` | 转写引擎 | jianying |

**ASR 引擎可选值**（videocaptioner 1.4.2 CLI）：`bijian`（必剪云）、`jianying`（剪映云，免费、中英文）、`whisper-api`、`whisper-cpp`。**无 faster-whisper**。中英文走 jianying/bijian；其他语言走 whisper-api/whisper-cpp（带 `--language`）。

**抖音下载目录**（DouyinAdapter 读取）：环境变量 `TIKTOK_DOWNLOAD_DIR`（指向 TikTokDownloader 的 Volume 目录）。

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
        │
        ▼
AI 分析（generate_note 单视频 / synthesize_moc 专题）
        │
        ▼
Obsidian 笔记（防覆盖写入）
```

**状态机（两段式，断点续跑）**：
- `asr_status`：pending → done / failed
- `note_status`：pending → done / failed

**幂等去重**：`upsert_item` 按 (platform, platform_id) 主键；已存在只补全空字段、不重置状态、不重复插入。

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

主键 `(platform, platform_id)`。字段与 VideoRecord 对应，状态拆为 `asr_status` + `note_status`，标签存 `tags_json`（JSON 数组字符串）。

---

## 6. CLI 命令完整参考

**入口**：`python -m videokb <命令>`（需已 `pip install -e .` 或 PYTHONPATH 指向 src/）。Windows 本机可用 `run.bat <命令>` 等价替代（run.bat 为个人部署脚本，不入仓库）。

### 6.1 incremental —— 增量全流程
采集 → 下载 → 转写 → 生成笔记。**最常用命令。**

```bash
python -m videokb incremental --platform douyin --limit 25
python -m videokb incremental --platform youtube --limit 5
python -m videokb incremental --platform bilibili --limit 5
# 可选 --source <链接/目录>：指定采集源
# 可选 --update-ai-zone：允许刷新未加锁笔记的 AI 区块
```

输出：`增量完成：新增采集 X，转写 Y，生成笔记 Z`

### 6.2 import —— 手动导入链接（YouTube/Bilibili）
```bash
python -m videokb import "https://www.youtube.com/watch?v=xxx" --platform youtube
python -m videokb import "https://www.bilibili.com/video/BVxxx" --platform bilibili
```

### 6.3 list —— 列出条目
```bash
python -m videokb list
python -m videokb list --platform youtube
```

### 6.4 search —— 检索
```bash
python -m videokb search 记忆                       # 关键词（标题/作者）
python -m videokb search --platform youtube --category AI工具与Agent
python -m videokb search --tag RAG
python -m videokb search --author 阿泽
```

### 6.5 show —— 查看单条元数据 + AI 摘要预览
```bash
python -m videokb show 7704620780851563810 --platform douyin
```

### 6.6 reanalyze —— 重新生成 AI 摘要
```bash
python -m videokb reanalyze 7704620780851563810 --platform douyin   # 单条
python -m videokb reanalyze --platform douyin                        # 整平台（asr 已完成者）
```

### 6.7 failures —— 查看失败记录
```bash
python -m videokb failures
```

### 6.8 moc —— 跨视频专题汇总
```bash
python -m videokb moc 记忆 --min-notes 3
```

### 6.9 selftest / migrate
```bash
python -m videokb selftest      # 本地自检（不调用外部 API）
python -m videokb migrate       # 旧库迁移（videos → items，幂等，一次性）
```

---

## 7. 三平台使用流程

### 7.1 抖音（DouyinAdapter）
采集靠外部工具 TikTokDownloader（不 fork、不内置）。

1. 运行 TikTokDownloader，粘贴抖音 Cookie（存其本地 settings.json）。
2. 选择收藏夹/点赞，下载视频到 `TIKTOK_DOWNLOAD_DIR`。
3. 运行 `incremental --platform douyin`：本地扫描目录 → 解析文件名（日期-作者-标题-话题-19位ID）→ 转写 → 笔记。
4. 抖音无官方字幕，一律走 ASR。

**文件名格式**（解析依据）：`<YYYY-MM-DD HH.MM.SS>-视频-<作者>-<标题> #<话题>_<19位ID>.mp4`

### 7.2 YouTube（YouTubeAdapter）
基于 yt-dlp。

1. `import <链接> --platform youtube`（单视频或播放列表/频道）。
2. `incremental --platform youtube`：下载音频（bestaudio）→ 官方字幕（--write-subs/--write-auto-subs）→ 无字幕则 ASR → 笔记。
3. 公开内容无需登录；私人数据（订阅/历史/私人播放列表）需 OAuth/Cookie。

### 7.3 Bilibili（BilibiliAdapter）
基于 yt-dlp，与 YouTube 共用基类。

1. `import <链接> --platform bilibili`。
2. `incremental --platform bilibili`。
3. 公开视频/收藏夹/投稿无需登录；点赞/稍后再看/私人收藏夹需 Cookie；搜索接口有 412 风控（需 Cookie/WBI 签名），直链不受影响。

---

## 8. 专题汇总（MOC）机制

- **触发**：`moc <主题> --min-notes N`。扫描 vault 内命中主题关键词（文件名或正文前 2500 字）的笔记，命中数 ≥ min_notes 才生成。
- **上限**：最多取 max_notes=35 篇，每篇截前 3200 字。
- **输出**：`ObsidianVault/99-专题汇总-MOC/MOC-<主题>系统化学习指南.md`。
- **五段式结构**：一、核心概念与原理 → 二、主流方案与工具对比 → 三、工程落地步骤与关键参数 → 四、常见踩坑与避坑清单 → 五、进阶研究路线图。
- **严格溯源**：每条结论附 `[[原笔记名]]` 双链，不编造。

---

## 9. 防覆盖机制（数据安全核心）

- 每篇笔记含 YAML frontmatter 的 `manual_lock` 字段（false/true）。
- 正文分两块：`<!-- AI-SYNC-START -->...<!-- AI-SYNC-END -->` 内的 AI 区块，及外部的"我的批注与实践记录"人工区。
- **写入规则**（`write_note_safely`）：
  - 文件不存在 → 创建完整文档；
  - 存在且 manual_lock=true → 绝对跳过；
  - 存在且未开 --update-ai-zone → 跳过；
  - 开 --update-ai-zone 且未加锁 → 仅替换 AI-SYNC 区块，不碰 YAML 人工字段与批注区。
- 用户手工改动后把 manual_lock 改为 true 即永久锁定。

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

参考 `adapters/example.py` 与 `adapters/youtube.py`（yt-dlp 基类）。

### 10.2 AIProvider（新增模型供应商）
实现 `providers/base.py` 的 `AIProvider`，用 `@register_provider` 注册。需实现 `chat` 与 `structured_json`。参考 `providers/openai_compat.py`。

### 10.3 Transcriber（新增转写引擎）
实现 `transcription/base.py` 的 `Transcriber`，用 `@register_transcriber` 注册。

---

## 11. 测试与自检

- **单元测试**：`pytest -q`（23 个用例：模型/去重/迁移/防覆盖/适配器/转写/AI/检索）。
- **自检**：`python -m videokb selftest`（临时目录验证去重 + AI-SYNC 隔离 + manual_lock 防覆盖，不调 API）。
- **端到端**：三平台各用一条真实视频验证 collect→download→subtitle/ASR→note 全链路。

---

## 12. 安全与发布

- **敏感信息**：API Key / Cookie / Token / 密码 / 手机号 / 邮箱 / 个人视频逐字稿笔记数据库，一律不进仓库。
- **发布前扫描**：`python scripts/secret_scan.py`（尊重 .gitignore，只扫会被提交的文件；检测 sk-/AIza/gh token/AKIA/cookie 键/本地绝对路径）。
- **日志脱敏**：`utils/log.py` 的 `redact_secrets` 过滤敏感值。
- **许可证**：核心代码 MIT；TikTokDownloader（GPL-3.0）不内置；ffmpeg 二进制不分发。
- **CI**：`.github/workflows/ci.yml` 在 push/PR 跑 pytest + secret_scan。

---

## 13. 故障排查

| 现象 | 原因/解决 |
|---|---|
| `未注册的平台适配器` | platform 参数拼写错误（应为 douyin/youtube/bilibili） |
| `未配置 LLM_API_KEY` | .env 未填 LLM_API_KEY |
| `转写失败` | ASR 引擎不支持该语言；长视频可试 jianying（bijian 会 412） |
| `HTTP 412`（B站搜索） | 搜索接口风控，改用直链 import |
| 抖音作者名被截断（如"P"） | 文件名里作者含连字符的已知歧义，上游数据所致 |
| 控制台中文乱码 | 用 chcp 65001 或 PYTHONUTF8=1（run.bat 已设） |

---

## 14. 成本控制

- ASR（jianying/bijian）：免费。
- LLM：仅笔记生成与 MOC 调用付费；单条视频通常极低（几分钱级），MOC 稍高。
- 控制手段：`--limit N` 限制单次处理条数；`MOC_LLM_MODEL` 可换更便宜的模型。
