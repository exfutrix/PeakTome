"""Qdrant 向量存储：固定窗口分块、幂等写入、Top-K 语义召回。

测试可注入 `embed_fn` 与内存 `QdrantClient(":memory:")`，不依赖真实网络模型。
生产默认通过 fastembed 加载轻量中文 BGE；调用方也可注入自定义嵌入函数。
"""
from __future__ import annotations

import hashlib
import logging
import re
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional

from peaktome.utils.log import redact_secrets

log = logging.getLogger(__name__)

EmbedFn = Callable[[list[str]], list[list[float]]]

DEFAULT_COLLECTION = "peaktome_notes"
DEFAULT_WINDOW = 500
DEFAULT_OVERLAP = 50
# BAAI/bge-small-zh-v1.5 via fastembed → 512 维
DEFAULT_BGE_MODEL = "BAAI/bge-small-zh-v1.5"
DEFAULT_BGE_DIM = 512

# 优先方括号视频内时间点；裸时间点需避开日期时间、「时长/duration」与无日期钟点标签
_BRACKET_TS_RE = re.compile(r"\[(?P<br>(?:\d{1,2}:)?\d{1,2}:\d{2})\]")
_BARE_TS_RE = re.compile(r"(?<!\d)(?P<raw>(?:\d{1,2}:)?\d{1,2}:\d{2})(?!\d)")
_DATETIME_RE = re.compile(
    r"\d{4}[-/]\d{1,2}[-/]\d{1,2}\s+\d{1,2}:\d{2}(?::\d{2})?"
)
_DURATION_RE = re.compile(
    r"(?:时长|duration)\s*[：:]?\s*(?:\d{1,2}:)?\d{1,2}:\d{2}",
    re.IGNORECASE,
)
# 「更新时间 10:00:00」等无日期钟点，不得当成视频内时间点
_LABELED_CLOCK_RE = re.compile(
    r"(?:更新时间|发布时间|修改时间|创建时间|更新于|发布于|修改于)"
    r"\s*[：:]?\s*(?:\d{1,2}:)?\d{1,2}:\d{2}(?::\d{2})?"
)


@dataclass(frozen=True)
class ChunkHit:
    platform: str
    platform_id: str
    chunk_idx: int
    text: str
    score: float
    title: str = ""
    note_path: str = ""
    publish_time: str = ""
    video_timestamp: Optional[str] = None


def extract_video_timestamp(text: str) -> Optional[str]:
    """从当前分块/命中片段提取视频内时间点。

    优先方括号标记（同一分块多个时取最后一个，适配重叠窗口）；
    跳过日期时间、「时长/duration」、无日期的「更新时间 HH:MM:SS」等标签钟点；
    无有效视频时间点返回 None。
    """
    if not text:
        return None
    brackets = list(_BRACKET_TS_RE.finditer(text))
    if brackets:
        return brackets[-1].group("br")
    # 遮罩伪时间后再找裸 MM:SS / HH:MM:SS
    masked = _DATETIME_RE.sub(" ", text)
    masked = _DURATION_RE.sub(" ", masked)
    masked = _LABELED_CLOCK_RE.sub(" ", masked)
    m = _BARE_TS_RE.search(masked)
    if not m:
        return None
    return m.group("raw")


def chunk_text(text: str, window: int = DEFAULT_WINDOW, overlap: int = DEFAULT_OVERLAP) -> list[str]:
    """按固定字符窗口分块；overlap 须小于 window。"""
    raw = (text or "").strip()
    if not raw:
        return []
    if window <= 0:
        raise ValueError("window must be positive")
    if overlap < 0 or overlap >= window:
        raise ValueError("overlap must satisfy 0 <= overlap < window")
    if len(raw) <= window:
        return [raw]
    step = window - overlap
    chunks: list[str] = []
    start = 0
    while start < len(raw):
        end = min(len(raw), start + window)
        chunks.append(raw[start:end])
        if end >= len(raw):
            break
        start += step
    return chunks


def _point_id(platform: str, platform_id: str, chunk_idx: int) -> str:
    """幂等点 ID：platform:platform_id + chunk_idx → 稳定 UUID 字符串。"""
    key = f"{platform}:{platform_id}:{chunk_idx}"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return str(uuid.UUID(digest[:32]))


def make_fastembed_fn(model_name: str = DEFAULT_BGE_MODEL) -> tuple[EmbedFn, int]:
    """加载 fastembed 文本嵌入；返回 (embed_fn, vector_size)。"""
    from fastembed import TextEmbedding

    model = TextEmbedding(model_name=model_name)

    def _embed(texts: list[str]) -> list[list[float]]:
        vectors = list(model.embed(texts))
        return [list(map(float, v)) for v in vectors]

    # 探测维度
    probe = _embed(["dim-probe"])
    dim = len(probe[0]) if probe else DEFAULT_BGE_DIM
    return _embed, dim


