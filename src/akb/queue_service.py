"""Durable SQLite-backed processing job queue, state machine, and atomic lease contract."""

from __future__ import annotations

import hashlib
import re
import sqlite3
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Any

from akb.config import Config
from akb.errors import RequestError
from akb.intelligence.providers import intelligence_mode
from akb.storage import agent_execution_enabled, checkpointed, json_text, now, queued

JOB_STATES = (
    "queued",
    "deferred",
    "running",
    "paused",
    "retry_wait",
    "blocked",
    "completed",
    "failed",
    "canceled",
)
ACTIVE_STATES = frozenset({"queued", "deferred", "running", "paused", "retry_wait", "blocked"})
CLAIMABLE_STATES = frozenset({"queued", "deferred", "retry_wait"})
RETRYABLE_STATES = frozenset({"failed", "canceled", "retry_wait", "blocked"})
TERMINAL_STATES = frozenset({"completed"})
JOB_TYPES = frozenset({"extract", "reprocess", "ingest_file", "reassess"})
RECONCILIATION_REASONS = frozenset(
    {
        "lease_expired_reconciliation_required",
        "external_outcome_uncertain",
        "cancellation_unconfirmed",
    }
)

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"running", "paused", "deferred", "blocked", "canceled"}),
    "deferred": frozenset({"queued", "running", "paused", "blocked", "canceled"}),
    "running": frozenset({"completed", "retry_wait", "blocked", "failed", "canceled"}),
    "paused": frozenset({"queued", "canceled"}),
    "retry_wait": frozenset({"queued", "running", "paused", "blocked", "canceled"}),
    "blocked": frozenset({"queued", "paused", "canceled"}),
    "failed": frozenset({"queued"}),
    "canceled": frozenset({"queued"}),
    "completed": frozenset(),
}

_SECRET_PATTERN = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{8,}|AIza[0-9A-Za-z_-]{16,}|Bearer\s+[A-Za-z0-9._-]+|ghp_[A-Za-z0-9]{16,})",
    re.I,
)
# Inbox metadata uses the narrower pattern. The Discord pattern stays after Discord capture was
# retired, because historical records can still contain its bot tokens and webhook addresses.
_DISCORD_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_-])(?:(?:https?://)?(?:[a-z]+\.)?discord(?:app)?\.com/api/(?:v\d+/)?webhooks/[^\s\"'<>]+"
    r"|\bBot\s+[A-Za-z0-9._-]{40,}"
    r"|[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{27,})",
    re.I,
)
_TELEGRAM_PATTERN = re.compile(
    r"(?:\b(?:https?://)?api\.telegram\.org/(?:file/)?bot[^\s\"'<>]+"
    r"|(?<![0-9])[0-9]{1,16}(?::|%3a)[A-Za-z0-9_-]{30,128})",
    re.I,
)


def redact(text: str) -> str:
    text = _TELEGRAM_PATTERN.sub("[redacted]", text)
    return _SECRET_PATTERN.sub("[redacted]", _DISCORD_PATTERN.sub("[redacted]", text))


def sanitize_metadata(value: str, *, max_len: int = 240) -> str:
    """Bound a submitted title, note or reference and remove unmistakable API keys."""
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or "")).strip()
    return _SECRET_PATTERN.sub("[redacted]", cleaned)[:max_len]


def sanitize_error(message: str, *, max_len: int = 240) -> str:
    """Strip control characters, potential credential patterns, and bound persisted error text."""
    return redact(re.sub(r"[\x00-\x1f\x7f]+", " ", str(message or "")).strip())[:max_len]


def require_queue_schema(conn: sqlite3.Connection | None) -> sqlite3.Connection:
    if conn is None:
        raise RequestError(
            "Workspace database does not exist yet. Submit an item or initialize the workspace first.",
            "workspace_unavailable",
        )
    if not queued(conn):
        raise RequestError(
            "Workspace database requires schema migration (v5) for inbox and queue persistence. "
            "Run a writable inbox or queue command to upgrade additively.",
            "migration_required",
        )
    return conn


def config_routing_fingerprint(config: Config) -> str:
    """Non-secret fingerprint of effective intelligence mode and routing (zero credentials)."""
    mode = intelligence_mode(config)
    basis = json_text(
        {
            "mode": mode["mode"],
            "operations": mode["operations"],
            "fallback": mode["fallback"],
            "vision": config.intelligence.vision,
        }
    )
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]


