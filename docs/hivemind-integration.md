# Optional HiveMind Integration (AKB — an app for HiveMind)

Agent Knowledge Base (AKB) is a standalone, CLI-first, local-first knowledge base. You do **not** need HiveMind, Telegram, Obsidian, or any graphical interface to use AKB, and HiveMind does not depend on AKB.

For Windows users who also run HiveMind Desktop, AKB includes an optional, independently built **HiveMind ABI v1** application package under [`integrations/hivemind/AKB/`](../integrations/hivemind/AKB/) that connects to your standalone AKB workspace through AKB's documented CLI, local capture folder, and local MCP contracts.

## Architectural Independence

- **Zero backend duplication:** The HiveMind app never opens AKB's SQLite database directly and never duplicates AKB's extraction pipeline, search engine, provider router, or authorization logic.
- **Process boundary:** All reads and actions run through AKB's versioned JSON CLI (`akb --config <file> ... --json`) using argument arrays (never shell interpolation) or through AKB's documented local capture folder (`*.akb.json`, [Capture folder](capture.md)).
- **Shared agent authorization:** HiveMind's `Agents` module manages standard Claude Code and Codex sessions. Connecting those agents to AKB uses `akb agents install` so they connect to AKB's local stdio MCP server (`akb mcp`) and canonical skill (`src/akb/skills/akb/`) under your existing `.permissions.json` policy.

## Compatibility & Supported Capabilities (HiveMind ABI v1)

| Capability | Status in ABI v1 | How AKB integrates |
| --- | --- | --- |
| Main application panel | Supported (`CreatePanel`, `IDisposable`) | 7 focused views: Overview, Inbox & Queue, Knowledge & Search (with evidence & visuals), Collections & Resources, Intelligence, Agents & Permissions, Settings |
| Home dashboard widget | Supported (`"widget": true`, `CreateDashboardWidget`, `DashboardOpenRequested`) | Calm status block (monitor, Telegram, queue counts, unattended external remaining allowance); stays idle when hidden |
| App-wide run state | Supported (`GetDashboardRunState`, `SetDashboardRunning`, `DashboardRunStateChanged`) | Maps cleanly to `akb service status` / `start` / `stop` |
| Native Settings entry | Supported (`"settings": true`, `ShowSettings`) | Opens AKB connection settings (`%APPDATA%\HiveMind\a-k-b.json`) |
| Theme & light/dark parity | Supported (`DynamicResource` shell brushes) | Uses HiveMind's `Shell*Brush` and `TDangerBrush` keys exclusively; zero hardcoded colors |
| Clean uninstall & data safety | Supported (`GetDataPaths`, `Uninstall`) | Removes only `%APPDATA%\HiveMind\a-k-b.json`; AKB's workspace, database, config, and Obsidian vault are never deleted |
| HiveMind Agents (MCP + skill) | Supported via standard Claude Code / Codex clients | Owner runs `akb agents install claude-code` or `akb agents install codex` |
| Native "Add to AKB" button inside HiveMind's `Inbox` module | **No ABI v1 host hook** | Use the explicit "Add to AKB" form inside the AKB app panel or AKB's capture folder; maintainer proposal recorded in [`MAINTAINER_HANDOFF.md`](../integrations/hivemind/MAINTAINER_HANDOFF.md) |

## Build, Validate, and Install from Folder (Windows)

Requirements:
- Windows 10 22H2 x64 or Windows 11 x64
- Standalone AKB installed and configured (`akb --help` working)
- **.NET 10 SDK** (required to publish `net10.0-windows` WPF ABI v1 packages; distinct from the .NET Desktop Runtime bundled with HiveMind)

1. Publish the optional package (always use `dotnet publish`, never `dotnet build`, so `HiveMind.AKB.deps.json` is emitted):

```powershell
.\integrations\hivemind\scripts\build.ps1
```

Or invoke `dotnet publish` directly:

```powershell
dotnet publish .\integrations\hivemind\AKB\HiveMind.AKB.csproj -c Release -o .\integrations\hivemind\AKB\out
```

2. Validate the published folder with HiveMind (keep `| Out-Host` because `HiveMind.exe` is a windowed executable):

```powershell
& "$env:LOCALAPPDATA\HiveMindDesktop\current\HiveMind.exe" --validate .\integrations\hivemind\AKB\out | Out-Host
$LASTEXITCODE
```

3. Install in HiveMind Desktop:
   - Open HiveMind **Store → Install from folder…** and select `integrations\hivemind\AKB\out`.
   - On first open, click the settings gear (or **Settings** tab) to verify your `akb` executable path and optional `config.toml` path, then click **Test AKB Connection**.

## Explicit "Add to AKB" Submission

Inside the **Inbox & Queue** tab, you can deliberately submit a URL, inline text note, or supported local file (`.md`, `.markdown`, `.txt`, `.png`, `.jpg`, `.jpeg`, `.webp`):

- **Direct AKB Inbox (default):** Runs `akb inbox add ... --origin hivemind --json` using argument arrays.
- **AKB Capture Folder (`*.akb.json`):** Writes an atomic, UTF-8 (no BOM) `akb_capture: 1` capture file (with SHA-256 attachment checksum when submitting a file) to your configured capture directory (`capture.directory`), following [Capture folder](capture.md).

AKB never automatically ingests unrelated HiveMind Inbox messages and never requires Telegram.

## Connecting HiveMind-Managed Agents to AKB

HiveMind's `Agents` module hosts Claude Code and Codex sessions. To let those agents read or submit to your AKB workspace under your explicit permission policy:

```powershell
# 1. Choose a permission profile for your workspace (default is disabled/deny):
akb --config config.toml permissions profile read-only --yes

# 2. Register AKB's canonical skill and local stdio MCP server:
akb --config config.toml agents install claude-code --scope user --yes
akb --config config.toml agents install codex --scope user --yes
```

Inspect active permissions and client status anytime from the **Agents & Permissions** tab or via `akb permissions show` and `akb agents status`.

## Security, Privacy, and Uninstallation

- **Host process model:** Per HiveMind's ABI v1 security boundary, HiveMind apps run in-process with user permissions (unsandboxed). This optional app stays strictly minimal: no unauthenticated HTTP endpoints, no shell execution, no direct SQLite access, and no unsolicited background network calls.
- **Untrusted content:** Extracted knowledge, quotes, and visual frames are displayed as plain read-only text and local image previews—imported Markdown, prompts, and skills are never executed.
- **Authorization boundaries:** Clicking buttons inside the GUI never silently widens `.permissions.json`, never enables external AI providers, and never bypasses `providers.allow_unattended_external` or daily request limits (which bound dispatch count only and are not a guaranteed monetary spending limit).
- **Safe uninstallation:** Removing AKB from HiveMind deletes only `%APPDATA%\HiveMind\a-k-b.json` (when you choose to remove app data). Your standalone AKB workspace, SQLite database, `config.toml`, `.permissions.json`, and Obsidian vault remain completely untouched.

## Distribution & Maintainer Handoff

This package is provided as an independently developed **"an app for HiveMind"** integration with `"publisher": "Agent Knowledge Base"`. It does not use the HiveMind logo or official Store branding. For host-side extension proposals (such as a native Inbox action hook), see [`integrations/hivemind/MAINTAINER_HANDOFF.md`](../integrations/hivemind/MAINTAINER_HANDOFF.md).
