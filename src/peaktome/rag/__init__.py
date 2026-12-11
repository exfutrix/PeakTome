"""RAG：本地向量索引与语义召回（Qdrant）。"""

from .vector_store import ChunkHit, VectorStore, chunk_text

__all__ = ["ChunkHit", "VectorStore", "chunk_text"]
