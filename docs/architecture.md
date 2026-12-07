# 多平台 AI 视频知识库 · 架构设计（第二阶段交付物）

> **项目工作名**：VideoKB（多平台 AI 视频知识库）· Python 包名 `videokb`
> **说明**：本文档源自内部技术审计整理（审计报告为个人文档，未随仓库公开）。
> **状态**：纯设计，本轮未改动任何代码

---

## 0. 定位与设计原则的落地方式

| 原则 | 在本架构中的具体落地 |
|---|---|
| **Local-first 本地优先** | 数据默认存用户本地目录（`~/.local/share/videokb` 或 `%LOCALAPPDATA%`，可配）；不依赖云服务器、不强制注册；敏感配置只存本地 `.env`；AI 供应商可自由切换 |
| **Modular 模块化** | 拆 10 个模块包（见 §2/§3），平台采集与公共处理严格解耦 |
| **Extensibility 可扩展** | 统一 `PlatformAdapter` / `AIProvider` / `Transcriber` 抽象基类 + 注册机制（见 §5/§6/§7） |
| **Simplicity 避免过度设计** | 单机 + SQLite + CLI 为核心；不引入多租户/微服务/消息队列/权限体系；OCR / Search / Web UI / Integration 仅预留接口 |
| **Community 社区协作** | 规范开源目录 + 示例适配器 + 开发文档 + CI（见 release-plan.md） |

---

## 1. 审计结论 → 架构决策映射

从《现有项目技术审计报告》提炼的 5 个必须解决的问题，及对应设计决策：

| 审计发现 | 架构决策 |
|---|---|
| 727 行单体脚本，7 大区块耦合 | 拆分为独立模块包，每模块单一职责、可独立测试 |
| DB schema 缺 `platform` 字段，无法表达多平台 | 新 `items` 表以 `(platform, platform_id)` 为主键，含平台维度 |
| 抖音假设散落 11 处（19 位 ID 提取、douyin.com 链接、favorite/like、CSV 中文列名等） | 全部下沉到 `adapters/douyin.py`，公共层只见统一 `VideoRecord` |
| Windows 盘符绝对路径硬编码（D 盘等） | 配置层用 `Path.home()` + `platformdirs` 跨平台默认值，仅 `.env` 覆盖 |
| LLM 调用无韧性、无重试、无脱敏 | `providers` 层统一重试/超时/JSON 修复 + `utils/log.py` 日志脱敏 |

**设计红线**：现有抖音功能在 v0.1 重构后必须继续可用（迁移旧库、保留 `manual_lock` + AI-SYNC 防覆盖机制、保留 jianying 引擎默认值）。

---

## 2. 总体架构（分层 + 数据流）

```text
                        ┌──────────────────────────────────────────┐
                        │  User Interface（CLI 优先，Web 预留）        │
                        │  videokb collect / transcribe / analyze /  │
                        │          moc / list / serve(预留)          │
                        └──────────────────┬───────────────────────┘
                                           │ 调用
┌────────────────────────────┐  ┌──────────▼──────────┐
│  Platform Adapters（采集层） │  │  Orchestrator 编排   │
│  ┌──────────────────────┐  │  │  （Pipeline 调度）    │
│  │ DouyinAdapter        │──┼──▶  collect → download │
│  │  (TikTokDownloader)  │  │  │  → subtitle → ASR    │
│  │ YouTubeAdapter       │  │  │  → AI 分析 → 笔记     │
│  │  (yt-dlp)            │  │  │  → 归档/索引         │
│  │ BilibiliAdapter      │  │  └─────────┬───────────┘
│  │  (yt-dlp)            │  │            │ 统一 VideoRecord
│  │ ExampleAdapter(示例) │  │            │
│  └──────────────────────┘  │            ▼
└────────────────────────────┘  ┌─────────────────────────────┐
                                │  公共处理流水线（平台无关）     │
                                │  Media Processing（ffmpeg）   │
                                │  Transcription（ASR/官方字幕）│
                                │  AI Processing（笔记/MOC/分类）│
                                │  Knowledge Mgmt（Obsidian 写入）│
                                └──────┬───────────────────┬───┘
                                       ▼                   ▼
                              Storage(SQLite)        ObsidianVault
                              Search(FTS 预留)        (本地 Markdown)
```

