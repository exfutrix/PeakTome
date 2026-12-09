# PeakTome 开源发布准备与合规清单

> **适用范围**：PeakTome（GitHub：`exfutrix/PeakTome`，Python 包与 CLI 保留 `peaktome`）公开仓库的合规基线、安全门禁与版本路线图说明。
> **配套文档**：[README.md](../README.md) · [README_EN.md](../README_EN.md) · [user-guide.md](user-guide.md) · [architecture.md](architecture.md) · [SECURITY.md](../SECURITY.md)
> **发布红线**：未经项目负责人明确授权，不得自动创建远程仓库、配置 Remote、推送代码或发布正式 Release。

---

## 1. 公开仓库结构基线

当前仓库已具备以下公开协作文件：

```text
仓库根文件
  README.md / README_EN.md        # 中英文文档（已同步 18 个 CLI 命令与功能边界）
  LICENSE                         # MIT（核心代码）
  CONTRIBUTING.md                 # 贡献指南
  CODE_OF_CONDUCT.md              # 社区行为准则
  SECURITY.md                     # 安全策略与默认数据边界说明
  CHANGELOG.md                    # 变更日志（Keep a Changelog）
  .gitignore                      # 敏感配置、Cookie、数据库与 WAL/SHM/备份锁产物、媒体与第三方工具排除规则
  .env.example                    # 全量配置项占位符模板
  pyproject.toml                  # 包元数据、依赖分组与 pytest 配置

.github/
  ISSUE_TEMPLATE/
    bug_report.yml
    feature_request.yml
  PULL_REQUEST_TEMPLATE.md
  workflows/ci.yml                # Ubuntu + Windows × Python 3.11 / 3.12：pytest -ra + selftest + secret_scan

scripts/
  secret_scan.py                  # 发布前敏感信息扫描（见 §3）

tests/                            # 自动化 pytest 套件（完全隔离在临时目录）
docs/                             # user-guide.md / architecture.md / release-plan.md
```

---

## 2. 许可证与第三方依赖边界（已核实）

核心包 `src/peaktome` 采用 **MIT** 许可证（见 [LICENSE](../LICENSE)）。全部直接依赖、可选依赖与外部工具的许可证已核实如下：

| 组件 | 声明位置 | 已核实许可证 | 分发与调用边界 |
|---|---|---|---|
| PeakTome 核心代码（`src/peaktome`） | 仓库源码 | **MIT** | 本仓库原创代码 |
| `openai` | `pyproject.toml` 核心依赖 | **Apache-2.0** | 运行时直接依赖，与 MIT 兼容 |
| `json-repair` | `pyproject.toml` 核心依赖 | **MIT** | 运行时直接依赖，与 MIT 兼容 |
| `PyYAML` | `pyproject.toml` 核心依赖 | **MIT** | 运行时直接依赖，与 MIT 兼容 |
| `pytest` | `pyproject.toml` `[test]` 可选依赖 | **MIT** | 仅测试开发使用，与 MIT 兼容 |
| `yt-dlp` | `pyproject.toml` `[download]` 可选依赖 | **Unlicense** | 可选下载/字幕依赖，无传染性 |
| `httpx` | `pyproject.toml` `[asr]` 可选依赖 | **BSD-3-Clause** | 可选依赖，与 MIT 兼容 |
| `videocaptioner`（`WEIFENG2333/VideoCaptioner`） | `pyproject.toml` `[asr]` 可选依赖 | **GPL-3.0**（已核实 PyPI 1.4.2 元数据与 `LICENSE` 及 GitHub 仓库） | **仓库不内置、不复制、不分发其源码或二进制**；`src/peaktome/transcription/videocaptioner.py` **不在进程内 `import videocaptioner`**，仅通过独立外部 CLI 子进程 `subprocess.run([sys.executable, "-m", "videocaptioner", ...])` 调用。用户若通过 `pip install -e ".[asr]"` 或单独安装使用，需自行遵守 GPL-3.0 条款；商业/闭源下游如希望避免在环境中安装 GPL-3.0 可选包，可不安装 `[asr]` 并实现自定义 `Transcriber`。 |
| `TikTokDownloader`（DouK-Downloader） | 仅文档说明，不在 `pyproject.toml` | **GPL-3.0** | **不内置、不分发源码**，仅作为抖音本地下载外部工具由用户自行安装 |
| `ffmpeg` | 仅文档说明，不在 `pyproject.toml` | **LGPL / GPL** | **不随仓库分发二进制**，由用户通过系统包管理器自行安装 |

