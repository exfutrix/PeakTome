# PeakTome · Local-First Video Knowledge Engine

A Local-First Video Knowledge Engine that transforms videos from Douyin / YouTube / Bilibili into structured, searchable, evidence-linked Obsidian knowledge notes and systematic topic guides.

> **Naming & compatibility note**: The product brand and GitHub repository are **PeakTome**. For backward compatibility, the Python package name, import path, environment variable prefix (`PEAKTOME_*`), and CLI command remain **`peaktome`** (`python -m peaktome` / `peaktome`).

[中文](README.md)

## Features

- **Multi-platform**: Douyin, YouTube, and Bilibili behind one unified pipeline; extensible via abstract interfaces.
- **Automatic knowledge extraction**: video → transcript → AI structured note (one-line takeaway / key points / practical steps & code / follow-up questions), with chunked Map-Reduce and resumable Checkpoints for long videos.
- **Verified timestamp deep links**: verifies timestamps strictly against parsed SRT/VTT cue intervals and generates clickable Obsidian-safe links for YouTube and Bilibili; unverified timestamps and unsupported platforms (such as Douyin or MOC) stay plain text, and raw `.srt` files are never modified.
- **In-memory SRT Glossary**: deterministic, non-fuzzy, single-pass longest-match-first terminology correction applied in memory before LLM prompt construction (currently passed via Python API `glossary` parameter; no `--glossary` CLI flag or persistent config/file loader yet); preserves UTF-8 BOM, line endings, timestamps, and VTT metadata byte-for-byte without touching raw `.srt` files, and integrates into Checkpoint fingerprints.
- **Topic synthesis (MOC)**: reads full matching notes without silent truncation and uses token-budgeted hierarchical batch synthesis when inputs exceed context limits, with strict per-claim `[[note]]` source links.
- **Local-first**: videos, transcripts, notes, and SQLite database **files** stay on your machine; under default settings, audio is sent to JianYing Cloud for ASR and transcripts are sent to the configured LLM API (see "Data boundary & privacy" below).
- **Non-destructive writes & read-only validation**: `manual_lock` + `<!-- AI-SYNC-START/END -->` block isolation + AI-zone identity verification + enforced Vault scan/write boundaries (hidden directory, symlink, and Windows NTFS Junction protection; mandatory `vault_dir` on `write_note_safely`) + Windows reserved filename protection never overwrite your manual edits; ships with a deterministic read-only Note Validator (Python API: `peaktome.knowledge.validator`; no `peaktome validate` CLI subcommand yet) and read-only environment diagnostics (`peaktome doctor`).
- **Model-agnostic**: works with any OpenAI-compatible provider (DeepSeek / Gemini / Claude / Ollama / Moonshot…), with strict fail-closed handling for leading `<think>...</think>` reasoning blocks.

## Supported platforms & collection boundaries

| Platform | Supported ingestion mode | Subtitles / ASR | Auth / Cookie requirements | Notes |
|---|---|---|---|---|
| Douyin (`douyin`) | **Local directory import only** (`incremental --platform douyin`) | No official subtitles → ASR | Cookies managed externally inside TikTokDownloader | **Direct Douyin URL download/import is not supported**; download videos locally with TikTokDownloader into `TIKTOK_DOWNLOAD_DIR` first |
| YouTube (`youtube`) | URL import (single video / public playlist / public channel via `yt-dlp`) | Official subtitles first → ASR | Public content requires no login; private lists need cookies/auth (no built-in auto-login) | Live fetching depends on local network conditions and platform rate limits |
| Bilibili (`bilibili`) | URL import (single video / public list via `yt-dlp`) | Official subtitles first → ASR | Public content requires no login; favorites/watch-later need cookies (no built-in auto-login) | Live fetching depends on local network conditions and platform rate limits |

> Only the 3 platform adapters above are currently implemented.

## How it works

```text
Platform Adapters (collect / download / subtitles)
        │  unified VideoRecord
        ▼
Transcription (official subtitles → existing .srt → ASR)
        │  optional in-memory SRT Glossary
        ▼
AI Analysis (structured note / verified timestamp links / MOC synthesis)
        │
        ▼
Obsidian Vault (non-destructive write + read-only Note Validator)
```

## Quick start

### 1. Requirements