**核心约束**：采集层（Platform Adapters）与公共处理流水线之间只通过 **统一 `VideoRecord` 数据模型** 交接，平台差异绝不泄漏进公共层。

### 模块职责表

| 模块 | 职责 | 当前版本 | 未来版本 |
|---|---|---|---|
| Platform Adapters | 采集、下载、官方字幕、元数据标准化 | 3 个 + 1 示例 | 社区扩展 |
| Media Processing | ffmpeg 抽音频/抽帧、格式统一 | 抽音频 | 抽帧（补 BiliNote 场景） |
| Transcription | 官方字幕优先 → ASR（bijian/jianying/whisper） | ✅ | 更多引擎 |
| OCR | 画面文字提取 | **预留接口** | 实现 |
| AI Processing | 单视频笔记、专题 MOC、分类/标签 | ✅ | 更多分析能力 |
| Knowledge Mgmt | Obsidian 笔记写入（防覆盖）、目录分类 | ✅ | 其他后端（Notion/导出） |
| Storage | SQLite 持久化、去重、状态机、迁移 | ✅ | — |
| Search | 全文/向量检索 | **预留接口** | SQLite FTS / 向量 |
| UI | CLI（argparse/typer） | ✅ | Web UI |
| Integration | 第三方集成（导出/同步） | **预留接口** | 实现 |

---

## 3. 目标目录结构（仓库布局）

```text
videokb/                          # 仓库根
├── README.md  README_EN.md       # 双语文档
├── LICENSE  CONTRIBUTING.md  CODE_OF_CONDUCT.md  SECURITY.md  CHANGELOG.md
├── .gitignore  .env.example
├── pyproject.toml                # 包元数据 + 依赖分组 + 入口点(videokb=...)
├── .github/
│   ├── ISSUE_TEMPLATE/           # bug_report.yml / feature_request.yml
│   ├── PULL_REQUEST_TEMPLATE.md
│   └── workflows/                # ci.yml（pytest+secret-scan）/ release.yml
├── src/videokb/                  # 核心包（纯 Python，无平台硬编码）
│   ├── config.py                 # 配置加载/校验，Path.home() 默认值
│   ├── models/                   # 统一数据模型
│   │   ├── enums.py              # Platform / ItemStatus / SourceType
│   │   └── video.py              # VideoRecord / Collection / Transcript / Note
│   ├── adapters/
│   │   ├── base.py               # PlatformAdapter ABC + register/get_adapter
│   │   ├── douyin.py             # 包装 TikTokDownloader（本地目录+其 SQLite）
│   │   ├── youtube.py            # 包装 yt-dlp
│   │   ├── bilibili.py           # 包装 yt-dlp
│   │   └── example.py            # ★ 最小可运行示例适配器（开发文档用）
│   ├── providers/
│   │   ├── base.py               # AIProvider ABC + register/get_provider
│   │   ├── openai_compat.py      # OpenAI 兼容（DeepSeek/Gemini/Claude/Ollama）
│   │   └── example.py            # ★ 最小示例 Provider
│   ├── media/                    # ffmpeg 封装、抽音频、yt-dlp 下载封装
│   ├── transcription/
│   │   ├── base.py               # Transcriber ABC + register
│   │   ├── videocaptioner.py     # bijian/jianying/whisper-api/whisper-cpp
│   │   └── strategy.py           # 官方字幕优先 → ASR 回退
│   ├── ai/                       # prompts.py / notes.py / moc.py
│   ├── knowledge/                # obsidian.py（防覆盖写入）/ categories.py
│   ├── storage/                  # db.py（items 表）/ migrations.py（旧→新）
│   ├── ui/                       # cli.py（typer/argparse）
│   └── utils/                    # log.py（脱敏）/ retry.py / paths.py
├── tests/                        # pytest：models/adapters/providers/storage/knowledge
├── docs/                         # architecture.md / adapters.md / providers.md / data-model.md / deployment.md
└── scripts/                      # secret_scan.py（发布前敏感信息扫描）等
```

---

## 4. 统一数据模型

### 4.1 枚举与核心结构