**合规红线**：
1. 绝不将 `TikTokDownloader`、`videocaptioner` 或 `ffmpeg` 的源码/二进制提交或打包进本仓库（`tools/` 已被 `.gitignore` 排除）。
2. 核心运行依赖（`dependencies`）保持纯宽松许可证（Apache-2.0 / MIT），不将 GPL 组件放入默认核心依赖，也不在源码中进程内 `import` GPL 模块。

---

## 3. 安全与隐私门禁

### 3.1 `.gitignore` 覆盖要求

仓库 `.gitignore` 必须持续覆盖以下本地产物（同时保留 `!.env.example` 例外）：
- 敏感配置与 Cookie：`.env`、`.env.*`（除 `.env.example`）、`cookies.txt`、`*cookie*.txt`、`*cookies*.json`
- 个人数据与知识库：`ObsidianVault/`、`archive/`、`data/`、`analysis_cache/`、`metadata.csv`
- SQLite 及伴生/运维文件：`*.db`、`*.sqlite3`、`*.db-wal`、`*.db-shm`、`*.db-journal`、`*.sqlite3-wal`、`*.sqlite3-shm`、`*.sqlite3-journal`、`*.peaktome.lock`、`*.restore_journal.json`、`*.db.meta.json`、`*.sqlite3.meta.json`、`*.db.corrupt.*`、`*.sqlite3.corrupt.*`、`*.corrupt_evidence`、`*.wal_evidence`、`*.shm_evidence`、`*.evidence.json`、`.peaktome_tmp_*`、`.peaktome_prev_*`、`.peaktome_restore_*`、`.peaktome_bak_*`、`.peaktome_json_*`、`.peaktome_cp_*`
- 媒体与字幕：`*.mp4`、`*.mov`、`*.mkv`、`*.mp3`、`*.m4a`、`*.webm`、`*.wav`、`*.aac`、`*.flac`、`*.ogg`、`*.opus`、`*.wma`、`*.srt`、`*.vtt`
- 第三方工具：`tools/`

### 3.2 敏感信息扫描（`scripts/secret_scan.py` + CI）

发布前及每次 push/PR 的 CI 均运行 `python scripts/secret_scan.py`，命中即以退出码 `1` 阻断，覆盖：
1. 常见云与模型 API Key（`sk-`、Google `AIza`、AWS `AKIA`）。
2. GitHub 经典与细粒度 Token（`ghp_` / `gho_` / `ghu_` / `ghs_` / `ghr_`、`github_pat_`）。
3. PEM 私钥块头（RSA / EC / DSA / OPENSSH / PKCS8 私钥标记）。
4. Cookie / Session / Token 赋值模式（`cookie` / `sessionid` / `msToken` / `ttwid` / `passport` 等）。
5. 本地绝对路径（Windows 盘符路径、POSIX 家目录路径）。

### 3.3 运行态安全

| 项 | 当前落地 |
|---|---|
| 日志脱敏 | `src/peaktome/utils/log.py` 的 `redact_secrets` 过滤密钥、Cookie 与 Token 值 |
| 只读诊断脱敏 | `peaktome doctor` 仅报告配置状态（`configured` / `missing`），剥离 URL 凭据与查询参数，绝不输出密钥片段或长度 |
| 凭证边界 | 密钥仅存本地 `.env`，仓库只提供占位符 `.env.example` |

---

## 4. 版本管理与发布流程

