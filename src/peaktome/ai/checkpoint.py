"""长视频分段分析的本地原子 Checkpoint 持久化与身份安全校验。"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


class CheckpointIOError(OSError):
    """本地 Checkpoint 目录创建、写权限或磁盘空间异常。"""


def checkpoint_path(cache_dir: Path, platform: str, platform_id: str) -> Path:
    """生成可读前缀 + 稳定身份哈希的缓存文件路径，杜绝字符清洗碰撞。"""
    safe_p = re.sub(r"[^A-Za-z0-9_-]+", "_", platform).strip("_")[:12] or "p"
    safe_id = re.sub(r"[^A-Za-z0-9_-]+", "_", platform_id).strip("_")[:20] or "id"
    id_hash = hashlib.sha256(f"{platform}\0{platform_id}".encode("utf-8")).hexdigest()[:16]
    return cache_dir / f"{safe_p}_{safe_id}_{id_hash}.json"


def compute_fingerprint(payload: dict[str, Any]) -> str:
    """对规范化指纹字典计算确定性 SHA-256。"""
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass
class AnalysisCheckpoint:
    platform: str
    platform_id: str
    fingerprint: str
    total_chunks: int
    chunks: dict[str, dict[str, Any]] = field(default_factory=dict)
    reduce_levels: dict[str, dict[str, Any]] = field(default_factory=dict)
    final_result: dict[str, Any] | None = None
    final_meta: dict[str, Any] | None = None
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "platform_id": self.platform_id,
            "fingerprint": self.fingerprint,
            "total_chunks": self.total_chunks,
            "chunks": self.chunks,
            "reduce_levels": self.reduce_levels,
            "final_result": self.final_result,
            "final_meta": self.final_meta,
            "updated_at": self.updated_at or dt.datetime.now().isoformat(timespec="seconds"),
        }


def save_checkpoint_atomic(path: Path, cp: AnalysisCheckpoint) -> None:
    """原子落盘 Checkpoint：同目录临时文件 -> flush + fsync -> os.replace + 存在性校验。"""
    cp.updated_at = dt.datetime.now().isoformat(timespec="seconds")
    payload = json.dumps(cp.to_dict(), ensure_ascii=False, indent=2)
    tmp_path: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=str(path.parent), prefix=".peaktome_cp_", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
        if not path.is_file() or path.stat().st_size == 0:
            raise CheckpointIOError(f"Checkpoint 写入校验失败: {path}")
    except CheckpointIOError:
        raise
    except OSError as e:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise CheckpointIOError(f"Checkpoint 写入失败: {e}") from e


def load_checkpoint(
    path: Path,
    *,
    platform: str,
    platform_id: str,
    fingerprint: str,
    total_chunks: int,
) -> AnalysisCheckpoint | None:
    """加载并强校验 Checkpoint（身份二次核验 + 全量指纹 + 结构完整性）。

    若文件损坏则返回 None 并尝试清理损坏文件；若指纹或身份不匹配则返回 None。
    """
    if not path.exists():
        return None
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
        log.warning("Checkpoint 损坏，将重建: %s (%s)", path.name, e)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return None

    if not isinstance(data, dict):
        log.warning("Checkpoint 结构非 dict，将重建: %s", path.name)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return None

    # 二次身份校验：禁止跨身份误加载
    if data.get("platform") != platform or data.get("platform_id") != platform_id:
        log.warning("Checkpoint 身份不匹配，忽略旧缓存: %s", path.name)
        return None

    # 指纹与总段数校验：任何关键参数/模型/Prompt/元数据/字幕变更均立即失效
    if data.get("fingerprint") != fingerprint or data.get("total_chunks") != total_chunks:
        return None

    chunks = data.get("chunks")
    reduce_levels = data.get("reduce_levels")
    final_result = data.get("final_result")
    final_meta = data.get("final_meta")
    if not isinstance(chunks, dict) or not isinstance(reduce_levels, dict):
        return None
    if final_result is not None and not isinstance(final_result, dict):
        return None
    if final_meta is not None and not isinstance(final_meta, dict):
        return None

    return AnalysisCheckpoint(
        platform=platform,
        platform_id=platform_id,
        fingerprint=fingerprint,
        total_chunks=total_chunks,
        chunks=chunks,
        reduce_levels=reduce_levels,
        final_result=final_result,
        final_meta=final_meta,
        updated_at=str(data.get("updated_at") or ""),
    )


def initialize_checkpoint(
    path: Path,
    *,
    platform: str,
    platform_id: str,
    fingerprint: str,
    total_chunks: int,
) -> AnalysisCheckpoint:
    """前置初始化 Checkpoint（在第 1 次付费 LLM 请求之前确保目录可建、可原子写入并校验成功）。"""
    existing = load_checkpoint(
        path,
        platform=platform,
        platform_id=platform_id,
        fingerprint=fingerprint,
        total_chunks=total_chunks,
    )
    if existing is not None:
        # 若尚未完成 final_result，主动做一次原子落盘验证写权限与磁盘空间，0 次新请求即发现 IO 故障
        if existing.final_result is None:
            save_checkpoint_atomic(path, existing)
        return existing

    fresh = AnalysisCheckpoint(
        platform=platform,
        platform_id=platform_id,
        fingerprint=fingerprint,
        total_chunks=total_chunks,
    )
    save_checkpoint_atomic(path, fresh)
    return fresh


def clear_checkpoint(path: Path) -> None:
    """删除缓存文件（调用方需在 SQLite commit 之后的独立异常隔离块内调用）。"""
    if path.exists():
        path.unlink()
