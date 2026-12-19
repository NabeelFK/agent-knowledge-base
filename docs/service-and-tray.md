# Login startup and system tray

Run the queue yourself, start the monitor when you need it, or register it to start when you sign in. The tray and menu bar show status and controls for the same monitor.

## Run the monitor at login

Ordinary installation (`scripts/setup.ps1`, `scripts/setup.sh`, `pip install`) never registers a login service. You choose one of three operating modes:

1. **Manual processing:** Run `akb queue run --limit N` when you want to process items.
2. **Manually started foreground monitor:** Run `akb queue watch` in a terminal window.
3. **Opt-in user-login startup:** Register a user-level background service with `akb service install`.

### Security, privacy, and operational guarantees

- **User-level only:** Uses no administrator privileges or elevation (`LeastPrivilege` on Windows, `~/Library/LaunchAgents` on macOS, `~/.config/systemd/user` on Linux). Starts only after you sign in on a running computer.
- **Workspace-bound & single-monitor safe:** Every registration is scoped to one resolved `--config` and `--workspace` (`akb-monitor-<12-hex>`) and enforces the existing `watch.lock` single-monitor lock.
- **Restart and stop.** Restart limits depend on the platform. `akb service stop` puts a stop request in `watch.stop` so the monitor can preserve work already checkpointed.
- **Inference and downloads.** The monitor uses local inference by default. To permit unattended inference on approved external routes, set `providers.allow_unattended_external = true`. The daily dispatch limit defaults to 50 and the hourly failure threshold to 3. External images need separate consent and experimental CLI providers require a supervised run. To revoke unattended inference, set `providers.allow_unattended_external` to `false`. Dispatch limits count requests and cannot cap a bill. Login startup media downloads use the separate `media.automatic_download` setting. [Provider settings](providers.md)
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
| Windows | User-level Task Scheduler logon task (`\AKB\akb-monitor-<id>`) | Live task verification pending | Run `akb --config config.toml queue watch` in a terminal or create a user logon task invoking `akb service run` |
| macOS | LaunchAgent (`~/Library/LaunchAgents/io.akb.akb-monitor-<id>.plist`) | Live LaunchAgent verification pending | Run `akb --config config.toml queue watch` or load the generated plist manually with `launchctl bootstrap` |
| Linux | systemd user unit (`~/.config/systemd/user/akb-monitor-<id>.service`) | Live systemd verification pending | Run `akb --config config.toml queue watch` or enable the unit manually with `systemctl --user enable --now` |

Configure optional vault note writing and log rotation in `config.toml`:

```toml
[service]
write_note = false
log_max_bytes = 1048576
log_backups = 3
```

## System tray and menu bar

The AKB icon in the tray or menu bar opens a status and control menu.

### Capabilities

- The dot on the AKB icon is green while running, amber when paused or attention is needed, and gray when stopped. The menu also shows the active processing stage when busy.
- **Telegram connection status:** Disabled, not configured, consent required, not paired, paired (idle), connected (polling), cooldown, or issue — read without touching OS credentials.
- **External AI authorization & request allowance:** Shows whether unattended external processing is active and the remaining daily request allowance (`remaining/limit reqs left`), or `Local-only monitor (manual external)` when off. Turns amber and notifies (if notifications are enabled) if the daily request allowance or hourly failure limit is reached.
- **Queue activity:** Live aggregate counts (queued, running, blocked, completed).
- **Pause / resume processing:** Toggles `watch.pause` cleanly so a running monitor stops claiming new jobs without killing work in progress.
- **Start / stop monitor:** Starts a detached local monitor or requests a graceful stop.
- **Desktop notifications.** When enabled with `tray.notifications`, alerts show counts and states for jobs, Telegram and the monitor. They omit source content, titles and tokens. Notifications start disabled.
- **Startup at login toggle:** Installs or uninstalls the user-level login service for the current workspace.

### Platform requirements

- **Windows:** Uses a built-in Python standard-library Win32 `ctypes` tray backend with **zero extra dependencies**.
- **macOS and Linux:** Install the `tray` extra, which supplies pystray and Pillow. From the repository checkout, in AKB's Python environment:
  ```text
  python -m pip install ".[tray]"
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
