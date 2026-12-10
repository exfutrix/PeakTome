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
import sqlite3
import time
from pathlib import Path
from typing import List, Optional

from dotenv import load_dotenv

load_dotenv()  # python-dotenv：把 .env 载入 os.environ

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, HttpUrl
from pydantic_settings import BaseSettings, SettingsConfigDict

from peaktome.config import load_config
from peaktome.pipeline import run_ingest_payload
from peaktome.storage.db import init_db
from peaktome.utils import redact_secrets


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------
class APISettings(BaseSettings):
    peaktome_api_key: str = "dev-peaktome-2026"
    peaktome_db_path: str = ""
    peaktome_api_port: int = 8000

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")


_SETTINGS = APISettings()
API_KEY: str = _SETTINGS.peaktome_api_key or "dev-peaktome-2026"

# 复用 peaktome 自身配置加载（读取 PEAKTOME_DATA_DIR / PEAKTOME_DB_PATH / LLM_* / ASR_* 等）
_CFG = load_config(load_dotenv=False)
DB_PATH: Path = Path(_SETTINGS.peaktome_db_path or _CFG.db_path).expanduser().resolve()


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


class SearchItem(BaseModel):
    video_id: str
    title: str
    snippet: str
    timestamp: str
    score: float


class SearchResponse(BaseModel):
    items: List[SearchItem]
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
                )
            )
        return out
    finally:
        conn.close()


# --------------------------------------------------------------------------
# FastAPI app
# --------------------------------------------------------------------------
app = FastAPI(
    title="PeakTome API",
    version="1.0.0",
    description="PeakTome 本地知识库 HTTP 服务（视频摄入 + 关键词检索）。",
)


async def verify_api_key(x_api_key: Optional[str] = Header(default=None, alias="X-API-Key")) -> None:
    if not x_api_key or x_api_key != API_KEY:
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")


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
        items = await run_in_threadpool(_search_items, req.query, req.top_k)
    except Exception as e:
        raise HTTPException(status_code=500, detail=redact_secrets(str(e)))
    elapsed_ms = int((time.perf_counter() - start) * 1000)
    return SearchResponse(items=items, elapsed_ms=elapsed_ms)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("api.server:app", host="127.0.0.1", port=_SETTINGS.peaktome_api_port, reload=False)
