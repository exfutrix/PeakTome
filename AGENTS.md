# PeakTome · AI 协同开发护栏

> 给 Agent / 贡献者的短护栏。产品品牌 **PeakTome**；Python 包名、CLI、环境变量前缀仍为 `peaktome`。
> 详阅：`docs/architecture.md` · `CONTRIBUTING.md` · `SECURITY.md` · `.env.example` · `docs/user-guide.md`。
> 有任务规格时：复制 `docs/specs/_template.md` → `docs/specs/<topic>.md` 再动手。

---

## 1. 项目底线

**一句话定位**：Local-first 视频知识引擎——抖音 / YouTube / Bilibili 经「适配器 → 转写 → LLM → Obsidian 安全写入」，SQLite 跟踪 `asr_status` / `note_status`。

**红线（违反即停，勿找变通）**

1. **密钥与隐私**：不读、不改、不提交 `.env`、`cookies.txt`、真实 Vault / `archive/` 个人数据；禁止把 Key 写进测试夹具或文档示例。
2. **依赖克制**：不引入无必要重依赖；核心仅 `openai` / `json-repair` / `PyYAML`。可选 `[download]`=`yt-dlp`、`[asr]`=`videocaptioner`（**GPL：禁止进程内 import，仅 subprocess CLI**）。
3. **范围控制**：不顺手重构未点名的模块；不「顺便」改 CLI 文案、无关测试、依赖版本。
4. **测试先行**：改 Bug / 加功能必须 **先写失败测试，再改实现**；无自动化验收视为未完成。
5. **笔记安全**：永不覆盖用户手写区——`manual_lock` + `<!-- AI-SYNC-START/END -->` + Vault 边界；越界 / symlink / Junction fail-closed。
6. **输出脱敏**：日志、CLI stderr、doctor、Checkpoint、SQLite error 字段须走 `utils/log.redact_secrets`；禁止回显 Cookie / Bearer / PEM。

**数据边界提醒**：默认 ASR/LLM 可能出网；纯离线需 `ASR_ENGINE=whisper-cpp` + 本地 Ollama。Agent 不得假设用户已离线。

---

## 2. 标准命令（3 秒本地护栏）

根目录、venv 已激活，且已执行 `pip install -e ".[test]"`（平台下载加 `[download]`，ASR 加 `[asr]`）：

```bash
pytest -q
python -m peaktome selftest
python scripts/secret_scan.py
```

| 命令 | 用途 | 备注 |
|---|---|---|
| `pytest -q` | 全量单测（临时目录隔离） | CI 同款；也可用 `pytest -ra` 看 skip 原因 |
| `python -m peaktome selftest` | 本地自检，不打外部 API | CONTRIBUTING 必跑 |
| `python scripts/secret_scan.py` | 防密钥/隐私泄漏进仓 | 唯一在仓脚本护栏 |
| `python -m peaktome doctor` | 只读环境诊断 | 可选；不改文件、不外呼、不打印密钥 |

**工具缺口（已核对仓库）**：

- **无 Ruff**：`pyproject.toml` 未声明 `ruff`，无 `ruff.toml` / `[tool.ruff]`。本地与 CI **不要假设** `ruff check .` 可用。
- **无** 根级 `requirements.txt`；API 层用 `requirements-api.txt`（与核心解耦）。
- `scripts/` 业务护栏脚本目前主要是 `secret_scan.py`（另有历史 `pipeline.py` / bat，新逻辑进包内 CLI）。

通过标准：上述三条退出码均为 0，且 diff 不含 `.env` / Cookie / 个人媒体。

---

## 3. 代码映射与解耦规则

### 3.1 目录职责

| 路径 | 职责 |
|---|---|
| `src/peaktome/cli.py` | 19 子命令入口（`python -m peaktome`） |
| `pipeline.py` | 全部 `run_*` 编排（CLI / watch / ingest 共用） |
| `watch.py` / `local_server.py` / `console.py` | 剪贴板 + `127.0.0.1:17865` 控制台 / SSE / ingest |
| `config.py` / `doctor.py` | 跨平台路径与 `.env`；只读诊断 |
| `adapters/` | 平台采集；抖音=本地目录，YT/B 站=yt-dlp；`@register_adapter` |
| `transcription/` | 官方字幕 → `.srt` → ASR；内存 Glossary |
| `providers/` | `AIProvider`；`openai_compat` + `@register_provider` |
| `ai/` | 笔记、Map-Reduce、时间戳核验、MOC、prompts |
| `knowledge/` | Vault 扫描、防覆盖写入、只读 Validator |
| `storage/` | SQLite `items`、Online Backup、Restore Journal、迁移 |
| `models/` | `Platform` / `SourceType` / `VideoRecord` |
| `utils/` | 脱敏、路径安全、剪贴板/通知 |
| `api/` | 可选 FastAPI（`uvicorn api.server:app`） |
| `browser-extension/` | MV3；字幕/音频直送本机 |
| `tests/` | pytest；禁止依赖开发者真实 Vault |
| `scripts/` | `secret_scan.py` 等；业务逻辑不沉此处 |
| `docs/` / `docs/specs/` | 架构文档与半屏任务规格 |

