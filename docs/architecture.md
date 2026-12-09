# PeakTome 架构说明

> **适用版本**：v0.1.x（反映当前已落地代码实现，并对未实现的后续规划模块做出明确标注；产品品牌为 **PeakTome**，Python 包名与 CLI 命令保留为 `peaktome` 以维持向后兼容）
> **配套文档**：[README.md](../README.md) · [user-guide.md](user-guide.md) · [release-plan.md](release-plan.md) · [SECURITY.md](../SECURITY.md)

---

## 1. 设计原则

| 原则 | 在当前实现中的落地 |
|---|---|
| **Local-first 本地优先** | 媒体、逐字稿、Markdown 笔记与 SQLite 状态库默认存本地目录（通过 Python 标准库 `os.environ` / `Path.home()` 推导跨平台默认路径，可由 `.env` 覆盖）；默认 ASR/LLM 使用云端 API，可切换 `whisper-cpp` + 本地 Ollama 实现纯离线 |
| **Modular 模块化** | 平台采集、转写、AI 分析、知识库写入与 SQLite 存储清晰分层，均支持独立单元测试 |
| **Extensibility 可扩展** | 统一 `PlatformAdapter` / `AIProvider` / `Transcriber` 抽象基类 + 装饰器注册机制 |
| **Reliability & Safety 可靠优先** | 原子写入、`manual_lock` + AI-SYNC 隔离、Windows 保留设备名防护、Provider `<think>` fail-closed 解析、SQLite Online Backup + Restore Journal、只读 `Note Validator` 与 `doctor` |
| **Simplicity 避免过度设计** | 单进程 Python + SQLite + 本地文件系统 + CLI 为核心；不引入多租户、微服务、消息队列或重型依赖 |

---

## 2. 总体架构与数据流

```text
                        ┌──────────────────────────────────────────────┐
                        │  CLI 入口（src/peaktome/ui/cli.py，18 个子命令）│
                        │  incremental / import / add / list / search  │
                        │  show / reanalyze / failures / retry         │
                        │  topics / moc / backup / verify-backup       │
                        │  restore / recover-restore / migrate         │
                        │  doctor / selftest                           │
                        └────────────────────┬─────────────────────────┘
                                             │
┌────────────────────────────┐  ┌────────────▼────────────┐
│  Platform Adapters（采集层） │  │  Pipeline 编排器         │
│  ┌──────────────────────┐  │  │  （src/peaktome/pipeline）│
│  │ DouyinAdapter        │──┼──▶  collect → download     │
│  │  (本地目录扫描)        │  │  │  → subtitle / ASR      │
│  │ YouTubeAdapter       │  │  │  → (可选) SRT Glossary   │
│  │  (yt-dlp)            │  │  │  → AI 笔记 / 时间戳核验   │
│  │ BilibiliAdapter      │  │  │  → Obsidian 防覆盖写入    │
│  │  (yt-dlp)            │  │  └────────────┬────────────┘
│  │ ExampleAdapter(模板)  │  │               │ 统一 VideoRecord
│  └──────────────────────┘  │               ▼
└────────────────────────────┘  ┌──────────────────────────────┐
                                │  存储与只读诊断 / 校验         │
                                │  SQLite items（WAL + Backup） │
                                │  ObsidianVault（Markdown）    │
                                │  Note Validator / doctor     │
                                └──────────────────────────────┘
```

**核心约束**：采集层（`adapters/`）与公共处理流水线之间只通过统一 `VideoRecord` 数据模型交接，平台特有解析细节不泄漏进公共层。

---

## 3. 模块现状与未来规划对照