- Python ≥ 3.11
- `ffmpeg` (install separately via winget / choco / brew / apt)
- (Douyin only) [TikTokDownloader](https://github.com/JoeanAmier/TikTokDownloader) 5.8 (requires Python ≥ 3.12)

### 2. Install

```bash
git clone https://github.com/exfutrix/PeakTome.git
cd PeakTome
python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate
pip install -e ".[download,asr]"   # includes speech-to-text; developers add test: pip install -e ".[download,asr,test]"
```

### 3. Configure

```bash
copy .env.example .env    # Linux/macOS: cp .env.example .env
# edit .env and set at least LLM_API_KEY (DeepSeek and other OpenAI-compatible keys usually start with sk-)
```

### 4. Usage

```bash
# Local self-test (no external API calls)
python -m peaktome selftest

# Read-only environment & database diagnostics
python -m peaktome doctor

# Persistent watcher: copy a video link to auto-process (listens to both the clipboard and the browser-extension ingest endpoint at http://127.0.0.1:17865)
python -m peaktome watch

# Douyin incremental sync (after downloading locally with TikTokDownloader)
python -m peaktome incremental --platform douyin --limit 25

# Import a YouTube URL, then run incremental processing (or use `add` in one step)
python -m peaktome import "https://www.youtube.com/watch?v=..." --platform youtube
python -m peaktome incremental --platform youtube --limit 5

# Cross-video topic synthesis (MOC)
python -m peaktome moc RAG --min-notes 3

# Search / inspect / view failures
python -m peaktome search RAG
python -m peaktome show <platform_id> --platform douyin
python -m peaktome failures
```

## CLI commands (18)

| Command | Description |
|---|---|
| `incremental` | Incremental pipeline: collect → transcribe → AI note (supports `--platform`, `--source`, `--limit`, `--update-ai-zone`) |
| `import <url>` | Manually import a YouTube / Bilibili video or public list URL (enqueue only) |
| `add <url>` | Auto-detect YouTube / Bilibili URL, import, and process immediately (supports `--queue-only`, `--limit`; Douyin requires local directory import) |
| `list` | List knowledge base items (supports `--platform`) |
| `search [keyword]` | Search by keyword, `--platform`, `--category`, `--tag`, or `--author` |
| `show <platform_id>` | Show metadata and AI summary preview for one item (`--platform`) |
| `reanalyze [platform_id]` | Regenerate AI summary for one item or the first `--limit` eligible items (`--platform`, `--limit`), clearing only targeted checkpoints |
| `failures` | List failed items |
| `retry` | Reset failed items back to pending (`--platform`, `--stage asr|note|all`, `--limit`) |
| `topics` | Count and recommend eligible topics for MOC (`--min-notes`) |
| `moc <topic>` | Cross-video topic synthesis reading full notes with token-budgeted hierarchical batching (`--min-notes`) |
| `backup` | Create a consistent single-file backup + `.meta.json` via SQLite Online Backup API (`--output`, `--overwrite`) |
| `verify-backup <path>` | Read-only verification of backup SQLite integrity, schema compatibility, and SHA-256 |
| `restore <path>` | Dry-run preflight by default (never mutates the live DB); pass `--yes` for journaled safe restore |
| `recover-restore` | Safely roll back or finalize an interrupted restore transaction (applies no new backup) |
| `migrate` | Migrate legacy `videos` table to multi-platform `items` table (idempotent) |
| `doctor` | Read-only diagnostics for environment, config, paths, SQLite, and Obsidian (`--json`) |
| `selftest` | Local self-test verifying dedup, AI-SYNC isolation, and `manual_lock` (no external API calls) |

## SQLite backup & safe restore

PeakTome stores sync state in SQLite (WAL mode) and provides built-in backup and recovery commands (old backups are never silently rotated or deleted):

```bash
# 1. Create a consistent online backup (defaults to archive/backups/ with .meta.json)
python -m peaktome backup

# 2. Verify backup SQLite integrity, SHA-256, and schema compatibility
python -m peaktome verify-backup <backup_path>

# 3. Restore preflight (read-only; never modifies the live database)
python -m peaktome restore <backup_path>

# 4. Execute safe restore (requires --yes; creates pre-restore safety backup & Restore Journal)
python -m peaktome restore <backup_path> --yes

# 5. Roll back or clean up an interrupted restore transaction
python -m peaktome recover-restore
```

**Operational notes & platform durability differences:**

- **Close external SQLite tools before restoring**: stop other PeakTome (`peaktome`) processes and close DB Browser for SQLite, VS Code SQLite extensions, or any tool holding handles on `sync_state.db` before running `restore --yes` or `recover-restore`.
- **Cross-platform persistence guarantees**:
  - Both Windows and POSIX use OS kernel file locks (`LockFileEx` on Windows / `flock` on POSIX), SQLite Online Backup API, Restore Journal, pre-restore safety backups, and post-rollback integrity checks.
  - **POSIX (Linux / macOS)**: calls `os.fsync(dir_fd)` on the parent directory after file replacement and metadata commits.
  - **Windows (NTFS)**: the OS does not support `fsync` on directory handles and `os.replace()` does not guarantee hardware-level `MOVEFILE_WRITE_THROUGH`; unexpected power loss relies on Restore Journal and SHA-256 verification for fail-closed rollback.

## Verified timestamp links, SRT Glossary & Note Validator

- **Verified timestamp deep links (`peaktome.ai.timestamps`)**: enabled automatically during single-video note generation. Parses `.srt`/`.vtt` cues and verifies timestamps against actual cue intervals `[start_sec, end_sec]` (plus duration bounds) before converting `[MM:SS]` / `[HH:MM:SS]` markers into Obsidian-safe links (`[01:25](url)`) for YouTube (`?v=<id>&t=<sec>s`) and Bilibili (`/video/<id>?t=<sec>`). Skips code blocks, inline code, existing links, wikilinks, and HTML comments; idempotent and never modifies `.srt` files. Douyin, MOC, unknown platforms, and unverified timestamps stay plain text.
- **In-memory SRT Glossary (`peaktome.transcription.glossary`)**: optional `SrtGlossary` / `apply_srt_glossary()` applies deterministic `exact`, `word`, or `literal` rules (single-pass longest-match-first, non-overlapping, idempotent) strictly to cue body lines in memory before sending transcripts to the LLM. Original `.srt`/`.vtt` files and C.2 cue timelines remain untouched; enabled glossary rules are hashed into long-video Checkpoint fingerprints. **Current boundary**: passed via Python API (`glossary` parameter on `generate_note` / `run_incremental` / `run_add` / `run_reanalyze`); **there is no `--glossary` CLI flag, persistent configuration, or glossary file loader yet**.
- **Deterministic read-only Note Validator (`peaktome.knowledge.validator`)**: `validate_note_text()`, `validate_note_file()`, and `validate_vault()` audit YAML frontmatter, platform identity conflicts, and AI-SYNC markers without modifying any files. `validate_vault()` defaults to `managed_only` mode for mixed real-world Obsidian vaults, excludes dot-prefixed hidden directories (`.obsidian`, `.trash`, `.git`), downgrades missing AI-SYNC markers on `manual_lock: true` managed notes to warnings, and refuses symlinks or vault-escaping paths. **Current boundary**: exposed via Python API only; **there is no `peaktome validate` CLI subcommand yet**.

## Directory structure

```text
PeakTome/
├── src/
│   └── peaktome/          # Core Python package (peaktome name & CLI kept for compatibility)
│       ├── adapters/     # Platform adapters (douyin / youtube / bilibili)
│       ├── providers/    # AI providers (openai_compat, etc.)
│       ├── transcription/# Official subtitles → ASR + in-memory SRT Glossary
│       ├── ai/           # Note generation + Map-Reduce + timestamp links + MOC
│       ├── knowledge/    # Non-destructive Obsidian writer + read-only Note Validator
│       ├── storage/      # SQLite persistence + online backup/restore + migration
│       ├── doctor.py     # Read-only diagnostics (peaktome doctor)
│       ├── models/       # Unified data models
│       └── ui/           # CLI (18 subcommands)
├── tests/                # pytest suite (dual-platform CI: Linux + Windows)
├── docs/                 # User guide, architecture, and release checklist
└── scripts/              # secret_scan.py pre-release secret scanner
```

## Configuration (.env)

See [.env.example](.env.example) for the complete template. Common variables:

| Variable | Description | Default |
|---|---|---|
| `AI_PROVIDER` | AI provider name | `openai_compat` |
| `LLM_API_KEY` | Model API key (required) | - |
| `LLM_BASE_URL` | API base URL | `https://api.deepseek.com/v1` |
| `LLM_MODEL` | Note generation model | `deepseek-chat` |
| `MOC_LLM_MODEL` | MOC synthesis model | same as `LLM_MODEL` |
| `ASR_ENGINE` | Transcription engine (`bijian` / `jianying` / `whisper-api` / `whisper-cpp`) | `bijian` |
| `ASR_FALLBACK_ENGINES` | Comma-separated ASR fallback engines (deduplicated; `none` to disable) | Auto built-in fallback |
| `TIKTOK_DOWNLOAD_DIR` | Local Douyin download directory (TikTokDownloader output) | `./tools/TikTokDownloader/Volume` |
| `PEAKTOME_DATA_DIR` | Local data root directory | OS default |
| `PEAKTOME_ARCHIVE_DIR` | Archive directory (media / transcripts / DB / backups) | `<DATA_DIR>/archive` |
| `PEAKTOME_VAULT_DIR` | Obsidian vault directory | `<DATA_DIR>/ObsidianVault` |
| `PEAKTOME_DB_PATH` | SQLite database path | `<ARCHIVE_DIR>/sync_state.db` |
| `NOTE_*` | Long-video chunked Map-Reduce budgets & cost guardrails (see `.env.example`) | Safe built-in defaults |
| `YTDLP_COOKIES_FROM_BROWSER` | Read cookies from the local browser (`firefox` / `edge` / `chrome`, optionally with a profile) | empty |
| `YTDLP_COOKIEFILE` | Path to a Netscape-format `cookies.txt` file | empty |
| `YTDLP_NO_CHECK_CERTIFICATE` | Skip TLS certificate verification (for corporate/proxy MITM; disabled by default) | `false` |

> ⚠️ Cookie and certificate settings are **structural**: restart `peaktome watch` after changing them (per-task settings such as `LLM_API_KEY` / `ASR_ENGINE` take effect on the next task).

## Testing, diagnostics & troubleshooting

### Read-only environment diagnostics (`peaktome doctor`)

```bash
python -m peaktome doctor
python -m peaktome doctor --json
```

`peaktome doctor` is strictly read-only: it never creates or modifies files or databases, never creates WAL/SHM files (uses SQLite `mode=ro&immutable=1` and checks for non-empty WAL/Restore Journals first), never reads Obsidian note contents, makes zero external API calls, and never prints API key/cookie/token values.

Exit codes:
- `0`: `PASS` or `WARN` (usable, no blocking failures)
- `1`: `FAIL` (blocking issue detected)
- `2`: `UNKNOWN` (no `FAIL`, but safety/environment conditions prevented a reliable check, e.g., an uncheckpointed non-empty WAL)

### Automated verification

```bash
# Run full test suite (fully isolated in temporary directories)
pytest -ra

# Run built-in self-test (no external API calls)
python -m peaktome selftest

# Run pre-release secret scan
python scripts/secret_scan.py
```

Common issues:
- **Incomplete restore transaction detected**: a prior restore was interrupted; PeakTome blocks DB reads/writes to protect data. Close other processes and run `python -m peaktome recover-restore`.
- **Database maintenance lock conflict**: stop other PeakTome (`peaktome`) processes and close external SQLite tools holding `sync_state.db`.
- **Douyin URL import error**: direct Douyin URL import is unsupported; download locally via TikTokDownloader and run `python -m peaktome incremental --platform douyin`.
- **Single-item ASR or note failure**: inspect redacted errors with `python -m peaktome failures`, fix the cause, then run `python -m peaktome retry` and `incremental`.

## Data boundary & privacy

| Data | Default destination |
|---|---|
| Video / audio files | Local only (`archive/media`) |
| Transcript / notes / DB files | Local only (`archive`, `ObsidianVault`) |
| Audio during transcription | JianYing Cloud (`ASR_ENGINE=jianying` or `bijian`) |
| Transcript during note generation | Configured LLM API (`LLM_BASE_URL`, default DeepSeek) |

- Secrets live only in your local `.env`; the repo ships a placeholder [.env.example](.env.example).
- Personal videos, transcripts, notes, databases (including WAL/SHM/backup artifacts), cookies, and metadata are gitignored.
- **Fully offline mode**: set `ASR_ENGINE=whisper-cpp` (local model required) and point `LLM_BASE_URL` at a local Ollama instance so neither audio nor transcripts leave your machine.
- ⚠️ **Never store plaintext cookies** (e.g. Douyin cookies) on the desktop or cloud-synced folders; remove them or store them in a password manager.
- Run `python scripts/secret_scan.py` before committing or publishing.

## Extensibility

- **New platform**: implement `PlatformAdapter` (see `src/peaktome/adapters/example.py`).
- **New model provider**: implement `AIProvider` (see `src/peaktome/providers/example.py`).

## License

- Core code: **MIT** (see [LICENSE](LICENSE)).
- Third-party & external tools:
  - `openai` (Apache-2.0), `json-repair` (MIT), `PyYAML` (MIT): core runtime dependencies.
  - `yt-dlp` (Unlicense): optional download dependency (`[download]`).
  - `videocaptioner` (**GPL-3.0**): optional ASR dependency (`[asr]`). **No source code or binaries of `videocaptioner` are bundled or redistributed in this repository**; PeakTome never imports it in-process and only invokes it as a separate external CLI subprocess (`subprocess.run`). Users who opt to install it do so under GPL-3.0 terms.
  - `TikTokDownloader` (GPL-3.0): external tool, not bundled; user-installed for Douyin only.
  - `ffmpeg` (LGPL/GPL): external binary, not bundled; user-installed.

## Documentation & contributing

- Guides: [docs/user-guide.md](docs/user-guide.md) · [docs/architecture.md](docs/architecture.md) · [CHANGELOG.md](CHANGELOG.md) · [SECURITY.md](SECURITY.md)
- Contributing: see [CONTRIBUTING.md](CONTRIBUTING.md) and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).
