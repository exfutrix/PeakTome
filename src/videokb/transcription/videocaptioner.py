"""videocaptioner CLI 封装：bijian / jianying / whisper-api / whisper-cpp。"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from .base import Transcriber, register_transcriber


@register_transcriber
class VideoCaptionerTranscriber(Transcriber):
    name = "videocaptioner"

    def __init__(self, engine: str = "jianying", timeout: int = 600):
        self.engine = engine
        self.timeout = timeout

    def transcribe(self, media_path: Path, *, language: str = "auto", out_dir: Path) -> Path:
        out_dir.mkdir(parents=True, exist_ok=True)
        target = out_dir / f"{media_path.stem}.srt"
        cmd = [sys.executable, "-m", "videocaptioner", "transcribe", str(media_path), "--asr", self.engine, "-o", str(target)]
        if language and language != "auto":
            cmd += ["--language", language]
        proc = subprocess.run(cmd, capture_output=True, check=False, timeout=self.timeout, encoding="utf-8", errors="replace")
        if proc.returncode != 0 or not target.exists():
            raise RuntimeError(f"转写失败 [{self.engine}]: {proc.stderr.strip()[:300]}")
        return target
