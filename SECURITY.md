# 安全策略（Security Policy）

## 报告漏洞

请通过 GitHub 的 **Security Advisory**（私密）或联系维护者报告安全漏洞，**切勿**在公开 Issue 中披露漏洞细节。我们会在确认后尽快响应。

## 安全约定（贡献者必须遵守）

本项目会接触用户的个人账号与收藏数据，请严格遵守：

1. **绝不提交**以下内容到仓库：
   - API Key（如 `sk-...`、`AIza...`）、Token、Cookie、密码；
   - 手机号、邮箱、真实姓名等个人标识；
   - 用户的视频、逐字稿、笔记、数据库。
2. 敏感配置仅保存在本地 `.env`（已被 `.gitignore` 排除），仓库只提供占位符 `.env.example`。
3. 第三方工具与可选 GPL 组件不随仓库分发：TikTokDownloader（GPL-3.0）、ffmpeg 二进制由用户自行安装；可选语音转写依赖 `videocaptioner`（GPL-3.0，位于 `[asr]` 分组）不在进程内 `import`，仅作为独立外部 CLI 子进程调用，用户按需安装并遵守 GPL-3.0 条款。
4. 发布前运行敏感信息扫描：`python scripts/secret_scan.py`。

## 数据边界（默认模式）

| 数据 | 默认去向 |
|---|---|
| 视频 / 音频文件 | 仅本机 |
| 逐字稿 / 笔记 / 数据库文件 | 仅本机 |
| 转写时的音频 | 剪映云（ASR_ENGINE=jianying/bijian） |
| 生成笔记时的逐字稿 | LLM API（LLM_BASE_URL） |

纯离线：`ASR_ENGINE=whisper-cpp` + 本地 Ollama。⚠️ 切勿在桌面/云同步目录保存明文 Cookie。

## 支持版本

| 版本 | 支持状态 |
|---|---|
| 0.1.x | 支持中 |

## 日志脱敏

程序内建日志与错误脱敏（`utils/log.py`），会自动过滤 API Key、JSON 引号凭据、`Authorization: Bearer/Basic`、URL 凭据、GitHub/HuggingFace/Slack Token、Cookie 与 PEM 私钥块等敏感值，并覆盖 SQLite 错误记录、Checkpoint、CLI 错误输出与只读 `doctor` 诊断。
