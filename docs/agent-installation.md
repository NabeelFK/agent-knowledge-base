# Agent-assisted installation

You can clone the AKB repository, open a supported AI coding agent (such as Claude Code, OpenAI Codex, Antigravity, or Gemini CLI), and ask:

> *"Set up Agent Knowledge Base on my computer. Detect my hardware, help me configure my knowledge interests, recommend an installation profile and verify everything works."*

## Owner decisions and approvals

Before changing anything on the user's computer, the agent **must** follow these rules:

1. **Inspect read-only first:** Detect OS, Python version, hardware, tools, and existing configuration before recommending anything.
2. **Ask for explicit user approval before:**
   - Installing Python packages or optional extras (`pip install`, `setup.ps1`, `setup.sh`)
   - Installing system binaries (`ffmpeg`, `yt-dlp`, `ollama`, `libsecret-tools`)
   - Downloading any AI model weights (Whisper `ggml-small.en.bin` ~466 MiB, Ollama models, embedding models, or PaddleOCR weights)
   - Enabling external cloud AI providers, experimental CLI providers, automatic media downloads (`media.automatic_download`), Telegram capture, or login startup (`akb service install`)
   - Modifying user-level agent config files (`~/.claude.json`, `~/.codex/config.toml`, etc.)
3. **Never bypass safeguards:** Do not use browser cookies, do not store tokens in `config.toml`, do not enable experimental providers without the user's explicit risk acknowledgement, and do not silently overwrite existing vault notes or configuration settings.
4. Use the [installation guide's platform table](installation.md#tested-vs-unverified-configurations) to distinguish tested configurations from those still awaiting a live check.
5. Ask whether the owner wants local AI (`fully_local`, the default route), cloud AI (`fully_external`, which can run without Ollama), hybrid AI (`hybrid`), or only import and search.

## Installation steps

### 1. Install in a virtual environment

- **Windows PowerShell:**
  ```powershell
  .\scripts\setup.ps1
  # Use this instead if the owner chose MCP:
  .\scripts\setup.ps1 -Extra mcp
  ```
- **macOS / Linux:**
  ```sh
  sh scripts/setup.sh
  # Use this instead if the owner chose MCP:
  sh scripts/setup.sh --extra mcp
  ```

Use `.\.venv\Scripts\akb.exe` on Windows PowerShell or `.venv/bin/akb` on macOS and Linux, or activate the environment before using the shorter `akb` commands below.

### 2. Detect local tools and hardware

```text
akb setup detect --json
akb setup profiles --json
```

Review `hardware`, `environment`, `recommendation.recommended_profile`, `recommendation.thresholds`, and `recommendation.tested_vs_unverified`.

### 3. Confirm preferences with the user

Ask the user to confirm these choices.

- Knowledge base workspace location and an Obsidian vault path if they use one
- Installation profile (`core`, `local-cpu`, `nvidia-gpu`, or `custom`)
- Knowledge domains and custom topics (AKB supports arbitrary user-defined domains)
- Intelligence mode: local Ollama (default), cloud provider (`fully_external`), or `hybrid`
- Whether to set up a capture folder, Telegram, automatic video downloads, login startup or tray notifications. Telegram is experimental. Telegram, automatic downloads and login startup begin disabled
- Desired local MCP permission level (`disabled`, `read-only`, `inbox-capture`, `knowledge-editor` or [`knowledge-worker`](permissions.md) for explicitly authorized local processing)

### 4. Preview and apply setup

Preview the requested options, show the result, and apply after approval. This example writes a configuration for import and search. Run it from the directory where you want the config file. Replace the workspace path with an absolute path.

```text
akb --config config.toml --workspace "/path/to/akb-workspace" setup --non-interactive --profile core --topic "Product design" --dry-run --json
```

Include any requested model route, vault or permission profile in the preview. For cloud or hybrid mode, choose an external provider with `--external-provider`. The preview covers configuration edits. Vault initialization and permission profile selection happen when you apply. Run the same command without `--dry-run` after approval. [Setup examples](setup-wizard.md#noninteractive-setup-for-automation-and-coding-agents)

### 5. Connect an agent client

If the user wants MCP + skill integration for their coding agent:

```text
akb --config config.toml agents detect --json
akb --config config.toml agents plan <client> --scope project --target <absolute-project-dir> --json
# After user approval:
akb --config config.toml agents install <client> --scope project --target <absolute-project-dir> --yes --json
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
