"""PeakTome RAG 量化评测：keyword / vector / hybrid+rerank。

用法：
  python eval/benchmark_rag.py              # 离线：内存 Qdrant + mock 嵌入
  python eval/benchmark_rag.py --live       # 对接本机 qdrant.exe:6333（集合 peaktome_eval）
  python eval/benchmark_rag.py --live --embed fastembed

pytest 只测指标/报告逻辑；本脚本可跑真实检索与打分。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

DEFAULT_QUERIES = Path(__file__).resolve().parent / "eval_queries.json"
DEFAULT_REPORT = ROOT / "docs" / "eval_report.md"
EVAL_COLLECTION = "peaktome_eval"
RRF_K = 60
MOCK_DIM = 32
# 与线上 PEAKTOME_MIN_VECTOR_SCORE 对齐（默认 0.55）
def _default_min_vector_score() -> float:
    import os

    raw = os.environ.get("PEAKTOME_MIN_VECTOR_SCORE", "0.55")
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 0.55


MIN_VECTOR_SCORE = _default_min_vector_score()
# 粗略 Token 单价（USD / 1K tokens），可用环境变量覆盖；仅用于报告估算
DEFAULT_USD_PER_1K_TOKENS = 0.00014

# 与语料主题对齐的 mock 嵌入词表（确定性，免下载模型）
_MOCK_TOPICS = (
    "rag",
    "检索",
    "增强",
    "幻觉",
    "embedding",
    "bge",
    "向量",
    "cosine",
    "rrf",
    "hybrid",
    "融合",
    "排名",
    "rerank",
    "cross",
    "encoder",
    "精排",
    "qdrant",
    "冷却",
    "恢复",
    "obsidian",
    "manual_lock",
    "ai-sync",
    "vault",
    "抖音",
    "tiktok",
    "incremental",
    "whisper",
    "离线",
    "ollama",
    "moc",
    "专题",
    "双链",
    "时间戳",
    "srt",
    "深链接",
    "map-reduce",
    "checkpoint",
    "fastapi",
    "search",
    "ask",
    "citations",
    "脱敏",
    "cookie",
    "redact",
    "分块",
    "chunk",
    "reindex",
    "sqlite",
    "asr_status",
    "note_status",
    "yt-dlp",
    "浏览器",
    "插件",
    "doctor",
    "selftest",
    "backup",
    "restore",
    "glossary",
    "架构",
    "peaktome",
    "排障",
    "正则",
    "video_timestamp",
    "时长",
    "更新时间",
)


@dataclass
class ModeMetrics:
    hit_at_3: float
    mrr: float
    retrieve_ms: float
    rerank_ms: float
    llm_ms: float = 0.0
    ttft_ms: float = 0.0
    token_cost: float = 0.0


def hit_at_k(ranked_ids: list[str], relevant: set[str] | Iterable[str], k: int = 3) -> float:
    """Hit@k；无答案（relevant 空）时：空召回记 1，否则 0。"""
    rel = set(relevant)
    top = list(ranked_ids[:k])
    if not rel:
        return 1.0 if not top else 0.0
    return 1.0 if any(x in rel for x in top) else 0.0


def mean_reciprocal_rank(ranked_ids: list[str], relevant: set[str] | Iterable[str]) -> float:
    """MRR；无答案时：空召回记 1，否则 0。"""
    rel = set(relevant)
    if not rel:
        return 1.0 if not ranked_ids else 0.0
    for i, vid in enumerate(ranked_ids, start=1):
        if vid in rel:
            return 1.0 / float(i)
    return 0.0


def aggregate_mode_metrics(rows: list[ModeMetrics]) -> ModeMetrics:
    n = max(len(rows), 1)
    return ModeMetrics(
        hit_at_3=sum(r.hit_at_3 for r in rows) / n,
        mrr=sum(r.mrr for r in rows) / n,
        retrieve_ms=sum(r.retrieve_ms for r in rows) / n,
        rerank_ms=sum(r.rerank_ms for r in rows) / n,
        llm_ms=sum(r.llm_ms for r in rows) / n,
        ttft_ms=sum(r.ttft_ms for r in rows) / n,
        token_cost=sum(r.token_cost for r in rows) / n,
    )


def load_eval_data(path: Path | None = None) -> dict[str, Any]:
    p = Path(path or DEFAULT_QUERIES)
    return json.loads(p.read_text(encoding="utf-8"))


def mock_embed_fn(texts: list[str]) -> list[list[float]]:
    out: list[list[float]] = []
    for t in texts:
        low = (t or "").lower()
        vec = [0.0] * MOCK_DIM
        for i, key in enumerate(_MOCK_TOPICS):
            if key.lower() in low:
                vec[i % MOCK_DIM] += 1.0
        for i, ch in enumerate((t or "").encode("utf-8")[:MOCK_DIM]):
            vec[i] += (ch % 7) / 100.0
        norm = sum(v * v for v in vec) ** 0.5 or 1.0
        out.append([v / norm for v in vec])
    return out


def _score_keyword(doc: dict[str, Any], query: str) -> float:
    kw = query.strip().lower()
    if not kw:
        return 0.0
    score = 0.0
    if kw in (doc.get("title") or "").lower():
        score = max(score, 1.0)
    if kw in (doc.get("description") or "").lower():
        score = max(score, 0.7)
    tags = doc.get("tags") or []
    tag_blob = " ".join(str(x) for x in tags).lower()
    if kw in tag_blob or any(kw in str(t).lower() for t in tags):
        score = max(score, 0.6)
    if kw in (doc.get("author") or "").lower():
        score = max(score, 0.5)
    if kw in (doc.get("text") or "").lower():
        score = max(score, 0.45)
    # 分词粗匹配：查询词拆开后命中正文
    parts = [p for p in kw.replace("/", " ").replace("=", " ").split() if len(p) >= 2]
    if parts:
        blob = " ".join(
            [
                str(doc.get("title") or ""),
                str(doc.get("description") or ""),
                tag_blob,
                str(doc.get("text") or ""),
            ]
        ).lower()
        hits = sum(1 for p in parts if p in blob)
        if hits:
            score = max(score, min(0.95, 0.35 + 0.15 * hits))
    return score


def keyword_search(corpus: list[dict[str, Any]], query: str, top_k: int) -> list[dict[str, Any]]:
    scored = []
    for doc in corpus:
        s = _score_keyword(doc, query)
        if s > 0:
            scored.append((s, doc))
    scored.sort(key=lambda x: x[0], reverse=True)
    out = []
    for s, doc in scored[:top_k]:
        out.append(
            {
                "video_id": doc["video_id"],
                "title": doc.get("title") or "",
                "snippet": (doc.get("text") or doc.get("description") or "")[:200],
                "score": float(s),
            }
        )
    return out


def merge_rrf(
    keyword_items: list[dict[str, Any]],
    vector_items: list[dict[str, Any]],
    top_k: int,
    *,
    rrf_k: int = RRF_K,
) -> list[dict[str, Any]]:
    scores: dict[str, float] = {}
    meta: dict[str, dict[str, Any]] = {}

    def _acc(items: list[dict[str, Any]]) -> None:
        for rank, it in enumerate(items):
            vid = it["video_id"]
            scores[vid] = scores.get(vid, 0.0) + 1.0 / (rrf_k + rank + 1)
            prev = meta.get(vid)
            if prev is None:
                meta[vid] = dict(it)
            else:
                snippet = prev["snippet"] if len(prev.get("snippet") or "") >= len(it.get("snippet") or "") else it.get("snippet")
                meta[vid] = {
                    "video_id": vid,
                    "title": prev.get("title") or it.get("title") or "",
                    "snippet": snippet or "",
                    "score": 0.0,
                }

    _acc(keyword_items)
    _acc(vector_items)
    merged = []
    for vid, sc in scores.items():
        base = meta[vid]
        merged.append(
            {
                "video_id": vid,
                "title": base.get("title") or "",
                "snippet": base.get("snippet") or "",
                "score": round(sc, 6),
            }
        )
    return sorted(merged, key=lambda x: x["score"], reverse=True)[:top_k]


def _build_vector_store(client: Any, embed_fn: Callable[[list[str]], list[list[float]]], dim: int):
    from peaktome.rag.vector_store import VectorStore

    return VectorStore(
        client=client,
        collection_name=EVAL_COLLECTION,
        embed_fn=embed_fn,
        vector_size=dim,
        window=200,
        overlap=40,
    )


def _resolve_embed(backend: str) -> tuple[Callable[[list[str]], list[list[float]]], int, str]:
    name = (backend or "mock").lower()
    if name == "fastembed":
        from peaktome.rag.vector_store import make_fastembed_fn

        fn, dim = make_fastembed_fn()
        return fn, dim, "fastembed"
    return mock_embed_fn, MOCK_DIM, "mock"


def _make_client(live: bool, qdrant_url: str) -> tuple[Any, str]:
    from qdrant_client import QdrantClient

    if live:
        client = QdrantClient(url=qdrant_url, timeout=5.0, check_compatibility=False)
        client.get_collections()
        return client, qdrant_url
    return QdrantClient(":memory:"), ":memory:"


def _vector_size_of(store: Any) -> Optional[int]:
    try:
        info = store._client.get_collection(store.collection_name)
        params = getattr(getattr(info, "config", None), "params", None)
        vectors = getattr(params, "vectors", None)
        size = getattr(vectors, "size", None)
        return int(size) if size is not None else None
    except Exception:
        return None


def _ensure_eval_collection(store: Any) -> None:
    """确保评测集合存在且维度匹配；避免 Windows 上 delete 残留导致无法重建。"""
    from qdrant_client.http import models as qm

    client = store._client
    name = store.collection_name
    names = {c.name for c in client.get_collections().collections}
    if name in names:
        existing = _vector_size_of(store)
        if existing == store.vector_size:
            return
        # 维度不一致才删建；删失败则换集合名后缀由调用方处理不了，直接抛错
        client.delete_collection(name)
        time.sleep(0.3)
    try:
        client.create_collection(
            collection_name=name,
            vectors_config=qm.VectorParams(
                size=store.vector_size, distance=qm.Distance.COSINE
            ),
        )
    except Exception as e:
        # 若元数据已无但目录残留，提示清理；仍尝试复用失败则抛出
        if "already exists" in str(e).lower():
            raise RuntimeError(
                f"Qdrant 集合 {name} 目录残留且元数据不一致；"
                f"请停止 qdrant 后删除 storage/collections/{name} 再重试"
            ) from e
        raise


def _ensure_corpus_indexed(store: Any, corpus: list[dict[str, Any]]) -> int:
    """重建评测集合文档；返回写入 chunk 总数。"""
    _ensure_eval_collection(store)

    total = 0
    for doc in corpus:
        platform = str(doc.get("platform") or "")
        platform_id = str(doc.get("platform_id") or "")
        if ":" in str(doc.get("video_id") or "") and (not platform or not platform_id):
            platform, platform_id = str(doc["video_id"]).split(":", 1)
        text = str(doc.get("text") or doc.get("description") or "")
        n = store.upsert_document(
            platform=platform,
            platform_id=platform_id,
            text=text,
            metadata={
                "title": doc.get("title") or "",
                "note_path": f"eval/{doc.get('video_id')}.md",
                "publish_time": "2026-12-01",
            },
        )
        total += int(n)
    return total


def _vector_search_items(
    store: Any,
    query: str,
    top_k: int,
    *,
    min_score: Optional[float] = None,
) -> list[dict[str, Any]]:
    threshold = float(MIN_VECTOR_SCORE if min_score is None else min_score)
    hits = store.search(query, top_k=max(top_k * 3, top_k))
    best: dict[str, dict[str, Any]] = {}
    for h in hits:
        score = float(h.score)
        if score < threshold:
            continue
        vid = f"{h.platform}:{h.platform_id}"
        item = {
            "video_id": vid,
            "title": h.title or "",
            "snippet": (h.text or "")[:200],
            "score": score,
            "text": h.text or "",
        }
        prev = best.get(vid)
        if prev is None or item["score"] > prev["score"]:
            best[vid] = item
    return sorted(best.values(), key=lambda x: x["score"], reverse=True)[:top_k]


def _get_reranker(*, prefer_identity: bool = False):
    from peaktome.rag.rerank import IdentityReranker, make_reranker

    if prefer_identity:
        return IdentityReranker()
    try:
        return make_reranker()
    except Exception:
        return IdentityReranker()


def hybrid_rerank_search(
    corpus: list[dict[str, Any]],
    store: Any,
    query: str,
    top_k: int,
    reranker: Any,
) -> tuple[list[dict[str, Any]], float, float]:
    """返回 (ranked_items, retrieve_ms, rerank_ms)。"""
    t0 = time.perf_counter()
    kw = keyword_search(corpus, query, top_k=max(top_k * 2, top_k))
    vec = _vector_search_items(store, query, top_k=max(top_k * 2, top_k))
    fused = merge_rrf(kw, vec, top_k=max(top_k * 3, top_k))
    # 候选文本：优先向量 snippet，否则关键词
    by_id = {it["video_id"]: it for it in vec}
    for it in kw:
        by_id.setdefault(it["video_id"], it)
    candidates = []
    for it in fused:
        base = by_id.get(it["video_id"], it)
        candidates.append(
            {
                "video_id": it["video_id"],
                "title": base.get("title") or it.get("title") or "",
                "snippet": base.get("snippet") or it.get("snippet") or "",
                "text": base.get("text") or base.get("snippet") or "",
                "score": it["score"],
            }
        )
    retrieve_ms = (time.perf_counter() - t0) * 1000.0

    t1 = time.perf_counter()
    if not candidates:
        return [], retrieve_ms, 0.0
    texts = [c.get("text") or c.get("snippet") or "" for c in candidates]
    ranked = reranker.rerank(query, texts, top_k=top_k)
    out = []
    for idx, score in ranked:
        if 0 <= idx < len(candidates):
            c = dict(candidates[idx])
            c["score"] = float(score)
            out.append(c)
    rerank_ms = (time.perf_counter() - t1) * 1000.0
    return out, retrieve_ms, rerank_ms


def render_markdown_report(
    comparison: dict[str, ModeMetrics],
    *,
    dataset_path: str,
    query_count: int,
    run_mode: str,
    embed_backend: str,
    qdrant_url: str,
    notes: str = "",
    indexed_chunks: int = 0,
    corpus_source: str = "eval_queries synthetic",
    min_vector_score: float = 0.55,
    llm_sample: Optional[dict[str, Any]] = None,
) -> str:
    lines = [
        "# PeakTome RAG 量化评测报告",
        "",
        "## 运行元数据",
        "",
        f"- **测试集**：`{dataset_path}`（{query_count} 条查询）",
        f"- **语料来源**：{corpus_source}",
        f"- **运行模式**：`{run_mode}`",
        f"- **嵌入后端**：`{embed_backend}`",
        f"- **Qdrant**：`{qdrant_url}`（集合 `{EVAL_COLLECTION}`）",
        f"- **向量置信度阈值**：`PEAKTOME_MIN_VECTOR_SCORE={min_vector_score}`",
        f"- **索引分块数**：{indexed_chunks}",
        "- **耗时拆分**：检索 / 重排 / LLM 生成分开统计；TTFT 为首字延迟（流式优先）",
    ]
    if notes:
        lines.append(f"- **备注**：{notes}")
    lines.extend(
        [
            "",
            "## 模式对比",
            "",
            "| 模式 | Hit@3 | MRR | 平均检索 ms | 平均重排 ms | 平均 LLM ms | 平均 TTFT ms | 平均 Token 成本 (USD) |",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for mode in ("keyword", "vector", "hybrid+rerank"):
        m = comparison[mode]
        lines.append(
            f"| `{mode}` | {m.hit_at_3:.4f} | {m.mrr:.4f} | {m.retrieve_ms:.2f} | "
            f"{m.rerank_ms:.2f} | {m.llm_ms:.2f} | {m.ttft_ms:.2f} | {m.token_cost:.6f} |"
        )
    if llm_sample:
        lines.extend(
            [
                "",
                "## LLM 小样本（流式 TTFT）",
                "",
                f"- **样本数**：{llm_sample.get('n', 0)}",
                f"- **语料标注**：{llm_sample.get('corpus_source', corpus_source)}",
                f"- **平均 TTFT**：{float(llm_sample.get('avg_ttft_ms', 0.0)):.2f} ms",
                f"- **平均总 Token**：{float(llm_sample.get('avg_total_tokens', 0.0)):.1f}",
                f"- **平均单次 Token 成本**：${float(llm_sample.get('avg_token_cost', 0.0)):.6f}",
            ]
        )
    lines.extend(
        [
            "",
            "## 说明",
            "",
            "- **Hit@3**：相关文档是否出现在 Top-3；`no_answer` 类在空召回时记命中。",
            "- **MRR**：第一个相关结果位次的倒数平均。",
            "- **hybrid+rerank**：关键词 + 向量 RRF 融合后再 Rerank；重排耗时单独统计。",
            "- **TTFT / Token 成本**：仅在启用 `--llm-sample` 时填入 hybrid+rerank 行；keyword/vector 为 0。",
            "- 本报告由 `python eval/benchmark_rag.py` 生成，指标来自真实检索打分逻辑，非手写死表。",
            "",
        ]
    )
    return "\n".join(lines)


def _usd_per_1k_tokens() -> float:
    import os

    raw = os.environ.get("PEAKTOME_USD_PER_1K_TOKENS", str(DEFAULT_USD_PER_1K_TOKENS))
    try:
        return float(raw)
    except (TypeError, ValueError):
        return DEFAULT_USD_PER_1K_TOKENS


def measure_llm_stream(
    messages: list[dict[str, str]],
    *,
    temperature: float = 0.2,
) -> dict[str, Any]:
    """流式测 TTFT + token；失败时回退非流式（ttft≈总耗时）。不打印密钥。"""
    from openai import OpenAI

    from peaktome.config import load_config

    cfg = load_config(load_dotenv=True)
    if not cfg.llm_api_key:
        raise RuntimeError("LLM_API_KEY missing; cannot run --llm-sample")
    client = OpenAI(
        api_key=cfg.llm_api_key,
        base_url=cfg.llm_base_url,
        timeout=120.0,
        max_retries=0,
    )
    model = cfg.llm_model
    t0 = time.perf_counter()
    ttft_ms: Optional[float] = None
    parts: list[str] = []
    prompt_tokens = 0
    completion_tokens = 0
    try:
        stream = client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=temperature,
            stream=True,
            stream_options={"include_usage": True},
        )
        for event in stream:
            usage = getattr(event, "usage", None)
            if usage is not None:
                prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
                completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
            choices = getattr(event, "choices", None) or []
            if not choices:
                continue
            delta = getattr(choices[0], "delta", None)
            content = getattr(delta, "content", None) if delta is not None else None
            if content:
                if ttft_ms is None:
                    ttft_ms = (time.perf_counter() - t0) * 1000.0
                parts.append(content)
    except Exception:
        # 部分兼容网关不支持 stream_options / stream
        resp = client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=temperature,
        )
        elapsed = (time.perf_counter() - t0) * 1000.0
        ttft_ms = elapsed
        msg = resp.choices[0].message.content if resp.choices else ""
        parts = [msg or ""]
        usage = getattr(resp, "usage", None)
        if usage is not None:
            prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
            completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if ttft_ms is None:
        ttft_ms = elapsed_ms
    total_tokens = prompt_tokens + completion_tokens
    if total_tokens <= 0:
        # 无 usage 时按字符粗估
        blob = "".join(parts)
        total_tokens = max(1, len(blob) // 2)
        completion_tokens = total_tokens
    token_cost = (total_tokens / 1000.0) * _usd_per_1k_tokens()
    return {
        "ttft_ms": float(ttft_ms),
        "llm_ms": float(elapsed_ms),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "token_cost": float(token_cost),
        "answer": "".join(parts).strip(),
    }


def run_llm_sample(
    corpus: list[dict[str, Any]],
    store: Any,
    queries: list[dict[str, Any]],
    reranker: Any,
    *,
    n: int = 3,
    top_k: int = 3,
) -> dict[str, Any]:
    """抽取有答案查询做 hybrid+rerank 上下文 + 流式 LLM。"""
    picked = [q for q in queries if q.get("relevant_ids")][: max(0, n)]
    rows = []
    for q in picked:
        qtext = str(q["query"])
        hy_items, ret_ms, rr_ms = hybrid_rerank_search(
            corpus, store, qtext, top_k=top_k, reranker=reranker
        )
        ctx = "\n\n".join(
            f"[{i + 1}] ({it['video_id']}) {it.get('snippet') or ''}"
            for i, it in enumerate(hy_items)
        ) or "（无检索片段）"
        messages = [
            {
                "role": "system",
                "content": "你是 PeakTome 知识库助手。仅依据引用片段简洁回答；证据不足请说明。",
            },
            {"role": "user", "content": f"问题：{qtext}\n\n引用片段：\n{ctx}"},
        ]
        stats = measure_llm_stream(messages)
        rows.append(
            {
                "query_id": q.get("id"),
                "retrieve_ms": ret_ms,
                "rerank_ms": rr_ms,
                **stats,
            }
        )
    if not rows:
        return {
            "n": 0,
            "avg_ttft_ms": 0.0,
            "avg_token_cost": 0.0,
            "avg_total_tokens": 0.0,
            "avg_llm_ms": 0.0,
            "rows": [],
        }
    n_rows = len(rows)
    return {
        "n": n_rows,
        "avg_ttft_ms": sum(r["ttft_ms"] for r in rows) / n_rows,
        "avg_token_cost": sum(r["token_cost"] for r in rows) / n_rows,
        "avg_total_tokens": sum(r["total_tokens"] for r in rows) / n_rows,
        "avg_llm_ms": sum(r["llm_ms"] for r in rows) / n_rows,
        "corpus_source": "eval_queries synthetic (labeled)",
        "rows": rows,
    }


def run_benchmark(
    *,
    live: bool = False,
    embed_backend: str = "mock",
    qdrant_url: str = "http://127.0.0.1:6333",
    queries_path: Path | None = None,
    report_path: Path | None = None,
    top_k: int = 3,
    llm_sample_n: int = 0,
) -> dict[str, Any]:
    data = load_eval_data(queries_path)
    corpus = list(data["corpus"])
    queries = list(data["queries"])
    embed_fn, dim, embed_name = _resolve_embed(embed_backend)
    client, resolved_url = _make_client(live, qdrant_url)
    store = _build_vector_store(client, embed_fn, dim)
    indexed_chunks = _ensure_corpus_indexed(store, corpus)
    # mock 嵌入语料为中文短句时，英文 cross-encoder 易扰动 RRF 序；fastembed 路径启用真实精排
    reranker = _get_reranker(prefer_identity=(embed_name == "mock"))
    corpus_source = "eval_queries synthetic (labeled; collection peaktome_eval)"

    mode_rows: dict[str, list[ModeMetrics]] = {
        "keyword": [],
        "vector": [],
        "hybrid+rerank": [],
    }

    for q in queries:
        qtext = str(q["query"])
        relevant = set(q.get("relevant_ids") or [])

        t0 = time.perf_counter()
        kw_items = keyword_search(corpus, qtext, top_k=top_k)
        kw_ms = (time.perf_counter() - t0) * 1000.0
        kw_ids = [x["video_id"] for x in kw_items]
        mode_rows["keyword"].append(
            ModeMetrics(
                hit_at_3=hit_at_k(kw_ids, relevant, k=top_k),
                mrr=mean_reciprocal_rank(kw_ids, relevant),
                retrieve_ms=kw_ms,
                rerank_ms=0.0,
                llm_ms=0.0,
            )
        )

        t1 = time.perf_counter()
        vec_items = _vector_search_items(store, qtext, top_k=top_k)
        vec_ms = (time.perf_counter() - t1) * 1000.0
        vec_ids = [x["video_id"] for x in vec_items]
        mode_rows["vector"].append(
            ModeMetrics(
                hit_at_3=hit_at_k(vec_ids, relevant, k=top_k),
                mrr=mean_reciprocal_rank(vec_ids, relevant),
                retrieve_ms=vec_ms,
                rerank_ms=0.0,
                llm_ms=0.0,
            )
        )

        hy_items, hy_ret_ms, hy_rr_ms = hybrid_rerank_search(
            corpus, store, qtext, top_k=top_k, reranker=reranker
        )
        hy_ids = [x["video_id"] for x in hy_items]
        mode_rows["hybrid+rerank"].append(
            ModeMetrics(
                hit_at_3=hit_at_k(hy_ids, relevant, k=top_k),
                mrr=mean_reciprocal_rank(hy_ids, relevant),
                retrieve_ms=hy_ret_ms,
                rerank_ms=hy_rr_ms,
                llm_ms=0.0,
            )
        )

    llm_sample_meta: Optional[dict[str, Any]] = None
    if llm_sample_n > 0:
        llm_sample_meta = run_llm_sample(
            corpus, store, queries, reranker, n=llm_sample_n, top_k=top_k
        )
        # 把小样本均值摊到 hybrid+rerank 聚合行的 TTFT / token / llm 字段
        if mode_rows["hybrid+rerank"] and llm_sample_meta.get("n"):
            # 仅覆盖聚合展示：在 aggregate 后再写回
            pass

    comparison = {mode: aggregate_mode_metrics(rows) for mode, rows in mode_rows.items()}
    if llm_sample_meta and llm_sample_meta.get("n"):
        hy = comparison["hybrid+rerank"]
        comparison["hybrid+rerank"] = ModeMetrics(
            hit_at_3=hy.hit_at_3,
            mrr=hy.mrr,
            retrieve_ms=hy.retrieve_ms,
            rerank_ms=hy.rerank_ms,
            llm_ms=float(llm_sample_meta["avg_llm_ms"]),
            ttft_ms=float(llm_sample_meta["avg_ttft_ms"]),
            token_cost=float(llm_sample_meta["avg_token_cost"]),
        )

    run_mode = "live-qdrant" if live else "offline-memory"
    if embed_name == "fastembed":
        run_mode = f"{run_mode}+fastembed"
    rel_dataset = "eval/eval_queries.json"
    md = render_markdown_report(
        comparison,
        dataset_path=rel_dataset,
        query_count=len(queries),
        run_mode=run_mode,
        embed_backend=embed_name,
        qdrant_url=resolved_url,
        notes="评测语料写入专用集合 peaktome_eval；不修改用户生产集合 peaktome_notes。",
        indexed_chunks=indexed_chunks,
        corpus_source=corpus_source,
        min_vector_score=MIN_VECTOR_SCORE,
        llm_sample=llm_sample_meta,
    )
    out = Path(report_path or DEFAULT_REPORT)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(md, encoding="utf-8")

    return {
        "query_count": len(queries),
        "run_mode": run_mode,
        "embed_backend": embed_name,
        "qdrant_url": resolved_url,
        "indexed_chunks": indexed_chunks,
        "corpus_source": corpus_source,
        "min_vector_score": MIN_VECTOR_SCORE,
        "llm_sample": llm_sample_meta,
        "report_path": str(out),
        "modes": {
            mode: asdict(metrics) for mode, metrics in comparison.items()
        },
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="PeakTome RAG benchmark")
    parser.add_argument(
        "--live",
        action="store_true",
        help="对接本机 Qdrant（默认 http://127.0.0.1:6333）",
    )
    parser.add_argument(
        "--qdrant-url",
        default="http://127.0.0.1:6333",
        help="live 模式 Qdrant HTTP 地址",
    )
    parser.add_argument(
        "--embed",
        choices=("mock", "fastembed"),
        default="mock",
        help="嵌入后端：mock（默认离线）或 fastembed",
    )
    parser.add_argument(
        "--llm-sample",
        type=int,
        default=0,
        help="对前 N 条有答案查询跑流式 LLM，统计 TTFT 与 Token 成本",
    )
    parser.add_argument(
        "--report",
        default=str(DEFAULT_REPORT),
        help="Markdown 报告输出路径",
    )
    parser.add_argument("--top-k", type=int, default=3)
    args = parser.parse_args(argv)

    try:
        summary = run_benchmark(
            live=bool(args.live),
            embed_backend=args.embed,
            qdrant_url=args.qdrant_url,
            report_path=Path(args.report),
            top_k=int(args.top_k),
            llm_sample_n=int(args.llm_sample),
        )
    except Exception as e:
        print(f"[benchmark] failed: {e}", file=sys.stderr)
        if args.live:
            print(
                "[benchmark] tip: 确认 qdrant.exe 已监听 6333，或改跑离线模式（不加 --live）",
                file=sys.stderr,
            )
        return 1

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"[benchmark] wrote {summary['report_path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