class VectorStore:
    """封装 Qdrant collection 的写入与召回。"""

    def __init__(
        self,
        client: Any,
        *,
        collection_name: str = DEFAULT_COLLECTION,
        embed_fn: EmbedFn,
        vector_size: int,
        window: int = DEFAULT_WINDOW,
        overlap: int = DEFAULT_OVERLAP,
    ) -> None:
        if vector_size <= 0:
            raise ValueError("vector_size must be positive")
        self._client = client
        self.collection_name = collection_name
        self._embed = embed_fn
        self.vector_size = vector_size
        self.window = window
        self.overlap = overlap
        self._ensure_collection()

    def _ensure_collection(self) -> None:
        from qdrant_client.http import models as qm

        names = {c.name for c in self._client.get_collections().collections}
        if self.collection_name in names:
            return
        self._client.create_collection(
            collection_name=self.collection_name,
            vectors_config=qm.VectorParams(size=self.vector_size, distance=qm.Distance.COSINE),
        )

    def count(self) -> int:
        info = self._client.get_collection(self.collection_name)
        return int(getattr(info, "points_count", 0) or 0)

    def delete_document(self, platform: str, platform_id: str) -> None:
        """按 platform + platform_id 删除该文档全部旧分块。"""
        from qdrant_client.http import models as qm

        if not platform or not platform_id:
            return
        self._client.delete(
            collection_name=self.collection_name,
            points_selector=qm.FilterSelector(
                filter=qm.Filter(
                    must=[
                        qm.FieldCondition(key="platform", match=qm.MatchValue(value=platform)),
                        qm.FieldCondition(key="platform_id", match=qm.MatchValue(value=platform_id)),
                    ]
                )
            ),
        )

    def upsert_document(
        self,
        *,
        platform: str,
        platform_id: str,
        text: str,
        metadata: Optional[dict[str, Any]] = None,
    ) -> int:
        """先清旧分块再写入；返回新 chunk 数。"""
        from qdrant_client.http import models as qm

        meta = dict(metadata or {})
        chunks = chunk_text(text, window=self.window, overlap=self.overlap)
        # 分块变少时必须先删旧点，否则残留高 chunk_idx
        self.delete_document(platform, platform_id)
        if not chunks:
            return 0
        vectors = self._embed(chunks)
        if len(vectors) != len(chunks):
            raise RuntimeError("embed_fn returned mismatched vector count")
        points = []
        for idx, (chunk, vec) in enumerate(zip(chunks, vectors)):
            payload = {
                "platform": platform,
                "platform_id": platform_id,
                "chunk_idx": idx,
                "text": chunk,
                "title": str(meta.get("title") or ""),
                "note_path": str(meta.get("note_path") or ""),
                "publish_time": str(meta.get("publish_time") or ""),
                "video_timestamp": extract_video_timestamp(chunk),
            }
            points.append(
                qm.PointStruct(
                    id=_point_id(platform, platform_id, idx),
                    vector=vec,
                    payload=payload,
                )
            )
        self._client.upsert(collection_name=self.collection_name, points=points)
        return len(chunks)

    def search(self, query: str, top_k: int = 5) -> list[ChunkHit]:
        q = (query or "").strip()
        if not q or top_k <= 0:
            return []
        vector = self._embed([q])[0]
        # qdrant-client >=1.10 推荐 query_points；兼容旧 search
        try:
            raw = self._client.query_points(
                collection_name=self.collection_name,
                query=vector,
                limit=top_k,
                with_payload=True,
            )
            points = list(getattr(raw, "points", raw) or [])
        except Exception:
            points = self._client.search(
                collection_name=self.collection_name,
                query_vector=vector,
                limit=top_k,
                with_payload=True,
            )
        hits: list[ChunkHit] = []
        for p in points:
            payload = getattr(p, "payload", None) or {}
            score = float(getattr(p, "score", 0.0) or 0.0)
            raw_ts = payload.get("video_timestamp", None)
            if raw_ts is None or raw_ts == "":
                video_ts: Optional[str] = None
            else:
                video_ts = str(raw_ts)
            hits.append(
                ChunkHit(
                    platform=str(payload.get("platform") or ""),
                    platform_id=str(payload.get("platform_id") or ""),
                    chunk_idx=int(payload.get("chunk_idx") or 0),
                    text=str(payload.get("text") or ""),
                    score=score,
                    title=str(payload.get("title") or ""),
                    note_path=str(payload.get("note_path") or ""),
                    publish_time=str(payload.get("publish_time") or ""),
                    video_timestamp=video_ts,
                )
            )
        return hits


def reindex_items(
    rows: Iterable[dict[str, Any]],
    store: VectorStore,
    *,
    read_text: Callable[[str], str],
) -> dict[str, int]:
    """将 SQLite items 行批量写入向量库。

    `read_text(path)` 负责读取笔记/转写正文；缺失或空内容跳过。
    """
    indexed_docs = 0
    indexed_chunks = 0
    skipped = 0
    for row in rows:
        platform = str(row.get("platform") or "")
        platform_id = str(row.get("platform_id") or "")
        note_path = str(row.get("note_path") or "").strip()
        transcript_path = str(row.get("transcript_path") or "").strip()
        path = note_path or transcript_path
        if not platform or not platform_id or not path:
            skipped += 1
            continue
        try:
            body = read_text(path)
        except OSError as e:
            log.warning("reindex skip unreadable path: %s", redact_secrets(str(e)))
            skipped += 1
            continue
        if not (body or "").strip():
            skipped += 1
            continue
        n = store.upsert_document(
            platform=platform,
            platform_id=platform_id,
            text=body,
            metadata={
                "title": str(row.get("title") or ""),
                "note_path": note_path,
                "publish_time": str(row.get("publish_time") or row.get("updated_at") or ""),
            },
        )
        if n > 0:
            indexed_docs += 1
            indexed_chunks += n
        else:
            skipped += 1
    return {
        "indexed_docs": indexed_docs,
        "indexed_chunks": indexed_chunks,
        "skipped": skipped,
    }


def connect_qdrant(url: str, timeout: float = 3.0) -> Any:
    """创建远程 Qdrant 客户端（连接失败由调用方捕获并降级）。"""
    from qdrant_client import QdrantClient

    return QdrantClient(url=url, timeout=timeout)