```python
# models/enums.py
from enum import Enum

class Platform(str, Enum):
    DOUYIN = "douyin"
    YOUTUBE = "youtube"
    BILIBILI = "bilibili"
    # 未来: TIKTOK / XHS / ...（社区扩展）

class ItemStatus(str, Enum):
    PENDING = "pending"          # 已入库待下载
    DOWNLOADED = "downloaded"    # 媒体已下载
    TRANSCRIBED = "transcribed"  # 已得逐字稿
    ANALYZED = "analyzed"        # 已生成笔记
    FAILED = "failed"

class SourceType(str, Enum):
    FAVORITE = "favorite"        # 收藏夹/播放列表
    LIKE = "like"                # 点赞
    SUBSCRIPTION = "subscription"# 订阅/关注
    CHANNEL = "channel"          # 频道/UP主投稿
    SEARCH = "search"            # 搜索导入
    MANUAL = "manual"            # 手动粘贴链接
```

```python
# models/video.py
from dataclasses import dataclass, field, asdict
from .enums import Platform, ItemStatus, SourceType

@dataclass
class VideoRecord:
    platform: Platform                 # 平台
    platform_id: str                   # 平台唯一 ID（抖音19位 / YT video_id / B站BV号）
    title: str = ""
    author: str = ""                   # 作者昵称
    channel: str = ""                  # 频道/UP主主页标识（YT channel_id / B站 mid）
    description: str = ""              # 简介
    url: str = ""                      # 原始链接
    publish_time: str = ""
    duration: int = 0                  # 秒
    language: str = "auto"             # 转写语言（ISO 639-1 或 auto）
    source_type: SourceType = SourceType.FAVORITE
    collection_name: str = ""          # 来源收藏夹/播放列表名
    video_path: str = ""               # 本地视频路径
    subtitle_path: str = ""            # 官方字幕路径（若取得）
    audio_path: str = ""               # 抽出的音频路径
    transcript_path: str = ""          # 逐字稿路径
    note_path: str = ""                # 笔记路径
    status: ItemStatus = ItemStatus.PENDING
    category: str = ""                 # 一级分类（LLM 分配）
    tags: list[str] = field(default_factory=list)
    needs_visual: bool = False         # 低口播密度标记
    error: str = ""                    # 失败原因
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict:
        return asdict(self)
```

### 4.2 新数据库 Schema（items 表）与迁移

```sql
CREATE TABLE items (
    platform        TEXT NOT NULL,        -- douyin/youtube/bilibili
    platform_id     TEXT NOT NULL,        -- 平台唯一 ID
    title           TEXT DEFAULT '',
    author          TEXT DEFAULT '',
    channel         TEXT DEFAULT '',
    description     TEXT DEFAULT '',
    url             TEXT DEFAULT '',
    publish_time    TEXT DEFAULT '',
    duration        INTEGER DEFAULT 0,
    language        TEXT DEFAULT 'auto',
    source_type     TEXT DEFAULT 'favorite',
    collection_name TEXT DEFAULT '',
    video_path      TEXT DEFAULT '',
    subtitle_path   TEXT DEFAULT '',
    audio_path      TEXT DEFAULT '',
    transcript_path TEXT DEFAULT '',
    note_path       TEXT DEFAULT '',
    status          TEXT DEFAULT 'pending',
    category        TEXT DEFAULT '',
    tags_json       TEXT DEFAULT '[]',
    needs_visual    INTEGER DEFAULT 0,
    error           TEXT DEFAULT '',
    created_at      TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at      TEXT DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (platform, platform_id)
);
```

**迁移策略（向后兼容，不丢旧数据）**：`storage/migrations.py` 提供 `migrate_v1_to_v2()`——读取旧 `videos` 表（aweme_id），逐行写入新 `items` 表（platform='douyin', platform_id=aweme_id），保留 title/author/paths/status/category/tags 全部字段。迁移幂等、只跑一次，完成后旧表重命名 `videos_backup` 保留。

---

## 5. Platform Adapter 接口设计

### 5.1 抽象基类 + 注册机制

