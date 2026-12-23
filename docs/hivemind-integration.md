# AKB in HiveMind

HiveMind is a Windows desktop app created by Jefferson Kline that brings agent sessions and desktop tools together. The AKB integration lets you browse your knowledge base, search notes, submit captures and manage background processing inside HiveMind. [HiveMind website](https://hive-mind.us/) · [Download HiveMind for Windows](https://hive-mind.us/download/)

The integration uses HiveMind ABI v1 and connects to the AKB workspace you select.

## How AKB connects

- The app reads and acts through AKB's JSON CLI (`akb --config <file> ... --json`) using argument arrays. It can also submit captures through the local [capture folder](capture.md). AKB manages the database, extraction, search and authorization.
- HiveMind's **Agents** module manages Claude Code and Codex sessions. Use `akb agents install` to register the skill and local stdio MCP server with those clients. The workspace's `.permissions.json` policy governs MCP access.

## Capabilities in HiveMind ABI v1

| Capability | Status in ABI v1 | How AKB integrates |
| --- | --- | --- |
| Main application panel | Supported (`CreatePanel`, `IDisposable`) | 7 focused views: Overview, Inbox & Queue, Knowledge & Search (with evidence & visuals), Collections & Resources, Intelligence, Agents & Permissions, Settings |
| Home dashboard widget | Implemented (`"widget": true`, `CreateDashboardWidget`, `DashboardOpenRequested`) | Shows monitor and Telegram status, queue counts, and remaining unattended requests. Polling pauses while hidden |
| App-wide run state | Implemented (`GetDashboardRunState`, `SetDashboardRunning`, `DashboardRunStateChanged`) | Calls `akb service status`, `start`, and `stop` |
| Native Settings entry | Supported (`"settings": true`, `ShowSettings`) | Opens AKB connection settings (`%APPDATA%\HiveMind\a-k-b.json`) |
| Theme & light/dark parity | Supported (`DynamicResource` shell brushes) | Uses HiveMind's `Shell*Brush` and `TDangerBrush` keys exclusively; zero hardcoded colors |
| Uninstall | Implemented (`GetDataPaths`, `Uninstall`) | The settings at `%APPDATA%\HiveMind\a-k-b.json` are the only AKB app data offered for deletion. The workspace and vault are separate |
| HiveMind Agents (MCP + skill) | Supported via standard Claude Code / Codex clients | Owner runs `akb agents install claude-code` or `akb agents install codex` |
| Native "Add to AKB" button inside HiveMind's `Inbox` module | **No ABI v1 host hook** | Use the explicit "Add to AKB" form inside the AKB app panel or AKB's capture folder; maintainer proposal recorded in [`MAINTAINER_HANDOFF.md`](../integrations/hivemind/MAINTAINER_HANDOFF.md) |

Manual desktop checks covered folder installation, connecting an isolated workspace, opening all seven views, browsing knowledge, and opening a note. End-to-end capture and processing, the dashboard toggle, HiveMind-managed agent calls, settings after restart, theme switching, and uninstall still need live checks.

## Build from source on Windows

Use Windows 10 22H2 x64 or Windows 11 x64 and install the .NET 10 SDK. HiveMind supplies the desktop runtime that runs the integration. The SDK is needed to build it.

From any PowerShell directory, replace the first path with your AKB checkout and run:

```powershell
$AkbCheckout = 'C:\path to\agent-knowledge-base'
& (Join-Path $AkbCheckout 'integrations\hivemind\scripts\build.ps1')
```

The script uses `dotnet publish` and prints the package directory. Its default is `integrations/hivemind/AKB/out` inside that checkout. Pass `-OutputDir` to publish elsewhere. An explicit relative output path is resolved from the PowerShell directory where you ran the script.

If HiveMind is already installed, you can pass its executable to run the ABI validator after publishing:

```powershell
$HiveMind = Join-Path $env:LOCALAPPDATA 'HiveMindDesktop\current\HiveMind.exe'
& (Join-Path $AkbCheckout 'integrations\hivemind\scripts\build.ps1') -HiveMindExe $HiveMind
```

Use the path to your copy of `HiveMind.exe` if it is installed elsewhere. The script reports validation failures and leaves installation to you.

## Install from a package folder

The [v0.1.3 release](https://github.com/NabeelFK/agent-knowledge-base/releases/tag/v0.1.3) includes the HiveMind module ZIP. Verify its checksum before extraction. Install HiveMind separately.

1. On Windows, [download and install HiveMind](https://hive-mind.us/download/) and open it. [Install AKB and run setup](installation.md#quick-installation-by-operating-system). For a source build, use the directory printed by the script above. If you already have a prebuilt package ZIP, extract it and use the folder containing `app.json`. The .NET SDK is only needed for a source build.
2. In HiveMind, open **Store → Install from folder…** and select the package folder. Then open **AKB** from HiveMind’s library.
3. In AKB's **Settings**, choose **AKB executable** and select the full path to `.venv/Scripts/akb.exe` in your checkout if you used its setup script. With the Windows installer, select the [bundled `akb.exe`](installation.md). Choose the same **Configuration file** you use in the terminal. Select **Save settings**, then **Test connection**. Expect **Connected. Configuration is valid.**
4. Add a test note in the terminal using the configuration you entered in HiveMind:

   ```text
   akb add --title "HiveMind setup test" --text "AKB is connected to this workspace."
   ```

   Open **Knowledge** in HiveMind and search for the note title. If the connection fails or the note is missing, run `akb config validate` and `akb search "HiveMind setup test"` using the same executable and config you entered in HiveMind.

## Browse and search notes

Open **Knowledge** to browse notes. Select a note header or its chevron to expand it in place. Select the header again to collapse it. Expanding another note closes the first.

Results refresh as you type in Keyword, Meaning, or Hybrid mode. Meaning and Hybrid wait a little longer before searching. Press **Enter** or select **Search** to run the query immediately. Clear the query to browse the current collection, or clear the collection field to browse all notes. Changing the mode or collection starts at the first page. Select **Load more** to see the next page.

## Submit a capture

Inside the **Inbox & Queue** tab, you can deliberately submit a URL, inline text note, or supported local file (`.md`, `.markdown`, `.txt`, `.png`, `.jpg`, `.jpeg`, `.webp`):

- **Direct AKB Inbox (default):** Runs `akb inbox add ... --origin hivemind --json` using argument arrays.
- **AKB Capture Folder (`*.akb.json`):** Writes an atomic, UTF-8 (no BOM) `akb_capture: 1` capture file (with SHA-256 attachment checksum when submitting a file) to your configured capture directory (`capture.directory`), following [Capture folder](capture.md).

AKB never automatically ingests unrelated HiveMind Inbox messages and never requires Telegram.

## Connect HiveMind-managed agents to AKB

HiveMind's `Agents` module hosts Claude Code and Codex sessions. To let those agents read or submit to your AKB workspace under your explicit permission policy:

```powershell
# 1. Choose a permission profile for your workspace (default is disabled/deny):
akb --config config.toml permissions profile read-only --yes

# 2. Register AKB's canonical skill and local stdio MCP server:
akb --config config.toml agents install claude-code --scope user --yes
akb --config config.toml agents install codex --scope user --yes
```

Inspect active permissions and client status anytime from the **Agents & Permissions** tab or via `akb permissions show` or `akb agents status claude-code --scope user`. Substitute `codex` for a Codex client.

## Security, privacy, and uninstall

- HiveMind loads the app in its own process with the Windows user's permissions. The app has no HTTP listener, shell execution, or direct SQLite access.
- The app displays evidence and notes as read-only text and local image previews. Imported Markdown, prompts, and skills are treated as data.
- AKB's CLI enforces provider consent and request limits. Request limits count dispatches and cannot cap a bill. Agent access still depends on the workspace policy.
- If you choose to remove app data during uninstall, HiveMind removes the app connection settings at `%APPDATA%\HiveMind\a-k-b.json`. AKB manages the workspace separately.

## Host integration

The integration is maintained in the AKB repository. The [maintainer handoff](../integrations/hivemind/MAINTAINER_HANDOFF.md) describes the proposed native Inbox action.