### 3.2 强制解耦

- **适配器 ↔ 流水线**：只经 `VideoRecord`；平台解析细节不得泄漏进 `pipeline` / `ai` / `knowledge`。
- **`pipeline.py` 禁止**直接 import `openai` 等模型 SDK；经 `providers.get_provider` 或测试注入的 `AIProvider`。
- **ASR**：只经 `transcription`；禁止核心包 import `videocaptioner`。
- **`api/server.py`**：阻塞流水线用 `await run_in_threadpool(...)`；`APISettings` 字段名与环境变量 **逐字对齐**。
- **写入**：`write_note_safely(..., vault_dir=...)` 必填；资格预检后再付费 LLM。
- **扩展**：新平台改 `enums.Platform` + 照 `adapters/example.py`；新模型照 `providers/example.py`。

### 3.3 入口速查

```text
CLI/watch/extension → pipeline.run_* → adapters → transcription → ai → knowledge + storage
可选：api/server.py --(threadpool)--> pipeline.run_ingest_payload
```

常用 CLI：`incremental` / `add` / `watch` / `moc` / `backup` / `doctor` / `selftest`。
抖音：**禁止**指望 URL 直连下载——先 TikTokDownloader 落盘，再 `incremental --platform douyin`。

风格：Python ≥3.11；注释/文档中文，标识符英文；类型标注尽量补齐。

---

## 4. 踩坑记录（持续追加）

> 追加格式：`- YYYY-MM-DD · 现象 → 正确做法`。与代码不符时标注「待核」。

- `run_incremental(..., source=None)`：**交给各适配器**。`DouyinAdapter.collect(None)` 扫描 `TIKTOK_DOWNLOAD_DIR` 默认目录；**禁止**在 pipeline 对抖音写死「source 为空则跳过」。
- `re.sub` 替换文本含 `\` 或组引用时：用 **`lambda m: ...`**（或正确转义），避免 `bad escape`。当前仓多为字面替换；新增动态 replacement 时仍适用。
- `APISettings`（`api/server.py`）字段如 `peaktome_api_port` / `peaktome_api_key` 须与 env **逐字一致**；漏字母会静默落到默认值。
- `tests/test_backup_hardening.py`：真实子进程 + WAL 时序，全量偶发红时 **单独复跑该文件** 再定性；勿一口咬定确定性回归。
- `2026-12-11` · 当前 Windows 本机未安装 Docker Desktop，本地 Qdrant 冒烟依赖官方 `qdrant.exe`（`127.0.0.1:6333`，配合 `QDRANT__STORAGE__STORAGE_PATH`）；`docker-compose.qdrant.yml` 主要供后续 Linux 云服务器部署。勿提交 `.qdrant-bin/` / `.qdrant-storage/`。
- `2026-12-12` · `tests/conftest.py` 须把**仓库根目录**与 `src/` 一并加入 `sys.path`，否则直接跑 `pytest.exe` 时 `import api.server` 会失败；优先 `python -m pytest`。
- `2026-12-12` · Windows 上 Qdrant `delete_collection` 后可能残留 `.qdrant-storage/collections/<name>`，同名 `create_collection` 会 400 → 停 `qdrant.exe` 后删残留目录；评测脚本仅在向量维度不匹配时删建，并使用专用集合 `peaktome_eval`。

---

## 5. 任务开工清单（每次）

1. 填写 `docs/specs/<topic>.md`（只做 / 不做 / 完成标准）。
2. 先补失败测试于 `tests/`，再改实现。
3. 跑第 2 节三条命令；密钥相关改动再确认未触及 `.env` / Cookie。
4. Diff 只含规格内文件；新踩坑写入第 4 节。
5. **本次护栏约定**：只增规范与 CI——不改业务代码除非规格明确要求。

疑问优先查 `docs/architecture.md` 与现有测试；不确定时缩小 diff，而不是扩大猜测面。

合并前再扫一眼：有无业务代码误改、有无密钥进仓、有无跨层耦合新增。
