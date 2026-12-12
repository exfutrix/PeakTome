"""PeakTome 本地 FastAPI 服务层。

在项目根目录启动：
    uvicorn api.server:app --host 127.0.0.1 --port 8000
或
    python -m api.server

鉴权：除 GET /health 外，所有业务接口须携带 X-API-Key 请求头
（值 = PEAKTOME_API_KEY，默认 dev-peaktome-2026）。
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import Any, List, Literal, Optional

from dotenv import load_dotenv

load_dotenv()  # python-dotenv：把 .env 载入 os.environ

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field, HttpUrl
from pydantic_settings import BaseSettings, SettingsConfigDict

from peaktome.config import load_config
from peaktome.pipeline import run_ingest_payload
from peaktome.storage.db import init_db
from peaktome.utils import redact_secrets

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------
class APISettings(BaseSettings):
    peaktome_api_key: str = "dev-peaktome-2026"
    peaktome_db_path: str = ""
    peaktome_api_port: int = 8000
    # 与 .env 字段名逐字对齐
    qdrant_url: str = "http://127.0.0.1:6333"
    embedding_model: str = "BAAI/bge-small-zh-v1.5"
    # 向量召回最低置信度；低于此分的 hit 在 search/ask 中丢弃（抑制无答案噪声）
    peaktome_min_vector_score: float = 0.55

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")


_SETTINGS = APISettings()
API_KEY: str = _SETTINGS.peaktome_api_key or "dev-peaktome-2026"


def _min_vector_score() -> float:
    try:
        return float(getattr(_SETTINGS, "peaktome_min_vector_score", 0.55) or 0.55)
    except (TypeError, ValueError):
        return 0.55

# 复用 peaktome 自身配置加载（读取 PEAKTOME_DATA_DIR / PEAKTOME_DB_PATH / LLM_* / ASR_* 等）
_CFG = load_config(load_dotenv=False)
DB_PATH: Path = Path(_SETTINGS.peaktome_db_path or _CFG.db_path).expanduser().resolve()

_VECTOR_STORE: Any = None
# 兼容旧测试清零；不再用作永久锁死
_VECTOR_STORE_INIT_ERROR: Optional[str] = None
_VECTOR_STORE_FAIL_UNTIL: float = 0.0
_VECTOR_STORE_COOLDOWN_SEC: float = 30.0
_RERANKER: Any = None
_ASK_LLM: Any = None
_RRF_K: int = 60


# --------------------------------------------------------------------------
# Pydantic 模型
# --------------------------------------------------------------------------
class IngestRequest(BaseModel):
    url: HttpUrl
    force_asr: bool = False
    tags: List[str] = Field(default_factory=list)


class IngestResponse(BaseModel):
    task_id: str
    status: str
    title: str
    source_type: str
    markdown_path: str
    elapsed_ms: int


class SearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=200)
    top_k: int = Field(default=5, ge=1, le=20)
    mode: Literal["keyword", "vector", "hybrid"] = "hybrid"


class SearchItem(BaseModel):
    video_id: str
    title: str
    snippet: str
    timestamp: str
    score: float
    note_path: str = ""
    video_timestamp: Optional[str] = None


class SearchResponse(BaseModel):
    items: List[SearchItem]
    elapsed_ms: int


class ReindexRequest(BaseModel):
    limit: Optional[int] = Field(default=None, ge=1, le=100000)


class ReindexResponse(BaseModel):
    indexed_docs: int
    indexed_chunks: int
    skipped: int
    elapsed_ms: int


class AskRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=500)
    top_k: int = Field(default=5, ge=1, le=20)


class Citation(BaseModel):
    video_id: str
    title: str
    note_path: str
    video_timestamp: Optional[str] = None
    snippet: str
    score: float


class AskResponse(BaseModel):
    answer: str
    citations: List[Citation]
    elapsed_ms: int


# --------------------------------------------------------------------------
# 数据库 / 检索辅助
# --------------------------------------------------------------------------
def _open_db() -> sqlite3.Connection:
    conn = init_db(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _find_item(platform: str, titles: list) -> Optional[dict]:
    if not platform:
        return None
    conn = _open_db()
    try:
        for t in titles or []:
            row = conn.execute(
                "SELECT * FROM items WHERE platform=? AND title=? ORDER BY updated_at DESC LIMIT 1",
                (platform, str(t)),
            ).fetchone()
            if row:
                return dict(row)
        row = conn.execute(
            "SELECT * FROM items WHERE platform=? ORDER BY updated_at DESC LIMIT 1",
            (platform,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _status_from(item: Optional[dict]) -> str:
    if not item:
        return "pending"
    if item.get("note_status") == "done":
        return "completed"
    if item.get("note_status") == "failed" or item.get("asr_status") == "failed":
        return "failed"
    return "pending"


def _merge_tags(platform: str, platform_id: str, tags: list) -> None:
    if not tags or not platform_id:
        return
    conn = _open_db()
    try:
        row = conn.execute(
            "SELECT tags_json FROM items WHERE platform=? AND platform_id=?",
            (platform, platform_id),
        ).fetchone()
        if row is None:
            return
        try:
            existing = json.loads(row["tags_json"] or "[]")
        except (TypeError, ValueError):
            existing = []
        merged = list(dict.fromkeys([*(existing or []), *tags]))
        conn.execute(
            "UPDATE items SET tags_json=? WHERE platform=? AND platform_id=?",
            (json.dumps(merged, ensure_ascii=False), platform, platform_id),
        )
        conn.commit()
    finally:
        conn.close()


def _score_row(row: dict, kw: str) -> float:
    score = 0.0
    if kw in (row.get("title") or "").lower():
        score = max(score, 1.0)
    if kw in (row.get("description") or "").lower():
        score = max(score, 0.7)
    if kw in (row.get("tags_json") or "").lower():
        score = max(score, 0.6)
    if kw in (row.get("author") or "").lower():
        score = max(score, 0.5)
    return score


def _snippet(row: dict, query: str) -> str:
    desc = row.get("description") or ""
    idx = desc.lower().find(query.lower())
    if idx >= 0:
        start = max(0, idx - 40)
        end = min(len(desc), idx + len(query) + 80)
        return ("…" if start > 0 else "") + desc[start:end] + ("…" if end < len(desc) else "")
    return (row.get("title") or "")[:200]


def _search_items(query: str, top_k: int) -> List[SearchItem]:
    conn = _open_db()
    try:
        like = f"%{query}%"
        rows = conn.execute(
            "SELECT * FROM items WHERE title LIKE ? OR author LIKE ? "
            "OR description LIKE ? OR tags_json LIKE ?",
            (like, like, like, like),
        ).fetchall()
        kw = query.strip().lower()
        scored: list = []
        for r in rows:
            d = dict(r)
            s = _score_row(d, kw)
            if s > 0:
                scored.append((s, d))
        scored.sort(key=lambda x: x[0], reverse=True)
        out: List[SearchItem] = []
        for s, d in scored[:top_k]:
            out.append(
                SearchItem(
                    video_id=f"{d['platform']}:{d['platform_id']}",
                    title=d["title"] or "",
                    snippet=_snippet(d, query),
                    timestamp=d["publish_time"] or d["updated_at"] or "",
                    score=round(s, 4),
                    note_path=d.get("note_path") or "",
                    video_timestamp=None,
                )
            )
        return out
    finally:
        conn.close()


def _connect_vector_store() -> Any:
    """创建并探测 VectorStore（可被测试替换）。"""
    from peaktome.rag.vector_store import (
        VectorStore,
        connect_qdrant,
        make_fastembed_fn,
    )

    client = connect_qdrant(_SETTINGS.qdrant_url, timeout=3.0)
    client.get_collections()
    embed_fn, dim = make_fastembed_fn(_SETTINGS.embedding_model)
    return VectorStore(
        client=client,
        embed_fn=embed_fn,
        vector_size=dim,
    )


def _get_vector_store() -> Any:
    """懒加载 VectorStore；失败后带冷却重试，恢复后无需重启服务。"""
    global _VECTOR_STORE, _VECTOR_STORE_INIT_ERROR, _VECTOR_STORE_FAIL_UNTIL
    if _VECTOR_STORE is not None:
        return _VECTOR_STORE
    now = time.monotonic()
    if now < (_VECTOR_STORE_FAIL_UNTIL or 0.0):
        msg = _VECTOR_STORE_INIT_ERROR or "qdrant cooling down"
        raise ConnectionError(msg)
    try:
        _VECTOR_STORE = _connect_vector_store()
        _VECTOR_STORE_INIT_ERROR = None
        _VECTOR_STORE_FAIL_UNTIL = 0.0
        return _VECTOR_STORE
    except Exception as e:
        msg = redact_secrets(str(e))
        _VECTOR_STORE_INIT_ERROR = msg
        _VECTOR_STORE_FAIL_UNTIL = time.monotonic() + float(_VECTOR_STORE_COOLDOWN_SEC)
        log.warning("Qdrant/embedding unavailable, will degrade to SQLite: %s", msg)
        raise ConnectionError(msg) from e


def _get_reranker() -> Any:
    global _RERANKER
    if _RERANKER is None:
        from peaktome.rag.rerank import make_reranker

        _RERANKER = make_reranker()
    return _RERANKER


def _get_ask_llm() -> Any:
    global _ASK_LLM
    if _ASK_LLM is None:
        from peaktome.providers import get_provider

        _ASK_LLM = get_provider(
            _CFG.ai_provider,
            base_url=_CFG.llm_base_url,
            api_key=_CFG.llm_api_key,
            model=_CFG.llm_model,
            moc_model=_CFG.moc_llm_model,
        )
    return _ASK_LLM


def _filter_vector_hits(hits: list, *, min_score: Optional[float] = None) -> list:
    """丢弃低于置信度阈值的向量命中。"""
    threshold = float(_min_vector_score() if min_score is None else min_score)
    out = []
    for h in hits or []:
        try:
            score = float(getattr(h, "score", 0.0) or 0.0)
        except (TypeError, ValueError):
            continue
        if score >= threshold:
            out.append(h)
    return out


def _hits_to_search_items(hits: list) -> List[SearchItem]:
    # 同一视频多 chunk 时保留最高分
    best: dict[str, SearchItem] = {}
    for h in hits:
        vid = f"{h.platform}:{h.platform_id}"
        item = SearchItem(
            video_id=vid,
            title=h.title or "",
            snippet=(h.text or "")[:200],
            timestamp=h.publish_time or "",
            score=round(float(h.score), 4),
            note_path=getattr(h, "note_path", "") or "",
            video_timestamp=getattr(h, "video_timestamp", None),
        )
        prev = best.get(vid)
        if prev is None or item.score > prev.score:
            best[vid] = item
    return sorted(best.values(), key=lambda x: x.score, reverse=True)


def _search_vector(query: str, top_k: int) -> List[SearchItem]:
    store = _get_vector_store()
    hits = _filter_vector_hits(store.search(query, top_k=max(top_k * 3, top_k)))
    return _hits_to_search_items(hits)[:top_k]


def _merge_hybrid(
    keyword_items: List[SearchItem],
    vector_items: List[SearchItem],
    top_k: int,
    *,
    rrf_k: int = _RRF_K,
) -> List[SearchItem]:
    """Reciprocal Rank Fusion：按排名融合，避免关键词 1.0 压制向量分。"""
    scores: dict[str, float] = {}
    meta: dict[str, SearchItem] = {}

    def _accumulate(items: List[SearchItem]) -> None:
        for rank, it in enumerate(items):
            scores[it.video_id] = scores.get(it.video_id, 0.0) + 1.0 / (rrf_k + rank + 1)
            prev = meta.get(it.video_id)
            if prev is None:
                meta[it.video_id] = it
            else:
                snippet = prev.snippet if len(prev.snippet) >= len(it.snippet) else it.snippet
                meta[it.video_id] = SearchItem(
                    video_id=it.video_id,
                    title=prev.title or it.title,
                    snippet=snippet,
                    timestamp=prev.timestamp or it.timestamp,
                    score=0.0,
                    note_path=prev.note_path or it.note_path,
                    video_timestamp=prev.video_timestamp or it.video_timestamp,
                )

    _accumulate(keyword_items)
    _accumulate(vector_items)
    merged = []
    for vid, sc in scores.items():
        base = meta[vid]
        merged.append(
            SearchItem(
                video_id=base.video_id,
                title=base.title,
                snippet=base.snippet,
                timestamp=base.timestamp,
                score=round(sc, 6),
                note_path=base.note_path,
                video_timestamp=base.video_timestamp,
            )
        )
    return sorted(merged, key=lambda x: x.score, reverse=True)[:top_k]


def _search_dispatch(query: str, top_k: int, mode: str) -> List[SearchItem]:
    mode_norm = (mode or "hybrid").lower()
    if mode_norm == "keyword":
        return _search_items(query, top_k)

    vector_items: List[SearchItem] = []
    vector_ok = False
    try:
        vector_items = _search_vector(query, top_k)
        vector_ok = True
    except Exception as e:
        log.warning(
            "vector search degraded to SQLite keyword: %s",
            redact_secrets(str(e)),
        )

    if mode_norm == "vector":
        if vector_ok:
            return vector_items
        return _search_items(query, top_k)

    # hybrid
    keyword_items = _search_items(query, top_k)
    if not vector_ok:
        return keyword_items
    return _merge_hybrid(keyword_items, vector_items, top_k)


def _read_note_text(path: str) -> str:
    return Path(path).expanduser().read_text(encoding="utf-8")


def _reindex_from_db(limit: Optional[int] = None) -> dict[str, int]:
    from peaktome.rag.vector_store import reindex_items

    store = _get_vector_store()
    conn = _open_db()
    try:
        sql = (
            "SELECT platform, platform_id, title, note_path, transcript_path, "
            "publish_time, updated_at FROM items "
            "WHERE (note_path != '' OR transcript_path != '')"
        )
        rows = conn.execute(sql).fetchall()
        items = [dict(r) for r in rows]
        if limit is not None:
            items = items[:limit]
        return reindex_items(items, store, read_text=_read_note_text)
    finally:
        conn.close()


def _hit_from_search_item(it: SearchItem) -> Any:
    """将关键词 SearchItem 转为 ask 用的伪 chunk。"""
    if ":" in it.video_id:
        platform, platform_id = it.video_id.split(":", 1)
    else:
        platform, platform_id = "", it.video_id
    return type(
        "Hit",
        (),
        {
            "platform": platform,
            "platform_id": platform_id,
            "chunk_idx": 0,
            "text": it.snippet,
            "score": it.score,
            "title": it.title,
            "note_path": it.note_path,
            "publish_time": it.timestamp,
            "video_timestamp": it.video_timestamp,
        },
    )()


def _retrieve_chunks_for_ask(query: str, top_k: int) -> list:
    """真正 hybrid（关键词 + 向量 RRF）召回候选 chunk，再经 Rerank 精排。"""
    from dataclasses import replace

    from peaktome.rag.vector_store import extract_video_timestamp

    keyword_items = _search_items(query, max(top_k * 2, top_k))
    vector_hits: list = []
    try:
        store = _get_vector_store()
        vector_hits = _filter_vector_hits(
            list(store.search(query, top_k=max(top_k * 4, top_k)))
        )
    except Exception as e:
        log.warning("ask vector recall degraded: %s", redact_secrets(str(e)))

    if not vector_hits:
        candidates = [_hit_from_search_item(it) for it in keyword_items[: max(top_k * 2, top_k)]]
    else:
        # 向量 hits → 按视频首次出现顺序构造 SearchItem，与关键词做 RRF
        vector_items: List[SearchItem] = []
        seen_vid: set[str] = set()
        for h in vector_hits:
            vid = f"{h.platform}:{h.platform_id}"
            if vid in seen_vid:
                continue
            seen_vid.add(vid)
            vector_items.append(
                SearchItem(
                    video_id=vid,
                    title=getattr(h, "title", "") or "",
                    snippet=(getattr(h, "text", "") or "")[:200],
                    timestamp=getattr(h, "publish_time", "") or "",
                    score=round(float(getattr(h, "score", 0.0) or 0.0), 4),
                    note_path=getattr(h, "note_path", "") or "",
                    video_timestamp=getattr(h, "video_timestamp", None),
                )
            )
        fused = _merge_hybrid(keyword_items, vector_items, top_k=max(top_k * 3, top_k))
        rrf_by_vid = {it.video_id: float(it.score) for it in fused}

        # 候选：向量 chunk（按所属视频 RRF 分）+ 仅关键词命中的伪 chunk
        candidates = []
        vec_vids = set()
        for h in vector_hits:
            vid = f"{h.platform}:{h.platform_id}"
            vec_vids.add(vid)
            rrf = rrf_by_vid.get(vid)
            if rrf is None:
                continue
            try:
                candidates.append(replace(h, score=rrf))
            except Exception:
                h.score = rrf  # type: ignore[attr-defined]
                candidates.append(h)
        for it in keyword_items:
            if it.video_id in vec_vids:
                continue
            if it.video_id not in rrf_by_vid:
                continue
            pseudo = _hit_from_search_item(it)
            pseudo.score = rrf_by_vid[it.video_id]  # type: ignore[attr-defined]
            # 关键词 snippet 也可能带方括号时间点
            if getattr(pseudo, "video_timestamp", None) is None:
                pseudo.video_timestamp = extract_video_timestamp(pseudo.text or "")  # type: ignore[attr-defined]
            candidates.append(pseudo)

        candidates.sort(key=lambda c: float(getattr(c, "score", 0.0) or 0.0), reverse=True)
        candidates = candidates[: max(top_k * 4, top_k)]

    if not candidates:
        return []

    reranker = _get_reranker()
    texts = [getattr(h, "text", "") or "" for h in candidates]
    ranked = reranker.rerank(query, texts, top_k=top_k)
    out = []
    for idx, score in ranked:
        if idx < 0 or idx >= len(candidates):
            continue
        h = candidates[idx]
        try:
            out.append(replace(h, score=float(score)))
        except Exception:
            h.score = float(score)  # type: ignore[attr-defined]
            out.append(h)
    return out


def _ask_with_llm(query: str, chunks: list) -> tuple[str, List[Citation]]:
    citations: List[Citation] = []
    context_parts: list[str] = []
    for i, h in enumerate(chunks):
        vid = f"{getattr(h, 'platform', '')}:{getattr(h, 'platform_id', '')}"
        snippet = (getattr(h, "text", "") or "")[:300]
        note_path = getattr(h, "note_path", "") or ""
        vts = getattr(h, "video_timestamp", None)
        citations.append(
            Citation(
                video_id=vid,
                title=getattr(h, "title", "") or "",
                note_path=note_path,
                video_timestamp=vts,
                snippet=snippet,
                score=round(float(getattr(h, "score", 0.0) or 0.0), 4),
            )
        )
        ts_label = vts or "未知时间点"
        context_parts.append(f"[{i + 1}] ({vid} @ {ts_label}) {snippet}")

    context = "\n\n".join(context_parts) if context_parts else "（无检索片段）"
    messages = [
        {
            "role": "system",
            "content": (
                "你是 PeakTome 知识库助手。仅依据给定引用片段回答用户问题；"
                "若证据不足请明确说明。回答使用中文，简洁准确。"
            ),
        },
        {
            "role": "user",
            "content": f"问题：{query}\n\n引用片段：\n{context}",
        },
    ]
    llm = _get_ask_llm()
    answer = (llm.chat(messages, temperature=0.2) or "").strip()
    if not answer:
        answer = "未能根据现有笔记生成回答。"
    return answer, citations


# --------------------------------------------------------------------------
# FastAPI app
# --------------------------------------------------------------------------
app = FastAPI(
    title="PeakTome API",
    version="1.0.0",
    description="PeakTome 本地知识库 HTTP 服务（视频摄入 + 关键词/向量检索）。",
)


async def verify_api_key(x_api_key: Optional[str] = Header(default=None, alias="X-API-Key")) -> None:
    if not x_api_key or x_api_key != API_KEY:
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")


_UI_HTML = Path(__file__).resolve().parent / "static" / "ui.html"


@app.get("/ui", response_class=HTMLResponse)
def demo_ui() -> FileResponse:
    """公网演示用极简前端（单文件，无 Node 构建）。"""
    if not _UI_HTML.is_file():
        raise HTTPException(status_code=404, detail="demo UI missing")
    return FileResponse(_UI_HTML, media_type="text/html; charset=utf-8")


@app.get("/health")
def health() -> dict:
    resolved = str(DB_PATH)
    exists = DB_PATH.exists()
    connected = False
    try:
        conn = init_db(DB_PATH)
        conn.execute("SELECT 1").fetchone()
        conn.close()
        connected = True
    except Exception:
        connected = False
    return {
        "status": "ok" if connected else "degraded",
        "sqlite": {"connected": connected, "file_exists": exists, "path": resolved},
    }


@app.post(
    "/api/v1/ingest",
    response_model=IngestResponse,
    dependencies=[Depends(verify_api_key)],
)
async def ingest(req: IngestRequest) -> IngestResponse:
    start = time.perf_counter()
    url = str(req.url)
    try:
        # 复用项目真实摄入流水线（URL -> 字幕直投/媒体拉流 -> ASR -> AI 笔记）
        result = await run_in_threadpool(run_ingest_payload, _CFG, {"url": url})
    except ValueError as e:
        raise HTTPException(status_code=400, detail=redact_secrets(str(e)))
    except Exception as e:
        raise HTTPException(status_code=500, detail=redact_secrets(str(e)))
    elapsed_ms = int((time.perf_counter() - start) * 1000)

    platform = str(result.get("platform") or "")
    titles = [str(t) for t in (result.get("titles") or [])]
    item = _find_item(platform, titles)
    platform_id = str(item.get("platform_id") or "") if item else ""
    if platform_id and req.tags:
        _merge_tags(platform, platform_id, list(req.tags))
    title = (item.get("title") if item else "") or (titles[0] if titles else "")
    return IngestResponse(
        task_id=f"{platform}:{platform_id}" if platform_id else platform,
        status=_status_from(item),
        title=title,
        source_type=item.get("source_type") if item else "favorite",
        markdown_path=item.get("note_path") if item else "",
        elapsed_ms=elapsed_ms,
    )


@app.post(
    "/api/v1/search",
    response_model=SearchResponse,
    dependencies=[Depends(verify_api_key)],
)
async def search(req: SearchRequest) -> SearchResponse:
    start = time.perf_counter()
    try:
        items = await run_in_threadpool(_search_dispatch, req.query, req.top_k, req.mode)
    except Exception as e:
        raise HTTPException(status_code=500, detail=redact_secrets(str(e)))
    elapsed_ms = int((time.perf_counter() - start) * 1000)
    return SearchResponse(items=items, elapsed_ms=elapsed_ms)


@app.post(
    "/api/v1/rag/reindex",
    response_model=ReindexResponse,
    dependencies=[Depends(verify_api_key)],
)
async def rag_reindex(req: ReindexRequest | None = None) -> ReindexResponse:
    """读取 SQLite items 的笔记/转写，批量写入 Qdrant。"""
    start = time.perf_counter()
    body = req or ReindexRequest()
    try:
        stats = await run_in_threadpool(_reindex_from_db, body.limit)
    except Exception as e:
        raise HTTPException(status_code=503, detail=redact_secrets(str(e)))
    elapsed_ms = int((time.perf_counter() - start) * 1000)
    return ReindexResponse(
        indexed_docs=int(stats.get("indexed_docs", 0)),
        indexed_chunks=int(stats.get("indexed_chunks", 0)),
        skipped=int(stats.get("skipped", 0)),
        elapsed_ms=elapsed_ms,
    )


def _run_ask(query: str, top_k: int) -> AskResponse:
    start = time.perf_counter()
    chunks = _retrieve_chunks_for_ask(query, top_k)
    answer, citations = _ask_with_llm(query, chunks)
    elapsed_ms = int((time.perf_counter() - start) * 1000)
    return AskResponse(answer=answer, citations=citations, elapsed_ms=elapsed_ms)


@app.post(
    "/api/v1/ask",
    response_model=AskResponse,
    dependencies=[Depends(verify_api_key)],
)
async def ask(req: AskRequest) -> AskResponse:
    """hybrid 召回 + Rerank 精排 + LLM 溯源问答。"""
    try:
        return await run_in_threadpool(_run_ask, req.query, req.top_k)
    except Exception as e:
        raise HTTPException(status_code=500, detail=redact_secrets(str(e)))


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("api.server:app", host="127.0.0.1", port=_SETTINGS.peaktome_api_port, reload=False)
