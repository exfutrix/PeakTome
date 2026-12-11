"""跨平台配置加载（无 Windows 盘符硬编码）。

优先级：系统环境变量 > 显式传入 .env > 当前目录 .env > 内置默认值（通过 os.environ.setdefault 加载 .env，不覆盖已有环境变量）。
为兼容旧部署，同时识别旧的 DOUYIN_KB_ROOT / OBSIDIAN_VAULT_DIR 等变量名。
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path


def load_dotenv_file(env_path: Path) -> None:
    """读取 .env 到 os.environ（只读，不覆盖已有系统环境变量）。"""
    if not env_path.exists():
        return
    if env_path.is_dir():
        raise IsADirectoryError(f"配置路径不是常规文件：{env_path}")
    try:
        content = env_path.read_text(encoding="utf-8")
    except UnicodeDecodeError as e:
        raise ValueError(
            f"配置文件无法按 UTF-8 解码：{env_path}（请以 UTF-8 编码重新保存，程序不会自动修改 .env）"
        ) from e
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        os.environ.setdefault(key, val)


def default_data_dir() -> Path:
    """按操作系统返回本地数据目录（跨平台默认值）。"""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or str(Path.home())
        return Path(base) / "peaktome"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "peaktome"
    return Path.home() / ".local" / "share" / "peaktome"


def _env_first(default: str, *names: str) -> str:
    for n in names:
        v = os.environ.get(n)
        if v:
            return v
    return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


def _env_csv(name: str) -> tuple[str, ...]:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return ()
    seen: list[str] = []
    for part in raw.split(","):
        val = part.strip().lower()
        if val and val not in seen:
            seen.append(val)
    return tuple(seen)


DEFAULT_CATEGORY_DIRS = {
    "AI与大模型": "01-AI与大模型",
    "AI工具与Agent": "02-AI工具与Agent",
    "Python与开发": "03-Python与开发",
    "职业与行业分析": "04-职业与行业分析",
    "其他学习资料": "00-Inbox-待复核",
}


def load_category_dirs(data_dir: Path) -> dict[str, str]:
    """从 data_dir/category_dirs.json 覆盖默认分类目录映射（可选）。"""
    import json as _json
    fp = data_dir / "category_dirs.json"
    if fp.exists():
        try:
            override = _json.loads(fp.read_text(encoding="utf-8"))
            if isinstance(override, dict):
                return {**DEFAULT_CATEGORY_DIRS, **override}
        except Exception:
            pass
    return dict(DEFAULT_CATEGORY_DIRS)


@dataclass
class Config:
    data_dir: Path
    archive_dir: Path
    vault_dir: Path
    db_path: Path
    ai_provider: str = "openai_compat"
    llm_api_key: str = ""
    llm_base_url: str = "https://api.deepseek.com/v1"
    llm_model: str = "deepseek-chat"
    moc_llm_model: str = ""
    asr_engine: str = "bijian"
    asr_fallback_engines: tuple[str, ...] = ()
    clipboard_ignore_platforms: tuple[str, ...] = ()
    ytdlp_cookies_from_browser: str = ""
    ytdlp_cookiefile: str = ""
    ytdlp_no_check_certificate: bool = False
    ytdlp_sleep_interval: float = 2.0
    ytdlp_max_sleep_interval: float = 5.0
    ytdlp_sleep_subtitles: float = 1.0
    category_dirs: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_CATEGORY_DIRS))
    note_direct_max_chars: int = 12000
    note_chunk_max_chars: int = 8000
    note_reduce_max_chars: int = 12000
    note_max_input_tokens: int = 12000
    note_output_reserve_tokens: int = 4096
    note_model_context_window: int = 0
    note_chunk_overlap_blocks: int = 1
    note_chunk_retries: int = 2
    note_rate_limit_retries: int = 2
    note_max_reduce_fanin: int = 8
    note_max_reduce_depth: int = 6
    note_max_chunks: int = 60
    note_max_llm_calls: int = 120
    note_max_estimated_total_input_tokens: int = 500000


def load_config(env_path: Path | None = None, *, load_dotenv: bool = True) -> Config:
    if load_dotenv:
        if env_path is not None:
            load_dotenv_file(env_path)
        load_dotenv_file(Path.cwd() / ".env")

    data_dir = Path(_env_first(str(default_data_dir()), "PEAKTOME_DATA_DIR", "DOUYIN_KB_ROOT")).expanduser()
    archive_dir = Path(_env_first(str(data_dir / "archive"), "PEAKTOME_ARCHIVE_DIR", "DOUYIN_ARCHIVE_DIR")).expanduser()
    vault_dir = Path(_env_first(str(data_dir / "ObsidianVault"), "PEAKTOME_VAULT_DIR", "OBSIDIAN_VAULT_DIR")).expanduser()
    db_path = Path(_env_first(str(archive_dir / "sync_state.db"), "PEAKTOME_DB_PATH", "SYNC_DB_PATH")).expanduser()

    llm_model = os.environ.get("LLM_MODEL", "deepseek-chat")
    ytdlp_sleep_interval = _env_float("YTDLP_SLEEP_INTERVAL", 2.0)
    ytdlp_max_sleep_interval = max(_env_float("YTDLP_MAX_SLEEP_INTERVAL", 5.0), ytdlp_sleep_interval)
    return Config(
        data_dir=data_dir,
        archive_dir=archive_dir,
        vault_dir=vault_dir,
        db_path=db_path,
        ai_provider=os.environ.get("AI_PROVIDER", "openai_compat"),
        llm_api_key=os.environ.get("LLM_API_KEY", ""),
        llm_base_url=os.environ.get("LLM_BASE_URL", "https://api.deepseek.com/v1"),
        llm_model=llm_model,
        moc_llm_model=os.environ.get("MOC_LLM_MODEL", llm_model),
        asr_engine=(os.environ.get("ASR_ENGINE") or "").strip().lower() or "bijian",
        asr_fallback_engines=_env_csv("ASR_FALLBACK_ENGINES"),
        clipboard_ignore_platforms=_env_csv("CLIPBOARD_IGNORE_PLATFORMS"),
        ytdlp_cookies_from_browser=os.environ.get("YTDLP_COOKIES_FROM_BROWSER", "").strip(),
        ytdlp_cookiefile=os.environ.get("YTDLP_COOKIEFILE", "").strip(),
        ytdlp_no_check_certificate=os.environ.get("YTDLP_NO_CHECK_CERTIFICATE", "").strip().lower() in ("1", "true", "yes", "on"),
        ytdlp_sleep_interval=ytdlp_sleep_interval,
        ytdlp_max_sleep_interval=ytdlp_max_sleep_interval,
        ytdlp_sleep_subtitles=_env_float("YTDLP_SLEEP_SUBTITLES", 1.0),
        category_dirs=load_category_dirs(data_dir),
        note_direct_max_chars=_env_int("NOTE_DIRECT_MAX_CHARS", 12000),
        note_chunk_max_chars=_env_int("NOTE_CHUNK_MAX_CHARS", 8000),
        note_reduce_max_chars=_env_int("NOTE_REDUCE_MAX_CHARS", 12000),
        note_max_input_tokens=_env_int("NOTE_MAX_INPUT_TOKENS", 12000),
        note_output_reserve_tokens=_env_int("NOTE_OUTPUT_RESERVE_TOKENS", 4096),
        note_model_context_window=_env_int("NOTE_MODEL_CONTEXT_WINDOW", 0),
        note_chunk_overlap_blocks=_env_int("NOTE_CHUNK_OVERLAP_BLOCKS", 1),
        note_chunk_retries=_env_int("NOTE_CHUNK_RETRIES", 2),
        note_rate_limit_retries=_env_int("NOTE_RATE_LIMIT_RETRIES", 2),
        note_max_reduce_fanin=_env_int("NOTE_MAX_REDUCE_FANIN", 8),
        note_max_reduce_depth=_env_int("NOTE_MAX_REDUCE_DEPTH", 6),
        note_max_chunks=_env_int("NOTE_MAX_CHUNKS", 60),
        note_max_llm_calls=_env_int("NOTE_MAX_LLM_CALLS", 120),
        note_max_estimated_total_input_tokens=_env_int("NOTE_MAX_ESTIMATED_TOTAL_INPUT_TOKENS", 500000),
    )
