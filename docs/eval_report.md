# PeakTome RAG 量化评测报告

## 运行元数据

- **测试集**：`eval/eval_queries.json`（50 条查询）
- **语料来源**：eval_queries synthetic (labeled; collection peaktome_eval)
- **运行模式**：`live-qdrant+fastembed`
- **嵌入后端**：`fastembed`
- **Qdrant**：`http://127.0.0.1:6333`（集合 `peaktome_eval`）
- **向量置信度阈值**：`PEAKTOME_MIN_VECTOR_SCORE=0.55`
- **索引分块数**：22
- **耗时拆分**：检索 / 重排 / LLM 生成分开统计；TTFT 为首字延迟（流式优先）
- **备注**：评测语料写入专用集合 peaktome_eval；不修改用户生产集合 peaktome_notes。

## 模式对比

| 模式 | Hit@3 | MRR | 平均检索 ms | 平均重排 ms | 平均 LLM ms | 平均 TTFT ms | 平均 Token 成本 (USD) |
|---|---:|---:|---:|---:|---:|---:|---:|
| `keyword` | 0.7000 | 0.6800 | 0.33 | 0.00 | 0.00 | 0.00 | 0.000000 |
| `vector` | 0.7000 | 0.6267 | 38.01 | 0.00 | 0.00 | 0.00 | 0.000000 |
| `hybrid+rerank` | 0.9000 | 0.8367 | 26.88 | 37.00 | 1223.94 | 615.78 | 0.000025 |

## LLM 小样本（流式 TTFT）

- **样本数**：3
- **语料标注**：eval_queries synthetic (labeled)
- **平均 TTFT**：615.78 ms
- **平均总 Token**：175.3
- **平均单次 Token 成本**：$0.000025

## 说明

- **Hit@3**：相关文档是否出现在 Top-3；`no_answer` 类在空召回时记命中。
- **MRR**：第一个相关结果位次的倒数平均。
- **hybrid+rerank**：关键词 + 向量 RRF 融合后再 Rerank；重排耗时单独统计。
- **TTFT / Token 成本**：仅在启用 `--llm-sample` 时填入 hybrid+rerank 行；keyword/vector 为 0。
- 本报告由 `python eval/benchmark_rag.py` 生成，指标来自真实检索打分逻辑，非手写死表。