```python
# adapters/base.py
from abc import ABC, abstractmethod
from pathlib import Path
from videokb.models import Platform, VideoRecord

class PlatformAdapter(ABC):
    platform: Platform
    display_name: str = ""

    @abstractmethod
    def extract_id(self, url: str) -> str:
        """从分享链接提取平台唯一 ID（抖音19位 / YT 11位 / B站 BV号）。"""

    @abstractmethod
    def fetch_metadata(self, platform_id: str) -> VideoRecord:
        """拉取单条视频元数据（标题/作者/简介/时长/发布时间/语言）。"""

    @abstractmethod
    def collect(self, source: str, source_type: str) -> list[VideoRecord]:
        """批量采集：收藏夹/播放列表/频道/点赞/搜索。返回标准化 VideoRecord 列表。"""

    @abstractmethod
    def download(self, item: VideoRecord, dest_dir: Path) -> VideoRecord:
        """下载视频或音频到 dest_dir，回填 item.video_path/audio_path。"""

    @abstractmethod
    def fetch_subtitles(self, item: VideoRecord, dest_dir: Path) -> Path | None:
        """获取官方字幕（若存在），返回字幕文件路径或 None。"""

    def normalize(self, raw: dict) -> VideoRecord:
        """平台原始字段 → 统一模型（各适配器自行实现字段映射）。"""


_ADAPTERS: dict[str, type[PlatformAdapter]] = {}

def register_adapter(cls):
    """装饰器：把适配器注册到全局表，供配置/CLI 按平台名查找。"""
    _ADAPTERS[cls.platform.value] = cls
    return cls

def get_adapter(platform: str) -> PlatformAdapter:
    """按平台名实例化适配器（读取其专属配置/凭证）。"""
    cls = _ADAPTERS.get(platform)
    if cls is None:
        raise ValueError(f"未注册的平台适配器: {platform}")
    return cls()
```

### 5.2 三个适配器的实现要点

| 适配器 | 技术底座 | 凭证 | 关键实现点 |
|---|---|---|---|
| **DouyinAdapter** | 包装 TikTokDownloader（不 fork、不改源码） | 抖音 Cookie（存本地） | `collect` = 扫描其下载目录 + 读 `Volume/DouK-Downloader.db` 富元数据（替代手工导 CSV）；`download` 委托其 GUI/CLI 完成 |
| **YouTubeAdapter** | 包装 yt-dlp | OAuth 或 Cookie（可选，公开信息无需） | `collect` 支持播放列表/频道/订阅；`fetch_subtitles` 用 `--write-subs / --write-auto-subs`；私人数据如实区分授权范围与配额 |
| **BilibiliAdapter** | 包装 yt-dlp | Cookie（收藏夹/稍后再看需登录） | `collect` 支持收藏夹/投稿/稍后再看/合集；`fetch_metadata` 处理分P |

**设计要点**：Douyin 与 YT/Bili 的采集方式天然不同（前者本地 GUI 工具、后者在线 yt-dlp），但都收敛到同一 `VideoRecord`，公共流水线无感知。

### 5.3 最小可运行示例适配器（社区开发文档用）

```python
# adapters/example.py —— 社区开发者照此模板加新平台
from pathlib import Path
from videokb.adapters.base import PlatformAdapter, register_adapter
from videokb.models import Platform, VideoRecord

@register_adapter
class ExampleAdapter(PlatformAdapter):
    platform = Platform.DOUYIN          # 示例借用枚举位；真实新平台需在 enums.py 增加成员
    display_name = "示例平台"

    def extract_id(self, url: str) -> str: ...
    def fetch_metadata(self, platform_id: str) -> VideoRecord: ...
    def collect(self, source: str, source_type: str) -> list[VideoRecord]: ...
    def download(self, item: VideoRecord, dest_dir: Path) -> VideoRecord: ...
    def fetch_subtitles(self, item: VideoRecord, dest_dir: Path) -> Path | None: ...
```

---

## 6. AI Provider 接口设计

### 6.1 抽象基类 + OpenAI 兼容实现

```python
# providers/base.py
from abc import ABC, abstractmethod

class AIProvider(ABC):
    name: str = ""

    @abstractmethod
    def chat(self, messages, *, temperature=0.2, response_format=None) -> str:
        """通用对话，返回文本。"""

    @abstractmethod
    def structured_json(self, messages, *, temperature=0.2) -> dict:
        """强制结构化 JSON 输出（笔记生成/MOC 用），内部做 JSON 修复与重试。"""


_PROVIDERS: dict[str, type[AIProvider]] = {}

def register_provider(cls):
    _PROVIDERS[cls.name] = cls
    return cls

def get_provider(name: str, **kw) -> AIProvider:
    cls = _PROVIDERS.get(name)
    if cls is None:
        raise ValueError(f"未注册的 AI Provider: {name}")
    return cls(**kw)
```

