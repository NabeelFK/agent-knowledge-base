# Agent Knowledge Base

AKB is a local-first CLI for developers who save technical posts and want to revisit what they learned. It imports Instagram exports, tracks saved posts in SQLite, and turns the evidence into structured records that you can search, with optional Obsidian notes.

AKB initializes a generic vault scaffold, preserves original export entries alongside normalized captions and metadata, and processes a bounded batch of sources. A Reel or public TikTok video can produce full-resolution PNG frames with a timestamp index, mono 16 kHz WAV audio, a raw Whisper transcript, and a JSON source record. Individual Instagram, TikTok, GitHub, and public web URLs can be registered offline via `akb sources add`, and official TikTok exports via `akb import tiktok`. [Source adapters and ingestion](docs/sources.md)

## Install

Core importing requires Python 3.11 or later with pip and virtual environment support. For Reel media, install or provide yt-dlp, FFmpeg, and FFprobe. For transcription, use an FFmpeg build with the whisper.cpp filter and a verified GGML model. Obsidian is optional for CLI use.

### Windows PowerShell

Run these commands from the repository root.

```powershell
.\scripts\setup.ps1
$Akb = '.\.venv\Scripts\akb.exe'
& $Akb doctor
& $Akb init --vault 'C:\path\to\vault'
& $Akb import instagram --posts 'C:\path\to\saved_posts.json' --collections 'C:\path\to\saved_collections.json'
& $Akb status
& $Akb process --dry-run --limit 5
& $Akb process --limit 1 --captions-only
```

### POSIX

```sh
sh scripts/setup.sh
.venv/bin/akb doctor
.venv/bin/akb init --vault /path/to/vault
.venv/bin/akb import instagram --posts /path/to/saved_posts.json --collections /path/to/saved_collections.json
.venv/bin/akb status
.venv/bin/akb process --dry-run --limit 5
.venv/bin/akb process --limit 1 --captions-only
```

## Extract knowledge locally (or with optional external providers)

AKB supports three intelligence modes derived from your `[providers]` routing:

1. **Fully local (default)**: Start a trusted local Ollama daemon and explicitly pull a compatible model. There are no required API keys, cloud accounts, or paid services.
2. **Hybrid**: Mix local and explicitly authorized external providers independently per operation (`relevance`, `vision`, `synthesis`, `reassessment`).
3. **Fully external**: Delegate all active intelligence operations to compatible, explicitly authorized external providers (including single-provider configurations such as Claude Code with text and vision)—no Ollama or local general-purpose LLM is required, while source storage, FFmpeg, Whisper, PaddleOCR, evidence validation, and SQLite search remain local.

PaddleOCR is optional, and external providers remain disabled unless explicitly authorized. [Local intelligence setup](docs/intelligence.md) · [Intelligence providers](docs/providers.md)

```text
ollama pull qwen3.5:4b
akb doctor --require-intelligence
akb providers status
akb providers models ollama --json
akb extract --dry-run --limit 5
akb extract --source-id <id-from-preview> --no-download --write-note
```

## Search your knowledge

```text
akb search menu animation
akb search --type prompt --availability gated
akb get <source-id>
akb evidence <source-id>
akb sources list --relevance irrelevant
akb stats --json
```

Full-text search covers knowledge, prompts, resources and your own imports, with filters, excerpts and links back to the original evidence. Skipped and uncertain sources stay out of the results and can be reviewed separately. Search needs no model, GPU or network connection, and every reading command can print JSON. [Search and retrieval](docs/search.md)

## Manage your knowledge

Use `akb queue watch` to discover and process durable inbox submissions from a foreground terminal. It runs local inference by default and downloads media only with `--allow-download` or after you turn on `media.automatic_download`. Use `akb queue watch --dry-run` to preview work, or `akb queue watch --max-jobs 5 --exit-when-idle` for a bounded session. External inference stays with the explicitly authorized `akb queue run` workflow. With your permission, an AI agent can add items to the inbox and explain or manage waiting jobs. Only you can run them. [Inbox and processing queue](docs/inbox.md) | [Recover queued work](docs/recovery.md)

```text
akb add --file review-prompt.md --type prompt
akb add --url https://github.com/owner/project --type repository
akb resources list --missing
akb resources attach <resource-id> --file received-prompt.md
akb relevance relevant <source-id>
akb extract --source-id <source-id> --reprocess --no-download
akb clean --remove frames --dry-run
akb sync --write-note
```

Import your own text, images and links, track resources that creators offer or withhold, correct relevance decisions, and free disk space after a preview. Imports, the registry and cleanup work without a model. Your own text in notes is never overwritten. [Managing knowledge](docs/knowledge.md)

## Capture from other devices

Choose a folder on your computer. AKB turns the capture files that your scripts or other programs write there into inbox submissions, also if they were written while AKB was not running.

```text
akb config set capture.directory "D:/AKB Capture"
akb capture create --url https://github.com/owner/repo
akb capture scan
akb capture status
```

In Chrome, Edge and Brave, the **Send to AKB** button saves the current page, a link or selected text with one click to a folder in your downloads that AKB collects from. Run `akb capture browser` to add it. [Capture from your computer](docs/desktop.md)

Capturing never downloads or processes anything by itself. The file format is documented for your own scripts. Capture from a phone or another computer is experimental: you send items to a Telegram bot that you create and control yourself, after turning on the owner-only `telegram.enabled` setting. Links become sources queued for processing, and text and files you send directly stay encrypted on hold. Telegram has not reviewed AKB, and its rules on AI use remain open. [Capture from other devices](docs/capture.md) · [Telegram capture](docs/telegram.md) · [Capture from your phone](docs/mobile.md)