| 模块 / 能力 | 路径 | 当前状态 | 说明 |
|---|---|---|---|
| Platform Adapters | `src/peaktome/adapters/` | **已实现** | `douyin`（本地目录扫描）、`youtube` / `bilibili`（`yt-dlp`）+ `example.py` |
| Media Download | `src/peaktome/media/` | **已实现** | `yt-dlp` 下载与字幕拉取封装 |
| Transcription & Glossary | `src/peaktome/transcription/` | **已实现** | 官方字幕优先 → 已有 `.srt` → `videocaptioner` 外部 CLI 子进程；`glossary.py` 提供确定性纯内存 SRT 术语纠偏（仅 Python API，尚无 `--glossary` CLI） |
| AI Providers | `src/peaktome/providers/` | **已实现** | `openai_compat.py`（基于 `openai` SDK + 标准库退避重试 + `json-repair` + 前导 `<think>` fail-closed 解析）+ `example.py` |
| AI Notes / Map-Reduce / Timestamps / MOC | `src/peaktome/ai/` | **已实现** | 单视频结构化笔记（空/无效逐字稿 fail-closed）、长视频分段 Map-Reduce 与断点恢复（`checkpoint.py`）、经字幕核验的时间戳深链接（`timestamps.py`）、无损预算分批 MOC（`moc.py`） |
| Knowledge, Vault Boundary & Validator | `src/peaktome/knowledge/` | **已实现** | `vault_scan.py`（共享只读 Vault 扫描与边界校验，排除隐藏目录、符号链接与 Windows NTFS Junction）、`obsidian.py`（PyYAML 安全序列化、强制 `vault_dir` 契约、`manual_lock` + AI-SYNC 隔离 + 身份一致校验、`.md.tmp` 原子写入与写入资格预检）、`validator.py`（只读确定性校验，仅 Python API，尚无 `peaktome validate` CLI） |
| Storage & Backup/Restore | `src/peaktome/storage/` | **已实现** | `db.py`（`items` 表、WAL、路径与音视频分离）、`backup.py`（Online Backup + 内核锁 + Restore Journal）、`migrations.py`（`videos` → `items` 幂等迁移） |
| Read-Only Doctor | `src/peaktome/doctor.py` | **已实现** | 23 项只读检查（环境/配置/目录/SQLite `immutable=1`/Obsidian），退出码 `0`/`1`/`2` |
| CLI | `src/peaktome/ui/cli.py` | **已实现** | 18 个子命令（`argparse`），可预期错误脱敏输出到 `stderr` 且返回非零退出码（批量部分失败亦返回 `1`） |
| 日志脱敏与路径工具 | `src/peaktome/utils/` | **已实现** | `log.py`（API Key / JSON 引号凭据 / Bearer / URL 凭据 / PEM / Cookie 脱敏）、`paths.py`（路径隔离与 Windows 保留设备名防护） |
| OCR / 关键帧视觉分析 | — | **未来规划（暂未实现）** | 拟在后续阶段按需引入，不提前增加重依赖 |
| 全文/向量检索（FTS/Vector） | — | **未来规划（暂未实现）** | 当前已提供 SQLite `search` 关键词/分类/标签/作者检索 |
| Web UI / 第三方导出集成 | — | **未来规划（暂未实现）** | 当前以 CLI + Obsidian Markdown 为稳定交付面 |
| 多租户 / 微服务 / 消息队列 | — | **明确不做** | 与 Local-First 单机定位不符 |

---

## 4. 仓库目录结构

```text
PeakTome/
├── README.md  README_EN.md
├── LICENSE  CONTRIBUTING.md  CODE_OF_CONDUCT.md  SECURITY.md  CHANGELOG.md
├── .gitignore  .env.example  pyproject.toml
├── .github/
│   ├── ISSUE_TEMPLATE/           # bug_report.yml / feature_request.yml
│   ├── PULL_REQUEST_TEMPLATE.md
│   └── workflows/ci.yml          # Ubuntu + Windows × Python 3.11 / 3.12
├── src/
│   └── peaktome/                  # 核心 Python 包（保留 peaktome 兼容命名）
│       ├── __main__.py
│       ├── config.py             # 跨平台默认目录 + .env 加载（无 platformdirs 依赖）
│       ├── doctor.py             # 只读诊断
│       ├── pipeline.py           # 编排与管理命令实现
│       ├── models/               # enums.py / video.py
│       ├── adapters/             # base.py / douyin.py / youtube.py / bilibili.py / _ytdlp.py / example.py
│       ├── providers/            # base.py / openai_compat.py / example.py
│       ├── media/                # ytdlp.py
│       ├── transcription/        # base.py / videocaptioner.py / strategy.py / glossary.py
│       ├── ai/                   # prompts.py / chunking.py / checkpoint.py / notes.py / timestamps.py / moc.py
│       ├── knowledge/            # vault_scan.py / obsidian.py / validator.py
│       ├── storage/              # db.py / backup.py / migrations.py
│       ├── ui/                   # cli.py
│       └── utils/                # log.py / paths.py
├── tests/                        # pytest 单元测试与集成验证套件
├── docs/                         # user-guide.md / architecture.md / release-plan.md
└── scripts/                      # secret_scan.py
```

---

## 5. 数据模型与 SQLite Schema

### 5.1 核心枚举与 `VideoRecord`

- `Platform`：`douyin`、`youtube`、`bilibili`（见 `src/peaktome/models/enums.py`）
- `SourceType`：`favorite`、`like`、`subscription`、`channel`、`search`、`manual`
- `VideoRecord`：统一承载平台身份、元数据、音视频/字幕/逐字稿/笔记路径、分类与标签（见 `src/peaktome/models/video.py`）

### 5.2 SQLite `items` 表（`user_version = 0`）

主表位于 `src/peaktome/storage/db.py`，以 `(platform, platform_id)` 为复合主键，采用两段式独立状态列：

- `asr_status`（`pending` / `done` / `failed`）
- `note_status`（`pending` / `done` / `failed`）

并区分 `video_path`、`audio_path`、`subtitle_path`、`transcript_path`、`note_path`、`tags_json`、`needs_visual`、`error` 等列。