```python
# providers/openai_compat.py —— 覆盖 DeepSeek/Gemini/Claude(经代理)/Ollama/Moonshot 等
from videokb.providers.base import AIProvider, register_provider

@register_provider
class OpenAICompatProvider(AIProvider):
    name = "openai_compat"
    def __init__(self, *, base_url: str, api_key: str, model: str, moc_model: str = None):
        self._client = ...            # openai.OpenAI(api_key=..., base_url=...)
        self.model = model
        self.moc_model = moc_model or model

    def chat(self, messages, *, temperature=0.2, response_format=None) -> str:
        # 内部：tenacity 重试 + 超时 + 日志脱敏
        ...

    def structured_json(self, messages, *, temperature=0.2) -> dict:
        # response_format={"type":"json_object"} + json_repair 兜底解析
        ...
```

**配置驱动**（`.env.example`）：

```bash
# 可选任意 OpenAI 兼容供应商，不绑定单一厂商
AI_PROVIDER=openai_compat
LLM_BASE_URL=https://api.deepseek.com/v1
LLM_MODEL=deepseek-chat
MOC_LLM_MODEL=deepseek-chat
# 转写引擎：bijian|jianying|whisper-api|whisper-cpp
ASR_ENGINE=jianying
```

---

## 7. 转写层（Transcription）接口

```python
# transcription/base.py
from abc import ABC, abstractmethod
from pathlib import Path
from videokb.models import VideoRecord

class Transcriber(ABC):
    name: str = ""
    @abstractmethod
    def transcribe(self, media_path: Path, *, language: str, out_dir: Path) -> Path:
        """音频/视频 → .srt，返回逐字稿路径。"""

# 官方字幕优先策略（transcription/strategy.py）
def obtain_transcript(item: VideoRecord, *, transcriber: Transcriber) -> VideoRecord:
    """顺序：官方字幕(adapter.fetch_subtitles) → 已有 .srt → ASR(transcriber)。"""
```

**语言分流规则**：中文/英文 → `jianying`/`bijian`（免费云 ASR）；其他语言 → `whisper-api`/`whisper-cpp`（带 `--language`）。策略层按 `item.language` 自动选引擎。

---

## 8. 知识管理 / 存储层（复用现有正确设计）

- **Obsidian 后端**（`knowledge/obsidian.py`）：整体迁移现有 `write_obsidian_note_safely`，**原样保留** `manual_lock` + `<!--AI-SYNC-START/END-->` 防覆盖机制、分类目录落位、`needs_visual` 警告。唯一改动：frontmatter 的 `douyin_id` 泛化为 `platform` + `platform_id`。
- **存储层**（`storage/db.py`）：幂等 upsert（改为主键 `(platform, platform_id)`）、状态机流转、断点续跑语义不变。

---

## 9. 预留但不实现的模块（遵循"避免过度设计"）

| 模块 | 本轮动作 | 未来版本触发条件 |
|---|---|---|
| OCR | 暂不实现（路线图保留，无占位代码） | 用户有大量无字幕录屏/PPT 视频需求时 |
| Search | 暂不实现（路线图保留）；当前用文件名/目录浏览 | 笔记量级达到百级，检索成刚需时（先 SQLite FTS，后向量） |
| Integration | 暂不实现（路线图保留） | 出现导出/同步第三方需求时 |
| Web UI | 仅保留 `serve` 子命令占位；当前 CLI 即交付 | CLI 稳定后按需引入 |
| 多租户/微服务/消息队列/权限 | **不建** | 本项目定位明确排除 |

---

## 附：本设计与"复用现有代码"的对应关系

| 现有 pipeline.py 区块 | 去向 | 改动量 |
|---|---|---|
| ① 配置 load_dotenv_file | config.py | 小改（跨平台默认值） |
| ② 入库 ingest_* | adapters/* + storage/db.py | 中改（拆平台、加 platform 主键） |
| ③ 转写 run_asr_for_pending | transcription/* | 小改（抽 Transcriber + 语言分流） |
| ④ AI generate_notes_for_pending | providers/* + ai/notes.py | 中改（抽 Provider，加重试/JSON 修复） |
| ⑤ 写笔记 write_obsidian_note_safely | knowledge/obsidian.py | 微改（字段泛化） |
| ⑥ MOC synthesize_topic_moc | ai/moc.py | 微改 |
| ⑦ CLI + self-test | ui/cli.py + tests/ | 重构（拆子命令，self-test 转 pytest） |
