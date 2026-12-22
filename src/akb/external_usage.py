"""Count external AI requests once and keep them within the owner's daily allowance.

A queue job records its requests in job_dispatch_markers. Requests that belong to no job, from
'akb extract', 'akb reassess run', AKB Setup and 'akb providers test', are recorded in
external_requests. One count covers both. Media downloads and local models are never counted.
"""

import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

from akb.config import Config
from akb.storage import checkpointed, now, request_ledger

DAILY_LIMIT = "daily_request_limit_reached"
OPERATIONS = ("relevance", "synthesis", "vision", "reassessment", "test")
# The provider may have accepted a request that ended like this.
UNCERTAIN = frozenset({"timeout", "external_outcome_uncertain", "ambiguous_transport"})


class ExternalAllowanceReached(Exception):
    """Stop a direct run. This is no AKBError, so no step mistakes it for a provider failure."""

    code = DAILY_LIMIT


def day_window(stamp: str) -> tuple[str, str]:
    """Return the start of the UTC day of a timestamp and the start of the next one."""
    moment = datetime.fromisoformat(stamp)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    day = moment.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return day.strftime("%Y-%m-%dT%H:%M:%S"), (day + timedelta(days=1)).isoformat(
        timespec="seconds"
    )


def requests_since(
    conn: sqlite3.Connection | None, start: str, statuses: tuple[str, ...] = ()
) -> int:
    if conn is None or not checkpointed(conn):
        return 0
    # The worker writes external_<operation>. Older markers have the bare name.
    names = [*OPERATIONS, *(f"external_{name}" for name in OPERATIONS)]
    condition = (
        f"operation IN ({','.join('?' * len(names))}) "
        "AND provider_id NOT IN ('', 'ollama') AND created_at >= ?"
    )
    values = [*names, start]
    if statuses:
        condition += f" AND status IN ({','.join('?' * len(statuses))})"
        values += statuses
    tables = ["job_dispatch_markers"]
    if request_ledger(conn):
        tables.append("external_requests")
    return sum(
        conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {condition}", values).fetchone()[0]
        for table in tables
    )


def allowance(conn: sqlite3.Connection | None, config: Config, stamp: str | None = None) -> dict:
    """Report today's external requests. This applies to manual and automatic work alike."""
    start, reset = day_window(stamp or now())
    limit = int(config.providers.unattended_max_requests_per_day)
    used = requests_since(conn, start)
    return {
        "limit": limit,
        "used": used,
        "remaining": max(0, limit - used),
        "next_reset_at": reset,
    }


def reached_message(state: dict) -> str:
    return (
        f"Today's external AI allowance is used ({state['used']}/{state['limit']}). "
        f"It resets at {state['next_reset_at']}. The setting is "
        "providers.unattended_max_requests_per_day."
    )


class DirectRequests:
    """Admit and record the requests of a run that has no queue job.

    The check and the entry share one write transaction, so concurrent processes cannot both
    take the last request of the day.
    """

    def __init__(self, conn: sqlite3.Connection, config: Config, origin: str) -> None:
        self._conn = conn
        self._config = config
        self._origin = origin
        self._open: tuple[str, str, str, str] | None = None

    def begin(self, provider_id: str, operation: str, model: str) -> None:
        key, stamp = f"req-{uuid.uuid4().hex[:24]}", now()
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            state = allowance(self._conn, self._config, stamp)
            if state["remaining"] <= 0:
                raise ExternalAllowanceReached(reached_message(state))
            self._conn.execute(
                "INSERT INTO external_requests VALUES (?, ?, ?, ?, ?, 'dispatched', ?, ?)",
                (key, self._origin, operation, provider_id, (model or "")[:128], stamp, stamp),
            )
        self._open = (key, provider_id, operation, model)

    def retry(self) -> None:
        """A transport retry sends the request again, so it counts as another one."""
        if self._open is None:
            return
        _, provider_id, operation, model = self._open
        self._settle("uncertain")
        self.begin(provider_id, operation, model)

    def finish(self, error: BaseException | None) -> None:
        if error is None:
            self._settle("response_received")
        elif not isinstance(error, Exception) or getattr(error, "code", "") in UNCERTAIN:
            self._settle("uncertain")
        else:
            self._settle("failed")

    def _settle(self, status: str) -> None:
        if self._open is None:
            return
        with self._conn:
            self._conn.execute(
                "UPDATE external_requests SET status = ?, updated_at = ? WHERE id = ?",
                (status, now(), self._open[0]),
            )
        self._open = None
