"""videocaptioner CLI 封装：bijian / jianying / whisper-api / whisper-cpp。"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from videokb.utils.log import redact_secrets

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
        with tempfile.TemporaryDirectory(dir=str(out_dir), prefix=".vc_") as tmp_dir:
            tmp_target = Path(tmp_dir) / target.name
            cmd = [
                sys.executable,
                "-m",
                "videocaptioner",
                "transcribe",
                str(media_path),
                "--asr",
                self.engine,
                "-o",
                str(tmp_target),
            ]
            if language and language != "auto":
                cmd += ["--language", language]
            proc = subprocess.run(
                cmd,
                capture_output=True,
                check=False,
                timeout=self.timeout,
                encoding="utf-8",
                errors="replace",
            )
            if proc.returncode != 0 or not tmp_target.is_file():
                raw_err = (proc.stderr or proc.stdout or "").strip()
                err_msg = redact_secrets(raw_err)[:300]
                raise RuntimeError(f"转写失败 [{self.engine}]: {err_msg}")
            try:
                size = tmp_target.stat().st_size
            except OSError as e:
                raise RuntimeError(f"转写产物不可读 [{self.engine}]: {redact_secrets(str(e))}") from e
            if size <= 0:
                raise RuntimeError(f"转写产物为空文件(0 字节) [{self.engine}]: {target.name}")
            text = tmp_target.read_text(encoding="utf-8", errors="ignore")
            from videokb.ai.notes import validate_transcript_text

            ok, reason = validate_transcript_text(text)
            if not ok:
                raise RuntimeError(f"转写产物无效 [{self.engine}]: {reason}")
            os.replace(tmp_target, target)
        return target
