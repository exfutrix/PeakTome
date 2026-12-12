# Spec 003: RAG 量化评测、Docker Compose 一键部署与作品集封板（Week 3）

- **分支名**：`feat/week3-eval-deploy`
- **目标**：产出可复现的 50 条 RAG 量化评测对比报告，补齐 API + Qdrant 的 Docker Compose 一键部署配置，并更新 README 中的架构、评测数据与生产排障说明。
- **状态**：已验收合并（2026-12-12）

## 本次只做
1. **50 条测试集与离线量化评测脚本**：
   - 新增 `eval/eval_queries.json`（50 条覆盖自然语言语义、精确术语、带时间点定位及无答案边界的测试集）与 `eval/benchmark_rag.py`。
   - 脚本一键对比 `keyword`、`vector`、`hybrid+rerank` 三种模式，输出 Markdown 表格：包含 `Hit@3`、`MRR`、平均检索/重排耗时（与 LLM 生成耗时拆分统计），并将最新结果保存至 `docs/eval_report.md`。
2. **Docker 化部署与环境说明**：
   - 新增 `Dockerfile`（封装 PeakTome FastAPI 服务）与 `docker-compose.yml`（编排 `peaktome-api` + `qdrant` 两个服务，带健康检查、数据卷持久化与 `.env` 注入）。
   - 若本机具备 Docker/WSL2 环境，执行一次 `docker compose up -d` 启动并跑通 `/health` 与 `/api/v1/search` 冒烟；若本机仍无 Docker，则通过 `docker compose config` 校验或编写静态配置校验单测，并在文档中注明 Linux 云服务器一键部署命令。
3. **简历级 README 更新**：
   - 在 `README.md` 新增：系统架构流（采集 → SQLite/Qdrant → RRF 融合 + Rerank → 溯源问答）、评测对比表摘要、`docker compose` 一键启动步骤，以及一节《生产级排障与容错设计》（总结 Qdrant 冷却自动恢复、重索引清理旧分块、时间戳防误判正则）。

## 本次明确不做
- **不做** 前端 WebUI 界面、OCR/VLM 抽帧或说话人分离（防止范围膨胀）。
- **不修改** 现有 CLI 抓取流水线与真实 `archive/sync_state.db`。
- **不强制** `pytest` 单元测试依赖外网或下载大型模型权重（评测与配置单测均须支持离线/Mock 快速跑通）。

## 怎么算做完（验收标准）
1. 新增 `tests/test_eval_benchmark.py`：验证评测脚本指标计算（Hit@3 / MRR）及报告生成逻辑无误。
2. 运行 `python eval/benchmark_rag.py` 可稳定输出 50 条测试集的 Markdown 对比表格并生成 `docs/eval_report.md`。
3. `Dockerfile` 与 `docker-compose.yml` 语法规范、无硬编码密钥，且与 `.env.example` 字段一致。
4. 本地护栏全绿：`pytest -q`、`python -m peaktome selftest`、`python scripts/secret_scan.py` 全部通过。