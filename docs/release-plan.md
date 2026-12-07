# 开源发布准备与分阶段实施计划（第二阶段交付物·下）

> **配套文档**：architecture.md · user-guide.md
> **原则**：直接公开 GitHub 仓库、社区协作；但**未经用户确认，不建仓库、不推送、不发布正式版本**。

---

## 1. 开源项目结构清单（发布前须全部就绪）

```text
仓库根文件
  README.md              # 中文主文档：定位/特性/快速开始/FAQ
  README_EN.md           # 英文文档（等价内容）
  LICENSE                # MIT（核心代码）
  CONTRIBUTING.md        # 贡献指南：分支/PR/开发环境/代码风格/测试
  CODE_OF_CONDUCT.md     # 社区行为准则（Contributor Covenant）
  SECURITY.md            # 安全上报流程 + 严禁提交的敏感内容清单
  CHANGELOG.md           # 版本变更记录（Keep a Changelog 格式）
  .gitignore             # .env / 数据目录 / tools / *.db / *.mp4 / *.srt 等
  .env.example           # 全部配置项的占位符模板（含注释）
  pyproject.toml         # 包元数据 + 依赖分组 + CLI 入口点
  lock 文件（如 uv.lock / requirements*.txt）

.github/
  ISSUE_TEMPLATE/
    bug_report.yml       # Bug 报告模板（含环境/复现步骤/日志）
    feature_request.yml  # 功能建议模板
  PULL_REQUEST_TEMPLATE.md
  workflows/
    ci.yml               # push/PR 触发：pytest + lint + secret-scan
    release.yml          # tag 触发：构建 + 打 Release + 发布 PyPI（可选）

scripts/
  secret_scan.py         # 发布前敏感信息扫描（见 §3）

tests/                   # pytest 单元/集成测试
docs/                    # architecture / adapters / providers / data-model / deployment
```

---

## 2. 许可证策略（含第三方依赖边界）

| 组件 | 许可证 | 处置 |
|---|---|---|
| 本项目核心代码（src/videokb） | **MIT**（推荐） | 宽松、社区友好，便于第三方复用 |
| TikTokDownloader（DouK-Downloader 5.8） | GPL-3.0（copyleft） | **不内置、不分发其源码**，仅作外部工具调用；文档明确"需自行安装" |
| yt-dlp | Unlicense（公有领域） | 作为核心依赖直接依赖，无传染性 |
| openai SDK | Apache-2.0 | 直接依赖，兼容 |
| videocaptioner | 待核对其许可证 | 若为传染性需评估，否则列可选依赖 |
| ffmpeg | LGPL/GPL（二进制构建常为 GPL） | **不随仓库分发二进制**，文档要求用户自行安装（winget/choco/brew/apt） |

**关键决策**：核心代码 MIT 可行，前提是**永不把 GPL 的 TikTokDownloader 源码和 GPL 的 ffmpeg 二进制提交进仓库**。二者都在 `tools/` 下且已 gitignore，发布时须再次确认。

---

## 3. 安全与隐私清单（发布前自动化扫描）

### 3.1 严禁进入仓库的内容（.gitignore 硬规则）

```text
# 敏感配置
.env
# 个人数据与产物
ObsidianVault/
archive/
data/
*.db
*.sqlite3
# 媒体与逐字稿
*.mp4 *.mov *.mkv *.mp3 *.m4a
*.srt *.vtt
# 元数据（含账号昵称/收藏夹名）
metadata.csv
# 第三方工具（含 GPL 源码与二进制）
tools/
```

### 3.2 敏感信息扫描（scripts/secret_scan.py + CI 自动执行）

扫描规则（命中即报错，阻断合并/发布）：
1. **API Key 模式**：`sk-` 开头、`AIza`、`ghp_/gho_/github_pat_/ghs_/ghu_/ghr_/ghb_/ghe_/gha_/ght_/ghv_/ghn_/ghm_/ghi_/ghq_/ghk_/ghx_/ghw_/ghc_/ghd_/ghe_/ghf_/ghg_/ghh_/ghj_/ghl_/ghs_/ght_/ghu_/ghv_/ghw_/ghx_/ghy_/ghz_/gh0_/gh1_/gh2_/gh3_/gh4_/gh5_/gh6_/gh7_/gh8_/gh9_/gha` 等。
2. **Cookie / Token**：包含 cookie / sessionid / msToken / ttwid / passport 等键名，或长 base64 串。
3. **本地绝对路径**：Windows 盘符路径（如 C 盘 / D 盘）或 /home/<user> 等。
4. **个人标识**：手机号、邮箱、真实姓名（按用户提供的脱敏名单）。

### 3.3 运行态安全