def _utc_after(seconds: int, *, base: str | None = None) -> str:
    if base:
        dt = datetime.fromisoformat(base.replace("Z", "+00:00")).astimezone(timezone.utc)
    else:
        dt = datetime.now(timezone.utc)
    return (dt + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def _row_to_job(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "source_id": row["source_id"],
        "submission_id": row["submission_id"],
        "job_type": row["job_type"],
        "requested_operation": row["requested_operation"],
        "state": row["state"],
        "priority": row["priority"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "eligible_at": row["eligible_at"],
        "attempts": row["attempts"],
        "max_attempts": row["max_attempts"],
        "last_error_code": row["last_error_code"],
        "last_error_summary": row["last_error_summary"],
        "blocked_reason": row["blocked_reason"],
        "cancel_requested": bool(row["cancel_requested"]),
        "owner_id": row["owner_id"],
        "lease_expires_at": row["lease_expires_at"],
        "config_fingerprint": row["config_fingerprint"],
        "outcome_summary": row["outcome_summary"],
    }


def _row_to_attempt(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "job_id": row["job_id"],
        "attempt_number": row["attempt_number"],
        "owner_id": row["owner_id"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "outcome": row["outcome"],
        "error_code": row["error_code"],
        "error_summary": row["error_summary"],
    }


def _validate_priority(priority: int) -> int:
    if isinstance(priority, bool) or not isinstance(priority, int) or not 0 <= priority <= 100:
        raise RequestError("Priority must be an integer between 0 and 100.", "invalid_request")
    return priority


# A job in these outcomes ran to its end without settling the source. Its state is completed,
# because the attempt finished, but the source still needs work and a new job may supply it.
UNRESOLVED_OUTCOMES = ("needs_review", "incomplete")


def _find_completed_source_job(
    db: sqlite3.Connection, source_id: str, job_type: str
) -> sqlite3.Row | None:
    """Return the latest job that settled this source, or None if no job has settled it yet."""
    if job_type == "reprocess":
        return None
    marks = ", ".join("?" for _ in UNRESOLVED_OUTCOMES)
    return db.execute(
        f"""SELECT * FROM processing_jobs
        WHERE source_id = ? AND job_type = ? AND state = 'completed'
          AND outcome_summary NOT IN ({marks})
        ORDER BY updated_at DESC, id DESC LIMIT 1""",
        (source_id, job_type, *UNRESOLVED_OUTCOMES),
    ).fetchone()


def _source_has_completed_knowledge(db: sqlite3.Connection, source_id: str) -> bool:
    row = db.execute(
        "SELECT 1 FROM records WHERE source_id = ? AND status = 'complete' LIMIT 1",
        (source_id,),
    ).fetchone()
    return row is not None


def attempt_limit_error(job_id: str) -> RequestError:
    return RequestError(
        f"Job '{job_id}' has used all of its allowed attempts. The owner can review it with "
        f"'akb queue attempts {job_id}' and decide whether to retry.",
        "attempt_limit_reached",
    )


def _require_remaining_attempts(db: sqlite3.Connection, source_id: str, job_type: str) -> None:
    """Explicit reprocessing and reassessment are separate permissions and new work."""
    if job_type not in {"extract", "ingest_file"}:
        return
    row = db.execute(
        """SELECT id, state, attempts, max_attempts FROM processing_jobs
        WHERE source_id = ? AND job_type = ? ORDER BY created_at DESC, rowid DESC LIMIT 1""",
        (source_id, job_type),
    ).fetchone()
    if row and row["state"] in {"failed", "canceled"} and row["attempts"] >= row["max_attempts"]:
        raise attempt_limit_error(row["id"])


def _enqueue_job_in_tx(
    db: sqlite3.Connection,
    config: Config,
    source_id: str,
    *,
    submission_id: str = "",
    job_type: str = "extract",
    requested_operation: str = "extract",
    priority: int | None = None,
    max_attempts: int | None = None,
    eligible_at: str | None = None,
    agent: bool = False,
) -> dict[str, Any]:
    """Enqueue or reuse a durable job inside the caller's active SQLite transaction.

    An agent cannot raise an existing job's priority by submitting it again, or replace a job
    that used all of its attempts with a fresh one.
    """
    if job_type not in JOB_TYPES:
        raise RequestError(f"Unsupported job type '{job_type}'.", "invalid_request")
    prio = _validate_priority(config.inbox.default_priority if priority is None else priority)
    attempts_cap = config.inbox.default_max_attempts if max_attempts is None else max_attempts
    if (
        isinstance(attempts_cap, bool)
        or not isinstance(attempts_cap, int)
        or not 1 <= attempts_cap <= 10
    ):
        raise RequestError("max_attempts must be between 1 and 10.", "invalid_request")
    stamp = now()
    eligible = eligible_at or stamp
    initial_state = "deferred" if eligible > stamp else "queued"
    fp = config_routing_fingerprint(config)

    existing = db.execute(
        """SELECT * FROM processing_jobs
        WHERE source_id = ? AND job_type = ?
          AND state IN ('queued','deferred','running','paused','retry_wait','blocked')""",
        (source_id, job_type),
    ).fetchone()
    if existing is not None:
        if not agent and prio > existing["priority"]:
            db.execute(
                "UPDATE processing_jobs SET priority = ?, updated_at = ? WHERE id = ?",
                (prio, stamp, existing["id"]),
            )
            existing = db.execute(
                "SELECT * FROM processing_jobs WHERE id = ?", (existing["id"],)
            ).fetchone()
        return {"dry_run": False, "action": "reused_active_job", "job": _row_to_job(existing)}

    if job_type in {"extract", "ingest_file"}:
        completed_job = _find_completed_source_job(db, source_id, job_type)
        if completed_job is not None or _source_has_completed_knowledge(db, source_id):
            return {
                "dry_run": False,
                "action": "already_completed",
                "job": _row_to_job(completed_job) if completed_job is not None else None,
            }

    require_source_reconciled(db, source_id)
    if agent:
        _require_remaining_attempts(db, source_id, job_type)
    job_id = f"job-{uuid.uuid4().hex[:24]}"
    try:
        db.execute(
            """INSERT INTO processing_jobs (
                id, source_id, submission_id, job_type, requested_operation,
                state, priority, created_at, updated_at, eligible_at,
                attempts, max_attempts, config_fingerprint
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)""",
            (
                job_id,
                source_id,
                submission_id,
                job_type,
                requested_operation,
                initial_state,
                prio,
                stamp,
                stamp,
                eligible,
                attempts_cap,
                fp,
            ),
        )
    except sqlite3.IntegrityError:
        raise RequestError(
            f"Another active job already exists for source '{source_id}' ({job_type}).",
            "duplicate_active_job",
        ) from None
    row = db.execute("SELECT * FROM processing_jobs WHERE id = ?", (job_id,)).fetchone()
    return {"dry_run": False, "action": "created_job", "job": _row_to_job(row)}


def enqueue_job(
    conn: sqlite3.Connection | None,
    config: Config,
    source_id: str,
    *,
    submission_id: str = "",
    job_type: str = "extract",
    requested_operation: str = "extract",
    priority: int | None = None,
    max_attempts: int | None = None,
    eligible_at: str | None = None,
    dry_run: bool = False,
    agent: bool = False,
) -> dict[str, Any]:
    """Atomically enqueue a durable job or reuse an existing active job for (source_id, job_type)."""
    if job_type not in JOB_TYPES:
        raise RequestError(f"Unsupported job type '{job_type}'.", "invalid_request")
    prio = _validate_priority(config.inbox.default_priority if priority is None else priority)
    attempts_cap = config.inbox.default_max_attempts if max_attempts is None else max_attempts
    if (
        isinstance(attempts_cap, bool)
        or not isinstance(attempts_cap, int)
        or not 1 <= attempts_cap <= 10
    ):
        raise RequestError("max_attempts must be between 1 and 10.", "invalid_request")
    stamp = now()
    eligible = eligible_at or stamp
    initial_state = "deferred" if eligible > stamp else "queued"
    fp = config_routing_fingerprint(config)

    if dry_run:
        existing = None
        completed_job = None
        has_completed = False
        if conn is not None and queued(conn):
            existing = conn.execute(
                """SELECT * FROM processing_jobs
                WHERE source_id = ? AND job_type = ?
                  AND state IN ('queued','deferred','running','paused','retry_wait','blocked')""",
                (source_id, job_type),
            ).fetchone()
            if existing is None and job_type in {"extract", "ingest_file"}:
                completed_job = _find_completed_source_job(conn, source_id, job_type)
                has_completed = completed_job is not None or _source_has_completed_knowledge(
                    conn, source_id
                )
        if existing is not None:
            return {
                "dry_run": True,
                "action": "would_reuse_active_job",
                "job": _row_to_job(existing),
            }
        if has_completed:
            return {
                "dry_run": True,
                "action": "already_completed",
                "job": _row_to_job(completed_job) if completed_job is not None else None,
            }
        require_source_reconciled(conn, source_id)
        if agent and conn is not None and queued(conn):
            _require_remaining_attempts(conn, source_id, job_type)
        return {
            "dry_run": True,
            "action": "would_create_job",
            "job": {
                "id": None,
                "source_id": source_id,
                "submission_id": submission_id,
                "job_type": job_type,
                "requested_operation": requested_operation,
                "state": initial_state,
                "priority": prio,
                "eligible_at": eligible,
                "max_attempts": attempts_cap,
                "config_fingerprint": fp,
            },
        }

    db = require_queue_schema(conn)
    try:
        db.execute("BEGIN IMMEDIATE")
        result = _enqueue_job_in_tx(
            db,
            config,
            source_id,
            submission_id=submission_id,
            job_type=job_type,
            requested_operation=requested_operation,
            priority=prio,
            max_attempts=attempts_cap,
            eligible_at=eligible,
            agent=agent,
        )
        db.execute("COMMIT")
        return result
    except sqlite3.OperationalError as exc:
        if db.in_transaction:
            db.execute("ROLLBACK")
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            raise RequestError("Database is busy; retry shortly.", "database_busy") from None
        raise
    except Exception:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise


def list_jobs(
    conn: sqlite3.Connection | None,
    *,
    state: str | None = None,
    source_id: str | None = None,
    job_type: str | None = None,
    min_priority: int | None = None,
    max_priority: int | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    db = require_queue_schema(conn)
    if state is not None and state not in JOB_STATES:
        raise RequestError(f"Unknown job state '{state}'.", "invalid_request")
    if job_type is not None and job_type not in JOB_TYPES:
        raise RequestError(f"Unknown job type '{job_type}'.", "invalid_request")
    if not 1 <= limit <= 500 or offset < 0:
        raise RequestError("limit must be 1..500 and offset >= 0.", "invalid_request")

    clauses: list[str] = []
    params: list[Any] = []
    if state:
        clauses.append("state = ?")
        params.append(state)
    if source_id:
        clauses.append("source_id = ?")
        params.append(source_id)
    if job_type:
        clauses.append("job_type = ?")
        params.append(job_type)
    if min_priority is not None:
        clauses.append("priority >= ?")
        params.append(_validate_priority(min_priority))
    if max_priority is not None:
        clauses.append("priority <= ?")
        params.append(_validate_priority(max_priority))
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    total = db.execute(f"SELECT COUNT(*) FROM processing_jobs{where}", params).fetchone()[0]
    rows = db.execute(
        f"""SELECT * FROM processing_jobs{where}
        ORDER BY priority DESC, eligible_at ASC, created_at ASC, id ASC
        LIMIT ? OFFSET ?""",
        [*params, limit, offset],
    ).fetchall()
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "jobs": [_row_to_job(r) for r in rows],
    }


def get_job(conn: sqlite3.Connection | None, job_id: str) -> dict[str, Any]:
    db = require_queue_schema(conn)
    row = db.execute("SELECT * FROM processing_jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        raise RequestError(f"Processing job '{job_id}' was not found.", "not_found")
    return _row_to_job(row)


def job_attempts(
    conn: sqlite3.Connection | None, job_id: str, *, limit: int = -1, offset: int = 0
) -> dict[str, Any]:
    db = require_queue_schema(conn)
    job = get_job(db, job_id)
    rows = db.execute(
        "SELECT * FROM processing_attempts WHERE job_id = ? ORDER BY attempt_number DESC LIMIT ? OFFSET ?",
        (job_id, limit, offset),
    ).fetchall()
    return {"job_id": job["id"], "attempts": [_row_to_attempt(r) for r in rows]}


def queue_status(conn: sqlite3.Connection | None) -> dict[str, Any]:
    db = require_queue_schema(conn)
    counts = {s: 0 for s in JOB_STATES}
    for row in db.execute("SELECT state, COUNT(*) AS n FROM processing_jobs GROUP BY state"):
        counts[row["state"]] = row["n"]
    total = sum(counts.values())
    active = sum(counts[s] for s in ACTIVE_STATES)
    now_iso = now()
    eligible_now = db.execute(
        """SELECT COUNT(*) FROM processing_jobs
        WHERE state IN ('queued','deferred','retry_wait') AND eligible_at <= ?""",
        (now_iso,),
    ).fetchone()[0]
    expired_leases = db.execute(
        """SELECT COUNT(*) FROM processing_jobs
        WHERE state = 'running' AND lease_expires_at != '' AND lease_expires_at <= ?""",
        (now_iso,),
    ).fetchone()[0]
    reconciliation_required = db.execute(
        f"SELECT COUNT(*) FROM processing_jobs AS job WHERE {_reconciliation_sql(db, 'job')}"
    ).fetchone()[0]
    return {
        "total": total,
        "active": active,
        "eligible_now": eligible_now,
        "expired_leases": expired_leases,
        "reconciliation_required": reconciliation_required,
        "by_state": counts,
    }


Guard = Callable[[sqlite3.Connection, dict[str, Any]], None]


def _atomic_change(action):
    """Serialize state checks and writes with claims from other connections.

    An optional guard sees the current job inside the same transaction, so a caller with
    narrower authority than the owner can refuse a change without acting on a stale read.
    """

    @wraps(action)
    def run(conn, job_id, *args, dry_run=False, guard: Guard | None = None, **kwargs):
        db = require_queue_schema(conn)

        def change():
            if guard is not None:
                guard(db, get_job(db, job_id))
            return action(db, job_id, *args, dry_run=dry_run, **kwargs)

        if dry_run or db.in_transaction:
            return change()
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                return change()
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                raise RequestError("Database is busy; retry shortly.", "database_busy") from None
            raise

    return run


@_atomic_change
def set_priority(
    conn: sqlite3.Connection | None, job_id: str, priority: int, *, dry_run: bool = False
) -> dict[str, Any]:
    db = require_queue_schema(conn)
    prio = _validate_priority(priority)
    job = get_job(db, job_id)
    if job["state"] in TERMINAL_STATES:
        raise RequestError(
            f"Cannot change priority of terminal job '{job_id}' ({job['state']}).",
            "invalid_state_transition",
        )
    if dry_run:
        return {
            "dry_run": True,
            "job_id": job_id,
            "previous_priority": job["priority"],
            "new_priority": prio,
        }
    db.execute(
        "UPDATE processing_jobs SET priority = ?, updated_at = ? WHERE id = ?",
        (prio, now(), job_id),
    )
    return {"dry_run": False, "job": get_job(db, job_id)}


def _transition(
    conn: sqlite3.Connection | None,
    job_id: str,
    target_state: str,
    *,
    dry_run: bool = False,
    clear_error: bool = False,
    reset_eligible: bool = False,
) -> dict[str, Any]:
    db = require_queue_schema(conn)
    job = get_job(db, job_id)
    current = job["state"]
    if target_state not in ALLOWED_TRANSITIONS.get(current, frozenset()):
        raise RequestError(
            f"Invalid state transition for job '{job_id}': '{current}' -> '{target_state}'.",
            "invalid_state_transition",
        )
    if target_state == "queued":
        require_source_reconciled(db, job["source_id"])
    if target_state in ACTIVE_STATES and current not in ACTIVE_STATES:
        conflict = db.execute(
            """SELECT id FROM processing_jobs
            WHERE source_id = ? AND job_type = ? AND id != ?
              AND state IN ('queued','deferred','running','paused','retry_wait','blocked')""",
            (job["source_id"], job["job_type"], job_id),
        ).fetchone()
        if conflict is not None:
            raise RequestError(
                f"Another active job ('{conflict['id']}') already exists for source "
                f"'{job['source_id']}' ({job['job_type']}).",
                "duplicate_active_job",
            )
    if dry_run:
        return {
            "dry_run": True,
            "job_id": job_id,
            "previous_state": current,
            "new_state": target_state,
        }
    stamp = now()
    sets = ["state = ?", "updated_at = ?"]
    params: list[Any] = [target_state, stamp]
    if clear_error:
        sets.extend(["last_error_code = ''", "last_error_summary = ''", "blocked_reason = ''"])
    if reset_eligible:
        sets.append("eligible_at = ?")
        params.append(stamp)
    if target_state in {"queued", "paused", "canceled"}:
        sets.extend(["owner_id = ''", "lease_token = ''", "lease_expires_at = ''"])
    params.append(job_id)
    try:
        db.execute(f"UPDATE processing_jobs SET {', '.join(sets)} WHERE id = ?", params)
    except sqlite3.IntegrityError:
        raise RequestError(
            f"Another active job already exists for source '{job['source_id']}' ({job['job_type']}).",
            "duplicate_active_job",
        ) from None
    return {"dry_run": False, "job": get_job(db, job_id)}


@_atomic_change
def pause_job(conn: sqlite3.Connection | None, job_id: str, *, dry_run: bool = False) -> dict:
    return _transition(conn, job_id, "paused", dry_run=dry_run)


@_atomic_change
def resume_job(
    conn: sqlite3.Connection | None,
    job_id: str,
    *,
    dry_run: bool = False,
    keep_eligibility: bool = False,
) -> dict:
    """Return a paused job to the queue. keep_eligibility preserves a pending backoff."""
    db = require_queue_schema(conn)
    job = get_job(db, job_id)
    if job["state"] != "paused":
        raise RequestError(
            f"Only paused jobs can be resumed (job '{job_id}' is '{job['state']}').",
            "invalid_state_transition",
        )
    waiting = keep_eligibility and job["eligible_at"] > now()
    return _transition(db, job_id, "queued", dry_run=dry_run, reset_eligible=not waiting)


@_atomic_change
def cancel_job(conn: sqlite3.Connection | None, job_id: str, *, dry_run: bool = False) -> dict:
    db = require_queue_schema(conn)
    job = get_job(db, job_id)
    if job["state"] in TERMINAL_STATES or job["state"] == "canceled":
        raise RequestError(
            f"Job '{job_id}' is already '{job['state']}' and cannot be canceled.",
            "invalid_state_transition",
        )
    if job["state"] == "running":
        if dry_run:
            return {
                "dry_run": True,
                "job_id": job_id,
                "previous_state": "running",
                "action": "would_request_cancel",
            }
        db.execute(
            "UPDATE processing_jobs SET cancel_requested = 1, updated_at = ? WHERE id = ?",
            (now(), job_id),
        )
        return {"dry_run": False, "action": "cancel_requested", "job": get_job(db, job_id)}
    result = _transition(db, job_id, "canceled", dry_run=dry_run)
    if not dry_run and agent_execution_enabled(db):
        db.execute(
            "UPDATE agent_execution_grants SET state = 'finished', outcome = 'canceled' "
            "WHERE job_id = ? AND state = 'pending'",
            (job_id,),
        )
    return result


@_atomic_change
def retry_job(conn: sqlite3.Connection | None, job_id: str, *, dry_run: bool = False) -> dict:
    """Explicitly re-queue a failed, canceled, retry_wait, or blocked job (never grants new auth)."""
    db = require_queue_schema(conn)
    job = get_job(db, job_id)
    if needs_reconciliation(db, job):
        raise RequestError(
            f"Job '{job_id}' requires explicit reconciliation ({job['blocked_reason']}) "
            "before retry. Run 'akb queue reconcile <job-id>' first.",
            "reconciliation_required",
        )
    if job["state"] not in RETRYABLE_STATES:
        raise RequestError(
            f"Retry is not permitted for job '{job_id}' in state '{job['state']}'.",
            "retry_not_permitted",
        )
    return _transition(db, job_id, "queued", dry_run=dry_run, clear_error=True, reset_eligible=True)


_UNRESOLVED_DISPATCH = "(status = 'dispatched' OR quota_uncertain = 1)"


def has_unresolved_dispatch(conn: sqlite3.Connection | None, job_id: str) -> bool:
    if not checkpointed(conn):
        return False
    return (
        conn.execute(
            f"SELECT 1 FROM job_dispatch_markers WHERE job_id = ? AND {_UNRESOLVED_DISPATCH}",
            (job_id,),
        ).fetchone()
        is not None
    )


def needs_reconciliation(conn: sqlite3.Connection | None, job: dict[str, Any]) -> bool:
    """Report uncertainty that only an owner can settle.

    The recorded reason outlives a later pause or cancellation. Only reconciliation clears it.
    """
    return job["state"] != "running" and (
        job["blocked_reason"] in RECONCILIATION_REASONS or has_unresolved_dispatch(conn, job["id"])
    )


def _reconciliation_sql(conn: sqlite3.Connection, job: str) -> str:
    """The same rule as needs_reconciliation for the aliased job row."""
    reasons = ", ".join(f"'{code}'" for code in sorted(RECONCILIATION_REASONS))
    dispatch = (
        f"""OR EXISTS (SELECT 1 FROM job_dispatch_markers
            WHERE job_id = {job}.id AND {_UNRESOLVED_DISPATCH})"""
        if checkpointed(conn)
        else ""
    )
    return f"({job}.state != 'running' AND ({job}.blocked_reason IN ({reasons}) {dispatch}))"


def held_sources(conn: sqlite3.Connection | None, *, processor_locked: bool = False) -> set[str]:
    """Return every source that unreconciled_job would hold, with one query."""
    if not queued(conn):
        return set()
    interrupted = "OR job.state = 'running'" if processor_locked else ""
    rows = conn.execute(
        f"""SELECT DISTINCT job.source_id FROM processing_jobs AS job
        WHERE {_reconciliation_sql(conn, "job")} {interrupted}"""
    )
    return {row["source_id"] for row in rows}


def unreconciled_job(
    conn: sqlite3.Connection | None, source_id: str, *, processor_locked: bool = False
) -> str | None:
    """Return one job whose uncertain outcome blocks further processing of this source.

    A caller that holds the processor lock knows that no worker is active. A job that still
    says it is running was interrupted, so its outcome is uncertain as well.
    """
    if not queued(conn):
        return None
    interrupted = "OR previous.state = 'running'" if processor_locked else ""
    row = conn.execute(
        f"""SELECT previous.id FROM processing_jobs AS previous
        WHERE previous.source_id = ?
          AND ({_reconciliation_sql(conn, "previous")} {interrupted})
        ORDER BY previous.updated_at DESC, previous.id LIMIT 1""",
        (source_id,),
    ).fetchone()
    return row["id"] if row is not None else None


def require_source_reconciled(
    conn: sqlite3.Connection | None, source_id: str, *, processor_locked: bool = False
) -> None:
    blocker = unreconciled_job(conn, source_id, processor_locked=processor_locked)
    if blocker is not None:
        origin = (
            "An external request may have completed or may still run."
            if has_unresolved_dispatch(conn, blocker)
            else "Its worker stopped before it recorded a result."
        )
        raise RequestError(
            f"Job '{blocker}' for this source has an uncertain outcome. {origin} The owner must "
            f"run 'akb queue reconcile {blocker}' before processing can continue.",
            "reconciliation_required",
        )


def reconcile_job(
    conn: sqlite3.Connection | None,
    job_id: str,
    *,
    resolution: str = "requeue",
    confirm_stopped: bool = False,
    note: str = "",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Inspect and explicitly reconcile a blocked/uncertain job after verifying prior execution."""
    db = require_queue_schema(conn)
    if resolution not in {"requeue", "fail", "cancel"}:
        raise RequestError("Resolution must be one of: requeue, fail, cancel.", "invalid_request")
    job = get_job(db, job_id)
    needs_recon = (
        job["state"] == "running"
        and bool(job["lease_expires_at"])
        and job["lease_expires_at"] <= now()
    ) or needs_reconciliation(db, job)
    if not needs_recon:
        raise RequestError(
            f"Job '{job_id}' (state='{job['state']}', blocked_reason='{job['blocked_reason']}') "
            "does not require lease/execution reconciliation."
            + (
                f" Its lease ends at {job['lease_expires_at']}."
                if job["state"] == "running"
                else ""
            ),
            "reconciliation_not_required",
        )
    uncertain_dispatches: list[dict[str, Any]] = []
    checkpoints: list[dict[str, Any]] = []
    if checkpointed(db):
        uncertain_dispatches = [
            dict(r)
            for r in db.execute(
                f"""SELECT id, attempt_id, operation, provider_id, model_id, status, quota_uncertain, created_at
                FROM job_dispatch_markers
                WHERE job_id = ? AND {_UNRESOLVED_DISPATCH}
                ORDER BY created_at DESC""",
                (job_id,),
            ).fetchall()
        ]
        checkpoints = [
            dict(r)
            for r in db.execute(
                """SELECT stage, status, artifact_path, completed_at, error_code
                FROM job_checkpoints WHERE job_id = ? ORDER BY completed_at ASC""",
                (job_id,),
            ).fetchall()
        ]
    warnings: list[str] = [
        "AKB cannot programmatically prove an external process or remote request stopped."
    ]
    if uncertain_dispatches:
        warnings.append(
            f"{len(uncertain_dispatches)} external operation dispatch marker(s) have uncertain "
            "completion or quota consumption."
        )
    diagnosis = {
        "job_id": job_id,
        "source_id": job["source_id"],
        "previous_state": job["state"],
        "blocked_reason": job["blocked_reason"],
        "execution_status": "unknown_external_process",
        "proposed_resolution": resolution,
        "uncertain_external_dispatches": uncertain_dispatches,
        "checkpoints": checkpoints,
        "warnings": warnings,
    }
    if dry_run:
        return {"dry_run": True, **diagnosis}
    if not confirm_stopped:
        raise RequestError(
            "Explicit owner confirmation (--confirm-stopped) is required to reconcile a job "
            "whose previous execution cannot be programmatically proven stopped.",
            "reconciliation_confirmation_required",
        )
    target_state = {"requeue": "queued", "fail": "failed", "cancel": "canceled"}[resolution]
    stamp = now()
    summary = sanitize_error(f"Reconciled ({resolution})" + (f": {note}" if note.strip() else ""))
    try:
        db.execute("BEGIN IMMEDIATE")
        current = get_job(db, job_id)
        if current != job:
            raise RequestError("Job changed during reconciliation.", "reconciliation_conflict")
        if job["state"] == "running":
            reclaim_expired_leases(db, now_iso=stamp)
        if checkpointed(db):
            db.execute(
                f"""UPDATE job_dispatch_markers
                SET status = 'uncertain', quota_uncertain = 0, updated_at = ?
                WHERE job_id = ? AND {_UNRESOLVED_DISPATCH}""",
                (stamp, job_id),
            )
        db.execute(
            """UPDATE processing_jobs
            SET state = ?, updated_at = ?, eligible_at = ?,
                owner_id = '', lease_token = '', lease_expires_at = '',
                cancel_requested = 0, blocked_reason = '',
                last_error_code = ?, last_error_summary = ?
            WHERE id = ?""",
            (
                target_state,
                stamp,
                stamp,
                "" if target_state == "queued" else "reconciled",
                "" if target_state == "queued" else summary,
                job_id,
            ),
        )
        db.execute("COMMIT")
    except sqlite3.IntegrityError:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise RequestError(
            f"Another active job already exists for source '{job['source_id']}' ({job['job_type']}).",
            "duplicate_active_job",
        ) from None
    except Exception:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
    return {"dry_run": False, **diagnosis, "job": get_job(db, job_id)}


def verify_active_ownership(
    conn: sqlite3.Connection | None,
    job_id: str,
    owner_id: str,
    lease_token: str,
    *,
    now_iso: str | None = None,
    check_cancel: bool = True,
) -> dict[str, Any]:
    """Fencing check verifying this worker still holds a valid non-expired lease (and no cancel)."""
    db = require_queue_schema(conn)
    stamp = now_iso or now()
    row = db.execute("SELECT * FROM processing_jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        raise RequestError(f"Processing job '{job_id}' was not found.", "not_found")
    if (
        row["state"] != "running"
        or row["owner_id"] != owner_id
        or row["lease_token"] != lease_token
    ):
        raise RequestError(
            f"Ownership lost for job '{job_id}'; publication fenced.", "job_ownership_mismatch"
        )
    if row["lease_expires_at"] and row["lease_expires_at"] <= stamp:
        raise RequestError(
            f"Worker lease expired for job '{job_id}'; publication fenced.",
            "job_ownership_mismatch",
        )
    if check_cancel and bool(row["cancel_requested"]):
        raise RequestError(
            f"Cancellation requested for job '{job_id}'; halting before publication.",
            "cancellation_requested",
        )
    return _row_to_job(row)


def execution_grant(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row | None:
    if not agent_execution_enabled(conn):
        return None
    return conn.execute(
        "SELECT * FROM agent_execution_grants WHERE job_id = ?", (job_id,)
    ).fetchone()


def claim_job_by_id(
    conn: sqlite3.Connection | None,
    job_id: str,
    owner_id: str,
    *,
    lease_seconds: int = 300,
    now_iso: str | None = None,
    grant_id: str | None = None,
    owner_takeover: bool = False,
) -> dict[str, Any]:
    """Atomically claim one explicitly targeted eligible job without bypassing state guards."""
    db = require_queue_schema(conn)
    if not owner_id.strip():
        raise RequestError("owner_id must be nonempty.", "invalid_request")
    stamp = now_iso or now()
    lease_expires = _utc_after(lease_seconds, base=stamp)
    try:
        db.execute("BEGIN IMMEDIATE")
        reclaim_expired_leases(db, now_iso=stamp)
        row = db.execute("SELECT * FROM processing_jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            db.execute("ROLLBACK")
            raise RequestError(f"Processing job '{job_id}' was not found.", "not_found")
        if row["state"] != "running":
            require_source_reconciled(db, row["source_id"])
        if row["state"] == "running":
            db.execute("ROLLBACK")
            raise RequestError(
                f"Job '{job_id}' is already claimed and running.", "job_already_claimed"
            )
        if row["state"] not in CLAIMABLE_STATES or row["eligible_at"] > stamp:
            db.execute("ROLLBACK")
            raise RequestError(
                f"Job '{job_id}' is not eligible for execution (state='{row['state']}').",
                "job_not_eligible",
            )
        grant = execution_grant(db, job_id)
        if grant_id is not None:
            if (
                grant is None
                or grant["id"] != grant_id
                or grant["state"] != "pending"
                or grant["source_id"] != row["source_id"]
                or grant["expires_at"] <= now()
            ):
                raise RequestError(
                    "The scoped execution request is no longer valid.", "agent_grant_revoked"
                )
        elif grant is not None and not (owner_takeover and grant["state"] != "running"):
            raise RequestError(
                "This job is reserved for a scoped agent request.", "agent_grant_reserved"
            )
        elif grant is not None:
            db.execute("DELETE FROM agent_execution_grants WHERE job_id = ?", (job_id,))
        lease_token = uuid.uuid4().hex
        attempt_num = row["attempts"] + 1
        attempt_id = f"att-{uuid.uuid4().hex[:24]}"
        db.execute(
            """UPDATE processing_jobs
            SET state = 'running', updated_at = ?, attempts = ?,
                owner_id = ?, lease_token = ?, lease_expires_at = ?, cancel_requested = 0
            WHERE id = ? AND state IN ('queued','deferred','retry_wait')""",
            (stamp, attempt_num, owner_id, lease_token, lease_expires, job_id),
        )
        db.execute(
            """INSERT INTO processing_attempts (
                id, job_id, attempt_number, owner_id, lease_token, started_at, outcome
            ) VALUES (?, ?, ?, ?, ?, ?, 'running')""",
            (attempt_id, job_id, attempt_num, owner_id, lease_token, stamp),
        )
        if grant_id is not None:
            db.execute(
                "UPDATE agent_execution_grants SET state = 'running', attempt_id = ? WHERE id = ?",
                (attempt_id, grant_id),
            )
        updated = db.execute("SELECT * FROM processing_jobs WHERE id = ?", (job_id,)).fetchone()
        db.execute("COMMIT")
        return {
            "job": _row_to_job(updated),
            "attempt_id": attempt_id,
            "attempt_number": attempt_num,
            "lease_token": lease_token,
            "lease_expires_at": lease_expires,
        }
    except sqlite3.OperationalError as exc:
        if db.in_transaction:
            db.execute("ROLLBACK")
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            raise RequestError("Database is busy; retry shortly.", "database_busy") from None
        raise
    except Exception:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise


def reclaim_expired_leases(conn: sqlite3.Connection, *, now_iso: str | None = None) -> list[str]:
    """Move expired running jobs to blocked for explicit reconciliation (never auto-redispatch)."""
    stamp = now_iso or now()
    expired = conn.execute(
        """SELECT * FROM processing_jobs
        WHERE state = 'running' AND lease_expires_at != '' AND lease_expires_at <= ?""",
        (stamp,),
    ).fetchall()
    reclaimed: list[str] = []
    for row in expired:
        conn.execute(
            """UPDATE processing_attempts
            SET finished_at = ?, outcome = 'lease_expired',
                error_code = 'lease_expired',
                error_summary = 'Worker lease expired; previous execution state is uncertain and requires reconciliation.'
            WHERE job_id = ? AND lease_token = ? AND outcome = 'running'""",
            (stamp, row["id"], row["lease_token"]),
        )
        conn.execute(
            """UPDATE processing_jobs
            SET state = 'blocked', updated_at = ?, owner_id = '', lease_token = '', lease_expires_at = '',
                blocked_reason = 'lease_expired_reconciliation_required',
                last_error_code = 'lease_expired',
                last_error_summary = 'Previous worker lease expired; verify prior execution stopped before retrying.'
            WHERE id = ?""",
            (stamp, row["id"]),
        )
        if agent_execution_enabled(conn):
            conn.execute(
                "UPDATE agent_execution_grants SET state = 'finished', outcome = 'lease_expired' "
                "WHERE job_id = ? AND state = 'running'",
                (row["id"],),
            )
        reclaimed.append(row["id"])
    return reclaimed


def claim_next_job(
    conn: sqlite3.Connection | None,
    owner_id: str,
    *,
    lease_seconds: int = 300,
    now_iso: str | None = None,
) -> dict[str, Any] | None:
    """Atomically reclaim expired leases and claim the highest-priority eligible job."""
    db = require_queue_schema(conn)
    if not owner_id.strip():
        raise RequestError("owner_id must be nonempty.", "invalid_request")
    stamp = now_iso or now()
    lease_expires = _utc_after(lease_seconds, base=stamp)
    try:
        db.execute("BEGIN IMMEDIATE")
        reclaim_expired_leases(db, now_iso=stamp)
        uncertain = _reconciliation_sql(db, "previous")
        reserved = ""
        if agent_execution_enabled(db):
            reserved = "AND id NOT IN (SELECT job_id FROM agent_execution_grants)"
        candidate = db.execute(
            f"""SELECT * FROM processing_jobs AS candidate
            WHERE state IN ('queued','deferred','retry_wait') AND eligible_at <= ? {reserved}
            AND NOT EXISTS (SELECT 1 FROM processing_jobs AS previous
                WHERE previous.source_id = candidate.source_id AND {uncertain})
            ORDER BY priority DESC, eligible_at ASC, created_at ASC, id ASC
            LIMIT 1""",
            (stamp,),
        ).fetchone()
        if candidate is None:
            db.execute("COMMIT")
            return None
        lease_token = uuid.uuid4().hex
        attempt_num = candidate["attempts"] + 1
        attempt_id = f"att-{uuid.uuid4().hex[:24]}"
        db.execute(
            """UPDATE processing_jobs
            SET state = 'running', updated_at = ?, attempts = ?,
                owner_id = ?, lease_token = ?, lease_expires_at = ?
            WHERE id = ? AND state IN ('queued','deferred','retry_wait')""",
            (stamp, attempt_num, owner_id, lease_token, lease_expires, candidate["id"]),
        )
        db.execute(
            """INSERT INTO processing_attempts (
                id, job_id, attempt_number, owner_id, lease_token, started_at, outcome
            ) VALUES (?, ?, ?, ?, ?, ?, 'running')""",
            (attempt_id, candidate["id"], attempt_num, owner_id, lease_token, stamp),
        )
        row = db.execute(
            "SELECT * FROM processing_jobs WHERE id = ?", (candidate["id"],)
        ).fetchone()
        db.execute("COMMIT")
        return {
            "job": _row_to_job(row),
            "attempt_id": attempt_id,
            "attempt_number": attempt_num,
            "lease_token": lease_token,
            "lease_expires_at": lease_expires,
        }
    except sqlite3.OperationalError as exc:
        if db.in_transaction:
            db.execute("ROLLBACK")
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            raise RequestError("Database is busy; retry shortly.", "database_busy") from None
        raise
    except Exception:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise


def renew_lease(
    conn: sqlite3.Connection | None,
    job_id: str,
    owner_id: str,
    lease_token: str,
    *,
    lease_seconds: int = 300,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Extend an active worker lease after verifying exact ownership and lease token."""
    db = require_queue_schema(conn)
    stamp = now_iso or now()
    new_expiry = _utc_after(lease_seconds, base=stamp)
    with db:
        row = db.execute("SELECT * FROM processing_jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise RequestError(f"Processing job '{job_id}' was not found.", "not_found")
        if row["state"] != "running":
            raise RequestError(
                f"Job '{job_id}' is not currently running.", "job_ownership_mismatch"
            )
        if row["owner_id"] != owner_id or row["lease_token"] != lease_token:
            raise RequestError(
                f"Lease ownership mismatch for job '{job_id}'.", "job_ownership_mismatch"
            )
        if row["lease_expires_at"] and row["lease_expires_at"] <= stamp:
            raise RequestError(
                f"Worker lease for job '{job_id}' has already expired; ownership invalidated.",
                "job_ownership_mismatch",
            )
        db.execute(
            "UPDATE processing_jobs SET lease_expires_at = ?, updated_at = ? WHERE id = ?",
            (new_expiry, stamp, job_id),
        )
    return {"job_id": job_id, "lease_expires_at": new_expiry}


def complete_attempt(
    conn: sqlite3.Connection | None,
    job_id: str,
    owner_id: str,
    lease_token: str,
    *,
    outcome: str,
    outcome_summary: str = "",
    error_code: str = "",
    error_summary: str = "",
    blocked_reason: str = "",
    retry_after_seconds: int = 0,
    eligible_at: str | None = None,
    now_iso: str | None = None,
    counted: bool = True,
) -> dict[str, Any]:
    """Finalize a claimed attempt and transition the job atomically after verifying ownership.

    An uncounted attempt stays in the history but does not use up the job's allowance.
    """
    db = require_queue_schema(conn)
    if outcome not in {"completed", "retry_wait", "blocked", "failed", "canceled"}:
        raise RequestError(f"Unsupported attempt outcome '{outcome}'.", "invalid_request")
    stamp = now_iso or now()
    clean_err = sanitize_error(error_summary)
    clean_code = sanitize_error(error_code, max_len=64)
    clean_blocked = sanitize_error(blocked_reason)
    clean_summary = sanitize_error(outcome_summary)
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM processing_jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise RequestError(f"Processing job '{job_id}' was not found.", "not_found")
        if row["state"] != "running":
            raise RequestError(
                f"Job '{job_id}' is not currently running.", "job_ownership_mismatch"
            )
        if row["owner_id"] != owner_id or row["lease_token"] != lease_token:
            raise RequestError(
                f"Lease ownership mismatch for job '{job_id}'.", "job_ownership_mismatch"
            )
        if row["lease_expires_at"] and row["lease_expires_at"] <= stamp:
            raise RequestError(
                f"Worker lease for job '{job_id}' has already expired; late completion rejected.",
                "job_ownership_mismatch",
            )
        final_state = outcome
        if has_unresolved_dispatch(db, job_id):
            final_state = "blocked"
            if clean_blocked not in RECONCILIATION_REASONS:
                clean_blocked = "external_outcome_uncertain"
        allowed = row["max_attempts"]
        if final_state == "retry_wait" and not counted:
            allowed += 1
        if final_state == "retry_wait" and row["attempts"] >= allowed:
            final_state = "failed"
        eligible = stamp
        if final_state == "retry_wait":
            eligible = eligible_at or _utc_after(max(0, retry_after_seconds), base=stamp)
        db.execute(
            """UPDATE processing_attempts
            SET finished_at = ?, outcome = ?, error_code = ?, error_summary = ?
            WHERE job_id = ? AND lease_token = ? AND outcome = 'running'""",
            (stamp, final_state, clean_code, clean_err, job_id, lease_token),
        )
        db.execute(
            """UPDATE processing_jobs
            SET state = ?, updated_at = ?, eligible_at = ?,
                last_error_code = ?, last_error_summary = ?, blocked_reason = ?,
                outcome_summary = ?, owner_id = '', lease_token = '', lease_expires_at = '',
                max_attempts = ?
            WHERE id = ?""",
            (
                final_state,
                stamp,
                eligible,
                clean_code,
                clean_err,
                clean_blocked,
                clean_summary,
                allowed,
                job_id,
            ),
        )
        if agent_execution_enabled(db):
            db.execute(
                """UPDATE agent_execution_grants SET state = 'finished', outcome = ?
                   WHERE job_id = ? AND state = 'running' AND attempt_id IN (
                       SELECT id FROM processing_attempts WHERE job_id = ? AND lease_token = ?)
                """,
                (
                    clean_blocked or clean_code or clean_summary or final_state,
                    job_id,
                    job_id,
                    lease_token,
                ),
            )
    return {"job": get_job(db, job_id)}
