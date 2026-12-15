# Agent Knowledge Base

AKB is a local-first CLI for developers who save technical posts and want to revisit what they learned. This foundation imports Instagram exports, tracks saved posts in SQLite, and extracts source material you can review alongside an Obsidian vault.

AKB initializes a generic vault scaffold, preserves original export entries alongside normalized captions and metadata, and processes a bounded batch of sources. A Reel can produce full-resolution PNG frames with a timestamp index, mono 16 kHz WAV audio, a raw Whisper transcript, and a JSON source record. Caption-only processing is available for posts whose captions already supply the evidence you need. Other Instagram post types currently produce source records.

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

The setup scripts create or reuse a project virtual environment. The package build may fetch its Python build backend. Use `-Dev` on PowerShell or `--dev` on POSIX to include Ruff. The vault-only wrappers are `scripts/setup-vault.ps1 -Vault <path>` and `sh scripts/setup-vault.sh <path>`.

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

Import, dry run, vault setup, and status work offline. Media mode retrieves public URLs through yt-dlp without browser cookies or site credentials. Source content stays data throughout the pipeline. AKB does not send source records to external AI services. Access failures and possible caption markers for DM-gated resources are recorded for manual review. Original exports remain read-only and the vault initializer creates missing folders and templates without overwriting existing notes or settings.

This phase produces source evidence. AI extraction, visual interpretation, knowledge-note generation, semantic retrieval, and agent integrations remain future work. Frame sampling uses a fixed rate, and automatic caption sufficiency detection is deferred. Python and FFmpeg smoke tests ran on Windows. The CI configuration targets Ubuntu and Windows.

- [Configuration and troubleshooting](docs/configuration.md)
- [Instagram export and import](docs/instagram.md)
- [Architecture and artifact layout](docs/architecture.md)
- [Backup and migration](docs/migration.md)
- [Security](SECURITY.md)
- [Contributing and verification](CONTRIBUTING.md)