**旧库迁移（`src/peaktome/storage/migrations.py`）**：`migrate_old_videos()` 受维护锁与 Restore Journal 守卫保护，从旧 `videos` 表按 `platform='douyin', platform_id=aweme_id` 幂等迁入 `items` 表，同时分离误混入的纯音频路径到 `audio_path`（不破坏原表）。

---

## 6. 核心子系统实现要点

### 6.1 平台适配器（`adapters/`）
- **DouyinAdapter**：不直连抖音下载接口，仅扫描 `TIKTOK_DOWNLOAD_DIR` 本地目录中由 TikTokDownloader 下载的媒体文件，解析富文件名中的时间、作者、标题、话题与 19 位作品 ID；对传入 URL 显式报错提示边界。
- **YouTubeAdapter / BilibiliAdapter**：共享 `_ytdlp.py` 封装，支持公开单视频与公开列表 URL 导入、音频下载与官方字幕拉取。

### 6.2 AI Provider（`providers/openai_compat.py`）
- 基于官方 `openai` SDK（核心仅依赖 `openai`、`json-repair`、`PyYAML`，无 `tenacity` 等重依赖），使用标准库退避重试与超时控制。
- 在 `chat()` 与 `structured_json()` 中执行确定性前导 `<think>...</think>` 剥离：仅剥离明确位于响应开头的完整推理块，不误删正文中的 `<think>`，对未闭合或畸形前导标签严格 fail-closed 抛出 `ProviderSchemaError`，防止 `json_repair` 从截断推理内容伪造 JSON。

### 6.3 笔记生成、时间戳深链接与 SRT Glossary（`ai/`、`transcription/glossary.py`）
- **长视频 Map-Reduce**：短逐字稿直出；超长逐字稿按字符与估算 Token 预算切块，逐段提炼、层级归约，Checkpoint 按输入指纹落盘，异常中断可续跑。
- **时间戳核验（`ai/timestamps.py`）**：解析 `.srt`/`.vtt` 字幕区间，仅将通过真实区间校验的 YouTube / Bilibili 时间戳转为 Obsidian 兼容链接，词法扫描避开代码块与已有链接，严格幂等。
- **内存态 SRT Glossary（`transcription/glossary.py`）**：按行状态机仅修改字幕正文行，单遍最长优先非重叠替换，不修改原始 `.srt` 文件，且将启用规则的指纹纳入 Checkpoint。

### 6.4 Obsidian 防覆盖、Vault 扫描边界与只读 Validator（`knowledge/`）
- **共享 Vault 扫描与目标边界（`vault_scan.py`）**：纯只读、零外部依赖，供 `build_identity_map()`、`collect_topic_notes()`、`validate_vault()`、`run_show()` 与写入前检查统一复用；仅按 Vault 内相对目录排除所有以 `.` 开头的隐藏目录（如 `.trash` / `.obsidian` / `.git`），不误伤 `01.AI-notes` 等普通目录，跳过文件/目录符号链接与 Windows NTFS Junction（Python 3.12+ `os.path.isjunction`），并校验解析路径严格处于 Vault 根目录内；不安全的历史 `note_path` 一律 fail-closed 拒绝且绝不自动改写数据库原记录。
- **写入保护（`obsidian.py`）**：`write_note_safely()` 通过必填 keyword-only 参数 `vault_dir: Path` 强制校验 Vault 边界（省略或 `None`/空串直接抛异常，越界/隐藏目录/symlink/Junction 返回 `'skipped_unsafe_path'`）；采用 `.md.tmp` 同目录原子写入避免崩溃残留引发身份冲突；提供 `check_note_write_eligibility()` 在单视频与 MOC 付费 LLM 调用前前置检验 `manual_lock`、文件存在性、Frontmatter 身份一致性（兼容合法历史 `douyin_id`，损坏/缺失/冲突/跨视频均 fail-closed）与 `<!-- AI-SYNC-START/END -->` 标记，并在最终写入时重复权威校验防御 TOCTOU；完整覆盖 Windows 保留设备名防护（含上标 `COM¹`–`COM³`、`LPT¹`–`LPT³`）。
- **只读校验（`validator.py`）**：`validate_vault()` 使用 `os.walk(..., followlinks=False)` 与 `vault_scan.py` 共享谓词，默认 `managed_only` 模式、按相对路径排除隐藏目录、拒绝符号链接与越界路径，对 `manual_lock: true` 托管笔记缺失 AI-SYNC 标记降级为 warning（当前仅提供 Python API，尚无 `peaktome validate` CLI 子命令）。

### 6.5 SQLite 备份恢复与只读 Doctor（`storage/backup.py`、`doctor.py`）
- **备份与恢复**：SQLite Online Backup API + 操作系统内核锁（Windows `LockFileEx` / POSIX `flock`）+ `.meta.json` SHA-256 + 恢复前安全副本 + Restore Journal 崩溃回滚。
- **只读 Doctor**：零文件创建、零锁写入、先检 Restore Journal 与非空 WAL，再以 `mode=ro&immutable=1` 只读核验 SQLite，确保诊断动作绝不污染用户环境。
