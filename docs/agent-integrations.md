# Agent integrations

Use `akb agents` to install AKB's skill and register its local MCP server with a supported client.
Choose the workspace and policy separately. [Local MCP server](mcp.md) · [Agent permissions](permissions.md)

## Connect your first client

1. Install and sign in to the client you want to use. For Claude Code or Codex, start the terminal client once and confirm it can open a session. Use the project directory you will open later. [Claude Code setup](https://code.claude.com/docs/en/setup) · [Codex CLI setup](https://developers.openai.com/codex/cli). For other supported clients, follow their installation and sign-in instructions first. [Gemini CLI installation](https://geminicli.com/docs/get-started/installation/) · [Antigravity documentation](https://antigravity.google/docs)
2. Install [AKB with the MCP extra](mcp.md#install-mcp-support) in the Python environment you use for AKB. Run `akb agents detect`. If the client is not detected, open a new terminal and check that the client's command is on PATH there.
3. In the workspace the client should read, add a test note. Choose the read-only profile only if you want all clients connected to this workspace to have that policy. Replace the config and project paths below with yours. Use `codex` in place of `claude-code` for Codex.

   ```text
   akb --config "<path to config.toml>" add --title "Agent setup test" --text "AKB is connected."
   akb --config "<path to config.toml>" permissions profile read-only --yes
   akb --config "<path to config.toml>" agents plan claude-code --scope project --target "<absolute project directory>"
   akb --config "<path to config.toml>" agents install claude-code --scope project --target "<absolute project directory>" --yes
   ```

4. Open a new client session in that project. Approve project or MCP configuration if prompted and if you trust the project and the AKB server entry. Ask the client to use AKB to search for **Agent setup test**. A successful connection returns the test note. If the tool is missing, check `akb agents status claude-code --scope project --target "<absolute project directory>"` with your client and target, then check the workspace policy with `akb permissions show`. A cloud-backed client may send retrieved notes to its own provider. Use synthetic material for the first check.

## Supported clients and test coverage

The table records the versions and workflows tested. “Fixture tests” means the integration was exercised with synthetic configuration or protocol tests. It does not establish behavior in a live client session.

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

## Plan and install a client integration

All integration commands are explicit and never modify your configuration during read-only
inspection or planning:

```text
akb agents list [--json]
akb agents detect [--json]
akb agents status <client> --scope project --target <abs-dir> [--json]
akb agents plan <client> --scope project --target <abs-dir> [--json]
akb agents install <client> --scope project --target <abs-dir> --yes [--json]
akb agents sync [--client <client>] [--scope user|project] [--target <abs-dir>] --yes [--json]
akb agents uninstall <client> --scope project --target <abs-dir> --yes [--json]
```

Client IDs are `claude-code` (`claude`), `codex`, `gemini-cli` (`gemini`), and `antigravity` (`agy`). The Gemini CLI client can connect to AKB when its own sign-in or API credentials work. The retired `gemini-cli` inference provider is a separate integration. [Provider migration](providers.md#providers-and-verification)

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

## Consultation policy vs. MCP permissions

AKB separates **when** an agent is encouraged to consult existing knowledge from **what** an agent
is allowed to do:

- **Consultation policy (`agents.consultation_policy`)** controls the guidance materialized into
  managed skills (`SKILL.md`, Claude Code frontmatter, Codex `agents/openai.yaml`) and local MCP
  server instructions:
  - `explicit` (default for new installs and existing v0.1.0 configs): consult AKB only when you
    explicitly request or authorize it for a task.
  - `context_aware`: proactively search existing AKB knowledge when it could meaningfully improve a
    development, design, research, or other relevant task, skipping trivial or unrelated requests.
    General tasks qualify too, because AKB holds reusable knowledge and not only the conventions of
    one project.
  - `always`: search existing AKB knowledge at the start of substantive tasks where it could
    reasonably contribute, avoiding redundant searches, greetings, trivial operations, and
    unrelated administrative tasks.
- **Explicit opt-out always wins**: telling an agent not to consult AKB overrides proactive
  consultation in every mode.
- **No extra permissions**: consultation policy encourages read-only retrieval of existing
  knowledge only. It never grants additional MCP permissions and never independently authorizes
  knowledge modifications, file imports, media acquisition or downloads, processing or
  reprocessing, external AI inference, configuration or permission changes, or uploading private
  knowledge to unrelated external tools.
- **Tool selection depends on the client**: consultation policy provides clear, consistent
  instructions to connected clients, but whether an agent invokes AKB automatically on a given
  task remains dependent on the client and its harness. Some clients show the agent only the start
  of these instructions, or a skill name without its description. If an agent does not consult AKB on
  its own, ask it to check AKB.
- **Updating existing integrations and restarting sessions**: changing `agents.consultation_policy`
  in **AKB Setup** (or running `akb agents sync --yes` after `akb config set`) refreshes managed
  skill files for integrations pointing to that `config.toml` without overwriting unrelated user
  skills or locally modified files. Restart active agent sessions so the client reloads updated
  skill files and receives fresh MCP server instructions on initialization.

## Files, backups and uninstall

- `akb agents install` and `akb agents sync` copy `SKILL.md` and all
  `references/*.md` files from the packaged canonical skill (`src/akb/skills/akb/`) and render
  consistent client-specific consultation controls (for example, `disable-model-invocation: true`
  for Claude Code and `policy.allow_implicit_invocation: false` for Codex under `explicit`, or
  enabling model/implicit invocation under `context_aware` and `always`) without altering the
  canonical skill.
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
