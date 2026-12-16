# Agent integrations

AKB provides an optional, owner-controlled CLI (`akb agents`) and reusable Python service
([`akb.agents`](../src/akb/agents.py)) to connect supported AI coding agents to your local
permission-controlled AKB MCP server and canonical portable skill.

AKB remains independent of any particular AI client. Users who do not use Claude Code, OpenAI
Codex, Gemini CLI, or Antigravity can continue using AKB's CLI and optional Obsidian workflow
normally.

## Supported clients and verified status

| Capability | Claude Code (`2.1.347`) | OpenAI Codex (`0.177.4`) | Gemini CLI | Antigravity (`1.5.31`) |
| --- | --- | --- | --- | --- |
| Client detected on test host | Verified in actual client | Verified in actual client | Blocked (not installed) | Verified in actual client |
| Skill materialization & file layout | Verified in actual client (project scope) | Verified in actual client (project scope) | Verified deterministically | Verified in actual client (project scope) |
| Actual `SKILL.md` / `references/*.md` loading | Unverified (logs show direct MCP calls) | Unverified (logs show direct MCP calls) | Unverified | Unverified |
| Natural-language explicit AKB invocation | Verified in actual client | Verified in actual client | Documentation verified | Blocked in headless mode (attempted `McpTool`) |
| Implicit skill suppression mechanism | `disable-model-invocation: true` materialized | `agents/openai.yaml` `allow_implicit_invocation: false` materialized | Documentation verified | Standard progressive disclosure |
| MCP startup & tool discovery | Verified in actual client (20 / 14 tools) | Verified in actual client | Verified deterministically | Verified in actual client (plugin validated) |
| Knowledge retrieval | Verified in actual client | Verified in actual client | Verified deterministically | Blocked in headless mode (requires interactive approval) |
| Authorized writes | Verified in actual client (`akb_add_knowledge`) | Verified in actual client (collections) | Verified deterministically | Blocked in headless mode |
| Permission denial (no bypass) | Verified in actual client | Verified in actual client | Verified deterministically | Blocked in headless mode |
| Permission revocation | Verified deterministically (concurrent MCP) | Verified deterministically (concurrent MCP) | Verified deterministically | Verified deterministically |
| Unrelated task & topic-overlap non-activation | Verified in actual client (`0` AKB calls) | Verified in actual client (`0` AKB calls) | Unverified | Verified in actual client (unrelated task `0` AKB calls) |
| Structured responses | Verified in actual client | Verified in actual client | Verified deterministically | Verified deterministically |
| Visual (`ImageContent`) delivery vs. understanding | Delivery: deterministic; model understanding: Unverified | Delivery: deterministic; model understanding: Unverified | Delivery: deterministic; understanding: Unverified | Blocked in headless mode; understanding: Unverified |
| Trusted human approval (AKB-verifiable) | Unsupported | Unsupported | Unsupported | Unsupported |
| Installation rollback & uninstall | Verified deterministically (project & synthetic user) | Verified deterministically (project & synthetic user) | Verified deterministically (project & synthetic user) | Verified deterministically (project & synthetic user) |

## Owner-controlled integration CLI

All integration commands are explicit and never modify your configuration during read-only
inspection or planning:

```text
akb agents list [--json]
akb agents detect [--json]
akb agents status <client> --scope project --target <abs-dir> [--json]
akb agents plan <client> --scope project --target <abs-dir> [--json]
akb agents install <client> --scope project --target <abs-dir> --yes [--json]
akb agents uninstall <client> --scope project --target <abs-dir> --yes [--json]
```

Supported `<client>` IDs: `claude-code` (`claude`), `codex`, `gemini-cli` (`gemini` — retained for enterprise/Vertex/API-key users; Google retired individual Gemini Code Assist OAuth for standalone Gemini CLI in favor of Antigravity), `antigravity` (`agy`).

### Configuration scopes

- **`project` (default, recommended)**: Requires an explicit absolute `--target <dir>` (never falls
  back to the current working directory). Writes only inside that project directory:
  - Claude Code: `<target>/.claude/skills/akb/` + `<target>/.mcp.json`
  - Codex: `<target>/.agents/skills/akb/` (plus `agents/openai.yaml`) + `<target>/.codex/config.toml`
  - Gemini CLI: `<target>/.gemini/skills/akb/` + `<target>/.gemini/settings.json`
  - Antigravity: `<target>/.agents/skills/akb/` + `<target>/.agents/plugins/akb/{plugin.json, mcp_config.json}`
