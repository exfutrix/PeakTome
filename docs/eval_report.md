# PeakTome RAG 量化评测报告

## 运行元数据

- **测试集**：`eval/eval_queries.json`（50 条查询）
- **运行模式**：`live-qdrant`
- **嵌入后端**：`mock`
- **Qdrant**：`http://127.0.0.1:6333`（集合 `peaktome_eval`）
- **索引分块数**：22
- **检索/重排耗时**：下表为各模式在全部查询上的**平均毫秒**（与 LLM 生成耗时拆分；本评测默认不调用 LLM，`LLM ms` 为 0）
- **备注**：评测语料写入专用集合 peaktome_eval；不修改用户生产集合 peaktome_notes。

## 模式对比

| 模式 | Hit@3 | MRR | 平均检索 ms | 平均重排 ms | 平均 LLM ms |
|---|---:|---:|---:|---:|---:|
| `keyword` | 0.7000 | 0.6800 | 0.20 | 0.00 | 0.00 |
| `vector` | 0.6200 | 0.5033 | 15.25 | 0.00 | 0.00 |
| `hybrid+rerank` | 0.7200 | 0.6400 | 16.57 | 0.01 | 0.00 |

## 说明

- **Hit@3**：相关文档是否出现在 Top-3；`no_answer` 类在空召回时记命中。
- **MRR**：第一个相关结果位次的倒数平均。
- **hybrid+rerank**：关键词 + 向量 RRF 融合后再 Rerank；重排耗时单独统计。
- 本报告由 `python eval/benchmark_rag.py` 生成，指标来自真实检索打分逻辑，非手写死表。