- **分支模型**：`main`（稳定主干）+ 独立特性分支 + Pull Request。
- **合并门禁**：双平台 CI（`ubuntu-latest` + `windows-latest` × Python `3.11` / `3.12`）执行 `pytest -ra`、`python -m peaktome selftest` 与 `python scripts/secret_scan.py` 全绿。
- **版本与记录**：语义化版本（SemVer）+ Keep a Changelog（[CHANGELOG.md](../CHANGELOG.md)）。
- **人工确认**：创建远程仓库、配置 Remote、执行 `git push`、打 Tag 与发布 Release 均需项目负责人显式授权。

---

## 5. 里程碑状态与后续路线图

### 5.1 已完成（当前 `main` 基线）

| 阶段 | 状态 | 核心交付物 |
|---|---|---|
| **v0.1 模块化重构与三平台基线** | ✅ 已完成 | 11 个模块包、统一 `VideoRecord` 与 SQLite `items` 表、抖音/YouTube/Bilibili 适配器、`migrate` 迁移、基础 CLI 与防覆盖写入 |
| **Stage 0 可靠性收口** | ✅ 已完成 | 采集与 Provider 修复、PyYAML 安全 Frontmatter、长视频分段 Map-Reduce 与断点恢复、SQLite Online Backup 与 Restore Journal 安全恢复、无损预算分批 MOC、路径隔离与音视频字段分离、端到端可靠性验证套件 |
| **Stage 1 Early A / A.1** | ✅ 已完成 | Obsidian 原子写入与故障保护、完整 Windows 保留设备名防护（含上标 `COM¹`–`COM³`/`LPT¹`–`LPT³`）、MOC 身份处理 |
| **Stage 1 Early B / B.1** | ✅ 已完成 | Provider 前导 `<think>` fail-closed 解析、只读确定性 Note Validator（适配真实混合 Obsidian Vault、隐藏目录排除、符号链接与越界防护）、双平台 CI |
| **Stage 1 Early C.1 / C.2 / C.3 / C.4** | ✅ 已完成 | 只读 `peaktome doctor` 诊断、基于真实字幕区间核验的视频时间戳深链接、确定性纯内存 SRT Glossary 术语纠偏（Python API）、Linux CI 备份并发测试确定性修复（`041d8bb`，双平台 4/4 CI 全绿） |
| **Closeout Batch 1 / 2.1 / 2.1.1** | ✅ 已完成 | PeakTome 品牌与公开文档对齐（`ae4d924`）、共享只读 `vault_scan.py` 边界加固与 NTFS Junction 防护（`0f97d8b`）、`write_note_safely` 强制必填 keyword-only `vault_dir` 安全契约（`2ea1cf2`，双平台 CI 4/4 全绿） |
| **Closeout Batch 2.2** | ✅ 已完成 | Obsidian `.md.tmp` 临时文件隔离与 AI 区身份校验、`reanalyze` 范围与缓存隔离、空/无效逐字稿 fail-closed 与付费 LLM 前资格预检、SQLite 写锁在 ASR 前释放与游标物化、全量密钥脱敏与精准 CLI 错误退出码、文档与配置模板同步 |

### 5.2 后续规划（暂未实现，按验收排期推进）

| 阶段 / 功能 | 状态 | 说明 |
|---|---|---|
| **Stage 1 Late** | 🗓️ 规划中 | 自然语言写作偏好、`ffprobe` 时长探测与 Brief/Deep 模板、两阶段 Agent 契约（`material` / `save-note`） |
| **Stage 2** | 🗓️ 规划中 | 媒体资产生命周期与安全清理、Markdown 复盘勾选闭环、按需关键帧与视觉补充 |
| **检索 / Web UI / 更多平台** | 🗓️ 按需评估 | SQLite FTS / 向量检索、可选 Web UI、社区扩展更多 `PlatformAdapter`（参考 `src/peaktome/adapters/example.py`） |
| **多租户 / 微服务 / 消息队列** | ❌ 明确不做 | 与单机 Local-First 定位冲突 |