- **`user` (opt-in only)**: Targets the user's home configuration directory (`--scope user --yes`).
  Verified deterministically against isolated synthetic home directories; **not** verified on real
  user-level client configurations. Never modified unless explicitly requested.

## Interactive testing notes (Antigravity & explicit skill activation)

- **Antigravity CLI**: Headless `--print` mode auto-denies MCP tool calls without interactive
  approval. To verify Antigravity MCP retrieval, writes, visuals, and interactive approval without
  disabling protections (`--dangerously-skip-permissions`), run an interactive `agy` session inside
  an isolated project directory configured via `akb agents install antigravity --scope project
  --target <isolated-dir> --yes` and approve AKB MCP calls interactively.
- **Explicit skill activation**: Recommended invocation mechanisms are `/akb` (Claude Code) or
  explicit natural-language requests naming AKB (all clients). Successful MCP retrieval does not
  by itself prove that `SKILL.md` or `references/*.md` was loaded; verify actual skill-file loading
  and visual image comprehension during interactive release testing.

## Canonical skill materialization and safety

- **Single source of truth**: `akb agents install` materializes `SKILL.md` and all
  `references/*.md` files from the packaged canonical skill (`src/akb/skills/akb/`) and injects
  minimal client-specific explicit-invocation controls (`disable-model-invocation: true` for Claude
  Code; `agents/openai.yaml` with `policy.allow_implicit_invocation: false` for Codex) without
  altering the canonical skill.
- **Configuration preservation**: Existing unrelated MCP servers, settings, and unknown keys are
  preserved. Strict JSON files are validated before editing (JSONC with comments is rejected rather
  than silently stripped). Codex TOML edits use delimited `# akb-managed-mcp-start` /
  `# akb-managed-mcp-end` markers and validate the full file with `tomllib`.
- **Ownership, backups, rollback, and uninstall**: AKB writes `.akb-agent-manifest.json` with
  SHA-256 hashes of managed files (no secrets). Unmanaged existing `akb` skills or MCP entries
  trigger `integration_conflict` instead of overwriting. Existing config files are backed up before
  modification and restored on failure. `akb agents uninstall` removes only AKB-managed files and
  the `akb` MCP entry, refusing to silently delete locally edited skill files.

## Shared workspace and authorization policy

Multiple clients connected to the same `config.toml` share the same AKB workspace, SQLite database,
collections, and **single workspace authorization policy** (`<config-file>.permissions.json`).

- Installing a client integration does **not** enable AKB permissions; agent access remains
  `disabled` until you explicitly run `akb permissions profile ... --yes`.
- Changing the workspace policy (for example, revoking `knowledge.write`) affects **every**
  connected client session immediately. Per-client authorization isolation is not currently
  implemented; do not assume different clients connected to the same workspace have independent
  permission profiles.
- Every client can use the inbox and queue tools that the policy permits, including while
  `akb queue watch` runs. Example requests: *"Add this article to my AKB inbox"*, *"Why is my last
  AKB submission still waiting?"*, *"Pause that AKB job"*. Update an installed skill with
  `akb agents install` to add the inbox and processing guides. These tools are covered by protocol
  tests. They have not been verified in a live session of each client.
- Concurrent MCP subprocesses coordinate through AKB's workspace and policy locks.

## Trusted human approval and privacy limitations

- **Trusted approvals**: None of the investigated clients currently provides AKB-verifiable
  server-side proof of human approval. Client tool-approval prompts govern client execution only and
  do not authorize `collections.delete`, which remains withheld from MCP.
- **External provider privacy**: Local stdio MCP governs AKB's own network access only. Cloud-backed
  clients (Claude Code, Codex, Gemini CLI, Antigravity) may transmit retrieved AKB knowledge to
  their respective external model providers.
- **Not an OS sandbox**: Application-level MCP authorization does not constrain a shell-capable
  agent running under your OS account.
