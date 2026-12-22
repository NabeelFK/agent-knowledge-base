# Setup wizard

`akb setup` guides you through choosing a workspace, setting topics and configuring the features you want to use.

## Ways to configure AKB

The wizard, CLI and MCP configuration tools use the same schema and validation rules.

1. **Interactive terminal wizard:** `akb setup` (or `akb setup --only <section>` to revisit one area).
2. **Direct configuration editing / CLI:** Edit `config.toml` directly or run `akb config set`, `akb config topics`, and `akb config validate`.
3. **Natural-language management through authorized MCP:** Ask a connected AI agent with `config.read` / `config.write` permissions to preview and apply non-sensitive changes (sensitive paths, endpoints, credentials, and external access controls always remain direct owner CLI operations).

Existing unrelated settings and unknown keys are preserved across updates and upgrades. Every wizard run previews the exact diff before asking to write.

## Running the interactive wizard

```text
akb setup
# Or target a specific configuration file:
akb --config /path/to/config.toml setup
# Preview without writing anything:
akb setup --dry-run
```

The full wizard walks through:

1. Knowledge base workspace location (`paths.workspace`)
2. Hardware, tool, provider, and agent client detection
3. Installation profile selection (`core`, `local-cpu`, `nvidia-gpu`, `custom`)
4. Knowledge domains and interests, including a broad editable preset for both lists
5. Custom knowledge topics and optional extraction categories
6. Relevance filtering, default search scope (`effective` vs. `completed`), optional [local search by meaning](search.md#search-by-meaning) and whether to plan reassessment of earlier imports
7. Local, cloud or hybrid model routing. For external providers, the wizard covers models, image consent, unattended dispatch limits and manual authorization commands. Cloud-only mode can run without Ollama. A daily request allowance counts dispatches and cannot cap billing
8. [Local media, speech and OCR checks](installation.md#reusing-an-existing-setup). These tools can work alongside cloud processing. Use `akb setup --only models` to revisit them.
9. Storage retention and hardware-recommended `[watch]` resource thresholds
10. Obsidian vault location and scaffold setup if you want vault notes
11. Continuous capture mode (manual runs, foreground monitor, or opt-in user-login service), local capture folder, browser extension, and separate opt-in consent for automatic video downloads (`media.automatic_download`)
12. Telegram setup and phone sharing if enabled
13. MCP client discovery (`akb agents detect`)
14. Local MCP permission preset (`disabled`, `read-only`, `inbox-capture`, `knowledge-editor` or [`knowledge-worker`](permissions.md)) and knowledge consultation policy (`explicit` default, `context_aware`, or `always`)
15. Tray notification preferences, a review of the changes, and validation diagnostics

## Where to get the setup values

| What the wizard asks for | What to enter or do |
| --- | --- |
| Workspace path and config | Pick a private folder for AKB data. The default config is `config.toml` in the current directory when present. If you use `--config`, keep passing the same file to later commands and integrations. [Installation](installation.md#quick-installation-by-operating-system) |
| Ollama model or cloud route | Use the exact local tag shown by `ollama list`, or the model ID your cloud account can use. [Install local models](installation.md#ollama-local-models-for-fully_local-or-hybrid-mode) · [Set up provider credentials](providers.md#set-up-a-cloud-provider) |
| Embedding model | Choose a detected local Ollama embedding model or enter its exact tag. Build the index after saving. Leave search by meaning off for word search alone. |
| Whisper or OCR | Review detected files, choose a trusted installation or enter your own paths. [Transcription and OCR setup](installation.md#media-tools-and-model-verification) |
| Obsidian vault | Select the folder opened as a vault in Obsidian. [Create or connect a vault](knowledge.md#set-up-an-obsidian-vault) |
| Capture folder | Save the browser extension's options first and use the full folder path it prints. [Browser capture setup](desktop.md#add-the-browser-button) |
| Telegram account ID | Send your bot a private message. Use **Find my account** in Windows Setup after saving, or `akb telegram identify` in the owner CLI. Changing tokens or repeating discovery clears the selection. Save recovery for the current account before pairing. [Create and pair a bot](telegram.md#create-your-personal-bot) |
| Agent client and permissions | Install and sign in to the client, install AKB with `mcp`, choose the access profile and knowledge consultation policy (`explicit` default, `context_aware`, or `always`), and restart open agent sessions after saving so updated instructions take effect. [First connection](agent-integrations.md#connect-your-first-client) |
| Monitor, tray, or login startup | Start with a foreground monitor if you want to watch the first job. Follow your OS's tray or login instructions when ready. [Monitor and startup setup](service-and-tray.md) |

The wizard previews config changes. After saving, run `akb config validate` and `akb doctor` with the same config. Then run the first-use check in the guide for the integration you enabled. Set up the [semantic index](search.md#search-by-meaning) separately if you want search by meaning.

## Re-running a single section

Update one area without repeating the full onboarding wizard:

```text
akb setup --only topics
akb setup --only intelligence
akb setup --only capture
akb setup --only telegram
akb setup --only permissions
akb setup --only tray
```

Supported sections: `paths`, `profile`, `topics`, `relevance`, `intelligence`, `models`, `storage`, `obsidian`, `capture`, `telegram`, `agents`, `permissions`, `tray`.

## Noninteractive setup for automation and coding agents

Use `--non-interactive` to supply settings explicitly. Add `--dry-run` to inspect the configuration changes before writing, and `--json` for structured output. In noninteractive setup, a global `--workspace <path>` records `paths.workspace`. Review any requested vault initialization and agent profile separately. Dry runs do not initialize a vault or apply a policy.

```text
# Inspect host hardware and recommendation:
akb setup detect --json

# Configure a core-only workspace noninteractively:
akb --config config.toml setup --non-interactive --profile core --topic "Software development" --topic "Product design" --json

# Configure cloud-only (no Ollama required) with optional bounded unattended background processing:
akb --config config.toml setup --non-interactive --profile custom --intelligence-mode fully_external --external-provider claude-cli --allow-unattended-external --unattended-daily-requests 50 --dry-run --json

# Configure local NVIDIA GPU + Obsidian vault + read-only agent policy:
akb --config config.toml setup --non-interactive --profile nvidia-gpu --vault /path/to/vault --init-vault --agent-profile read-only --json
```

## Configuration defaults and precedence

Precedence order (highest wins):

1. **CLI runtime overrides** (`--workspace`, `init --vault`, `--ocr-device`)
2. **Non-empty environment variables** (`AKB_WORKSPACE`, `AKB_VAULT`, `AKB_MODEL`)
3. **Configuration file** (`config.toml` or `--config <file>`)
4. **Built-in schema defaults** (`akb config show` / `akb config describe <key>`)

Paths inside `config.toml` resolve relative to the configuration file's directory; environment and CLI paths resolve relative to the current working directory.

## Guided migration for legacy pre-marker Obsidian notes

Early development notes created before AKB added `%% akb:begin %%` / `%% akb:end %%` protection markers are not overwritten automatically. Inspect and upgrade them safely:

```text
akb setup migrate-notes --dry-run
akb setup migrate-notes --yes
```

Migration inspects vault notes containing a `source_id:` property without `%% akb:begin %%`, adds markers around the generated content, and preserves any differing prior note body outside `%% akb:end %%` under a `## Preserved prior note` heading so user edits are never lost.
