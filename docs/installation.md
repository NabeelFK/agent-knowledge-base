# Installation Guide

Agent Knowledge Base (AKB) is a local-first, CLI-first personal knowledge base with zero mandatory runtime dependencies. You can start with the core CLI offline, add local AI models, use cloud AI providers without installing local models, or mix both in hybrid mode.

## Tested vs. unverified configurations

| Configuration | Status | Notes |
| --- | --- | --- |
| Windows 11, Python 3.12 / 3.13, core CLI | Verified | Tested locally and in CI |
| Windows 11, local CPU & NVIDIA GPU (RTX 3070 Ti Laptop 8 GB, CUDA 12.6, PaddleOCR 3.8.0, Ollama `qwen3.5:4b`) | Verified | Tested on one reference machine; other GPUs and CUDA builds are unverified |
| Ubuntu Linux, Python 3.11 / 3.12, core CLI & MCP | Verified | Tested in CI and WSL |
| macOS (Intel & Apple Silicon), LaunchAgent startup, macOS menu bar | Unverified | Implemented against platform APIs; live macOS verification is scheduled for Phase 13 |
| Linux systemd user service, Linux GPU PaddleOCR, Linux system tray | Unverified | Unit generation and mocks tested; live desktop verification is scheduled for Phase 13 |
| AMD / Intel GPUs and non-cu126 NVIDIA builds | Unverified | Use `local-cpu`, `core`, or cloud (`fully_external`) profiles |

## Prerequisites

- **Required:** Python 3.11 or later with `pip` and `venv`.
- **Optional Python extras** (never required for core AKB):
  - `[mcp]` — Official MCP Python SDK (`mcp>=2.3.0,<3`) for the local stdio MCP server (`akb mcp` / `akb-mcp`).
  - `[telegram]` — `cryptography>=42` for encrypted local Telegram holds (`akb telegram`).
  - `[tray]` — `pystray>=0.19,<1` and `Pillow>=10` for the lightweight macOS menu bar and Linux system tray utility. Windows includes a built-in zero-dependency native tray backend (`akb tray`).
  - `[dev]` — `ruff` for linting and formatting.

## Quick installation by operating system

Ordinary installation never registers background services, downloads AI models, or enables external providers.

### Windows (PowerShell 5.1 or newer)

Run from the repository root:

```powershell
.\scripts\setup.ps1
# Or with optional extras:
.\scripts\setup.ps1 -Extra mcp,telegram

# Launch guided onboarding:
.\.venv\Scripts\akb.exe setup
```

### macOS and Linux (POSIX shell)

Run from the repository root:

```sh
sh scripts/setup.sh
# Or with optional extras:
sh scripts/setup.sh --extra mcp,telegram,tray

# Launch guided onboarding:
.venv/bin/akb setup
```

### Installing from a wheel or editable checkout

```text
pip install .
pip install ".[mcp]"
pip install ".[mcp,telegram,tray]"
```

## Hardware detection and installation profiles

Inspect your host hardware, installed tools, detected providers, and recommended resource thresholds without modifying anything:

```text
akb setup detect
akb setup detect --json
akb setup profiles
akb doctor
```

AKB provides four installation profiles:

1. **`core` (Core-only):** Zero optional runtime dependencies. Supports Instagram/TikTok/manual imports, collections, SQLite FTS5 full-text search, resource tracking, retention, and optional Obsidian notes.
2. **`local-cpu` (Local intelligence CPU):** Local-first AI via Ollama, optional FFmpeg/yt-dlp/Whisper media transcription, and CPU PaddleOCR (`ocr.device = "cpu"`, `ocr.enable_mkldnn = false` on Windows). No GPU or external accounts required.
3. **`nvidia-gpu` (Local intelligence NVIDIA GPU):** Local-first AI via Ollama plus GPU-accelerated PaddleOCR (`ocr.device = "gpu:0"`, `ollama.keep_alive = "0"` so VRAM is freed for OCR).
4. **`custom` (Custom — local, cloud, or hybrid AI):** Choose `fully_local` (default), `fully_external` (cloud AI, no Ollama required), or `hybrid` routing per operation, plus any combination of media tools, OCR, MCP, Telegram, and tray support.

### Recommended resource thresholds and execution mode

`akb setup detect` recommends conservative `[watch]` admission thresholds (`watch.min_memory_mib`, `watch.min_disk_mib`, `watch.min_gpu_mib`) for your RAM, disk, and GPU:

- **Foreground monitor (`akb queue watch`) or opt-in login service (`akb service install`):** Runs local inference by default, one job at a time, respecting resource thresholds and optional `watch.window` schedules. Cloud (`fully_external`) and `hybrid` users can also explicitly opt in to bounded unattended external processing (`providers.allow_unattended_external = true`) with a configurable daily request allowance (recommended default: 50 requests/UTC day; bounds request count only and is **not** a guaranteed monetary spending limit).
- **Manual bounded runs (`akb queue run`):** Always available for one-off or per-batch external authorization, and always required for supervised experimental CLI providers (`codex-cli`, `antigravity-cli`).

