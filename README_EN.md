# PeakTome · Local-First Video Knowledge Engine

[![CI](https://github.com/exfutrix/PeakTome/actions/workflows/ci.yml/badge.svg)](https://github.com/exfutrix/PeakTome/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-%3E%3D%203.11-blue.svg)](https://www.python.org/)

**What you learn from videos, you forget — and you never watch them a second time. PeakTome turns them into a knowledge base you can actually review.**

Drop in a video from Douyin, YouTube, or Bilibili, and get a structured, searchable, evidence-linked Obsidian note: the core conclusion, the key steps, timestamped evidence you can click back to, and related videos grouped into one topic page (MOC). Each note also records when it is due for review, 7 days later.

> Naming note: the brand and repository are **PeakTome**. The Python package name, CLI command, and environment variable prefix stay `peaktome` (`python -m peaktome` / `peaktome`) for backward compatibility.

[中文](README.md)

## What you get

Take a 20-minute technical talk. After PeakTome processes it, your Obsidian vault has a note like this:

```markdown
# But what is a neural network? | Deep learning chapter 1

> Core conclusion: a neural network is a stack of tunable functions……
> Topic: [[MOC-AI与大模型]]    Next review: 2026-12-17

## Key points
- Each layer computes a weighted sum, then a non-linearity [03:20](https://www.youtube.com/watch?v=...&t=200s)
- ……

## Review yourself
> [!faq]- What exactly does each layer compute?
> A weighted sum, followed by a non-linear function.
```

Click a timestamp to jump back to that moment in the video. Notes you write by hand live outside the AI block and are never overwritten. The more videos on a topic you collect, the more complete its topic page becomes.

## Get started in 3 steps

### 1. Install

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

Requirements: Python ≥ 3.11, ffmpeg (via winget / choco / brew / apt); Douyin only needs [TikTokDownloader](https://github.com/JoeanAmier/TikTokDownloader) 5.8 (requires Python ≥ 3.12).

### 2. Configure

```bash
copy .env.example .env    # Linux/macOS: cp .env.example .env
# Edit .env and set at least LLM_API_KEY (DeepSeek and other OpenAI-compatible keys usually start with sk-)
```

Sanity-check the setup first:

```bash
python -m peaktome selftest
python -m peaktome doctor
```

### 3. Start it and open the console

```bash
python -m peaktome watch
```

Open **http://127.0.0.1:17865** in your browser — that is the PeakTome console (next section). From then on, copying a video link processes it automatically, or you can paste a link in the console.

## Console: manage everything from one page

Once `peaktome watch` is running, open http://127.0.0.1:17865. No command line, no subcommands to memorize:

![PeakTome console](docs/assets/console.png)

| Section | What you can do |
|---|---|
| **Overview & submit** | Paste a link at the top to submit it (Douyin / YouTube / Bilibili); the status light shows the health-check result — click it to re-run the check |
| **Live queue & logs** | Watch a task move through its stages in real time (fetch → extract audio → ASR → generate note); retry a failed task with one click |
| **Config center** | Edit `.env` as a form: LLM key, model, ASR engine, Obsidian vault path, Douyin sync directory; keys are write-only and shown masked |
| **Status & maintenance** | Filter videos by processing / failed / completed, jump straight to their Obsidian notes; one-click backup, one-click health check, sync the local Douyin directory |

The console binds to localhost only (127.0.0.1). Config changes, syncs, and retries check the Host and Origin headers, so other websites cannot call it from your browser.

## Browser extension: one click to collect, bypassing bot checks

YouTube often blocks download tools with `Sign in to confirm you're not a bot`. The extension takes a different route: you play the video normally in your browser, and it sends the **existing subtitles** straight to the local service. For videos with no subtitles, it sends the **audio stream** the browser is already playing, for direct transcription — no yt-dlp involved, so no bot check is triggered.

Install (Chrome / Edge; not listed in the web store, load it manually):

1. Open `chrome://extensions` (Edge: `edge://extensions`) and turn on **Developer mode** in the top right.
2. Click **Load unpacked** and select the `browser-extension/` folder in this repo.
3. Start `peaktome watch` in a terminal first, then open a YouTube / Bilibili / Douyin / TikTok video page, click the extension icon, and hit **收进 PeakTome** ("Collect into PeakTome").

The extension only talks to `http://127.0.0.1/*` and uploads nothing to any third party.

## If it doesn't work, check here first

Most problems are one of these three. Go in order:

**1. YouTube says `Sign in to confirm you're not a bot` / 403**

That is platform bot protection, not a bad link. Try in order:

- First choice: use the browser extension above — play the video and collect it directly, bypassing yt-dlp.
- Next: add cookies in `.env`, pick one of the two, then **restart `peaktome watch`**:
  - `YTDLP_COOKIES_FROM_BROWSER=chrome` (use your actual browser: chrome / edge / firefox)
  - or `YTDLP_COOKIEFILE=/path/to/cookies.txt` (Netscape-format file exported from a browser extension)
- Avoid running it on a datacenter VPS IP. A home residential IP plus the extension's direct ingest is the most reliable combination.

**2. `SSL CERTIFICATE_VERIFY_FAILED`**

This usually happens behind a corporate proxy / MITM setup, where yt-dlp does not trust the proxy's certificate. Add to `.env`:

```bash
YTDLP_NO_CHECK_CERTIFICATE=true
```

Then restart `peaktome watch`. It is off by default — only turn it on in that kind of environment.

**3. "I changed `.env`, why is nothing different?"**

Cookie and certificate settings are **structural**: they only take effect after restarting `peaktome watch`. Per-task settings such as `LLM_API_KEY` / `ASR_ENGINE` take effect on the next task, no restart needed.

Other issues:

- **Douyin URL import fails**: direct Douyin URL import is not supported. Download locally with TikTokDownloader first, then run `python -m peaktome incremental --platform douyin`.
- **A task failed**: run `python -m peaktome failures` to see the redacted error, fix the cause, then `python -m peaktome retry` and run `incremental` again.
- **"Incomplete restore transaction detected"**: a previous database restore was interrupted. Close other PeakTome processes and run `python -m peaktome recover-restore`.
- **"Database maintenance lock conflict"**: stop other PeakTome processes and close DB Browser for SQLite, VS Code SQLite extensions, or anything else holding `sync_state.db` open.

Still stuck? Run `python -m peaktome doctor` (read-only: it changes no files, calls no external API, and never prints keys) and paste the result in an Issue.

## How it works

```text
Video link (copy / console submit / extension collect)
        │  unified VideoRecord
        ▼
Transcription: official subtitles first → existing .srt → ASR (bijian, with automatic fallback)
        │  optional in-memory SRT Glossary
        ▼
AI analysis: structured note / verified timestamp links / MOC topic synthesis / review questions
        │
        ▼
Obsidian vault (non-destructive writes inside the Vault boundary; your manual notes are never overwritten)
```

## Supported platforms

| Platform | Ingestion | Subtitles / ASR | Login needed |
|---|---|---|---|
| Douyin | **Local directory import only** (`incremental --platform douyin`, after downloading with TikTokDownloader into `TIKTOK_DOWNLOAD_DIR`) | No official subtitles → ASR | Cookies are managed by TikTokDownloader |
| YouTube | URL import (single video / public playlist / public channel via yt-dlp; or extension direct ingest) | Official subtitles first → ASR | Public content needs no login; private lists need cookies |
| Bilibili | URL import (single video / public list via yt-dlp; or extension direct ingest) | Official subtitles first → ASR | Public content needs no login; favorites need cookies |

Live fetching depends on your network and on platform bot protection — see "If it doesn't work" above. Only these 3 platforms are implemented.

## Features

- **One pipeline, three platforms**: Douyin, YouTube, and Bilibili, extensible to more.
- **Automatic knowledge extraction**: video → transcript → structured AI note (conclusion / key points / practical steps), with chunked summarization and resumable checkpoints for long videos.
- **Verified timestamps**: only timestamps verified against real subtitle intervals become clickable jump links; unverified ones stay plain text, and the original `.srt` is never modified.
- **Topic synthesis (MOC)**: videos on the same topic are summarized into one topic page, with every claim linked back to its source note.
- **Built-in review**: each note records a next-review date and 2–4 active-recall questions (answers hidden in a foldable callout). Low-density videos skip the questions instead of padding them.
- **Local-first**: videos, transcripts, notes, and the database stay on your machine; by default, audio goes to the ASR cloud service for transcription and transcripts go to the LLM API for note generation (see "Data boundary & privacy").
- **Never overwrites your writing**: `manual_lock` + AI-SYNC block isolation + Vault boundary checks keep your manual annotations safe.
- **Model-agnostic**: any OpenAI-compatible provider (DeepSeek / Gemini / Claude / Ollama / Moonshot…).

## CLI commands (19)

| Command | Description |
|---|---|
| `incremental` | Incremental pipeline: collect → transcribe → AI note (`--platform` / `--source` / `--limit` / `--update-ai-zone`) |
| `import <url>` | Manually import a YouTube / Bilibili video or public list URL, enqueue only (`--platform`) |
| `add <url>` | Auto-detect a YouTube / Bilibili URL, import, and process immediately (`--queue-only` / `--limit`; Douyin requires local directory import) |
| `watch` | Persistent watcher: clipboard + local `127.0.0.1:17865` ingest endpoint and console (`--interval` / `--dry-run` / `--no-notify` / `--port` / `--no-server`) |
| `list` | List knowledge base items (`--platform`) |
| `search [keyword]` | Search by keyword, `--platform`, `--category`, `--tag`, or `--author` |
| `show <platform_id>` | Show metadata and AI summary preview for one item (`--platform`) |
| `reanalyze [platform_id]` | Regenerate the AI summary for one item or the first `--limit` eligible items (`--platform` / `--limit`) |
| `failures` | List failed items |
| `retry` | Reset failed items back to pending (`--platform` / `--stage asr\|note\|all` / `--limit`) |
| `topics` | Count and recommend eligible topics for MOC (`--min-notes`) |
| `moc <topic>` | Cross-video topic synthesis (`--min-notes`) |
| `backup` | Create a consistent SQLite online backup + `.meta.json` (`--output` / `--overwrite`) |
| `verify-backup <path>` | Read-only verification of backup SQLite integrity, schema compatibility, and SHA-256 |
| `restore <path>` | Restore preflight (never mutates the live DB without `--yes`); pass `--yes` for the journaled safe restore |
| `recover-restore` | Roll back or finalize an interrupted restore transaction |
| `migrate` | Migrate the legacy `videos` table to multi-platform `items` (idempotent) |
| `doctor` | Read-only diagnostics for environment, config, paths, SQLite, and Obsidian (`--json`) |
| `selftest` | Local self-test (no external API calls) |

Common combinations:

```bash
# Import and process one YouTube video
python -m peaktome add "https://www.youtube.com/watch?v=..."
# Douyin incremental sync (after downloading with TikTokDownloader)
python -m peaktome incremental --platform douyin --limit 25
# Cross-video topic synthesis
python -m peaktome moc RAG --min-notes 3
# Search / inspect
python -m peaktome search RAG
python -m peaktome show <platform_id> --platform douyin
```

## Configuration (.env)

See [.env.example](.env.example) for the complete template. Common variables:

| Variable | Description | Default |
|---|---|---|
| `LLM_API_KEY` | Model API key (required) | - |
| `LLM_BASE_URL` | API base URL | `https://api.deepseek.com/v1` |
| `LLM_MODEL` | Note generation model | `deepseek-chat` |
| `MOC_LLM_MODEL` | MOC synthesis model | same as `LLM_MODEL` |
| `ASR_ENGINE` | Transcription engine (`bijian` / `jianying` / `whisper-api` / `whisper-cpp`) | `bijian` |
| `ASR_FALLBACK_ENGINES` | Comma-separated ASR fallback engines; `none` to disable | Auto built-in fallback |
| `TIKTOK_DOWNLOAD_DIR` | Local Douyin download directory | `./tools/TikTokDownloader/Volume` |
| `PEAKTOME_DATA_DIR` | Local data root directory | OS default |
| `PEAKTOME_VAULT_DIR` | Obsidian vault directory | `<DATA_DIR>/ObsidianVault` |
| `PEAKTOME_ARCHIVE_DIR` | Archive directory (media / transcripts / DB / backups) | `<DATA_DIR>/archive` |
| `PEAKTOME_DB_PATH` | SQLite database path | `<ARCHIVE_DIR>/sync_state.db` |
| `NOTE_*` | Long-video chunked Map-Reduce budgets & cost guardrails | Safe built-in defaults |
| `YTDLP_COOKIES_FROM_BROWSER` | Read cookies from the local browser (`chrome` / `edge` / `firefox`, optionally with a profile) | empty |
| `YTDLP_COOKIEFILE` | Path to a Netscape-format `cookies.txt` file | empty |
| `YTDLP_NO_CHECK_CERTIFICATE` | Skip TLS certificate verification (for corporate/proxy MITM; disabled by default) | `false` |

## Backup & restore

```bash
python -m peaktome backup                          # Consistent online backup (archive/backups/ + .meta.json)
python -m peaktome verify-backup <backup_path>     # Read-only integrity, SHA-256, and schema check
python -m peaktome restore <backup_path>           # Restore preflight, never touches the live DB
python -m peaktome restore <backup_path> --yes     # Execute the safe restore (creates a safety backup first)
python -m peaktome recover-restore                 # Roll back or clean up an interrupted restore
```

Before restoring, stop other PeakTome processes and close external SQLite tools holding the database open. Old backups are never auto-deleted or rotated.

## Advanced: timestamps, glossary & Note Validator

- **Verified timestamp deep links**: only timestamps verified against real `.srt`/`.vtt` cue intervals become Obsidian jump links (YouTube `?v=<id>&t=<sec>s`, Bilibili `/video/<id>?t=<sec>`). Code blocks, existing links, and wikilinks are skipped; the process is idempotent. Douyin, MOC, and unverified timestamps stay plain text.
- **In-memory SRT Glossary**: passed via the Python API `glossary` parameter (`generate_note` / `run_incremental` / `run_add` / `run_reanalyze`), it applies deterministic terminology corrections in memory without modifying the original `.srt`. There is currently no `--glossary` CLI flag or persistent config/file loader.
- **Read-only Note Validator**: Python API (`peaktome.knowledge.validator`) only; it audits YAML frontmatter, platform identity conflicts, and AI-SYNC markers without modifying files. There is currently no `peaktome validate` CLI subcommand.

## Directory structure

```text
PeakTome/
├── src/peaktome/       # Core Python package
│   ├── adapters/       # Platform adapters (douyin / youtube / bilibili)
│   ├── providers/      # AI providers (openai_compat, etc.)
│   ├── transcription/  # Transcription (official subtitles → ASR) + in-memory SRT Glossary
│   ├── ai/             # Note generation + long-video chunking + timestamps + MOC
│   ├── knowledge/      # Non-destructive Obsidian writer + read-only Note Validator
│   ├── storage/        # SQLite persistence + online backup / safe restore + migration
│   ├── console.py      # Local console (SSE + config whitelist + maintenance API)
│   ├── doctor.py       # Read-only environment diagnostics
│   └── models/         # Unified data models
├── browser-extension/  # Chrome / Edge extension (Manifest V3, not listed — load manually)
├── tests/              # pytest (Ubuntu + Windows × Python 3.11 / 3.12)
├── docs/               # User guide / architecture / release checklist
└── scripts/            # secret_scan.py, etc.
```

## Data boundary & privacy

| Data | Default destination |
|---|---|
| Video / audio files | Local only (`archive/media`) |
| Transcript / notes / DB files | Local only (`archive`, `ObsidianVault`) |
| Audio during transcription | ASR cloud service (`bijian` / `jianying`) |
| Transcript during note generation | Configured LLM API (`LLM_BASE_URL`, default DeepSeek) |

- Secrets live only in your local `.env`; the repo ships a placeholder [.env.example](.env.example).
- Personal videos, transcripts, notes, databases, cookies, and metadata are gitignored.
- **Fully offline mode**: set `ASR_ENGINE=whisper-cpp` (local model required) and point `LLM_BASE_URL` at a local Ollama instance, so neither audio nor transcripts leave your machine.
- ⚠️ **Never store plaintext cookies** (e.g. Douyin cookies) on the desktop or in cloud-synced folders; remove them or store them in a password manager.
- Run `python scripts/secret_scan.py` before committing or publishing.

`peaktome doctor` is strictly read-only: it creates/modifies no files or databases, writes no WAL files, reads no note contents, makes no external API calls, and never prints keys, cookies, or tokens. Exit codes: `0` for PASS or WARN, `1` for FAIL, `2` for UNKNOWN.

## Testing

```bash
pytest -ra            # Full test suite (isolated in temp dirs, no real data touched)
python -m peaktome selftest
python scripts/secret_scan.py
```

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
