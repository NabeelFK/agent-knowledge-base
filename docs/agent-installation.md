# Agent-Assisted Installation Guide

You can clone the AKB repository, open a supported AI coding agent (such as Claude Code, OpenAI Codex, Antigravity, or Gemini CLI), and ask:

> *"Set up Agent Knowledge Base on my computer. Detect my hardware, help me configure my knowledge interests, recommend an installation profile and verify everything works."*

This guide defines the safe, auditable workflow an AI coding agent should follow.

## Safety and approval rules for installing agents

Before changing anything on the user's computer, the agent **must** follow these rules:

1. **Inspect read-only first:** Detect OS, Python version, hardware, tools, and existing configuration before recommending anything.
2. **Ask for explicit user approval before:**
   - Installing Python packages or optional extras (`pip install`, `setup.ps1`, `setup.sh`)
   - Installing system binaries (`ffmpeg`, `yt-dlp`, `ollama`, `libsecret-tools`)
   - Downloading any AI model weights (Whisper `ggml-small.en.bin` ~466 MiB, Ollama models, embedding models, or PaddleOCR weights)
   - Enabling external cloud AI providers, experimental CLI providers, automatic media downloads (`media.automatic_download`), Telegram capture, or login startup (`akb service install`)
   - Modifying user-level agent config files (`~/.claude.json`, `~/.codex/config.toml`, etc.)
3. **Never bypass safeguards:** Do not use browser cookies, do not store tokens in `config.toml`, do not enable experimental providers without the user's explicit risk acknowledgement, and do not silently overwrite existing vault notes or configuration settings.
4. **Distinguish tested vs. unverified configurations clearly:** Report whether the user's OS/GPU setup is verified (Windows 11 Python 3.12/3.13, Ubuntu Linux core/MCP) or unverified (macOS, Linux GPU OCR, non-cu126 CUDA).
5. **Respect first-class AI provider choices:** Offer local AI (`fully_local`, default), cloud AI (`fully_external`, no Ollama required), and hybrid AI (`hybrid`) equally clearly. Never force a cloud-only user to install Ollama or local LLMs.

## Step-by-step agent installation workflow

### 1. Bootstrap the isolated virtual environment (with user approval)

- **Windows PowerShell:**
  ```powershell
  .\scripts\setup.ps1
  # Optional extras after approval (e.g. mcp, telegram, tray):
  .\scripts\setup.ps1 -Extra mcp
  ```
- **macOS / Linux:**
  ```sh
  sh scripts/setup.sh
  # Optional extras after approval:
  sh scripts/setup.sh --extra mcp
  ```

### 2. Detect hardware, tools, providers, and agent clients (read-only)

```text
akb setup detect --json
akb setup profiles --json
```

Review `hardware`, `environment`, `recommendation.recommended_profile`, `recommendation.thresholds`, and `recommendation.tested_vs_unverified`.

### 3. Confirm preferences with the user

Ask the user to confirm:
- Knowledge base workspace location (and optional Obsidian vault path)
- Installation profile (`core`, `local-cpu`, `nvidia-gpu`, or `custom`)
- Knowledge domains and custom topics (AKB supports arbitrary user-defined domains)
- Intelligence mode: local Ollama (default), cloud provider (`fully_external`), or `hybrid`
- Whether to configure optional continuous capture, local capture folder, automatic video downloads (off by default), Telegram capture (experimental, off by default), login startup (off by default), or lightweight tray utility
- Desired local MCP permission level (`disabled`, `read-only`, `inbox-capture`, or `knowledge-editor`)

### 4. Preview, then apply configuration noninteractively

Always preview with `--dry-run` first, show the diff to the user, and apply after confirmation:

```text
akb --config config.toml setup --non-interactive \
  --profile <chosen-profile> \
  --intelligence-mode <fully_local|hybrid|fully_external> \
  --topic "<Topic 1>" --topic "<Topic 2>" \
  --dry-run --json
```

Then run the same command without `--dry-run` (adding `--vault <path> --init-vault` or `--agent-profile <preset>` if requested).

### 5. Optional agent integration and verification

If the user wants MCP + skill integration for their coding agent:

```text
akb agents detect --json
akb agents plan <client> --scope project --target <dir> --json
# After user approval:
akb agents install <client> --scope project --target <dir> --yes --json
```

### 6. Final diagnostics

Run read-only verification checks and report exact results to the user:

```text
akb --config config.toml config validate --json
akb --config config.toml doctor
# Only if local or external intelligence was configured:
akb --config config.toml doctor --intelligence
akb --config config.toml permissions validate --json
```

Do not start a background service, pull models, or transmit private data unless the user explicitly requested those steps.
