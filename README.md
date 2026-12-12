# PeakTome · 本地优先视频知识引擎

[![CI](https://github.com/exfutrix/PeakTome/actions/workflows/ci.yml/badge.svg)](https://github.com/exfutrix/PeakTome/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-%3E%3D%203.11-blue.svg)](https://www.python.org/)

**刷视频学到的东西，看完就忘、再也不会看第二遍？PeakTome 把它变成能复习的知识库。**

把抖音 / YouTube / Bilibili 上的视频一键收进来，自动转成结构化、可检索、可溯源的 Obsidian 笔记：核心结论、关键步骤、带时间戳的原文证据、同主题自动归到一个专题（MOC）里，笔记里还记着 7 天后该复习。

> 命名说明：品牌与仓库已统一为 **PeakTome**；Python 包名、CLI 命令与环境变量前缀仍保留为 `peaktome`（`python -m peaktome` / `peaktome`），向后兼容。

[English](README_EN.md)

## 你会得到什么

以一个 20 分钟的技术讲解视频为例，收进来之后 Obsidian 里会多一篇这样的笔记：

```markdown
# 但什么是神经网络？| 深度学习第一章

> 核心结论：神经网络就是一层层可调参数的函数……
> 专题：[[MOC-AI与大模型]]    下次复习：2026-12-17

## 核心观点
- 每一层都在做一次“加权求和 + 非线性变换” [03:20](https://www.youtube.com/watch?v=...&t=200s)
- ……

## 复习自测
> [!faq]- 每一层到底在算什么？
> 加权求和，再过一个非线性函数。
```

时间戳点一下就能跳回视频原位置；手工写的批注放在 AI 区块之外，永远不会被覆盖；同主题的视频越多，专题页越完整。

## 3 步上手

### 1. 安装

```bash
git clone https://github.com/exfutrix/PeakTome.git
cd PeakTome
python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate
pip install -e ".[download,asr]"   # 含语音转写；开发者追加 test：pip install -e ".[download,asr,test]"
```

环境要求：Python ≥ 3.11，ffmpeg（winget / choco / brew / apt 自行安装）；仅抖音需要 [TikTokDownloader](https://github.com/JoeanAmier/TikTokDownloader) 5.8（需 Python ≥ 3.12）。

### 2. 配置

```bash
copy .env.example .env    # Linux/macOS: cp .env.example .env
# 编辑 .env，至少填写 LLM_API_KEY（DeepSeek 等 OpenAI 兼容服务的 Key，通常以 sk- 开头）
```

先跑一次自检，确认环境没问题：

```bash
python -m peaktome selftest
python -m peaktome doctor
```

### 3. 启动，打开控制台

```bash
python -m peaktome watch
```

浏览器打开 **http://127.0.0.1:17865**，就是 PeakTome 控制台（见下节）。之后复制视频链接就会自动处理；也可以直接在控制台里粘贴链接投递。

## 控制台：一个页面管全盘

`peaktome watch` 启动后，打开 http://127.0.0.1:17865，不用开命令行、不用记子命令：

![PeakTome 控制台](docs/assets/console.png)

| 板块 | 能做什么 |
|---|---|
| **总览与投递** | 顶部粘贴链接直接投递（抖音 / YouTube / Bilibili）；状态灯显示体检结果，点击可重新体检 |
| **实时队列与日志** | 实时看当前任务走到哪一步（拉流 → 提音频 → ASR → 生成笔记）；失败的任务点一下就能重试 |
| **配置中心** | 表单改 `.env`：LLM Key、模型、ASR 引擎、Obsidian Vault 路径、抖音同步目录；Key 只写不回显，保存时打码显示 |
| **状态与维护** | 按处理中 / 失败 / 已完成筛选视频，点击直达 Obsidian 笔记；一键备份、一键体检、同步抖音本地目录 |

控制台只绑定本机（127.0.0.1），修改配置、同步、重试等操作会校验 Host 与 Origin，防止别的网页跨站调用。

## 浏览器插件：一键收取，绕过机器人校验

YouTube 经常对下载工具报 `Sign in to confirm you're not a bot`。插件走另一条路：你在浏览器里正常播放视频，插件把**现成字幕**直接发给本地服务；没有字幕的视频，插件把浏览器里正在播的**音频流**直投进来转写，全程不走 yt-dlp，也就不会触发机器人校验。

安装（Chrome / Edge，未上架应用商店，需手动加载）：

1. 打开 `chrome://extensions`（Edge 是 `edge://extensions`），打开右上角**开发者模式**。
2. 点**加载已解压的扩展程序**，选择仓库里的 `browser-extension/` 目录。
3. 先在终端启动 `peaktome watch`，再打开一个 YouTube / B 站 / 抖音 / TikTok 视频页，点插件图标 → **收进 PeakTome**。

插件只向 `http://127.0.0.1/*` 发请求，不上传任何数据到第三方。

## 跑不通先看这里

按顺序排查，90% 的问题出在这三条：

**1. YouTube 报 `Sign in to confirm you're not a bot` / 403**

这是平台风控，不是你的视频链接错了。按顺序试：

- 首选：用上面的浏览器插件播放后直投，不走 yt-dlp。
- 其次：在 `.env` 里加 Cookie，二选一，改完**重启 `peaktome watch`**：
  - `YTDLP_COOKIES_FROM_BROWSER=chrome`（按实际浏览器填 chrome / edge / firefox）
  - 或 `YTDLP_COOKIEFILE=/你的路径/cookies.txt`（浏览器扩展导出的 Netscape 格式）
- 尽量别在机房 IP 的 VPS 上跑，家用住宅 IP + 插件直投最稳。

**2. 报 `SSL CERTIFICATE_VERIFY_FAILED`**

一般出现在公司代理 / MITM 环境，yt-dlp 不认代理的证书。在 `.env` 里加：

```bash
YTDLP_NO_CHECK_CERTIFICATE=true
```

改完重启 `peaktome watch`。默认关闭，只在这种环境下开。

**3. 改了 `.env` 怎么还不行**

Cookie、证书这类**结构性配置**改完必须重启 `peaktome watch` 才生效；`LLM_API_KEY` / `ASR_ENGINE` 这类逐任务配置，下一条任务就生效，不用重启。

其他问题：

- **抖音 URL 导入报错**：抖音不支持 URL 直接下载，先用 TikTokDownloader 下载到本地目录，再跑 `python -m peaktome incremental --platform douyin`。
- **某条任务失败了**：`python -m peaktome failures` 看脱敏后的错误，修好后 `python -m peaktome retry` 重置，再跑 `incremental`。
- **提示“检测到未完成的恢复事务”**：上次数据库恢复异常中断，先关掉其他 PeakTome 进程，再跑 `python -m peaktome recover-restore`。
- **提示“数据库维护锁冲突”**：先停掉其他 PeakTome 进程，关掉 DB Browser for SQLite、VS Code SQLite 插件等正在打开 `sync_state.db` 的工具。

还搞不定就跑 `python -m peaktome doctor`（只读诊断，不改文件、不调外部 API、不输出 Key），把结果贴到 Issue 里。

## YouTube 账号安全与防限流建议

1. **优先使用浏览器插件采集**：有字幕的视频直接通过扩展读取当前页面字幕轨，几乎不产生额外下载请求；仅无字幕视频才回退本地 `yt-dlp` 音频下载。
2. **使用独立小号导出 `cookies.txt`**：强烈建议单独注册学习用小号导出 Cookie，避免绑定主力 Gmail / 支付服务的主号承受风控风险。
3. **合理控制批量队列间隔**：批量导入合集时保持串行，并利用 `YTDLP_SLEEP_INTERVAL` / `YTDLP_MAX_SLEEP_INTERVAL`（默认 2–5 秒随机间隔）降低 `429` 限流概率；设为 `0` 可关闭。
4. **保持出口 IP 稳定**：导出 Cookie 与后台运行期间尽量使用同一地区 / 稳定网络节点，避免频繁跨区切换触发人机校验。

## 工作原理

```text
视频链接（复制 / 控制台投递 / 插件直投）
        │  统一 VideoRecord
        ▼
转写：官方字幕优先 → 已有 .srt → ASR（bijian，失败自动兜底）
        │  可选内存态 SRT 术语表
        ▼
AI 分析：结构化笔记 / 核验时间戳深链接 / MOC 专题整合 / 复习自测
        │
        ├──────────────────┐
        ▼                  ▼
   SQLite（元数据 /        Qdrant（笔记分块向量）
   asr_status / note_status）
        │                  │
        └────────┬─────────┘
                 ▼
        关键词 + 向量 RRF 融合 → Rerank 精排 → 溯源问答（/api/v1/ask）
                 ▼
Obsidian 知识库（Vault 边界防覆盖写入，手工批注永不被覆盖）
```

## RAG 评测摘要

50 条标注查询（语义 / 精确术语 / 时间点 / 无答案）对比 `keyword`、`vector`、`hybrid+rerank`。完整表格与运行元数据见 [docs/eval_report.md](docs/eval_report.md)；本地复现：

```bash
# 离线：内存 Qdrant + mock 嵌入（CI / 无 daemon）
python eval/benchmark_rag.py

# 真实：本机 qdrant.exe:6333 + fastembed 嵌入/重排 + 小样本流式 LLM（TTFT / Token）
python eval/benchmark_rag.py --live --embed fastembed --llm-sample 3
```

| 模式 | Hit@3 | MRR | 平均检索 ms | 平均重排 ms | 平均 TTFT ms | 平均 Token 成本 (USD) |
|---|---:|---:|---:|---:|---:|---:|
| `keyword` | 0.70 | 0.68 | 0.33 | 0.00 | 0 | 0 |
| `vector` | 0.70 | 0.63 | 38.0 | 0.00 | 0 | 0 |
| `hybrid+rerank` | **0.90** | **0.84** | 26.9 | 37.0 | **616** | **2.45e-05** |

> 摘自本机 `qdrant.exe:6333` · `live-qdrant+fastembed` · 语料为标注集 `eval/eval_queries.json`（集合 `peaktome_eval`，非用户生产库）· `PEAKTOME_MIN_VECTOR_SCORE=0.55`；演示页见 `GET /ui`。

## Docker Compose 一键启动

编排 **peaktome-api + qdrant**（保留独立的 `docker-compose.qdrant.yml` 供仅启向量库）：

```bash
cp .env.example .env   # 填写 PEAKTOME_API_KEY / LLM_* 等；勿把真实 Key 写入镜像
docker compose up -d --build
curl http://127.0.0.1:8000/health
# 浏览器打开演示页：http://127.0.0.1:8000/ui
# 检索冒烟（替换 Key）
curl -s -X POST http://127.0.0.1:8000/api/v1/search \
  -H "X-API-Key: $PEAKTOME_API_KEY" \
  -H "Content-Type: application/json" \
  -d "{\"query\":\"RAG\",\"top_k\":3,\"mode\":\"hybrid\"}"
```

Linux 云服务器同样一条 `docker compose up -d --build`。本机无 Docker Desktop 时，Windows 可继续用官方 `qdrant.exe`（见 `docs/specs/001-qdrant-rag.md`），并用静态单测 / `docker compose config` 校验编排文件。

## 生产级排障与容错设计

| 场景 | 设计 |
|---|---|
| Qdrant 短暂不可用 | API 侧冷却后重试（默认约 30s），恢复后**无需重启**即可切回向量检索；冷却期内 keyword 降级保活 |
| 重索引分块变少 | `reindex` 按 `platform + platform_id` **先删旧分块再写入**，杜绝残留高 `chunk_idx` |
| 时间戳误判 | `video_timestamp` 优先方括号；跳过日期时间、「时长/duration」、无日期「更新时间 HH:MM:SS」等标签钟点 |
| 密钥泄漏面 | 日志 / doctor / Checkpoint / SQLite error 字段走 `redact_secrets`；Compose 仅 `.env` 注入，镜像不硬编码 Key |

## 支持的平台

| 平台 | 导入方式 | 字幕 / 转写 | 登录依赖 |
|---|---|---|---|
| 抖音 | **仅本地目录导入**（`incremental --platform douyin`，需先用 TikTokDownloader 下载到 `TIKTOK_DOWNLOAD_DIR`） | 无官方字幕 → ASR | Cookie 由 TikTokDownloader 自行管理 |
| YouTube | URL 导入（单条 / 公开播放列表 / 公开频道，基于 yt-dlp；或插件直投） | 官方字幕优先 → ASR | 公开内容无需登录；私人列表需 Cookie |
| Bilibili | URL 导入（单条 / 公开列表，基于 yt-dlp；或插件直投） | 官方字幕优先 → ASR | 公开内容无需登录；收藏夹需 Cookie |

实际在线拉取受本地网络与平台风控影响，见上节“跑不通先看这里”。当前仅实现上述 3 个平台。

## 特性

- **多平台统一采集**：抖音、YouTube、Bilibili 一个流程，未来可按接口扩展。
- **自动知识提取**：视频 → 逐字稿 → AI 结构化笔记（结论 / 观点 / 实操步骤），长视频自动分段汇总，支持断点续跑。
- **可校验的时间戳**：只把真实字幕区间核验通过的时间戳转成可点击跳转链接；没核验过的保持纯文本，原始 `.srt` 永不被改写。
- **专题整合（MOC）**：同主题视频自动汇总成专题页，每条结论都带来源双链，可溯源。
- **复习机制**：笔记自带下次复习日期和 2–4 个主动回忆问句（答案折叠隐藏），低信息密度视频不硬凑题目。
- **本地优先**：视频、逐字稿、笔记、数据库都在本机；但默认配置下，转写音频会发往 ASR 云服务、逐字稿会发往 LLM API（见“数据边界与隐私”）。
- **绝不覆盖手工内容**：`manual_lock` + AI-SYNC 区块隔离 + Vault 边界校验，你写的批注永远安全。
- **模型可切换**：任意 OpenAI 兼容供应商（DeepSeek / Gemini / Claude / Ollama / Moonshot…）。

## 命令速查（19 个子命令）

| 命令 | 说明 |
|---|---|
| `incremental` | 增量全流程：采集 → 转写 → AI 笔记（`--platform` / `--source` / `--limit` / `--update-ai-zone`） |
| `import <url>` | 手动导入 YouTube / Bilibili 视频或公开列表链接，仅入库（`--platform`） |
| `add <url>` | 自动识别 YouTube / Bilibili 链接并导入处理（`--queue-only` / `--limit`；抖音需本地目录导入） |
| `watch` | 常驻监听：剪贴板 + 本地 `127.0.0.1:17865` 接收口与控制台（`--interval` / `--dry-run` / `--no-notify` / `--port` / `--no-server`） |
| `list` | 列出知识库条目（`--platform`） |
| `search [关键词]` | 按关键词 / `--platform` / `--category` / `--tag` / `--author` 检索 |
| `show <platform_id>` | 查看单条元数据 + AI 摘要预览（`--platform`） |
| `reanalyze [platform_id]` | 重新生成单条或按 `--limit` 重跑前 N 条的 AI 摘要（`--platform` / `--limit`） |
| `failures` | 查看失败记录 |
| `retry` | 将失败条目重置为待处理（`--platform` / `--stage asr\|note\|all` / `--limit`） |
| `topics` | 统计并推荐可汇总的专题标签（`--min-notes`） |
| `moc <主题>` | 跨视频专题汇总（`--min-notes`） |
| `backup` | 创建一致性 SQLite 在线备份与 `.meta.json`（`--output` / `--overwrite`） |
| `verify-backup <path>` | 只读校验备份的 SQLite 完整性、Schema 兼容性与 SHA-256 |
| `restore <path>` | 恢复预检（不传 `--yes` 绝不改正式数据库）；传 `--yes` 执行受保护的安全恢复 |
| `recover-restore` | 仅回滚或收尾未完成的数据库恢复事务 |
| `migrate` | 旧库迁移（`videos` → `items`，幂等） |
| `doctor` | 只读诊断环境、配置、目录、SQLite 与 Obsidian 状态（`--json`） |
| `selftest` | 本地自检（不调用外部 API） |

常用组合：

```bash
# 手动导入一个 YouTube 视频并处理
python -m peaktome add "https://www.youtube.com/watch?v=..."
# 抖音增量（先用 TikTokDownloader 下载好）
python -m peaktome incremental --platform douyin --limit 25
# 跨视频专题汇总
python -m peaktome moc 记忆 --min-notes 3
# 检索 / 查看
python -m peaktome search RAG
python -m peaktome show <platform_id> --platform douyin
```

## 配置项（.env）

完整列表见 [.env.example](.env.example)。常用的：

| 变量 | 说明 | 默认 |
|---|---|---|
| `LLM_API_KEY` | 模型 API Key（必填） | - |
| `LLM_BASE_URL` | API 地址 | `https://api.deepseek.com/v1` |
| `LLM_MODEL` | 笔记模型 | `deepseek-chat` |
| `MOC_LLM_MODEL` | MOC 汇总模型 | 同 `LLM_MODEL` |
| `ASR_ENGINE` | 转写引擎（`bijian` / `jianying` / `whisper-api` / `whisper-cpp`） | `bijian` |
| `ASR_FALLBACK_ENGINES` | ASR 失败自动兜底列表，逗号分隔；设 `none` 关闭 | 自动内置兜底 |
| `TIKTOK_DOWNLOAD_DIR` | 抖音本地下载目录 | `./tools/TikTokDownloader/Volume` |
| `PEAKTOME_DATA_DIR` | 本地数据根目录 | 按操作系统默认 |
| `PEAKTOME_VAULT_DIR` | Obsidian 知识库目录 | `<DATA_DIR>/ObsidianVault` |
| `PEAKTOME_ARCHIVE_DIR` | 归档目录（媒体 / 逐字稿 / 数据库 / 备份） | `<DATA_DIR>/archive` |
| `PEAKTOME_DB_PATH` | SQLite 数据库文件 | `<ARCHIVE_DIR>/sync_state.db` |
| `NOTE_*` | 长视频分段预算与成本护栏 | 内置安全默认值 |
| `YTDLP_COOKIES_FROM_BROWSER` | 从本机浏览器读 Cookie（`chrome` / `edge` / `firefox`，可带配置档） | 空 |
| `YTDLP_COOKIEFILE` | Netscape 格式 `cookies.txt` 路径 | 空 |
| `YTDLP_NO_CHECK_CERTIFICATE` | 跳过 TLS 证书校验（企业 / 代理 MITM 环境用，默认关闭） | `false` |
| `YTDLP_SLEEP_INTERVAL` | yt-dlp 随机请求间隔（秒，防限流） | `2.0` |
| `YTDLP_MAX_SLEEP_INTERVAL` | 随机间隔上限（秒） | `5.0` |
| `YTDLP_SLEEP_SUBTITLES` | 字幕提取请求间隔（秒） | `1.0` |

## 备份与恢复

```bash
python -m peaktome backup                          # 创建一致性在线备份（archive/backups/ + .meta.json）
python -m peaktome verify-backup <backup_path>     # 只读校验完整性、SHA-256 与 Schema
python -m peaktome restore <backup_path>           # 恢复预检，不改正式数据库
python -m peaktome restore <backup_path> --yes     # 正式恢复（恢复前自动创建安全备份）
python -m peaktome recover-restore                 # 恢复中途中断时，仅做安全回滚或收尾
```

恢复前请先停掉其他 PeakTome 进程，并关闭正在打开数据库的外部 SQLite 工具。默认不自动删除或轮转旧备份。

## 进阶：时间戳、术语表与 Note Validator

- **可校验时间戳深链接**：只把真实字幕区间核验通过的时间戳转成 Obsidian 跳转链接（YouTube `?v=<id>&t=<sec>s`、Bilibili `/video/<id>?t=<sec>`），跳过代码块、已有链接与双链，严格幂等；抖音、MOC 与未核验时间戳保持纯文本。
- **内存态 SRT 术语表**：通过 Python API 的 `glossary` 参数传入（`generate_note` / `run_incremental` / `run_add` / `run_reanalyze`），在内存中做确定性术语纠偏，不改写原始 `.srt`。当前尚无 `--glossary` CLI 参数与持久化配置文件。
- **只读 Note Validator**：Python API（`peaktome.knowledge.validator`）只读校验 Frontmatter、平台身份与 AI-SYNC 标记；当前尚无 `peaktome validate` CLI 子命令。

## 目录结构

```text
PeakTome/
├── src/peaktome/       # 核心 Python 包
│   ├── adapters/       # 平台适配器（douyin / youtube / bilibili）
│   ├── providers/      # AI Provider（openai_compat 等）
│   ├── rag/            # Qdrant 向量库 + Rerank
│   ├── transcription/  # 转写（官方字幕 → ASR）+ 内存 SRT Glossary
│   ├── ai/             # 笔记生成 + 长视频分段汇总 + 时间戳 + MOC
│   ├── knowledge/      # Obsidian 防覆盖写入 + 只读 Note Validator
│   ├── storage/        # SQLite 持久化 + 在线备份 / 安全恢复 + 迁移
│   ├── console.py      # 本地控制台（SSE + 配置白名单 + 维护接口）
│   ├── doctor.py       # 只读环境诊断
│   └── models/         # 统一数据模型
├── api/                # 可选 FastAPI（ingest / search / ask / reindex）
├── eval/               # 50 条 RAG 评测集 + benchmark_rag.py
├── Dockerfile          # peaktome-api 镜像
├── docker-compose.yml  # peaktome-api + qdrant 全栈
├── docker-compose.qdrant.yml  # 仅 Qdrant（保留）
├── browser-extension/  # Chrome / Edge 插件（Manifest V3，未上架，需手动加载）
├── tests/              # pytest（Ubuntu + Windows × Python 3.11 / 3.12）
├── docs/               # 使用指南 / 架构说明 / 评测报告 / 发布合规清单
└── scripts/            # secret_scan.py 等
```

## 数据边界与隐私

| 数据 | 默认去向 |
|---|---|
| 视频 / 音频文件 | 仅本机（archive/media） |
| 逐字稿 / 笔记 / 数据库 | 仅本机（archive、ObsidianVault） |
| 转写时的音频 | 发往 ASR 云服务（`bijian` / `jianying`） |
| 生成笔记时的逐字稿 | 发往 LLM API（`LLM_BASE_URL`，默认 DeepSeek） |

- 敏感信息只存本地 `.env`；仓库只有占位符 `.env.example`。
- 个人视频 / 逐字稿 / 笔记 / 数据库均被 `.gitignore` 排除。
- **纯离线模式**：`ASR_ENGINE=whisper-cpp`（自行下载模型）+ `LLM_BASE_URL` 指向本地 Ollama，即可不上传音频与逐字稿。
- ⚠️ 切勿在桌面或云同步目录保存明文 Cookie，应删除或移入密码管理器。
- 发布前跑 `python scripts/secret_scan.py` 做敏感信息扫描。

`peaktome doctor` 是严格只读诊断：不创建 / 修改文件与数据库，不写 WAL，不扫描笔记内容，不调外部 API，绝不输出 Key / Cookie / Token。退出码：`0` 为 PASS 或 WARN，`1` 为 FAIL，`2` 为 UNKNOWN。

## 测试

```bash
pytest -ra            # 全部自动化测试（隔离在临时目录，不碰真实数据）
python -m peaktome selftest
python scripts/secret_scan.py
```

## 扩展

- **新平台**：实现 `PlatformAdapter`（参考 `src/peaktome/adapters/example.py`）。
- **新模型**：实现 `AIProvider`（参考 `src/peaktome/providers/example.py`）。

## 许可证

- 核心代码：**MIT**（见 [LICENSE](LICENSE)）。
- 第三方与外部工具：
  - `openai`（Apache-2.0）、`json-repair`（MIT）、`PyYAML`（MIT）：核心运行依赖。
  - `yt-dlp`（Unlicense）：可选下载依赖（`[download]`）。
  - `videocaptioner`（**GPL-3.0**）：可选 ASR 依赖（`[asr]`），仓库不内置、不分发其源码或二进制，仅通过独立外部 CLI 子进程调用，不在进程内 `import`，用户自行安装并遵守 GPL-3.0。
  - `TikTokDownloader`（GPL-3.0）：外部独立工具，不内置、不分发，仅抖音场景由用户自行安装。
  - `ffmpeg`（LGPL/GPL）：外部二进制，不随仓库分发，用户自行安装。

## 文档与参与贡献

- 使用指南：[docs/user-guide.md](docs/user-guide.md) · 架构说明：[docs/architecture.md](docs/architecture.md) · 变更记录：[CHANGELOG.md](CHANGELOG.md) · 安全策略：[SECURITY.md](SECURITY.md)
- 参与贡献：见 [CONTRIBUTING.md](CONTRIBUTING.md) 与 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)。
