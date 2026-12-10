# PeakTome · 本地优先视频知识引擎（Local-First Video Knowledge Engine）

将抖音 / YouTube / Bilibili 上的优质视频，自动转化为结构化、可检索、可溯源的 Obsidian 知识笔记与系统化专题指南。

> **命名与兼容说明**：产品品牌与 GitHub 仓库已统一为 **PeakTome**；为保证向后兼容，Python 包名、导入路径、环境变量前缀（`PEAKTOME_*`）与 CLI 命令仍保留为 **`peaktome`**（`python -m peaktome` / `peaktome`）。

[English](README_EN.md)

## 特性

- **多平台**：抖音、YouTube、Bilibili 统一采集，未来可按接口扩展新平台。
- **自动知识提取**：视频 → 逐字稿 → AI 结构化笔记（一句话结论 / 核心观点 / 实操步骤与代码 / 延伸问题），长视频自动分段 Map-Reduce 并支持断点恢复。
- **可校验时间戳深链接**：按真实 SRT/VTT 字幕时间区间核验时间戳，为 YouTube / Bilibili 自动生成 Obsidian 兼容的可点击跳转链接；未核验或不支持平台（如抖音、MOC）保持纯文本，原始 `.srt` 不被修改。
- **内存态 SRT 术语表（SRT Glossary）**：提供纯内存、确定性、非模糊的专业术语纠偏（当前通过 Python API 的 `glossary` 参数传入，尚无 `--glossary` CLI 参数与持久化配置文件；字节级保留 BOM、换行符、时间轴与 VTT 元数据，自动参与分段 Checkpoint 指纹）。
- **专题整合（MOC）**：多条同主题视频无损读取完整笔记并在超预算时分批层级汇总，逐条附来源双链、严格溯源。
- **本地优先**：视频、逐字稿、笔记、数据库等**文件**都保存在本地；但默认配置下，转写音频会发往剪映云、逐字稿会发往 LLM API（见下方「数据边界与隐私」）。
- **防覆盖与只读校验**：`manual_lock` + AI-SYNC 区块隔离 + AI 区更新身份校验 + 强制 Vault 边界（隐藏目录/符号链接/Windows NTFS Junction 防护、`write_note_safely` 必填 `vault_dir`）+ Windows 保留文件名保护，绝不覆盖你的手工批注；内置只读确定性 `Note Validator`（Python API：`peaktome.knowledge.validator`，尚无 `peaktome validate` CLI 命令）与只读环境诊断 `peaktome doctor`。
- **模型可切换**：任意 OpenAI 兼容供应商（DeepSeek / Gemini / Claude / Ollama / Moonshot…），并对前导 `<think>...</think>` 推理块做严格 fail-closed 解析。

## 支持的平台与采集边界

| 平台 | 支持的导入方式 | 字幕/转写 | 登录 / Cookie 依赖 | 说明 |
|---|---|---|---|---|
| 抖音（`douyin`） | **仅支持本地目录导入**（`incremental --platform douyin`） | 无官方字幕 → ASR | Cookie 由外部工具 TikTokDownloader 自行管理 | **不支持抖音 URL 直接下载或导入**；需先用 TikTokDownloader 下载到本地目录（`TIKTOK_DOWNLOAD_DIR`） |
| YouTube（`youtube`） | URL 导入（单条视频 / 公开播放列表 / 公开频道，基于 `yt-dlp`） | 官方字幕优先 → ASR | 公开内容无需登录；私人列表需 Cookie/鉴权（当前未内置自动登录） | 实际在线拉取受本地网络与平台风控环境影响 |
| Bilibili（`bilibili`） | URL 导入（单条视频 / 公开列表，基于 `yt-dlp`） | 官方字幕优先 → ASR | 公开内容无需登录；收藏夹/稍后再看需 Cookie（当前未内置自动登录） | 实际在线拉取受本地网络与平台风控环境影响 |

> 当前仅实现上述 3 个平台适配器，未内置其他视频平台支持。

## 工作原理

