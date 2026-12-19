# HiveMind maintainer notes

These notes describe the ABI v1 features AKB uses and propose host hooks for future Inbox and Agents integration.

## ABI v1 features used by AKB

The AKB package (`integrations/hivemind/AKB/`) uses HiveMind ABI v1 (`schema: 1`, `abi: 1`, `net10.0-windows` WPF, `EnableDynamicLoading=true`) without referencing host assemblies. See the [integration guide](../../docs/hivemind-integration.md) for desktop verification status.

- **Panel & lifecycle:** `CreatePanel()`, `IDisposable` teardown, `Shutdown()`, and `ShutdownAsync()` (bounded cleanup within the host's 5-second exit deadline).
- **Home dashboard widget:** `"widget": true`, `CreateDashboardWidget()`, `DashboardOpenRequested` (idle when hidden).
- **Settings integration:** `"settings": true`, `ShowSettings(UIElement)`.
- **Global run state:** `GetDashboardRunState()`, `SetDashboardRunning(bool)`, and `DashboardRunStateChanged` mapped to AKB's background monitor service (`akb service status|start|stop`).
- **Theme parity:** Strictly uses `DynamicResource` shell brushes (`ShellSurfaceBrush`, `ShellPanelBrush`, `ShellBorderBrush`, `ShellChipBrush`, `ShellInkBrush`, `ShellTextBrush`, `ShellMutedBrush`, `ShellHintBrush`, `ShellAccentBrush`, `ShellHoverBrush`, `ShellSelectedBrush`, `TDangerBrush`).
- **Clean storage & removal:** Declares only `%APPDATA%/HiveMind/a-k-b.json` (`ownership: "owned"`, `action: "removeData"`). Uninstalling the HiveMind app never touches AKB's independent workspace, SQLite database, `config.toml`, or Obsidian vault.
- **Agents integration:** HiveMind's `Agents` module manages standard Claude Code and Codex sessions, which connect directly to AKB's local stdio MCP server and canonical skill via `akb agents install claude-code` / `akb agents install codex` using the shared `.permissions.json` policy.

## Verified ABI v1 gaps (host-side extension points not yet present)

Per HiveMind `APP_SPEC.md` ("Security boundary"), ABI v1 intentionally omits a host service API, cross-app RPC, shared settings store, or general scheduler. As a result, two optional workflows cannot currently be added natively inside other HiveMind modules without host support:

1. **Native "Add to AKB" action inside HiveMind's `Inbox` module**
   - **Current status:** `Inbox` stores its messages under `%LOCALAPPDATA%/HiveMind/Inbox` with no documented cross-app action hook or context-menu extension API. Because AKB never scrapes or mutates another app's private storage, users currently submit items explicitly inside the AKB app panel ("Add to AKB") or via AKB's documented local capture folder (`*.akb.json`).
   - **Proposed minimal host extension (ABI v1.1 / v2):**
     - Allow an installed app's `app.json` to declare an optional `"inboxActions"` list (for example: `{ "id": "save-to-akb", "label": "Add to AKB", "accepts": ["url", "text", "file"] }`) and an optional static reflection method:
       ```csharp
       public static Task<string> HandleInboxActionAsync(string actionId, string payloadJson, CancellationToken ct);
       ```
     - Alternatively, allow `Inbox` to offer a user-configured "Export item as capture file" directory so any external local tool (including AKB's documented `akb_capture: 1` capture folder) can receive explicit, user-triggered items without cross-app reflection coupling.
   - **Security benefit:** Preserves explicit user intent per item (never auto-processing all Inbox items), keeps private credentials isolated inside `Inbox`, and requires zero AKB-specific code in HiveMind.

2. **MCP server discovery in HiveMind's `Agents` module**
   - **Current status:** AKB already registers with Claude Code and Codex via `akb agents install`. HiveMind's `Agents` module does not need AKB-specific code, and AKB never edits HiveMind's private config files.
   - **Proposed optional enhancement:** A read-only "Connected MCP servers" indicator in `Agents` (reflecting the client's existing `.mcp.json` / `.codex/config.toml` entries) would give users clear visibility into which local tools their managed agents can invoke, while keeping authorization strictly governed by each tool's own policy (`.permissions.json` for AKB).

## Distribution and branding

- Users install the package through HiveMind's **Install from folder** action. The [build instructions](../../docs/hivemind-integration.md#build-from-source-on-windows) are in the integration guide.
- The manifest names the app **AKB** and uses `"publisher": "Agent Knowledge Base"`. The package uses its own logo. Folder installation is the supported route.
- If the HiveMind maintainers wish to evaluate official Store inclusion or test a host-side Inbox handoff hook in the future, this package can be shared cleanly without changing AKB's standalone core or licensing boundaries.