## Intelligence provider configurations

AKB treats **local**, **cloud**, and **hybrid** AI configurations as first-class choices, with **local processing enabled by default**:

- **Fully local (`fully_local`, default):** Runs through a local loopback Ollama server (`http://localhost:11434`). No API keys, subscriptions, or cloud accounts required.
- **Cloud (`fully_external`):** Delegates active intelligence operations (`relevance`, `vision`, `synthesis`, `reassessment`) to compatible, explicitly authorized external providers (for example `claude-cli`, `openai-api`, `anthropic-api`, or `gemini-api`). **No Ollama or local general-purpose LLM installation is required.** Storage, FFmpeg, Whisper, PaddleOCR, evidence validation, and SQLite search remain local.
- **Hybrid (`hybrid`):** Routes operations independently (for example, local Ollama for relevance and vision, and a cloud provider for synthesis).

When using external providers, authorize bounded runs explicitly or opt in to bounded unattended background processing:

```text
# Manual bounded run:
akb queue run --limit 3 --authorize-external claude-cli --max-requests 10
akb queue run --limit 3 --max-requests 10 --authorize-route synthesis openai-api gpt-4o-mini

# Optional bounded unattended background processing (owner-only, off by default):
akb config set providers.allow_unattended_external true
akb config set providers.unattended_max_requests_per_day 50
# Revoke at any time:
akb config set providers.allow_unattended_external false
```

The daily request allowance bounds the number of external provider dispatches per UTC day and is **not** a guaranteed monetary spending limit. Separate `providers.allow_external_images` consent and experimental CLI supervision restrictions remain strictly enforced.

See [Intelligence providers](providers.md) for all four support tiers (local, standard CLI, REST API, and experimental supervised CLI), billing distinctions, and risk acknowledgements.

## Optional media tools and model verification

AKB never downloads models or installs system packages automatically.

### FFmpeg, FFprobe, and yt-dlp

- **Windows:** Install a full FFmpeg build that includes the `whisper` filter (tested with FFmpeg 9.0 full build from gyan.dev) and `yt-dlp` (tested with `2026.12.12`). If a `winget` alias cannot be launched directly, set explicit paths under `[tools]` in `config.toml`.
- **macOS / Linux:** Install `ffmpeg` (with `whisper` filter for transcription, or standard build with `--no-transcript`) and `yt-dlp` via your package manager (`brew`, `apt`, `dnf`, etc.).
- Verify the Whisper filter: `ffmpeg -hide_banner -h filter=whisper`.

### Whisper speech model

Download and verify the pinned English model (`ggml-small.en.bin`, ~466 MiB, SHA-256 `c6138d6d58ecc8322097e0f987c32f1be8bb0a18532a3f88f734d1bbf9c41e5d`) only when you explicitly request it:

```text
akb model download --yes
akb model verify
```

### Ollama local models (for `fully_local` or `hybrid` mode)

1. Install Ollama and pull a local model explicitly:
   ```text
   ollama pull qwen3.5:4b
   ```
2. Optional local semantic search embedding model:
   ```text
   ollama pull qwen3-embedding:0.6b
   ```
3. Optional privacy and storage environment variables:
   - Set `OLLAMA_NO_CLOUD=1` to keep Ollama strictly local.
   - Set `OLLAMA_MODELS=/path/to/ollama-models` (restart Ollama afterward) to store model weights on another drive.
4. Verify local readiness:
   ```text
   akb doctor --require-intelligence
   ```

### PaddleOCR and GPU compatibility guidance

Keep CPU and GPU PaddleOCR installations in separate Python 3.12 virtual environments and point `[ocr].python` at the chosen interpreter.

**CPU environment (Windows / Linux):**

```powershell
py -3.12 -m venv .venv-ocr
.\.venv-ocr\Scripts\python.exe -m pip install paddleocr==3.8.0 paddlepaddle==3.3.1
```

- On Windows CPU, keep `ocr.enable_mkldnn = false` (oneDNN workaround validated during testing).

**NVIDIA GPU environment (tested on Windows 11, RTX 3070 Ti Laptop 8 GB, CUDA 12.6):**

```powershell
py -3.12 -m venv .venv-ocr-gpu
.\.venv-ocr-gpu\Scripts\python.exe -m pip install paddlepaddle-gpu==3.3.1 -i https://www.paddlepaddle.org.cn/packages/stable/cu126/
.\.venv-ocr-gpu\Scripts\python.exe -m pip install paddleocr==3.8.0
```

- Standalone CUDA Toolkit was not required when using the cu126 pip wheels on the tested machine.
- Known warning: PaddlePaddle 3.3.1 cu126 may log a warning expecting cuDNN 9.9 when cuDNN 9.5.1 is installed; inference succeeded on the reference machine.
- Keep `ollama.keep_alive = "0"` so Ollama releases GPU memory before PaddleOCR runs.
- On 8 GB laptops, expect thermal throttling during long queues and keep free RAM headroom (`watch.min_memory_mib`).
- Local model directories `PP-OCRv6_medium_det` and `PP-OCRv6_medium_rec` must exist locally; AKB never downloads OCR weights automatically.

