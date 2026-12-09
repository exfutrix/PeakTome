"""videocaptioner CLI 封装：bijian / jianying / whisper-api / whisper-cpp，支持失败自动兜底。"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from pathlib import Path

from peaktome.utils.log import redact_secrets

from .base import Transcriber, register_transcriber

log = logging.getLogger(__name__)

DEFAULT_ASR_ENGINE = "bijian"
DEFAULT_BUILTIN_ASR_ENGINES: tuple[str, ...] = ("bijian", "jianying")
_NO_FALLBACK_TOKENS = frozenset({"none", "off", "false", "0"})


def parse_asr_fallback_engines(raw: str | Iterable[str] | None) -> tuple[str, ...]:
    """解析逗号分隔或可迭代的兜底 ASR 引擎列表（去空白、转小写、保序去重）。"""
    if raw is None:
        return ()
    items = raw.split(",") if isinstance(raw, str) else raw
    seen: list[str] = []
    for item in items:
        val = str(item).strip().lower()
        if val and val not in seen:
            seen.append(val)
    return tuple(seen)


def resolve_asr_engine_chain(
    primary: str | None = None,
    fallback_engines: str | Iterable[str] | None = None,
) -> tuple[str, ...]:
    """构建主引擎排第一、兜底引擎去重顺位排列的执行链。

    - 未配置 `fallback_engines` 时：若主引擎属于免费云端内置引擎（bijian/jianying），
      自动补齐其余内置引擎兜底；若为显式指定模式（如 whisper-cpp/whisper-api），
      仅使用主引擎，避免静默将本地/私有音频上传至云端。
    - 配置为 `none`/`off`/`false`/`0` 时：显式关闭兜底，仅执行主引擎。
    """
    primary_eng = (primary or "").strip().lower() or DEFAULT_ASR_ENGINE
    parsed_fallbacks = parse_asr_fallback_engines(fallback_engines)
    if not parsed_fallbacks:
        if primary_eng in DEFAULT_BUILTIN_ASR_ENGINES:
            chain = [primary_eng] + [eng for eng in DEFAULT_BUILTIN_ASR_ENGINES if eng != primary_eng]
            return tuple(chain)
        return (primary_eng,)
    if len(parsed_fallbacks) == 1 and parsed_fallbacks[0] in _NO_FALLBACK_TOKENS:
        return (primary_eng,)
    chain = [primary_eng]
    for eng in parsed_fallbacks:
        if eng not in _NO_FALLBACK_TOKENS and eng not in chain:
            chain.append(eng)
    return tuple(chain)


@register_transcriber
class VideoCaptionerTranscriber(Transcriber):
    name = "videocaptioner"

    def __init__(
        self,
        engine: str = DEFAULT_ASR_ENGINE,
        timeout: int = 600,
        fallback_engines: str | Iterable[str] | None = None,
    ):
        self.engine = (engine or "").strip().lower() or DEFAULT_ASR_ENGINE
        self.timeout = timeout
        self.engines = resolve_asr_engine_chain(self.engine, fallback_engines)
        self.fallback_engines = self.engines[1:]
        self.last_used_engine = ""

    def _transcribe_with_engine(
        self,
        engine: str,
        media_path: Path,
        *,
        language: str,
        out_dir: Path,
    ) -> Path:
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
                engine,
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
                raise RuntimeError(f"转写失败 [{engine}]: {err_msg}")
            try:
                size = tmp_target.stat().st_size
            except OSError as e:
                raise RuntimeError(f"转写产物不可读 [{engine}]: {redact_secrets(str(e))}") from e
            if size <= 0:
                raise RuntimeError(f"转写产物为空文件(0 字节) [{engine}]: {target.name}")
            text = tmp_target.read_text(encoding="utf-8", errors="ignore")
            from peaktome.ai.notes import validate_transcript_text

            ok, reason = validate_transcript_text(text)
            if not ok:
                raise RuntimeError(f"转写产物无效 [{engine}]: {reason}")
            os.replace(tmp_target, target)
        return target

    def transcribe(self, media_path: Path, *, language: str = "auto", out_dir: Path) -> Path:
        out_dir.mkdir(parents=True, exist_ok=True)
        engines = self.engines or resolve_asr_engine_chain(self.engine, self.fallback_engines)
        failures: list[tuple[str, str]] = []
        last_exc: Exception | None = None
        for idx, engine in enumerate(engines):
            try:
                result = self._transcribe_with_engine(
                    engine, media_path, language=language, out_dir=out_dir
                )
                self.last_used_engine = engine
                return result
            except Exception as e:
                last_exc = e
                safe_err = redact_secrets(str(e)).strip()[:300] or type(e).__name__
                failures.append((engine, safe_err))
                if idx + 1 < len(engines):
                    next_engine = engines[idx + 1]
                    log.warning(
                        "[ASR兜底] %s 失败（%s），自动切换至 %s 重试",
                        engine,
                        safe_err,
                        next_engine,
                    )
        if len(engines) == 1 and last_exc is not None:
            raise last_exc
        tried = " -> ".join(engines)
        summary = " | ".join(f"{eng}: {msg}" for eng, msg in failures)
        raise RuntimeError(f"所有 ASR 引擎均转写失败（尝试顺序：{tried}）：{summary}") from last_exc
