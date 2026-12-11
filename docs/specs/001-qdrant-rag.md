# Spec 001: 接入 Qdrant 向量检索与混合搜索降级

## 元信息

- 分支名：`feat/qdrant-rag`
- 目标：为 PeakTome 接入本地 Qdrant 向量检索，升级 `/api/v1/search` 支持自然语言语义检索，并保留现有 SQLite 检索作为无损降级兜底。
- 状态：已验收合并（2026-12-11）

## 本次只做

1. **容器与配置**：新增 `docker-compose.qdrant.yml` 一键拉起本地 Qdrant 服务；在 `.env.example` 补充 `QDRANT_URL`（默认 `http://127.0.0.1:6333`）与 `EMBEDDING_MODEL`（默认轻量中文 BGE 模型）配置项；将 `qdrant-client` 等必要依赖写入 `pyproject.toml` 的 `[project.optional-dependencies] api`（CI 安装的是 `peaktome[api]` / `peaktome[test]`），并同步补到 `requirements-api.txt`（不可只改后者）。
2. **独立向量模块**：新建 `src/peaktome/rag/vector_store.py`，实现 Markdown 笔记/转写文本的固定窗口分块（Chunking）、向量化写入 Qdrant（按 `platform:platform_id + chunk_idx` 幂等去重）以及 Top-K 语义召回。
3. **API 无损升级**：升级 `api/server.py` 中的 `POST /api/v1/search`，新增可选参数 `mode`（`keyword` / `vector` / `hybrid`，默认 `hybrid`）；若 Qdrant 未启动或连接超时，自动记录日志并平滑降级为现有 SQLite `LIKE` 检索，确保接口不崩溃。

## 实际落地补充

> 相对初稿规格，验收时额外落地的入口与运行说明：

- **批量索引接口**：新增 `POST /api/v1/rag/reindex`（需 `X-API-Key`），读取当前 SQLite `items` 表的 `note_path` / `transcript_path`，一键批量写入 Qdrant；响应含 `indexed_docs` / `indexed_chunks` / `skipped`。
- **嵌入依赖**：`[api]` / `requirements-api.txt` 同时引入 `qdrant-client` 与 `fastembed`（默认 `BAAI/bge-small-zh-v1.5`）；单测注入 Mock Embedding，不下载模型。
- **Windows 冒烟**：本机无 Docker Desktop 时，用官方 `qdrant.exe` 监听 `127.0.0.1:6333` 完成真实库 reindex + `mode=vector` 冒烟；`docker-compose.qdrant.yml` 供后续 Linux 云部署。

## 本次明确不做

- **不修改**现有 CLI 视频抓取、ASR 转写与 `src/peaktome/pipeline.py` 核心逻辑。
- **不做**独立前端页面，也不在本次引入 Rerank 重排模型与 50 条测试集评测（留给 `Spec 002`）。
- **不触碰**真实 `archive/sync_state.db` 与本地 `.env` 文件（冒烟仅只读业务数据、不改 `.env`）。

## 怎么算做完（验收标准）

1. 新增 `tests/test_vector_store.py`：基于 `QdrantClient(":memory:")` 与轻量 Mock Embedding，验证分块、幂等写入、Top-K 召回与来源元数据映射全部通过。
2. 扩展 `tests/test_api.py`：覆盖 `mode="vector"` / `mode="hybrid"` 正常返回，以及 Qdrant 不可用时自动降级为 SQLite 检索并返回 `200` 的用例；并覆盖 `POST /api/v1/rag/reindex` 鉴权与索引计数。
3. 本地护栏全绿：`pytest -q`、`python -m peaktome selftest`、`python scripts/secret_scan.py` 全部通过且工作区无敏感信息泄露（仓库未配置 Ruff，不以 `ruff check` 为门禁）。
