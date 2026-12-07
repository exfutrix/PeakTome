# VideoKB · Multi-platform AI Video Knowledge Base

Turn quality videos from Douyin / YouTube / Bilibili into structured Obsidian study notes, automatically.

[中文](README.md)

## Features

- **Multi-platform**: Douyin, YouTube, Bilibili behind one unified pipeline; extensible by interface.
- **Automatic knowledge extraction**: video → transcript → AI structured note (takeaway / key points / steps & code / follow-ups).
- **Topic synthesis (MOC)**: merge same-topic videos into a systematic guide with per-claim source links.
- **Local-first**: videos, transcripts, notes, DB **files** stay on your machine; but by default the audio goes to JianYing Cloud for ASR and the transcript goes to the LLM API (see "Data boundary & privacy" below).
- **Non-destructive**: `manual_lock` + AI-SYNC block isolation never overwrites your manual edits.
- **Model-agnostic**: any OpenAI-compatible provider (DeepSeek / Gemini / Claude / Ollama / Moonshot…).

## Supported platforms

| Platform | Collection | Subtitles | Auth |
|---|---|---|---|
| Douyin | TikTokDownloader (external tool, local scan) | none → ASR | Cookie (inside TikTokDownloader) |
| YouTube | yt-dlp | official → ASR | none for public; OAuth/Cookie for private |
| Bilibili | yt-dlp | official → ASR | none for public; Cookie for favorites/watch-later |

## Quick start

### 1. Requirements

- Python ≥ 3.11
- ffmpeg (winget / choco / brew / apt)
- (Douyin only) [TikTokDownloader](https://github.com/JoeanAmier/TikTokDownloader) 5.8 (Python ≥ 3.12)

### 2. Install

```bash
git clone <repo-url>
cd videokb
python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate
pip install -e ".[download,test]"   # add asr for speech-to-text
```

### 3. Configure

```bash
cp .env.example .env
# edit .env and fill in LLM_API_KEY
```

### 4. Usage

```bash
python -m videokb selftest
python -m videokb incremental --platform douyin --limit 25
python -m videokb import "https://www.youtube.com/watch?v=..." --platform youtube
python -m videokb incremental --platform youtube --limit 5
python -m videokb moc memory --min-notes 3
python -m videokb search RAG
python -m videokb failures
```

## Commands

`incremental` · `import` · `list` · `search` · `show` · `reanalyze` · `failures` · `moc` · `migrate` · `selftest`

## Data boundary & privacy

| Data | Default destination |
|---|---|
| Video / audio files | Local only (archive/media) |
| Transcript / notes / DB files | Local only (archive, ObsidianVault) |
| Audio during transcription | JianYing Cloud (ASR_ENGINE=jianying/bijian) |
| Transcript during note generation | LLM API (LLM_BASE_URL, default DeepSeek) |

Secrets live only in your local `.env`; the repo ships a placeholder `.env.example`. Personal videos / transcripts / notes / DB / metadata are all gitignored. **Fully offline**: set `ASR_ENGINE=whisper-cpp` (model download required) and point `LLM_BASE_URL` at a local Ollama. ⚠️ **Never store plaintext cookies** (e.g. Douyin cookie) on the desktop or a synced folder. Run `python scripts/secret_scan.py` before releasing.

## License

Core code: **MIT**. Third-party: TikTokDownloader (GPL-3.0, external, not bundled); yt-dlp (Unlicense); ffmpeg (user-installed).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).
