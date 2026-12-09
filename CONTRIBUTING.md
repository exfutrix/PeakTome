# PeakTome 贡献指南

感谢你参与 PeakTome 项目的贡献！为保持向后兼容，项目内部 Python 包名与 CLI 命令保留为 `peaktome`。以下是参与本项目的方式。

## 开发环境

```bash
git clone https://github.com/exfutrix/PeakTome.git
cd PeakTome
python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate
pip install -e ".[test,download]"
# 如需开发或测试语音转写，可追加可选依赖 asr（包含 GPL-3.0 的外部 CLI 工具 videocaptioner，不在进程内 import）：
# pip install -e ".[test,download,asr]"
```

## 开发流程

1. Fork 本仓库并 clone。
2. 从 `main` 创建功能分支：`git checkout -b feature/xxx`。
3. 编写代码与测试。
4. 提交前运行：`pytest -ra`、`python -m peaktome selftest` 与 `python scripts/secret_scan.py`。
5. 推送分支并发起 Pull Request（需双平台 CI 全绿）。

## 代码风格

- Python 3.11+，尽量标注类型。
- 函数与模块保持单一职责。
- 注释与文档用中文，代码标识符用英文。

## 测试

```bash
pytest -ra
python -m peaktome selftest
python scripts/secret_scan.py
```

## 添加新平台适配器

1. 在 `src/peaktome/models/enums.py` 的 `Platform` 枚举增加成员。
2. 实现 `PlatformAdapter`（参考 `adapters/example.py`），用 `@register_adapter` 注册。
3. 实现 `extract_id / collect / download / fetch_subtitles` 等方法。
4. 补充测试与文档。

## 添加新 AI Provider

1. 实现 `AIProvider`（参考 `providers/example.py`），用 `@register_provider` 注册。
2. 实现 `chat` 与 `structured_json`。

## 安全红线

- 绝不提交 API Key / Cookie / Token / 个人数据。
- 提交前运行 `python scripts/secret_scan.py`。