| 项 | 方案 |
|---|---|
| 日志脱敏 | `utils/log.py` 统一 redactor，过滤 key/cookie/token 值后再写日志 |
| 文件权限 | 敏感文件（.env、含 Cookie 的 settings.json）仅当前用户可读 |
| 凭证存储 | 优先环境变量与 .env；绝不写进源码/配置模板 |

---

## 4. 版本管理与发布流程

- **分支模型**：`main`（稳定，只进已测代码）+ 独立 `feature/*` 分支 + Pull Request 合并。
- **合并门禁**：CI（pytest + lint + secret-scan）全绿才允许合并。
- **版本**：语义化版本（SemVer）；重要版本打 Git Tag；通过 GitHub Releases 发布。
- **CHANGELOG**：Keep a Changelog 格式，每次 PR 同步更新。
- **红线**：未经用户确认，不创建远程仓库、不推送、不发布正式版本。

---

## 5. 分阶段实施计划（里程碑）

| 版本 | 目标 | 交付物 | 验收标准 | 影响范围 |
|---|---|---|---|---|
| **v0.1 模块化重构** | 在不破坏抖音的前提下完成工程化 | 拆包后的 src/videokb + 迁移脚本 + .env.example + pytest | 旧 5 条抖音记录迁移成功；`manual_lock` 防覆盖仍生效；`--self-test` 通过 | 代码结构大改，抖音功能行为不变 |
| **v0.2 YouTube** | 接入 YouTube | YouTubeAdapter + 官方字幕 + whisper 回退 | 导入单链接/播放列表，生成笔记 | 新增模块，不动抖音 |
| **v0.3 Bilibili** | 接入 Bilibili | BilibiliAdapter + 收藏夹/投稿/稍后再看 | 收藏夹批量采集，生成笔记 | 新增模块，不动抖音 |
| **v0.4 统一 AI** | AI Provider 抽象 + MOC 完善 | providers/* + ai/moc.py | 三家平台统一走同一 AI 流程；专题整合带溯源 | 公共 AI 层 |
| **v0.5 管理界面** | CLI 完善 + 可选 Web | ui/cli.py 子命令 + serve 占位 | 按平台/收藏夹/标签筛选、搜索、批量处理 | 交互层 |
| **v1.0 开源发布** | 发布就绪 | 全部文档 + CI + 安全扫描 + Release | 新开发者按 README 独立跑通；secret-scan 通过 | 全项目 |

---

## 6. 当前版本必须完成 vs 未来版本

### 6.1 必须在本轮改造完成（v0.1，影响发布质量）

1. **模块化拆分**：pipeline.py 727 行 → 10 个模块包（复用全部现有逻辑，不重写）。
2. **platform 字段 + 旧库迁移**：items 表新 schema，`migrate_v1_to_v2()` 幂等迁移旧 5 条。
3. **跨平台路径**：移除全部 Windows 盘符硬编码，改用 `Path.home()/platformdirs` + .env 覆盖。
4. **.env.example + 完善 .gitignore**：占位符模板 + 数据/媒体/tools 排除规则。
5. **日志脱敏**：`utils/log.py` redactor。
6. **LLM/ASR 韧性**：重试 + 超时 + JSON 修复（用已装未用的 tenacity/json_repair）。
7. **pytest 基础测试**：迁移 `--self-test` 三断言 + 数据模型/适配器/存储的单元测试。
8. **CLI 子命令**：`collect/transcribe/analyze/moc/list`。

### 6.2 可留到未来版本（明确不做，避免过度设计）

| 功能 | 延期原因 |
|---|---|
| OCR 画面文字提取 | 需引入重依赖，当前仅占位接口 |
| Search（FTS/向量检索） | 笔记量级尚小，文件名浏览够用 |
| Web UI | CLI 已满足个人使用，待稳定 |
| Integration / 导出格式 | 无明确需求 |
| 更多平台（TikTok/XHS 等） | 社区按 adapter 模板自行扩展 |
| 多租户/微服务/消息队列/权限 | 定位明确排除 |

---

## 7. 社区贡献架构（配套开发文档）

| 文档 | 内容 |
|---|---|
| docs/architecture.md | 本设计文档（架构/数据流/模块职责） |
| docs/data-model.md | VideoRecord 字段逐项说明 + items 表 schema + 状态机 |
| docs/adapters.md | PlatformAdapter 接口逐方法说明 + 注册机制 + 示例适配器走读 |
| docs/providers.md | AIProvider 接口 + OpenAI 兼容配置 + 加新供应商步骤 |
| docs/deployment.md | Windows 11 / Linux / macOS 三平台安装与配置教程 |
| adapters/example.py | ★ 最小可运行示例适配器（新增平台照此改） |
| providers/example.py | ★ 最小示例 Provider |

**开发者体验目标**：一个陌生开发者按 README 能在 15 分钟内完成"克隆 → 装依赖 → 配 .env → 启动 → 导入视频 → 生成笔记 → 查看知识库"全流程。