```text
平台适配器（采集/下载/字幕）
        │  统一 VideoRecord
        ▼
转写（官方字幕优先 → 已有 .srt → ASR）
        │  可选内存态 SRT Glossary
        ▼
AI 分析（结构化笔记 / 核验时间戳深链接 / MOC 专题整合）
        │
        ▼
Obsidian 知识库（Vault 边界防覆盖写入 + 只读 Note Validator）
```

## 快速开始

### 1. 环境要求

- Python ≥ 3.11
- ffmpeg（自行安装：winget / choco / brew / apt）
- （仅抖音）[TikTokDownloader](https://github.com/JoeanAmier/TikTokDownloader) 5.8，需 Python ≥ 3.12

### 2. 安装

```bash
git clone https://github.com/exfutrix/PeakTome.git
cd PeakTome
python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate
pip install -e ".[download,asr]"   # 含语音转写依赖；开发者追加 test：pip install -e ".[download,asr,test]"
```

### 3. 配置

```bash
copy .env.example .env    # Linux/macOS: cp .env.example .env
# 编辑 .env，至少填写 LLM_API_KEY（DeepSeek 等 OpenAI 兼容服务的 Key 通常以 sk- 开头）
```

### 4. 使用

```bash
# 本地自检（不调用外部 API）
python -m peaktome selftest

# 只读环境与数据库诊断
python -m peaktome doctor

# 常驻监听：复制视频链接即自动处理（同时监听剪贴板与浏览器插件直投口 http://127.0.0.1:17865）
python -m peaktome watch

# 抖音增量（先运行 TikTokDownloader 完成采集下载）
python -m peaktome incremental --platform douyin --limit 25

# 手动导入 YouTube 视频，然后增量处理
python -m peaktome import "https://www.youtube.com/watch?v=..." --platform youtube
python -m peaktome incremental --platform youtube --limit 5

# 跨视频专题汇总
python -m peaktome moc 记忆 --min-notes 3

# 检索 / 查看 / 失败记录
python -m peaktome search RAG
python -m peaktome show <platform_id> --platform douyin
python -m peaktome failures
```

## 命令速查（19 个子命令）

| 命令 | 说明 |
|---|---|
| `incremental` | 增量全流程：采集 → 转写 → AI 笔记（支持 `--platform` / `--source` / `--limit` / `--update-ai-zone`） |
| `import <url>` | 手动导入 YouTube / Bilibili 视频或公开列表链接（仅入库，支持 `--platform`） |
| `add <url>` | 自动识别 YouTube / Bilibili 链接并导入处理（支持 `--queue-only` / `--limit`；抖音需本地目录导入） |
| `watch` | 常驻监听剪贴板与本地 `127.0.0.1:17865` 浏览器插件接收口，复制链接即自动处理（支持 `--interval` / `--dry-run` / `--no-notify` / `--port` / `--no-server`） |
| `list` | 列出知识库条目（支持 `--platform`） |
| `search [关键词]` | 按关键词 / `--platform` / `--category` / `--tag` / `--author` 检索 |
| `show <platform_id>` | 查看单条元数据 + AI 摘要预览（支持 `--platform`） |
| `reanalyze [platform_id]` | 重新生成单条或按 `--limit` 受控重跑前 N 条的 AI 摘要（支持 `--platform` / `--limit`，仅清理目标条目旧缓存） |
| `failures` | 查看失败记录 |
| `retry` | 将失败条目重置为待处理（支持 `--platform` / `--stage asr|note|all` / `--limit`） |
| `topics` | 统计并推荐可汇总的专题标签（支持 `--min-notes`） |
| `moc <主题>` | 跨视频专题汇总（无损读取完整笔记并在超预算时分批层级汇总，支持 `--min-notes`） |
| `backup` | 使用 SQLite Online Backup API 创建一致性单文件备份与 `.meta.json`（支持 `--output` / `--overwrite`） |
| `verify-backup <path>` | 只读校验备份文件 SQLite 完整性、Schema 兼容性与 SHA-256 |
| `restore <path>` | 恢复预检（不传 `--yes` 绝不修改正式数据库）；传 `--yes` 执行受 Journal 保护的安全恢复 |
| `recover-restore` | 仅回滚或收尾未完成的数据库恢复事务（不应用任何新备份） |
| `migrate` | 旧库迁移（`videos` → `items`，幂等） |
| `doctor` | 只读诊断运行环境、配置、目录、SQLite 与 Obsidian 状态（支持 `--json`） |
| `selftest` | 本地自检（不调用外部 API） |

## SQLite 数据库备份与恢复

PeakTome 使用 SQLite WAL 模式存储同步状态，并提供内置备份与安全恢复命令（默认不自动删除或轮转旧备份）：

```bash
# 1. 创建一致性在线备份（默认输出到 archive/backups/ 并生成 .meta.json）
python -m peaktome backup

# 2. 独立校验备份完整性、SHA-256 与 Schema 兼容性
python -m peaktome verify-backup <backup_path>

# 3. 恢复预检（只读检查，不修改正式数据库）
python -m peaktome restore <backup_path>

# 4. 正式恢复（必须显式传 --yes；恢复前自动创建安全备份并写入 Restore Journal）
python -m peaktome restore <backup_path> --yes

# 5. 若恢复中途异常中断，仅执行安全回滚或收尾清理
python -m peaktome recover-restore
```

**操作注意事项与平台差异：**

- **恢复前必须关闭外部 SQLite 工具**：执行 `restore --yes` 或 `recover-restore` 前，请先停止其他 PeakTome（`peaktome`）进程，并关闭 DB Browser for SQLite、VS Code SQLite 插件等所有可能持有数据库连接的外部工具。
- **跨平台持久化保证差异**：
  - Windows 与 POSIX 均使用操作系统内核文件锁（Windows `LockFileEx` / POSIX `flock`）、SQLite Online Backup API、Restore Journal、恢复前安全副本与回滚后完整性校验。
  - **POSIX（Linux / macOS）**：文件替换与元数据提交后会对父目录执行 `os.fsync(dir_fd)`，确保目录项变更落盘。
  - **Windows（NTFS）**：系统不支持目录句柄 `fsync`，且 `os.replace()` 不具备硬件级 `MOVEFILE_WRITE_THROUGH` 保证；突发物理断电时依靠 Restore Journal 与 SHA-256 校验执行 fail-closed 安全回滚。

## 可校验时间戳深链接、SRT 术语表与 Note Validator

- **可校验时间戳深链接（`peaktome.ai.timestamps`）**：自动在单视频笔记生成流程中启用。解析 `.srt`/`.vtt` 真实字幕区间 `[start_sec, end_sec]`（并校验已知视频时长边界），仅将通过核验的 `[MM:SS]` / `[HH:MM:SS]` 时间戳转为 Obsidian 兼容链接（YouTube `?v=<id>&t=<sec>s`、Bilibili `/video/<id>?t=<sec>`）；跳过代码块、行内代码、已有链接、双链与 HTML 注释，严格幂等且不改写原始 `.srt`。抖音、MOC、未知平台与未核验时间戳一律保持纯文本。
- **内存态 SRT 术语表（`peaktome.transcription.glossary`）**：提供 `SrtGlossary` 与 `apply_srt_glossary()`，按单遍最长优先非重叠策略（`exact` / `word` / `literal`，无模糊匹配）在内存中修正字幕正文行，字节级保留 BOM、换行符、时间轴与 VTT 元数据，不改写原始 `.srt` 且自动纳入长视频 Checkpoint 指纹。**当前能力边界**：仅支持通过 Python API 的 `glossary` 参数传入（`generate_note` / `run_incremental` / `run_add` / `run_reanalyze`），**尚无 `--glossary` CLI 参数，尚无持久化配置或术语表文件加载器**。
- **只读确定性 Note Validator（`peaktome.knowledge.validator`）**：提供 `validate_note_text()`、`validate_note_file()` 与 `validate_vault()`，只读校验 YAML Frontmatter、平台身份冲突与 AI-SYNC 标记；`validate_vault()` 默认以 `managed_only` 模式适配真实混合 Obsidian Vault，排除 `.obsidian`/`.trash`/`.git` 等隐藏目录，对 `manual_lock: true` 托管笔记缺失 AI-SYNC 标记降级为 warning，拒绝符号链接与越界路径。**当前能力边界**：仅通过 Python API 使用，**尚无 `peaktome validate` CLI 子命令**。

## 目录结构

```text
PeakTome/
├── src/
│   └── peaktome/          # 核心 Python 包（保持 peaktome 包名与 CLI 兼容）
│       ├── adapters/     # 平台适配器（douyin/youtube/bilibili）
│       ├── providers/    # AI Provider（openai_compat 等）
│       ├── transcription/# 转写（官方字幕 → ASR）+ 内存 SRT Glossary
│       ├── ai/           # 笔记生成 + 长视频 Map-Reduce + 时间戳深链接 + MOC 整合
│       ├── knowledge/    # Obsidian 防覆盖写入 + 只读 Note Validator
│       ├── storage/      # SQLite 持久化 + 在线备份/安全恢复 + 迁移
│       ├── doctor.py     # 只读环境诊断（peaktome doctor）
│       ├── models/       # 统一数据模型
│       └── ui/           # CLI（18 个子命令）
├── tests/                # pytest（双平台 CI：Linux + Windows）
├── docs/                 # 使用指南 / 架构说明 / 发布合规清单
└── scripts/              # secret_scan.py 等
```

## 配置项（.env）

完整变量列表见 [.env.example](.env.example)。常用配置如下：

| 变量 | 说明 | 默认 |
|---|---|---|
| `AI_PROVIDER` | AI 供应商 | `openai_compat` |
| `LLM_API_KEY` | 模型 API Key（必填） | - |
| `LLM_BASE_URL` | API 地址 | `https://api.deepseek.com/v1` |
| `LLM_MODEL` | 笔记模型 | `deepseek-chat` |
| `MOC_LLM_MODEL` | MOC 汇总模型 | 同 `LLM_MODEL` |
| `ASR_ENGINE` | 转写引擎（`bijian` / `jianying` / `whisper-api` / `whisper-cpp`） | `bijian` |
| `ASR_FALLBACK_ENGINES` | ASR 失败自动兜底引擎列表（逗号分隔，自动去重；设 `none` 关闭） | 自动内置兜底 |
| `TIKTOK_DOWNLOAD_DIR` | 抖音本地下载目录（TikTokDownloader 输出路径） | `./tools/TikTokDownloader/Volume` |
| `PEAKTOME_DATA_DIR` | 本地数据根目录 | 按操作系统默认 |
| `PEAKTOME_ARCHIVE_DIR` | 归档目录（媒体 / 逐字稿 / 数据库 / 备份） | `<DATA_DIR>/archive` |
| `PEAKTOME_VAULT_DIR` | Obsidian 知识库目录 | `<DATA_DIR>/ObsidianVault` |
| `PEAKTOME_DB_PATH` | SQLite 数据库文件路径 | `<ARCHIVE_DIR>/sync_state.db` |
| `NOTE_*` | 长视频分段 Map-Reduce 预算与成本护栏（见 `.env.example`） | 内置安全默认值 |
| `YTDLP_COOKIES_FROM_BROWSER` | 从本机浏览器读取 Cookie（`firefox` / `edge` / `chrome`，可带配置档） | 空 |
| `YTDLP_COOKIEFILE` | Netscape 格式 `cookies.txt` 文件路径 | 空 |
| `YTDLP_NO_CHECK_CERTIFICATE` | 跳过 TLS 证书校验（企业/代理 MITM 环境用，默认关闭） | `false` |

> ⚠️ Cookie 与证书校验属**结构性配置**：修改后需重启 `peaktome watch` 方可生效（`LLM_API_KEY` / `ASR_ENGINE` 等逐任务配置则下一条任务即生效）。

## 测试与故障排查

### 只读环境诊断（`peaktome doctor`）

```bash
python -m peaktome doctor
python -m peaktome doctor --json
```

`peaktome doctor` 为严格只读诊断工具：不会创建/修改文件与数据库、不会写入 WAL/SHM、不会扫描 Obsidian 笔记内容、不会调用外部 API，且绝不输出任何 API Key/Cookie/Token 值。

退出码约定：
- `0`：`PASS` 或 `WARN`（无阻断性失败，系统可用或仅有非阻断警告）
- `1`：`FAIL`（存在明确阻断性问题）
- `2`：`UNKNOWN`（无 `FAIL`，但存在因安全或环境限制无法可靠判断的检查项，例如检测到未归档非空 WAL）

### 自动化验证

```bash
# 运行全部自动化测试（完全隔离在临时目录，不触碰真实个人数据）
pytest -ra

# 运行内置自检（不调用外部 API）
python -m peaktome selftest

# 提交或发布前扫描敏感信息
python scripts/secret_scan.py
```

常见问题：

- **提示“检测到未完成的恢复事务”**：说明上次数据库恢复异常中断，系统已自动阻断读写以保护数据；请先关闭其他进程后执行 `python -m peaktome recover-restore`。
- **提示“数据库维护锁冲突”或“无法获取独占访问”**：请停止其他 PeakTome（`peaktome`）进程，并关闭所有打开 `sync_state.db` 的外部 SQLite 工具。
- **抖音 URL 导入报错**：抖音不支持 URL 直接导入，请先用 TikTokDownloader 下载到本地目录后运行 `python -m peaktome incremental --platform douyin`。
- **单条任务转写或 AI 生成失败**：运行 `python -m peaktome failures` 查看脱敏错误信息，修复后用 `python -m peaktome retry` 重置再运行 `incremental`。

## 数据边界与隐私

| 数据 | 默认去向 |
|---|---|
| 视频 / 音频文件 | 仅本机（archive/media） |
| 逐字稿 / 笔记 / 数据库文件 | 仅本机（archive、ObsidianVault） |
| 转写时的音频 | 发往剪映云（ASR_ENGINE=jianying/bijian） |
| 生成笔记时的逐字稿 | 发往 LLM API（LLM_BASE_URL，默认 DeepSeek） |

- 敏感信息只存本地 `.env`；仓库只含占位符 `.env.example`。
- 个人视频 / 逐字稿 / 笔记 / 数据库 / 元数据均被 `.gitignore` 排除。
- **纯离线模式**：`ASR_ENGINE=whisper-cpp`（需自行下载模型）+ `LLM_BASE_URL` 指向本地 Ollama，即可不上传音频与逐字稿。
- ⚠️ **切勿在桌面或云同步目录保存明文 Cookie**（如抖音 Cookie），应删除或移入密码管理器。
- 发布前运行 `python scripts/secret_scan.py` 做敏感信息扫描。

## 扩展

- **新平台**：实现 `PlatformAdapter`（参考 `src/peaktome/adapters/example.py`）。
- **新模型**：实现 `AIProvider`（参考 `src/peaktome/providers/example.py`）。

## 许可证

- 核心代码：**MIT**（见 [LICENSE](LICENSE)）。
- 第三方与外部工具：
  - `openai`（Apache-2.0）、`json-repair`（MIT）、`PyYAML`（MIT）：核心运行依赖。
  - `yt-dlp`（Unlicense）：可选下载依赖（`[download]`）。
  - `videocaptioner`（**GPL-3.0**）：可选 ASR 依赖（`[asr]`），**仓库不内置、不分发其源码或二进制**，代码仅通过独立外部 CLI 子进程（`subprocess.run`）调用，不在进程内 `import`。用户自行按需安装并遵守 GPL-3.0 条款。
  - `TikTokDownloader`（GPL-3.0）：外部独立工具，不内置、不分发，仅抖音场景由用户自行安装。
  - `ffmpeg`（LGPL/GPL）：外部二进制，不随仓库分发，由用户自行安装。

## 文档与参与贡献

- 使用指南：[docs/user-guide.md](docs/user-guide.md) · 架构说明：[docs/architecture.md](docs/architecture.md) · 变更记录：[CHANGELOG.md](CHANGELOG.md) · 安全策略：[SECURITY.md](SECURITY.md)
- 参与贡献：见 [CONTRIBUTING.md](CONTRIBUTING.md) 与 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)。
