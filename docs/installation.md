# Installation guide

The core CLI can import and search offline without extra Python packages. For AI processing, choose local models, cloud models, or a mix of both.

## Windows x64 installer

Download `AKB-0.1.3-win-x64.exe` and `SHA256SUMS.txt` from the [official release](https://github.com/NabeelFK/agent-knowledge-base/releases/tag/v0.1.3). In the download folder, compare the following output with the installer entry in the manifest.

~~~powershell
Get-FileHash -Algorithm SHA256 .\AKB-0.1.3-win-x64.exe
~~~

The installer is unsigned. A matching hash checks file integrity against the manifest. It cannot authenticate the publisher. Keep antivirus protection enabled. Stop on a mismatch or security alert and see the [security policy](../SECURITY.md).

Run the installer as your normal Windows user. Open **AKB Setup** from Start. The installer includes Python and the desktop runtime. Media tools and models are separate. The bundled CLI is at `%LOCALAPPDATA%\Programs\AKB\payload\runtime\python.exe` under the default location. For example, in PowerShell use the same configuration as Setup.

~~~powershell
& "$env:LOCALAPPDATA\Programs\AKB\payload\runtime\python.exe" -m akb --config "$env:LOCALAPPDATA\AKB\config.toml" doctor
~~~

Programs that ask for an `akb.exe`, such as the HiveMind module, can use `%LOCALAPPDATA%\Programs\AKB\payload\runtime\Lib\site-packages\bin\akb.exe` from v0.1.3 on.

For an upgrade, stop the monitor, exit the tray and Setup, and disconnect AKB MCP servers in coding apps. Install in the existing directory. If the installer identifies a possible folder user, close that application normally and retry. Keep any reported Windows error code. Avoid deleting installation folders during a failed update.

You can upgrade from any earlier version directly. Your configuration, workspace, vault, credentials and agent connections stay in place. Setup, imports and agent registration do not need to be repeated. AKB upgrades its database the first time it needs to write, and saves a verified copy in the workspace's `backups` folder first. **Earlier versions cannot open the upgraded database.** To go back, restore that copy before you open the earlier version. [Upgrade and roll back](migration.md#upgrade-an-older-database)

### Update AKB

AKB looks for new stable releases in its official GitHub repository. Drafts, prereleases and older versions are never offered. The tray and AKB Setup check when they start and once a day. You can check at any time with **Check for updates** in either of them, or on the command line.

~~~text
akb update check
akb update status
akb update download
akb update install --wait 600
~~~

With the Windows installer, an update has three separate steps, and AKB takes none of them without you.

1. **Review.** AKB shows your version, the new version and its release notes.
2. **Download and verify.** AKB downloads the installer from the official release only. It keeps the file only if its size and SHA-256 match the digest in GitHub's release data and the entry in `SHA256SUMS.txt`. At least one of the two must exist, and they must agree.
3. **Install.** After you confirm, AKB asks its monitor to finish, closes the tray, saves a verified database copy in the `backups` folder and opens the installer. A running job is never interrupted: if one is still busy after the wait, AKB cancels the update and carries on as before.

A matching checksum shows that the file is the one in the GitHub release. It is not a code signature. The installer is unsigned, so Windows may still warn about an unknown publisher. AKB does not hide that warning and does not ask for administrator rights.

Disconnect AKB from open coding agents first, because the installer cannot replace files that they use. Open the tray or AKB Setup after the update. If the monitor ran before, it starts again then. `akb update resume` does the same.

For Python installations and source checkouts, `akb update check` shows the matching instructions instead of an installer. Turn automatic checks off with `akb config set updates.automatic false`.

To uninstall, stop monitoring, remove login startup and disconnect agent integrations first. Use Windows **Settings > Apps > Installed apps > AKB > Uninstall**. Configuration, credentials, workspace and vault are separate from the installed files. Remove private data separately only if you intend to discard it.

For Python installations, use the release wheel or a source checkout. AKB is not published on PyPI. Verify each download against the checksum manifest.

## Tested vs. unverified configurations

| Configuration | Status | Notes |
| --- | --- | --- |
| Windows 11, Python 3.12 / 3.13, core CLI | Verified | Tested locally and in CI |
| Windows 11, local CPU & NVIDIA GPU (RTX 3070 Ti Laptop 8 GB, CUDA 12.6, PaddleOCR 3.8.0, Ollama `qwen3.5:4b`) | Verified | Tested on one reference machine; other GPUs and CUDA builds are unverified |
| Ubuntu Linux, Python 3.11 / 3.12, core CLI & MCP | Verified | Tested in CI and WSL |
| macOS (Intel & Apple Silicon), LaunchAgent startup, macOS menu bar | Unverified | Live platform testing is pending |
| Linux systemd user service, Linux GPU PaddleOCR, Linux system tray | Unverified | Service unit generation has automated coverage. Live desktop testing is pending |
| AMD / Intel GPUs and non-cu126 NVIDIA builds | Unverified | Use `local-cpu`, `core`, or cloud (`fully_external`) profiles |

## Prerequisites for installation from source

- **Python 3.11 or later with `pip` and `venv`.** Use the [official Python downloads](https://www.python.org/downloads/) on Windows or macOS. On Windows, open a new PowerShell window after installation and check `python --version`. If only the Python launcher works, check `py --version` and pass `-Python py` to the Windows setup script. On macOS and Linux, check `python3 --version`. On Linux, use your distribution's Python and install its venv package if it is separate, such as `python3-venv` on Debian or Ubuntu. [Python virtual environments](https://docs.python.org/3/library/venv.html)
- **An AKB checkout or an AKB wheel you already have.** Open a terminal in the folder containing `pyproject.toml` for the checkout instructions. Use [GitHub's clone instructions](https://docs.github.com/en/repositories/creating-and-managing-repositories/cloning-a-repository) or extract a source archive you received. The setup scripts use the checkout. Use the wheel instructions below if you received a wheel.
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

The scripts create the `.venv` folder beside `pyproject.toml`. Use that environment for the guide commands. In PowerShell you can invoke `& "./.venv/Scripts/akb.exe"` followed by the arguments. On macOS or Linux, use `.venv/bin/akb` followed by the arguments or activate the environment with `. .venv/bin/activate`. If PowerShell blocks activation scripts, call the executable directly.

In the wizard, choose **core** for your first offline search. Pick a private workspace folder where your account can write. Keep using the same config file. After saving, try the [README's sample note and search](../README.md#quick-start) to confirm setup. If `akb` cannot be found, check that the setup script completed and run the executable from the environment above.

### Install from a checkout or wheel

```text
python -m pip install .
python -m pip install ".[mcp]"
python -m pip install ".[mcp,telegram,tray]"
```

Run one of these commands from the checkout in your chosen Python environment. They install a regular copy. Use `python -m pip install -e .` for editable development, or `python -m pip install "path/to/your.whl"` if you already have a wheel.

## Reusing an existing setup

In Windows Setup, **Knowledge interests** offers an editable broad preset with 27 interests and 10 categories. It replaces both lists in the draft after confirmation. Customize either list before saving. The limits are 50 interests, 50 categories and 100 characters per entry. In the line-by-line wizard, enter `broad` at the domain prompt.

**Search preferences** includes optional [search by meaning](search.md#search-by-meaning). **Media tools** shows the current checks and alternatives. Choose a suggested file only if you trust its location. You can browse to another file or directory and check again.

| Feature | What Setup checks |
| --- | --- |
| Audio, frames and video information | FFmpeg and FFprobe version output, configured commands, PATH, Windows WinGet links and companion executables |
| Automatic public video downloads | yt-dlp with user configuration and plugins disabled, plus FFmpeg and FFprobe. Choosing a tool does not grant download consent. |
| Speech transcription | FFmpeg Whisper filter and the trusted checksum of a GGML model. Setup looks for `models/ggml-small.en.bin` in the workspace and processing folders, and in the user Whisper cache. For other GGML files, provide the publisher's SHA-256. |
| On-screen text | PaddleOCR and PaddlePaddle packages, local detection and recognition folders, and an NVIDIA device for GPU mode. Selected environments get a package check without running inference. CPU is available when GPU prerequisites are missing. |

Setup checks the workspace and the conventional `AKB-Processing` folder beside the workspace, in your home directory and at the root of fixed Windows drives. Python suggestions use the `ocr-gpu-env`, `ocr-env` and `.venv` subfolders. The default PaddleX cache is `~/.paddlex/official_models`. No recursive disk search or automatic installation is needed. Package detection cannot confirm driver compatibility or actual inference speed.

If Windows reports a sign-in registration failure, review **Needs attention**. For a timeout, check Task Scheduler for the workspace task before retrying. For a policy denial, ask your administrator or choose manual startup. Saved settings remain available.

When pairing Telegram, send a fresh private message to the bot and use **Find my account**. Check the returned account number. Editing the bot token or repeating discovery clears the previous selection. A saved account number alone cannot authorize a new pairing.

## Hardware detection and installation profiles

Inspect your host hardware, installed tools, detected providers, and recommended resource thresholds without modifying anything:

```text
akb setup detect
akb setup detect --json
akb setup profiles
akb doctor
```

AKB provides four installation profiles:

1. **`core`** supports Instagram, TikTok and manual imports, collections, full-text search, resource tracking, retention and Obsidian notes. It requires no Python extras.
2. **`local-cpu`** uses Ollama, optional FFmpeg/yt-dlp/Whisper media transcription, and CPU PaddleOCR (`ocr.device = "cpu"`, `ocr.enable_mkldnn = false` on Windows). This profile can run without a GPU or external accounts.
3. **`nvidia-gpu`** uses Ollama and GPU-accelerated PaddleOCR (`ocr.device = "gpu:0"`, `ollama.keep_alive = "0"` so VRAM is freed for OCR).
4. **`custom`** lets you choose local, cloud or hybrid model routes and configure the other features you need.

### Recommended resource thresholds and execution mode

`akb setup detect` recommends conservative `[watch]` admission thresholds (`watch.min_memory_mib`, `watch.min_disk_mib`, `watch.min_gpu_mib`) for your RAM, disk, and GPU:

- **Foreground monitor (`akb queue watch`) or opt-in login service (`akb service install`):** Runs local inference by default, one job at a time, respecting resource thresholds and optional `watch.window` schedules. Cloud (`fully_external`) and `hybrid` users can also explicitly opt in to bounded unattended external processing (`providers.allow_unattended_external = true`) with a configurable daily request allowance (recommended default: 50 requests/UTC day; bounds request count only and is **not** a guaranteed monetary spending limit).
- **Manual bounded runs (`akb queue run`):** Always available for one-off or per-batch external authorization, and always required for supervised experimental CLI providers (`codex-cli`, `antigravity-cli`).

## Intelligence provider configurations

Choose which provider and model each operation uses. The default route is local Ollama.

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

The daily request allowance bounds the number of external provider dispatches per UTC day, from background and manual commands together, and is **not** a guaranteed monetary spending limit. Separate `providers.allow_external_images` consent and experimental CLI supervision restrictions remain strictly enforced.

See [Intelligence providers](providers.md) for all four support tiers (local, standard CLI, REST API, and experimental supervised CLI), billing distinctions, and risk acknowledgements.

## Media tools and model verification

AKB never downloads models or installs system packages automatically.

### FFmpeg, FFprobe, and yt-dlp

- **Windows:** From the [FFmpeg download page](https://ffmpeg.org/download.html), choose a Windows build that includes the `whisper` filter. The tested build was FFmpeg 9.0 full from gyan.dev. Extract it and add its `bin` directory to your user PATH, or point `tools.ffmpeg` and `tools.ffprobe` at the extracted executables. If you want to acquire public video links, follow the [yt-dlp installation guide](https://github.com/yt-dlp/yt-dlp/wiki/Installation). Set `tools.yt_dlp` if the executable is outside PATH or a package-manager alias cannot be launched.
- **macOS / Linux:** Install `ffmpeg` (with `whisper` filter for transcription, or standard build with `--no-transcript`) and `yt-dlp` via your package manager (`brew`, `apt`, `dnf`, etc.).
- Open a new terminal after changing PATH. Check `ffmpeg -version`, `ffprobe -version` and, if installed, `yt-dlp --version`. Run `ffmpeg -hide_banner -h filter=whisper` for the binary AKB will use. If it reports an unknown filter, choose a build with Whisper support or process with `--no-transcript`. `akb doctor` shows the tools AKB resolves.

### Whisper speech model

Download and verify the pinned English model (`ggml-small.en.bin`, ~466 MiB, SHA-256 `c6138d6d58ecc8322097e0f987c32f1be8bb0a18532a3f88f734d1bbf9c41e5d`) only when you explicitly request it:

```text
akb model download --yes
akb model verify
```

Run `akb model verify` with the same config you use for processing. For the first transcription, process a supported video you have permission to use and inspect its [source evidence](search.md#read-one-source) for speech or transcript text. With a different model file, set `whisper.model` to its path. Match the model and language to the audio.

### Ollama local models (for `fully_local` or `hybrid` mode)

1. Install Ollama using its [official quickstart](https://docs.ollama.com/quickstart). Start the Ollama app on Windows or macOS. On Linux, check that its service is running or start `ollama serve` in a separate terminal when no server is running. In the AKB setup wizard, use the exact local tag you pull. For example:
   ```text
   ollama pull qwen3.5:4b
   ```
2. For [search by meaning](search.md#search-by-meaning), pull its separate embedding model:
   ```text
   ollama pull qwen3-embedding:0.6b
   ```
3. Optional privacy and storage environment variables:
   - Set `OLLAMA_NO_CLOUD=1` to keep Ollama strictly local.
   - Set `OLLAMA_MODELS=/path/to/ollama-models` (restart Ollama afterward) to store model weights on another drive.
4. Verify local readiness:
   ```text
   ollama list
   akb doctor --require-intelligence
   ```

   Check that `ollama list` shows the exact tag in `ollama.model`. For a first inference check, run `akb providers test ollama --yes`. It sends synthetic text to local Ollama and reports `ok=True` on success. If AKB cannot connect, check that the server is running at the loopback endpoint in `ollama.endpoint`.

### PaddleOCR and GPU compatibility guidance

Keep CPU and GPU PaddleOCR installations in separate Python 3.12 virtual environments and point `[ocr].python` at the chosen interpreter.

**CPU environment on Windows PowerShell:**

```powershell
py -3.12 -m venv .venv-ocr
.\.venv-ocr\Scripts\python.exe -m pip install paddleocr==3.8.0 paddlepaddle==3.3.1
```

- On Windows CPU, keep `ocr.enable_mkldnn = false` (oneDNN workaround validated during testing).

On Linux, use a Python 3.12 environment and its `bin/python` rather than `Scripts\python.exe`. Check the [upstream PaddlePaddle package instructions](https://www.paddlepaddle.org.cn/install/quick) for your platform and accelerator.

After installing the packages, [provision the OCR model directories and configure the interpreter](intelligence.md#paddleocr). Set `ocr.python` to the executable in your OCR environment. Use the directory containing each model's files for `ocr.detection_dir` and `ocr.recognition_dir`. Enable OCR, run `akb doctor --require-intelligence`, then process one known image or video with readable text and check its evidence. If the check reports missing packages or weights, check that AKB is using your OCR environment and the actual model directories.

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
- **[Create or connect an Obsidian vault](knowledge.md#set-up-an-obsidian-vault)**
- **Instagram & TikTok imports:** [Instagram guide](instagram.md) · [TikTok export and import](tiktok.md)
- **Mobile & desktop capture:** [Capture overview](capture.md) · [Mobile capture (iPhone & Android)](mobile.md) · [Desktop browser capture](desktop.md) · [Create and pair your Telegram bot](telegram.md#create-your-personal-bot)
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
- **"AKB did not upgrade its database because it could not save a verified backup first":** Your database is unchanged. Free some disk space, check that you can write to the workspace's `backups` folder, and run the command again.
- **"File is not a supported AKB database" after installing an earlier version:** A newer AKB already upgraded the database. Install the newer version again or [restore the backup](migration.md#return-to-an-earlier-version).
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
