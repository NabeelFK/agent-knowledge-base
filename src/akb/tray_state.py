"""Headless, stdlib-only status aggregation, menu model, and actions for the tray utility."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from akb import connectivity, queue_service, queue_watch, service, telegram_cli, updates
from akb.config import Config, config_path, load_config
from akb.config_service import ConfigurationService
from akb.errors import AKBError
from akb.storage import database, queued

TELEGRAM_TITLE = "AKB Telegram Status"
LOST_TITLE = "AKB Lost Its Telegram Connection"
BACK_TITLE = "AKB Reconnected"
LOST_MESSAGE = (
    "AKB cannot reach Telegram and keeps trying. New messages wait at Telegram for up to 24 hours. "
    "You get no reply until AKB is connected again."
)
ALERT_SECONDS = 900
UPDATE_TITLE = "AKB Updates"


def _telegram_summary(config: Config) -> dict[str, Any]:
    """Derive privacy-safe Telegram connection status without touching the OS credential store.

    Only a recorded answer from Telegram counts as a connection. A running monitor does not.
    """
    raw = telegram_cli.status(config)
    found = connectivity.describe(
        config.workspace, active=queue_watch.monitor_status(config.workspace)["active"]
    )
    reason = found["reason_code"]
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
    else:
        state, label = found["state"], found["label"]
    return {
        "state": state,
        "label": label,
        "enabled": bool(raw.get("enabled")),
        "paired": bool(raw.get("paired")),
        "reason_code": reason,
        "last_reached_at": found["last_reached_at"],
        "failing_since": found["failing_since"],
        "next_attempt_at": found["next_attempt_at"],
        "network": found["network"] if raw.get("paired") else "unknown",
    }


def _queue_summary(config: Config) -> dict[str, Any]:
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
        "unresolved_failed": 0,
    }
    providers: list[dict[str, Any]] = []
    try:
        with database(config.database, readonly=True, timeout=0.25) as conn:
            providers = connectivity.provider_status(conn)
            if conn is not None and queued(conn):
                raw = queue_service.queue_status(conn)
                by_state = raw.get("by_state", {})
                for key in list(counts):
                    if key in by_state:
                        counts[key] = int(by_state[key])
                counts["total"] = int(raw.get("total", 0))
                # A failed job stays in the history after a later job completed its source.
                counts["unresolved_failed"] = conn.execute(
                    """SELECT COUNT(*) FROM processing_jobs AS job WHERE state = 'failed'
                    AND NOT EXISTS (SELECT 1 FROM processing_jobs AS later
                        WHERE later.source_id = job.source_id AND later.state = 'completed'
                        AND later.updated_at >= job.updated_at)"""
                ).fetchone()[0]
    except (AKBError, OSError, sqlite3.Error):
        pass
    return {
        **counts,
        "providers": providers,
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
    telegram = _telegram_summary(config)
    queue_info = _queue_summary(config)
    providers = queue_info.pop("providers")
    queue_info["waiting_for_network"] = svc["waiting_for_network"]
    return {
        "monitor": {
            "state": svc["state"],
            "running": svc["running"],
            "paused": svc["paused"],
            "active_stage": svc["active_stage"],
            "responding": svc["responding"],
            "last_report_at": svc["last_report_at"],
        },
        "telegram": telegram,
        "ai_providers": providers,
        "unattended_external": svc["unattended_external"],
        "queue": queue_info,
        "startup": {
            "supported": svc["supported"],
            "installed": svc["installed"],
            "platform": svc["platform"],
            "service_id": svc["service_id"],
        },
        "update": updates.status(config),
        "notifications_enabled": bool(config.tray.notifications),
        "poll_seconds": int(config.tray.poll_seconds),
    }


def format_tooltip(status: dict[str, Any]) -> str:
    mon = status["monitor"]
    q = status["queue"]
    tg = status["telegram"]
    ext = status.get("unattended_external") or {}
    state_label = _monitor_label(mon)
    ext_suffix = ""
    if ext.get("enabled"):
        ext_suffix = f" | Ext AI: {ext['requests_remaining_today']}/{ext['daily_request_limit']}"
    return (
        f"AKB: {state_label} | Telegram: {tg['label']} | "
        f"Queue: {q['pending']} pending, {q['blocked']} blocked, "
        f"{q.get('failed', 0)} failed{ext_suffix}"
    )


def _monitor_label(mon: dict[str, Any]) -> str:
    if mon["running"] and mon.get("responding") is False:
        return "Not responding"
    if mon["active_stage"]:
        return f"{mon['state'].capitalize()} ({mon['active_stage']})"
    return mon["state"].capitalize()


def menu_items(status: dict[str, Any]) -> list[dict[str, Any]]:
    """Build the cross-platform lightweight tray/menu bar item list."""
    mon = status["monitor"]
    tg = status["telegram"]
    ext = status.get("unattended_external") or {}
    q = status["queue"]
    startup = status["startup"]
    notif = bool(status["notifications_enabled"])

    status_text = f"Monitor: {_monitor_label(mon)}"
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
    if q.get("waiting_for_network"):
        queue_text += f", {q['waiting_for_network']} waiting for a connection"
    items: list[dict[str, Any]] = [
        {"id": "status_monitor", "label": status_text, "enabled": False},
        {"id": "status_telegram", "label": f"Telegram: {tg['label']}", "enabled": False},
    ]
    if tg.get("network") in {"unavailable", "uncertain"}:
        label = connectivity.NETWORK_LABELS[tg["network"]]
        items.append({"id": "status_network", "label": label, "enabled": False})
    items.append({"id": "status_external_ai", "label": ext_text, "enabled": False})
    for item in status.get("ai_providers") or []:
        if item["availability"] not in {"available", "unknown"}:
            reason = f" ({item['last_error_code']})" if item["last_error_code"] else ""
            label = f"{item['provider_id']}: {item['availability'].replace('_', ' ')}{reason}"
            items.append({"id": "status_ai_provider", "label": label, "enabled": False})
    items += [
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
        update_item(status.get("update") or {}),
        {"id": "quit", "label": "Quit AKB Tray", "enabled": True},
    ]
    if _import_gui() is not None:
        items.insert(
            -2, {"id": "import_export", "label": "Import saved videos...", "enabled": True}
        )
    return items


def update_item(update: dict[str, Any]) -> dict[str, Any]:
    if update.get("update_available"):
        return {
            "id": "open_update",
            "label": f"AKB {update['latest']} is available...",
            "enabled": True,
        }
    return {"id": "check_updates", "label": "Check for updates", "enabled": True}


def open_update(config: Config, config_file: Path) -> None:
    """Show the release where the owner can decide. Nothing is downloaded or installed here."""
    if (gui := _import_gui()) is not None:
        subprocess.Popen([str(gui), "--config", str(config_file), "--update"])
    else:
        import webbrowser

        webbrowser.open(updates.status(config)["release_url"])


def update_result(update: dict[str, Any]) -> tuple[str, str]:
    """Word the answer to a manual check."""
    if update["update_available"]:
        return (
            UPDATE_TITLE,
            f"AKB {update['latest']} is available. You have {update['installed']}.",
        )
    if update["error"]:
        return UPDATE_TITLE, "AKB could not check for updates. It will try again later."
    return UPDATE_TITLE, f"AKB {update['installed']} is up to date."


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
    if curr_tg != prev_tg and curr_tg == "disconnected":
        alerts.append((LOST_TITLE, LOST_MESSAGE))
    elif curr_tg != prev_tg and curr_tg == "connected":
        alerts.append((BACK_TITLE, "AKB has reconnected to Telegram."))
    elif curr_tg != prev_tg and curr_tg in {"cooldown", "error", "authentication_failed"}:
        alerts.append(
            (TELEGRAM_TITLE, f"Telegram receiver status: {current['telegram']['label']}.")
        )
    curr_up, prev_up = current.get("update") or {}, previous.get("update") or {}
    if curr_up.get("update_available") and curr_up["latest"] != prev_up.get("latest"):
        alerts.append(update_result(curr_up))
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
                "Daily external request allowance reached. Resets at UTC midnight.",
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


class AlertFilter:
    """Pass each kind of alert on at most once in a while, so that a weak connection stays quiet."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.shown: dict[str, float] = {}
        self.lost = False

    def check(
        self, previous: dict[str, Any] | None, current: dict[str, Any]
    ) -> tuple[str, str] | None:
        """Return one notification for everything new, or None."""
        now = self.clock()
        kept = []
        for title, message in detect_notifications(previous, current):
            if title == BACK_TITLE:
                # Only the end of a loss that was announced is news.
                if self.lost:
                    kept.append((title, message))
                self.lost = False
                continue
            if title in {LOST_TITLE, TELEGRAM_TITLE}:
                last = self.shown.get(title)
                if last is not None and now - last < ALERT_SECONDS:
                    continue
                self.shown[title] = now
                self.lost = self.lost or title == LOST_TITLE
            kept.append((title, message))
        if len(kept) > 1:
            return "AKB", " ".join(message for _, message in kept)
        return kept[0] if kept else None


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

    if action_id == "check_updates":
        found = updates.check(config)
        return {"action": action_id, "notify": update_result(found), "update": found}

    if action_id == "open_update":
        open_update(config, resolved_cfg)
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
