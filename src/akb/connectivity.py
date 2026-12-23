"""Record when Telegram was last reached and say what that proves about the connection.

A running monitor only proves that a local process is alive. Everything here comes from requests that
were really made. The file holds times and codes, never message content, identifiers or tokens.
"""

import errno
import json
import os
import re
import socket
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from akb.errors import AKBError
from akb.paths import managed_child

FILE = "telegram.health.json"
# The request failed before Telegram answered, so nothing is known about the token or the bot.
UNREACHED = frozenset(
    {"telegram_unreachable", "telegram_unavailable", "telegram_incomplete_response"}
)
AUTHENTICATION = frozenset(
    {"telegram_authentication_failed", "telegram_forbidden", "telegram_invalid_identity"}
)
# A short interruption is only shown. A longer one is worth a notification.
LOST_SECONDS = 120
# The receiver reports at least this often, even during a cooldown.
WRITE_SECONDS = 15
STALE_SECONDS = 90
# A message counts as delayed when it waited at least this long because AKB was out of reach.
DELAY_SECONDS = 60
NOTICE_OUTAGE_SECONDS = 300
NOTICE_INTERVAL_SECONDS = 3600
OFFLINE_ERRORS = {
    errno.ENETDOWN,
    errno.ENETUNREACH,
    errno.EHOSTUNREACH,
    10050,
    10051,
    10065,
}
TELEGRAM_HOST = "api.telegram.org"
PROBE_SECONDS = 3
PROBE_INTERVAL = 30
PUBLISHERS = {"instagram": "www.instagram.com", "tiktok": "www.tiktok.com"}
PROVIDERS = {
    "claude": "api.anthropic.com",
    "anthropic": "api.anthropic.com",
    "openai": "api.openai.com",
    "codex": "api.openai.com",
    "gemini": "generativelanguage.googleapis.com",
    "google": "generativelanguage.googleapis.com",
}
NETWORK_CODES = frozenset(
    {"download_dns", "download_network", "download_read_timeout", "network_unavailable"}
)


def offline_error(error: BaseException) -> bool:
    """Report whether the computer itself had no usable route or name lookup."""
    return isinstance(error, socket.gaierror) or (
        isinstance(error, OSError)
        and (error.errno in OFFLINE_ERRORS or getattr(error, "winerror", None) in OFFLINE_ERRORS)
    )


