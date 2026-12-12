# Spec 002: 修复 RAG 三处隐患、接入 Rerank 与溯源问答（Week 2 收口）

- **分支名**：`feat/week2-rag-qa`
- **目标**：修复 Spec 001 的三个实现隐患，补齐视频内时间戳与 `note_path` 来源引用，接入 Rerank 重排与 `POST /api/v1/ask` 溯源问答，完成 Week 2 强制验收。
- **状态**：已验收合并（2026-12-12）

## 本次只做
1. **修复 3 个实现隐患**：
   - **Qdrant 自动恢复**：移除进程级“首次失败永久锁死降级”的状态缓存，改为每次请求按轻量超时尝试或带冷却时间重试，确保 Qdrant 恢复后无需重启服务即可自动切回向量检索。
   - **清理旧分块**：同一视频重新索引（`reindex`）前，先按 `platform + platform_id` 删除该文档在 Qdrant 中的旧分块再写入，杜绝分块变少时的旧数据残留。
   - **混合检索分数融合**：将 `hybrid` 模式的 `max(keyword_score, vector_score)` 替换为 **RRF（Reciprocal Rank Fusion）** 倒数排名融合，消除关键词 `1.0` 压制向量相似度的问题。
2. **视频内时间戳与来源引用**：
   - 分块时从笔记/字幕正文正则提取视频内时间点（如 `[02:15]` / `00:02:15`）存入 chunk 元数据 `video_timestamp`（若原文无时间点则显式置为 `null`，不再用发布/更新时间冒充）。
   - 在 `POST /api/v1/search` 响应中透出 `note_path` 与真实 `video_timestamp`。
3. **Rerank 重排与溯源问答（`POST /api/v1/ask`）**：
   - 在 `src/peaktome/rag/` 新增可注入的轻量 Rerank 重排器（默认支持 `fastembed` 或可降级），用于 `hybrid` 召回后的精排。
   - 在 `api/server.py` 新增 `POST /api/v1/ask`（需 `X-API-Key`）：调用 `hybrid + rerank` 召回 Top-K 片段，结合现有 LLM 配置生成自然语言回答，返回 `answer`、`citations`（含 `video_id`、`title`、`note_path`、`video_timestamp`、`snippet`、`score`）及 `elapsed_ms`。

## 本次明确不做
- **不做** 50 条测试集量化评测脚本与云服务器 Docker 部署（留给 Week 3 的 `Spec 003`）。
- **不修改** 现有 CLI 抓取流水线与真实 `archive/sync_state.db`。
- **不强制** 在 `pytest` 中下载外部大模型/重排权重（测试中必须用 Mock Reranker 与 Mock LLM，保证 CI 3 秒内跑通）。

## 怎么算做完（验收标准）
1. 新增/扩展 `tests/test_vector_store.py` 与 `tests/test_rerank_qa.py`，覆盖：
   - Qdrant 首次失败降级后，模拟恢复能自动切回向量检索；
   - 同一文档重索引且分块数变少时，旧多余分块被彻底清理；
   - `hybrid` 使用 RRF 融合，不会被关键词 `1.0` 机械覆盖；
   - 正文含时间点时正确提取 `video_timestamp`，`search` 与 `ask` 响应均包含 `note_path` 与 `citations`。
2. 本地护栏全绿：`pytest -q`、`python -m peaktome selftest`、`python scripts/secret_scan.py` 全部通过。
3. （可选留痕）在 `docs/specs/002-rerank-eval.md` 末尾补录一条本地真实库冒烟输出摘要，方便外部验收核对。

## 本地真实库冒烟留痕（2026-12-12）

> 环境：Windows 官方 `qdrant.exe` @ `127.0.0.1:6333` + `uvicorn api.server:app` @ `:8000`；`note_path` 仅保留文件名脱敏。

| 步骤 | 结果 |
|---|---|
| `POST /api/v1/rag/reindex` | **9 docs / 84 chunks**，`skipped=0`，`elapsed_ms=3802` |
| 检索链路 | `ask` 内部：向量召回 + Rerank 精排 + LLM 生成 |
| `POST /api/v1/ask` | query=`逆袭改变自己有哪些关键方法？`，`top_k=3`，命中 **3** 条 citations，`elapsed_ms=52648` |

脱敏后 `citations` 摘要：

| video_id | title（截断） | note_path（basename） | video_timestamp | score |
|---|---|---|---|---|
| `douyin:7707197365442071846` | VIbe知识大赏 学霸都在用的321记忆… | `…071846.md` | `00:06:38` | 8.3365 |
| `douyin:7715037136235334975` | 18分钟彻底讲透：2026如何向AI提问… | `…334975.md` | `00:06:06` | 8.1189 |
| `douyin:7704620780851563810` | Vibe知识大赏 学习开挂的7个方法… | `…563810.md` | `00:06:31` | 7.7999 |

回答摘要（截断）：能归纳「立即行动 / 个性化学习方案 / 反向提问明确目标 / 整理知识点与错题」等方法，且 citations 均含真实 `video_timestamp` 与笔记文件名。

## 修复冒烟留痕（2026-12-12 · `fix/week2-timestamp-hybrid`）

> 验证点：`video_timestamp` 优先方括号且跳过日期/时长；`ask` 走 **hybrid（关键词 + 向量 RRF）→ Rerank**；citations 附原文 snippet 便于核对时间点与正文。

| 步骤 | 结果 |
|---|---|
| `POST /api/v1/rag/reindex` | **9 docs / 84 chunks**，`skipped=0`，`elapsed_ms=3437` |
| 检索链路 | `ask`：SQLite 关键词 + Qdrant 向量 **RRF hybrid** → Rerank → LLM |
| `POST /api/v1/ask` | query=`逆袭改变自己有哪些关键方法？`，`top_k=3`，命中 **3** 条，`elapsed_ms=2786` |

脱敏 `citations`（含 snippet 摘录）：

1. **`douyin:7707197365442071846`** · `video_timestamp=00:06:38` · `note_path=…071846.md` · score=8.3365  
   snippet: `…需要个性化学习方案 [00:06:38]。  ## 值得进一步研究的问题…`（时间点出现在正文方括号中）

2. **`douyin:7715037136235334975`** · `video_timestamp=00:06:06` · `note_path=…334975.md` · score=8.1189  
   snippet: `…AI列出“什么是熵”“为什么房间变乱这个比喻有误导性”等关键问题。 - 进阶追问：“在这一块里，初学者最容易踩的坑…`

3. **`douyin:7704620780851563810`** · `video_timestamp=00:06:31` · `note_path=…563810.md` · score=7.7999  
   snippet: `…### 方法七：每天10分钟当日复盘 [00:06:31-00:07:11] - 误区：每天学到熄…`（时间点与章节标题一致）