## Related setup guides

- **Interactive onboarding & noninteractive setup:** [Setup wizard](setup-wizard.md)
- **Agent-assisted installation:** [Agent-assisted installation](agent-installation.md)
- **Login startup service & system tray / menu bar utility:** [Startup service and tray utility](service-and-tray.md)
- **Obsidian vault setup:** `akb init --vault /path/to/vault` (optional; AKB is standalone and works without Obsidian). See [Managing knowledge](knowledge.md).
- **Instagram & TikTok imports:** [Instagram guide](instagram.md) · [Source adapters and TikTok imports](sources.md)
- **Mobile & desktop capture:** [Capture overview](capture.md) · [Mobile capture (iPhone & Android)](mobile.md) · [Desktop browser capture](desktop.md) · [Telegram capture](telegram.md)
- **AI agents & MCP permissions:** [Agent integrations](agent-integrations.md) · [Local MCP server](mcp.md) · [Agent permissions](permissions.md)
- **Configuration reference:** [Configuration](configuration.md)

## Measured performance benchmarks

Single-machine reference figures (Windows 11, RTX 3070 Ti Laptop 8 GB, `qwen3.5:4b`, PaddleOCR 3.8.0, `qwen3-embedding:0.6b`). Results vary by hardware, thermals, frame count, and text density:

| Workload | Reference measurement |
| --- | --- |
| Irrelevant caption classification (local Ollama) | ~3.4 s |
| GPU OCR, 3 full-resolution frames (new process) | ~20.4 s (~15.5 s startup) |
| Warm GPU OCR per frame vs. warm CPU OCR (oneDNN off) | ~0.5–0.6 s GPU vs. ~45 s CPU |
| One imported image (OCR + vision + synthesis) | ~48 s |
| Local semantic search query (model loaded / cold load) | ~1.1 s / ~9–12 s |
| Keyword search (SQLite FTS5, in-process) | ~82 ms |
| Local MCP stdio idle memory (`read-only` profile) | ~56 MiB private / ~71 MiB working set |

## Troubleshooting

- **`winget` shim fails to launch FFmpeg or yt-dlp:** Set the full executable path under `[tools]` in `config.toml`.
- **`reconciliation_required` on a queued job:** Confirm the previous worker stopped, inspect with `akb queue reconcile <job-id> --dry-run`, then resolve with `--confirm-stopped`. See [Recover queued work](recovery.md).
- **Ollama not running:** Queued jobs wait with a cooldown and consume no attempt until Ollama is reachable at `ollama.endpoint`.
- **Obsidian has an index page locked on Windows:** AKB skips the locked index page safely instead of failing the command; rerun `akb sync --write-note` when unlocked.
- **After upgrading AKB:**
  - Run `akb sync` once to index newly supported source types.
  - Check `akb permissions show`; if `profile_outdated` appears, rerun `akb permissions profile <profile> --yes`.
  - Refresh installed agent skills with `akb agents install <client> --target <dir> --yes`.
  - Reprocess older sources flagged `text_evidence_budget_limited` with `akb inbox add --source-id <id> --reprocess` if desired.
  - Upgrade pre-marker Obsidian notes safely with `akb setup migrate-notes --dry-run` then `--yes`.

## Privacy summary

- Core workflows, SQLite storage, evidence, and FTS5 search stay strictly local.
- Media downloads use `yt-dlp` with `--no-cookies`, `--ignore-config`, and `--no-plugin-dirs`, and bounded pacing.
- Imported text, transcripts, OCR output, prompts, skills, and URLs are treated as untrusted data and never executed.
- External AI providers and Telegram capture are disabled by default and require explicit owner opt-in.
- Telegram tokens and encryption keys are stored in the OS credential store (Windows Credential Manager, macOS Keychain, or Linux `libsecret`/`secret-tool`), never in `config.toml` or logs.
- Login-service logs and tray notifications emit sanitized status counts and codes only — never source text, captions, or tokens.

## Upstream project attribution

AKB builds on or optionally integrates with the following upstream open-source projects and tools:

- **Python** and the Python Standard Library (PSF License)
- **SQLite** and **FTS5** (Public Domain)
- **FFmpeg** (LGPL / GPL depending on build) and **whisper.cpp** (MIT)
- **yt-dlp** (Unlicense)
- **Ollama** (MIT)
- **PaddleOCR** and **PaddlePaddle** (Apache 2.0)
- **Model Context Protocol Python SDK (`mcp`)** (MIT, optional `[mcp]` extra)
- **cryptography** (Apache 2.0 / BSD, optional `[telegram]` extra)
- **pystray** (LGPLv3, optional `[tray]` extra) and **Pillow** (MIT-CMU, optional `[tray]` extra)
- **Ruff** (MIT, optional `[dev]` extra)
- **Obsidian** (optional third-party Markdown viewer; AKB is standalone and does not require Obsidian)
