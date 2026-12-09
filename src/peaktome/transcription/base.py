"""Transcriber 抽象基类与注册机制。"""
from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path


class Transcriber(ABC):
    name: str = ""

    @abstractmethod
    def transcribe(self, media_path: Path, *, language: str = "auto", out_dir: Path) -> Path:
        """音频/视频 → .srt，返回逐字稿路径。"""


_TRANSCRIBERS: dict[str, type[Transcriber]] = {}


def register_transcriber(cls):
    _TRANSCRIBERS[cls.name] = cls
    return cls


def get_transcriber(name: str) -> Transcriber:
    cls = _TRANSCRIBERS.get(name)
    if cls is None:
        raise ValueError(f"未注册的转写器: {name}")
    return cls()