## Extraction behavior

Configure `paths.vault` or `AKB_VAULT` before requesting notes. With `--no-download`, extraction uses captions and cached evidence. Live downloads require confirmed in-scope relevance and a need for media. AKB keeps uncertain or incomplete sources in the private review queue. For complete extractions, `--write-note` publishes a descriptive, categorized note with links to its structured record and raw evidence.

## Organize and reassess imports

```text
akb collections create "Mobile animation references"
akb collections add "Mobile animation references" --source <source-id>
akb search animation --collection "Mobile animation references" --tag mobile
akb config topics add "Marketing"
akb reassess plan --relevance irrelevant --limit 25
akb reassess run --relevance irrelevant --limit 25
akb sources list --eligible
```

Collections group existing sources and resources. Planning reassessment works offline. An explicit run uses the configured local Ollama model and stored text to review relevance. Media processing is a separate command. [Collections and reassessment](docs/knowledge.md#collections)

The setup scripts create or reuse a project virtual environment and leave login startup untouched. Pass `-Extra mcp,telegram,tray` on PowerShell or `--extra mcp,telegram,tray` on POSIX to include optional extras, or `-Dev` / `--dev` for Ruff. Run `akb setup` for the interactive onboarding wizard, `akb setup detect` for hardware and profile recommendations, `akb service install` for optional user-login startup, or `akb tray` for the optional lightweight status utility. The vault-only wrappers are `scripts/setup-vault.ps1 -Vault <path>` and `sh scripts/setup-vault.sh <path>`.

## Configure AKB

Edit `config.toml` directly or use the offline configuration commands. Use `--config <file>` before the command to select a different file.

```text
akb config show
akb config get paths.workspace --json
akb config set media.frame_rate 0.5 --dry-run
akb config topics replace "Marketing" "Photography"
akb config validate
```

Topic changes apply to future relevance decisions. Existing sources, evidence and your relevance corrections stay available. [Configuration reference](docs/configuration.md)

## Extract Reel media

Copy [config.example.toml](config.example.toml) to `config.toml` to set machine-local paths. Use `AKB_MODEL` or `[whisper].model` for a previously downloaded model. `akb model verify` verifies it offline. The following commands assume `akb` is on PATH. You can also use the virtual-environment executable shown above.

```text
akb doctor --require-media --require-whisper
akb process --dry-run --limit 1
akb process --limit 1
```

To obtain the pinned English model in the configured workspace, explicitly run `akb model download --yes` and then `akb model verify`. The download is approximately 466 MiB. CPU processing is the default. Use `akb process --limit 1 --no-transcript` for audio and frames with a regular FFmpeg build. Each processing invocation requires a limit. A completed caption-only run finishes that source for this phase, so choose the media mode before claiming a source you want to transcribe.

Artifacts live under `<workspace>/artifacts/<source-id>/`. Use `akb status` for states and failure codes, `akb retry <source-id>` to requeue a terminal failure after manual review, and `akb clean` to remove interrupted staging directories. Keep the workspace private and backed up.

## Privacy and scope

The local permissions CLI prepares an authorization policy for agent integrations, and the optional `[mcp]` extra provides a local stdio MCP server (`akb mcp` or `akb-mcp`) backed by the same authorization gateway. Direct AKB commands remain under your operating-system account. Running the MCP server locally does not prevent a consuming AI client from sending retrieved knowledge to its own model provider. [Agent authorization and policy administration](docs/permissions.md) | [Local MCP server](docs/mcp.md)

Import, dry run, vault setup, and status work offline. Media mode retrieves public URLs through yt-dlp without browser cookies or site credentials. Source content stays data throughout the pipeline. AKB does not send source records to external AI services. Access failures and possible caption markers for DM-gated resources are recorded for manual review. Original exports remain read-only and the vault initializer creates missing folders and templates without overwriting existing notes or settings.

The intelligence engine extracts quotes, resource references, and separately flagged visual observations. [Roadmap](ROADMAP.md) The CI configuration targets Ubuntu and Windows. Hardware-backed integration tests are opt-in.

- [Installation guide (Windows, macOS, Linux, profiles, GPU, benchmarks)](docs/installation.md)
- [Interactive setup wizard and noninteractive configuration](docs/setup-wizard.md)
- [Agent-assisted installation](docs/agent-installation.md)
- [User-login startup service and lightweight system tray utility](docs/service-and-tray.md)
- [Optional HiveMind desktop integration](docs/hivemind-integration.md)
- [Configuration and troubleshooting](docs/configuration.md)
- [Inbox and processing queue](docs/inbox.md)
- [Capture from other devices](docs/capture.md)
- [Telegram capture (experimental)](docs/telegram.md), [capture from your phone](docs/mobile.md), [capture from your computer](docs/desktop.md) and [privacy and operator guide](docs/telegram-privacy.md)
- [Recover queued work](docs/recovery.md)
- [Local MCP server](docs/mcp.md)
- [Portable agent skills](docs/agent-skills.md)
- [Agent integrations](docs/agent-integrations.md)
- [Agent permissions](docs/permissions.md)
- [Instagram export and import](docs/instagram.md)
- [Search and retrieval](docs/search.md)
- [Managing knowledge, resources and storage](docs/knowledge.md)
- [Architecture and artifact layout](docs/architecture.md)
- [Local intelligence setup, performance and known limitations](docs/intelligence.md)
- [Backup and migration](docs/migration.md)
- [Security](SECURITY.md)
- [Contributing and verification](CONTRIBUTING.md)
