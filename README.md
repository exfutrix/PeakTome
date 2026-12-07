# VideoKB · 多平台 AI 视频知识库

把抖音 / YouTube / Bilibili 上的优质视频，自动转化为结构化 Obsidian 学习笔记，并整合成系统化知识体系。

[English](README_EN.md)

## 特性

- **多平台**：抖音、YouTube、Bilibili 统一采集，未来可按接口扩展新平台。
- **自动知识提取**：视频 → 逐字稿 → AI 结构化笔记（一句话结论 / 核心观点 / 实操步骤与代码 / 延伸问题）。
- **专题整合（MOC）**：多条同主题视频自动合并为系统化学习指南，逐条附来源双链、严格溯源。
- **本地优先**：视频、逐字稿、笔记、数据库等**文件**都保存在本地；但默认配置下，转写音频会发往剪映云、逐字稿会发往 LLM API（见下方「数据边界与隐私」）。
- **防覆盖**：`manual_lock` + AI-SYNC 区块隔离，绝不覆盖你的手工批注。
- **模型可切换**：任意 OpenAI 兼容供应商（DeepSeek / Gemini / Claude / Ollama / Moonshot…）。

## 支持的平台

| 平台 | 采集方式 | 字幕 | 登录要求 |
|---|---|---|---|
| 抖音 | TikTokDownloader（外部工具，本地扫描） | 无官方字幕 → ASR | Cookie（存于 TikTokDownloader） |
| YouTube | yt-dlp | 官方字幕 → ASR | 公开内容无需；私人数据需 OAuth/Cookie |
| Bilibili | yt-dlp | 官方字幕 → ASR | 公开内容无需；收藏夹/稍后再看需 Cookie |

## 工作原理

```text
平台适配器（采集/下载/字幕）
        │  统一 VideoRecord
        ▼
转写（官方字幕优先 → 已有 .srt → ASR）
        │
        ▼
AI 分析（结构化笔记 / MOC 专题整合）
        │
        ▼
Obsidian 知识库（防覆盖写入）
```

## 快速开始

### 1. 环境要求

- Python ≥ 3.11
- ffmpeg（自行安装：winget / choco / brew / apt）
- （仅抖音）[TikTokDownloader](https://github.com/JoeanAmier/TikTokDownloader) 5.8，需 Python ≥ 3.12

### 2. 安装

```bash
git clone <repo-url>
cd videokb
python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate
pip install -e ".[download,test]"   # 需要语音转写时加 asr
```

### 3. 配置

```bash
copy .env.example .env    # Linux/macOS: cp .env.example .env
# 编辑 .env，至少填写 LLM_API_KEY
```

### 4. 使用

```bash
# 本地自检（不调用外部 API）
python -m videokb selftest

# 抖音增量（先运行 TikTokDownloader 完成采集下载）
python -m videokb incremental --platform douyin --limit 25

# 手动导入 YouTube 视频，然后增量处理
python -m videokb import "https://www.youtube.com/watch?v=..." --platform youtube
python -m videokb incremental --platform youtube --limit 5

# 跨视频专题汇总
python -m videokb moc 记忆 --min-notes 3

# 检索 / 查看 / 失败记录
python -m videokb search RAG
python -m videokb show <platform_id> --platform douyin
python -m videokb failures
```

## 命令速查

| 命令 | 说明 |
|---|---|
| `incremental` | 增量全流程：采集 → 转写 → AI 笔记 |
| `import <url>` | 手动导入视频/列表链接 |
| `list` | 列出知识库条目 |
| `search <关键词>` | 按关键词/平台/分类/标签/作者检索 |
| `show <id>` | 查看元数据 + AI 摘要预览 |
| `reanalyze [id]` | 重新生成 AI 摘要 |
| `failures` | 查看失败记录 |
| `moc <主题>` | 跨视频专题汇总 |
| `migrate` | 旧库迁移（一次性） |
| `selftest` | 本地自检 |

## 目录结构

```text
videokb/
├── src/videokb/          # 核心包
│   ├── adapters/         # 平台适配器（douyin/youtube/bilibili）
│   ├── providers/        # AI Provider（openai_compat 等）
│   ├── transcription/    # 转写（官方字幕 → ASR）
│   ├── ai/               # 笔记生成 + MOC 整合
│   ├── knowledge/        # Obsidian 防覆盖写入
│   ├── storage/          # SQLite 持久化 + 迁移
│   ├── models/           # 统一数据模型
│   └── ui/               # CLI
├── tests/                # pytest
├── docs/                 # 设计文档 / 开发文档
└── scripts/              # secret_scan.py 等
```

## 配置项（.env）

| 变量 | 说明 | 默认 |
|---|---|---|
| `AI_PROVIDER` | AI 供应商 | openai_compat |
| `LLM_API_KEY` | 模型 API Key（必填） | - |
| `LLM_BASE_URL` | API 地址 | https://api.deepseek.com/v1 |
| `LLM_MODEL` | 笔记模型 | deepseek-chat |
| `ASR_ENGINE` | 转写引擎 | jianying |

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

- **新平台**：实现 `PlatformAdapter`（参考 `src/videokb/adapters/example.py`）。
- **新模型**：实现 `AIProvider`（参考 `src/videokb/providers/example.py`）。

## 许可证

- 核心代码：**MIT**。
- 第三方：TikTokDownloader（GPL-3.0，外部工具、不内置）；yt-dlp（Unlicense）；ffmpeg（用户自行安装）。

## 参与贡献

见 [CONTRIBUTING.md](CONTRIBUTING.md) 与 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)。