def read(workspace: Path) -> dict:
    try:
        data = json.loads(managed_child(workspace, FILE).read_text(encoding="utf-8"))
    except (AKBError, OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write(workspace: Path, data: dict) -> None:
    """Replace the file atomically. Losing one observation is harmless, so errors are ignored."""
    try:
        target = managed_child(workspace, FILE)
        temporary = managed_child(workspace, f".{FILE}.{uuid.uuid4().hex}.tmp")
        try:
            temporary.write_text(json.dumps(data, ensure_ascii=True), encoding="utf-8")
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
    except (AKBError, OSError):
        pass


def number(data: dict, name: str) -> float | None:
    value = data.get(name)
    return float(value) if type(value) in {int, float} else None


def gap(data: dict, now: float) -> dict | None:
    """Describe the time since Telegram was last reached, if messages could have waited in it."""
    reached = number(data, "reached_at")
    if reached is None or now - reached < DELAY_SECONDS:
        return None
    interrupted = data.get("kind") == "connectivity" and number(data, "failing_since") is not None
    return {
        "from": reached,
        "to": now,
        "kind": "connectivity" if interrupted else "not_running",
    }


def reached(workspace: Path, now: float) -> None:
    """Record that Telegram answered a poll."""
    data = read(workspace)
    last = number(data, "reached_at")
    if not data.get("kind") and last is not None and 0 <= now - last < WRITE_SECONDS:
        return
    found = gap(data, now)
    write(
        workspace,
        {
            "schema_version": 1,
            "checked_at": now,
            "reached_at": now,
            "failing_since": None,
            "kind": "",
            "reason_code": "",
            "network": "available",
            "next_attempt_at": None,
            "last_gap": found or data.get("last_gap"),
            "noticed_at": data.get("noticed_at"),
            "notice": data.get("notice", ""),
            "unsent_gap": data.get("unsent_gap"),
        },
    )


def failed(workspace: Path, now: float, code: str, *, offline=False, retry_at=None, kind=""):
    """Record a request or a precondition that failed, without calling an outage anything else."""
    data = read(workspace)
    if not kind:
        kind = (
            "connectivity"
            if code in UNREACHED
            else "authentication"
            if code in AUTHENTICATION
            else "rate_limited"
            if code == "telegram_rate_limited"
            else "problem"
        )
    same = data.get("kind") == kind
    since = number(data, "failing_since") if same else None
    network = "available" if kind in {"authentication", "rate_limited"} else "uncertain"
    if kind == "local":
        network = data.get("network", "unknown")
    write(
        workspace,
        {
            **data,
            "schema_version": 1,
            "checked_at": now,
            "failing_since": now if since is None else since,
            "kind": kind,
            "reason_code": code,
            "network": "unavailable" if offline else network,
            "next_attempt_at": retry_at if retry_at not in {None, float("inf")} else None,
        },
    )


def alive(workspace: Path, now: float) -> None:
    """Record that the receiver still runs while it waits out a cooldown."""
    data = read(workspace)
    checked = number(data, "checked_at")
    if data and (checked is None or not 0 <= now - checked < WRITE_SECONDS):
        write(workspace, {**data, "checked_at": now})


def noticed(workspace: Path, at: float | None, outcome: str, unsent: dict | None = None) -> None:
    """Record a reconnection message as sent, uncertain or not_sent. Only the last is due again."""
    write(
        workspace,
        {**read(workspace), "noticed_at": at, "notice": outcome, "unsent_gap": unsent},
    )


def notice_due(data: dict, found: dict | None, now: float) -> bool:
    """Allow one reconnection message per hour, after an outage that a person would notice."""
    last = number(data, "noticed_at")
    return bool(
        found
        and found["kind"] == "connectivity"
        and found["to"] - found["from"] >= NOTICE_OUTAGE_SECONDS
        and (last is None or not 0 <= now - last < NOTICE_INTERVAL_SECONDS)
    )


def iso(value: float | None) -> str | None:
    if value is None:
        return None
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds")


def ago(value: float | None, now: float) -> str:
    if value is None:
        return "never"
    seconds = max(0, int(now - value))
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    if seconds < 172800:
        return f"{seconds // 3600} h {seconds % 3600 // 60} min ago"
    return f"{seconds // 86400} days ago"


def describe(workspace: Path, *, active: bool, now: float | None = None) -> dict:
    """Say whether Telegram is being polled, from recorded results and their age."""
    now = time.time() if now is None else now
    data = read(workspace)
    last, checked = number(data, "reached_at"), number(data, "checked_at")
    since, kind = number(data, "failing_since"), data.get("kind") or ""
    code = data.get("reason_code")
    code = code if isinstance(code, str) else ""
    seen = f"last reached {ago(last, now)}"
    network = data.get("network", "unknown")
    if not active:
        state, label, network = "not_polling", f"Not polling, monitor stopped ({seen})", "unknown"
    elif checked is None:
        state, label, network = "unconfirmed", "No poll confirmed yet", "unknown"
    elif now - checked > STALE_SECONDS or checked - now > STALE_SECONDS:
        state = "stale"
        label = f"Unknown, no recent report from the receiver ({seen})"
        network = "unknown"
    elif not kind:
        state, label = "connected", f"Connected ({seen})"
    elif kind == "connectivity":
        lost = since is not None and now - since >= LOST_SECONDS
        state = "disconnected" if lost else "reconnecting"
        label = f"{'Disconnected' if lost else 'Reconnecting'} ({seen})"
    elif kind == "authentication":
        state, label = "authentication_failed", f"Token or access refused ({code})"
    elif kind == "rate_limited":
        state, label = "cooldown", f"Cooldown ({code})"
    else:
        state, label = "error", f"Issue ({code})"
    return {
        "state": state,
        "label": label,
        "reason_code": code if active else "",
        "last_reached_at": iso(last),
        "last_checked_at": iso(checked),
        "failing_since": iso(since) if kind and active else None,
        "next_attempt_at": iso(number(data, "next_attempt_at")) if active else None,
        "reconnection_notice": data.get("notice") or None,
        "network": network,
    }


NETWORK_LABELS = {
    "available": "Internet: reachable",
    "unavailable": "Internet: unavailable on this computer",
    "uncertain": "Internet: uncertain, Telegram cannot be reached",
    "unknown": "Internet: not checked",
}


class Gate:
    """Hold network jobs back during an outage, so that waiting costs them no attempt.

    Nothing is probed while the connection works. After evidence of an outage, one connection is
    opened to a host that the job would contact anyway, without sending a request.
    """

    def __init__(self, *, connect=None, monotonic=time.monotonic, clock=time.time):
        self.connect = connect or self.open
        self.monotonic, self.clock = monotonic, clock
        self.suspect = False
        self.results: dict[str, tuple[float, bool]] = {}

    @staticmethod
    def open(host: str) -> None:
        with socket.create_connection((host, 443), timeout=PROBE_SECONDS):
            pass

    def suspected(self, workspace: Path) -> bool:
        data = read(workspace)
        checked = number(data, "checked_at")
        return self.suspect or bool(
            data.get("kind") == "connectivity"
            and checked is not None
            and abs(self.clock() - checked) <= STALE_SECONDS
        )

    def blocked(self, workspace: Path, entry: dict) -> bool:
        host = needed_host(entry)
        if host is None or not self.suspected(workspace):
            return False
        now = self.monotonic()
        checked, reachable = self.results.get(host, (None, True))
        if checked is None or now - checked >= PROBE_INTERVAL:
            try:
                self.connect(host)
                reachable = True
            except OSError:
                reachable = False
            self.results[host] = (now, reachable)
        if reachable:
            self.suspect = False
        return not reachable

    def observe(self, code: str) -> None:
        """Remember that a job just failed because of the connection."""
        if code in NETWORK_CODES:
            self.suspect = True
            self.results.clear()


def confirmed_outage(workspace: Path, host: str | None, *, now: float | None = None) -> bool:
    """Report whether this computer is offline, as opposed to one host that does not answer.

    The host must be out of reach now. Where Telegram is in use, it must be out of reach as well.
    Otherwise only a missing route or name lookup counts.
    """
    now = time.time() if now is None else now
    checked = number(read(workspace), "checked_at")
    telegram = checked is not None and abs(now - checked) <= STALE_SECONDS
    hosts = [name for name in (host, TELEGRAM_HOST if telegram else None) if name]
    local = False
    for name in hosts:
        try:
            Gate.open(name)
        except OSError as error:
            local = local or offline_error(error)
        else:
            return False
    return len(hosts) > 1 or local


def source_host(source_id: str) -> str | None:
    return PUBLISHERS.get(source_id.partition("-")[0])


def needed_host(entry: dict) -> str | None:
    """Name one host that the next network step of a job needs."""
    providers = None
    for operation in entry.get("potential_external_operations", []):
        name = operation.partition(":")[2]
        if operation.startswith("media_acquisition:"):
            return PUBLISHERS.get(name)
        family = re.split(r"[-_]", name)[0]
        providers = providers or PROVIDERS.get(family)
    return providers


def provider_status(conn: sqlite3.Connection | None) -> list[dict]:
    """Return what AKB last observed of each AI provider, apart from the connection state."""
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """SELECT provider_id, availability, last_error_code, last_success_at,
            last_failure_at, cooldown_until, owner_action_required FROM provider_runtime_state
            WHERE scope_key = 'default' ORDER BY provider_id"""
        ).fetchall()
    except sqlite3.Error:
        return []
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return [
        {
            **dict(row),
            "owner_action_required": bool(row["owner_action_required"]),
            "held": bool(row["owner_action_required"]) or (row["cooldown_until"] or "") > now,
        }
        for row in rows
    ]
