"""Headless, stdlib-only status aggregation, menu model, and actions for the tray utility."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from akb import queue_service, queue_watch, service, telegram_cli
from akb.config import Config, config_path, load_config
from akb.config_service import ConfigurationService
from akb.errors import AKBError
from akb.storage import database, queued


def _telegram_summary(config: Config, snapshot: dict[str, Any] | None) -> dict[str, Any]:
    """Derive privacy-safe Telegram connection status without touching the OS credential store."""
    raw = telegram_cli.status(config)
    reason = (snapshot or {}).get("telegram_reason_code", "")
    if not raw.get("enabled"):
        state = "disabled"
        label = "Disabled"
    elif not raw.get("configured"):
        state = "not_configured"
        label = "Not configured"
    elif not raw.get("consented"):
        state = "not_consented"
        label = "Consent required"
    elif not raw.get("paired"):
        state = "not_paired"
        label = "Not paired"
    elif reason and "cooldown" in reason or reason == "telegram_rate_limited":
        state = "cooldown"
        label = f"Cooldown ({reason})"
    elif reason and reason not in {"", "ok"}:
        state = "error"
        label = f"Issue ({reason})"
    elif queue_watch.monitor_status(config.workspace)["active"]:
        state = "connected"
        label = "Connected (polling)"
    else:
        state = "ready_idle"
        label = "Paired (monitor stopped)"
    return {
        "state": state,
        "label": label,
        "enabled": bool(raw.get("enabled")),
        "paired": bool(raw.get("paired")),
        "reason_code": reason,
    }


def _queue_summary(config: Config, snapshot: dict[str, Any] | None) -> dict[str, Any]:
    """Read aggregate queue counts read-only without mutating or migrating the database."""
    counts = {
        "queued": 0,
        "deferred": 0,
        "running": 0,
        "paused": 0,
        "blocked": 0,
        "retry_wait": 0,
        "completed": 0,
        "failed": 0,
        "canceled": 0,
        "total": 0,
    }
    try:
        with database(config.database, readonly=True, timeout=0.25) as conn:
            if conn is not None and queued(conn):
                raw = queue_service.queue_status(conn)
                by_state = raw.get("by_state", {})
                for key in list(counts):
                    if key in by_state:
                        counts[key] = int(by_state[key])
                counts["total"] = int(raw.get("total", 0))
    except (AKBError, OSError, sqlite3.Error):
        pass
    active_stage = (
        (snapshot or {}).get("stage", "") if (snapshot or {}).get("state") == "processing" else ""
    )
    return {
        **counts,
        "active_stage": active_stage,
        "pending": sum(
            counts[k] for k in ("queued", "retry_wait", "running", "deferred", "paused")
        ),
    }


def collect_status(
    config: Config,
    config_file: Path | None = None,
    *,
    platform_name: str | None = None,
    runner: Callable[[list[str]], subprocess.CompletedProcess] | None = None,
    registration_root: Path | None = None,
    check_startup: bool = True,
) -> dict[str, Any]:
    """Return one privacy-safe live snapshot for tray menus, notifications, and CLI inspection."""
    resolved_cfg = config_path(config_file)
    svc_kwargs: dict[str, Any] = {}
    if platform_name is not None:
        svc_kwargs["platform_name"] = platform_name
    if runner is not None:
        svc_kwargs["runner"] = runner
    if registration_root is not None:
        svc_kwargs["registration_root"] = registration_root
    svc = service.service_status(config, resolved_cfg, check_startup=check_startup, **svc_kwargs)
    snapshot = svc.get("last_snapshot")
    telegram = _telegram_summary(config, snapshot)
    queue_info = _queue_summary(config, snapshot)
    return {
        "monitor": {
            "state": svc["state"],
            "running": svc["running"],
            "paused": svc["paused"],
            "active_stage": queue_info["active_stage"],
        },
        "telegram": telegram,
        "unattended_external": svc["unattended_external"],
        "queue": queue_info,
        "startup": {
            "supported": svc["supported"],
            "installed": svc["installed"],
            "platform": svc["platform"],
            "service_id": svc["service_id"],
        },
        "notifications_enabled": bool(config.tray.notifications),
        "poll_seconds": int(config.tray.poll_seconds),
    }


def format_tooltip(status: dict[str, Any]) -> str:
    mon = status["monitor"]
    q = status["queue"]
    tg = status["telegram"]
    ext = status.get("unattended_external") or {}
    state_label = mon["state"].capitalize()
    if mon["active_stage"]:
        state_label = f"Running ({mon['active_stage']})"
    ext_suffix = ""
    if ext.get("enabled"):
        ext_suffix = f" | Ext AI: {ext['requests_remaining_today']}/{ext['daily_request_limit']}"
    return (
        f"AKB: {state_label} | Queue: {q['pending']} pending, {q['blocked']} blocked, "
        f"{q.get('failed', 0)} failed | "
        f"Telegram: {tg['label']}{ext_suffix}"
    )


def menu_items(status: dict[str, Any]) -> list[dict[str, Any]]:
    """Build the cross-platform lightweight tray/menu bar item list."""
    mon = status["monitor"]
    tg = status["telegram"]
    ext = status.get("unattended_external") or {}
    q = status["queue"]
    startup = status["startup"]
    notif = bool(status["notifications_enabled"])

    status_text = f"Status: {mon['state'].capitalize()}"
    if mon["active_stage"]:
        status_text += f" ({mon['active_stage']})"
    if ext.get("enabled"):
        if ext.get("daily_limit_reached"):
            ext_text = f"External AI: Daily limit (0/{ext['daily_request_limit']} left)"
        elif ext.get("failure_limit_reached"):
            ext_text = "External AI: Paused (hourly failure limit)"
        else:
            ext_text = (
                f"External AI: Authorized "
                f"({ext['requests_remaining_today']}/{ext['daily_request_limit']} reqs left)"
            )
    else:
        ext_text = "External AI: Local-only monitor (manual external)"
    queue_text = (
        f"Queue: {q['queued']} queued, {q['running']} running, "
        f"{q['blocked']} blocked, {q['completed']} done"
    )
    for state, label in (
        ("retry_wait", "waiting to retry"),
        ("deferred", "deferred"),
        ("paused", "paused"),
        ("failed", "failed"),
    ):
        if q.get(state):
            queue_text += f", {q[state]} {label}"
    items: list[dict[str, Any]] = [
        {"id": "status_monitor", "label": status_text, "enabled": False},
        {"id": "status_telegram", "label": f"Telegram: {tg['label']}", "enabled": False},
        {"id": "status_external_ai", "label": ext_text, "enabled": False},
        {"id": "status_queue", "label": queue_text, "enabled": False},
        {"id": "sep_1", "separator": True},
        {
            "id": "toggle_pause",
            "label": "Resume processing" if mon["paused"] else "Pause processing",
            "enabled": True,
        },
        {
            "id": "toggle_monitor",
            "label": "Stop monitor" if mon["running"] else "Start monitor",
            "enabled": True,
        },
        {"id": "sep_2", "separator": True},
        {
            "id": "toggle_notifications",
            "label": "Notifications: On" if notif else "Notifications: Off",
            "checked": notif,
            "enabled": True,
        },
        {
            "id": "toggle_startup",
            "label": "Start at login: On" if startup["installed"] else "Start at login: Off",
            "checked": bool(startup["installed"]),
            "enabled": bool(startup["supported"]),
        },
        {"id": "sep_3", "separator": True},
        {"id": "quit", "label": "Quit AKB Tray", "enabled": True},
    ]
    if _import_gui() is not None:
        items.insert(
            -2, {"id": "import_export", "label": "Import saved videos...", "enabled": True}
        )
    return items


def _import_gui() -> Path | None:
    runtime = Path(sys.executable).parent
    gui = runtime.parent / "gui" / "AKB.Setup.exe"
    if sys.platform == "win32" and runtime.name == "runtime" and gui.is_file():
        return gui
    return None


def detect_notifications(
    previous: dict[str, Any] | None, current: dict[str, Any]
) -> list[tuple[str, str]]:
    """Return privacy-safe (title, message) notifications on meaningful state transitions."""
    if previous is None or not current.get("notifications_enabled"):
        return []
    alerts: list[tuple[str, str]] = []
    prev_q = previous.get("queue", {})
    curr_q = current.get("queue", {})
    done_delta = int(curr_q.get("completed", 0)) - int(prev_q.get("completed", 0))
    if done_delta > 0:
        noun = "job" if done_delta == 1 else "jobs"
        alerts.append(("AKB Processing Complete", f"Completed {done_delta} queued {noun}."))
    blocked_delta = int(curr_q.get("blocked", 0)) - int(prev_q.get("blocked", 0))
    if blocked_delta > 0:
        alerts.append(
            ("AKB Attention Needed", f"{blocked_delta} queue item(s) require owner review.")
        )
    prev_tg = previous.get("telegram", {}).get("state")
    curr_tg = current.get("telegram", {}).get("state")
    if curr_tg != prev_tg and curr_tg in {"cooldown", "error"}:
        alerts.append(
            ("AKB Telegram Status", f"Telegram receiver status: {current['telegram']['label']}.")
        )
    prev_mon = previous.get("monitor", {}).get("state")
    curr_mon = current.get("monitor", {}).get("state")
    if curr_mon != prev_mon and curr_mon in {"paused", "stopped"}:
        alerts.append(("AKB Monitor", f"Queue monitor is now {curr_mon}."))
    prev_ext = previous.get("unattended_external") or {}
    curr_ext = current.get("unattended_external") or {}
    if curr_ext.get("daily_limit_reached") and not prev_ext.get("daily_limit_reached"):
        alerts.append(
            (
                "AKB Request Allowance",
                "Daily unattended external request allowance reached. Resets at UTC midnight.",
            )
        )
    elif curr_ext.get("failure_limit_reached") and not prev_ext.get("failure_limit_reached"):
        alerts.append(
            (
                "AKB External AI Paused",
                "Unattended external processing paused after reaching the hourly failure limit.",
            )
        )
    return alerts


def spawn_background_monitor(config_file: Path, workspace: Path) -> subprocess.Popen:
    """Start one detached local monitor subprocess bound to this config and workspace."""
    argv = service.service_command_argv(config_file, workspace)
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "cwd": str(config_file.expanduser().resolve().parent),
    }
    if sys.platform == "win32":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
            subprocess, "DETACHED_PROCESS", 0
        )
        kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(argv, **kwargs)


def perform_action(
    action_id: str,
    config_file: Path | None,
    *,
    overrides: dict[str, Any] | None = None,
    platform_name: str | None = None,
    runner: Callable[[list[str]], subprocess.CompletedProcess] | None = None,
    registration_root: Path | None = None,
    spawner: Callable[[Path, Path], Any] = spawn_background_monitor,
) -> dict[str, Any]:
    """Execute one owner tray menu action safely through AKB's existing services."""
    resolved_cfg = config_path(config_file)
    config = load_config(resolved_cfg if resolved_cfg.exists() else None, overrides=overrides)
    svc_kwargs: dict[str, Any] = {}
    if platform_name is not None:
        svc_kwargs["platform_name"] = platform_name
    if runner is not None:
        svc_kwargs["runner"] = runner
    if registration_root is not None:
        svc_kwargs["registration_root"] = registration_root

    if action_id == "import_export" and (gui := _import_gui()) is not None:
        subprocess.Popen([str(gui), "--config", str(resolved_cfg), "--import"])
        return {"action": action_id}

    if action_id == "toggle_pause":
        if queue_watch.monitor_paused(config.workspace):
            return {"action": "resume", **queue_watch.resume_monitor(config.workspace)}
        return {"action": "pause", **queue_watch.pause_monitor(config.workspace)}

    if action_id == "toggle_notifications":
        cfg_service = ConfigurationService(resolved_cfg, overrides=overrides)
        new_value = not bool(config.tray.notifications)
        prepared = cfg_service.prepare(updates={"tray.notifications": new_value})
        if prepared.report["would_write"]:
            cfg_service.apply(prepared)
        return {"action": "toggle_notifications", "notifications_enabled": new_value}

    if action_id == "toggle_startup":
        current = service.service_status(config, resolved_cfg, **svc_kwargs)
        if current["installed"]:
            return {
                "action": "uninstall_startup",
                **service.uninstall_service(config, resolved_cfg, **svc_kwargs),
            }
        return {
            "action": "install_startup",
            **service.install_service(config, resolved_cfg, **svc_kwargs),
        }

    if action_id == "toggle_monitor":
        if queue_watch.monitor_status(config.workspace)["active"]:
            return {
                "action": "stop_monitor",
                **service.stop_service(config, resolved_cfg, wait_seconds=1.0, **svc_kwargs),
            }
        spawner(resolved_cfg, config.workspace)
        return {"action": "start_monitor", "started": True}

    return {"action": action_id, "handled": False}
