# Startup Service and Lightweight System Tray Utility

AKB always remains **CLI-first, MCP-ready, and fully usable headless**. Neither login startup nor the system tray / menu bar utility is required. Both are optional, lightweight layers over AKB's existing Phase 8.4 queue monitor.

## Optional execution at user login (`akb service`)

Ordinary installation (`scripts/setup.ps1`, `scripts/setup.sh`, `pip install`) never registers a login service. You choose one of three operating modes:

1. **Manual processing:** Run `akb queue run --limit N` when you want to process items.
2. **Manually started foreground monitor:** Run `akb queue watch` in a terminal window.
3. **Opt-in user-login startup:** Register a user-level background service with `akb service install`.

### Security, privacy, and operational guarantees

- **User-level only:** Uses no administrator privileges or elevation (`LeastPrivilege` on Windows, `~/Library/LaunchAgents` on macOS, `~/.config/systemd/user` on Linux). Starts only after you sign in on a running computer.
- **Workspace-bound & single-monitor safe:** Every registration is scoped to one resolved `--config` and `--workspace` (`akb-monitor-<12-hex>`) and enforces the existing `watch.lock` single-monitor lock.
- **Bounded restarts & graceful stop:** Automatic restarts on failure are bounded (at most 3 attempts with backoff), and `akb service stop` signals a cooperative drain (`watch.stop`) so in-progress checkpoints are preserved cleanly.
- **Local-first with optional bounded external opt-in:** Reuses `akb queue watch` (`unattended=True`). By default, background monitoring runs local-only inference and never makes external calls. Cloud (`fully_external`) and `hybrid` users may explicitly opt in via owner-only `providers.allow_unattended_external = true` (with configurable `providers.unattended_max_requests_per_day`, recommended default `50`, and hourly failure circuit breaker `providers.unattended_max_failures_per_hour`, default `3`). Experimental CLI providers (`codex-cli`, `antigravity-cli`) remain permanently excluded from unattended execution, external images remain separately gated (`providers.allow_external_images`), and you can revoke unattended external authorization at any time with `akb config set providers.allow_unattended_external false`. **Note:** The daily request allowance bounds dispatch count only and is not a guaranteed monetary spending limit. Media downloads remain off unless you explicitly enable `media.automatic_download`.
- **Privacy-safe rotating logs:** Status events (timestamps, monitor state, aggregate counts, reason codes) are written to `<workspace>/logs/monitor.log` with bounded rotation (`service.log_max_bytes`, `service.log_backups`). Tokens, message plaintext, source content, and URLs are never logged.
- **Owner-only control:** All `service.*` operations are direct CLI only (`agent=False`); AI agents cannot install, uninstall, start, stop, or alter login services through MCP.
- **Safe uninstall:** `akb service uninstall` removes only the OS registration and leaves your database, knowledge records, config file, and Obsidian vault completely untouched.

### Service commands

```text
# Preview the generated OS registration (XML / plist / systemd unit) without installing:
akb --config config.toml service install --dry-run

# Register user-level startup at login:
akb --config config.toml service install

# Inspect registration and live monitor state:
akb --config config.toml service status
akb --config config.toml service status --json

# Control the service:
akb --config config.toml service start
akb --config config.toml service pause
akb --config config.toml service resume
akb --config config.toml service restart
akb --config config.toml service stop

# Read recent privacy-safe status log lines:
akb --config config.toml service logs --lines 50

# Remove login registration (preserves all AKB data):
akb --config config.toml service uninstall
```

### Supported platforms and manual alternatives

| OS | Mechanism | Status | Manual alternative |
| --- | --- | --- | --- |
| Windows | User-level Task Scheduler logon task (`\AKB\akb-monitor-<id>`) | Implemented; live task verification scheduled for Phase 13 | Run `akb --config config.toml queue watch` in a terminal or create a user logon task invoking `akb service run` |
| macOS | LaunchAgent (`~/Library/LaunchAgents/io.akb.akb-monitor-<id>.plist`) | Implemented; live macOS verification scheduled for Phase 13 | Run `akb --config config.toml queue watch` or load the generated plist manually with `launchctl bootstrap` |
| Linux | systemd user unit (`~/.config/systemd/user/akb-monitor-<id>.service`) | Implemented; live systemd verification scheduled for Phase 13 | Run `akb --config config.toml queue watch` or enable the unit manually with `systemctl --user enable --now` |

Configure optional vault note writing and log rotation in `config.toml`:

```toml
[service]
write_note = false
log_max_bytes = 1048576
log_backups = 3
```

## Lightweight system tray / menu bar utility (`akb tray` / `akb-tray`)

The tray utility is a minimal status indicator and control menu — never a full desktop application or heavy GUI framework.

### Capabilities

- **Running status:** Running, paused, or stopped (plus active processing stage when busy), reflected by a simple green / amber / gray status indicator.
- **Telegram connection status:** Disabled, not configured, consent required, not paired, paired (idle), connected (polling), cooldown, or issue — read without touching OS credentials.
- **External AI authorization & request allowance:** Shows whether unattended external processing is active and the remaining daily request allowance (`remaining/limit reqs left`), or `Local-only monitor (manual external)` when off. Turns amber and notifies (if notifications are enabled) if the daily request allowance or hourly failure limit is reached.
- **Queue activity:** Live aggregate counts (queued, running, blocked, completed).
- **Pause / resume processing:** Toggles `watch.pause` cleanly so a running monitor stops claiming new jobs without killing work in progress.
- **Start / stop monitor:** Starts a detached local monitor or requests a graceful stop.
- **Optional desktop notifications:** Off by default (`tray.notifications = false`). When toggled on, shows privacy-safe aggregate alerts (jobs completed, items needing owner attention, Telegram cooldown/error, monitor paused/stopped) without displaying source content, titles, or tokens.
- **Startup at login toggle:** Installs or uninstalls the user-level login service for the current workspace.

### Platform backends and zero-dependency core

- **Windows:** Uses a built-in Python standard-library Win32 `ctypes` tray backend with **zero extra dependencies**.
- **macOS menu bar & Linux system tray:** Lazy-imports the optional `[tray]` extra (`pystray` + `Pillow`):
  ```text
  pip install "agent-knowledge-base[tray]"
  ```
- **Headless / CLI status (all OSes, zero GUI dependencies):**
  ```text
  akb --config config.toml tray status
  akb --config config.toml tray status --json
  ```

### Running the tray utility

```text
akb --config config.toml tray
# Or via the dedicated entry point:
akb-tray --config config.toml
```

Configure defaults in `config.toml`:

```toml
[tray]
notifications = false
poll_seconds = 5
```

Ordinary `akb` CLI commands and `akb mcp` never import `akb.tray`, `pystray`, or `Pillow`.
