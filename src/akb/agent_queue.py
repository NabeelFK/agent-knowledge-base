"""Inbox and processing operations available to agents through the authorized gateway.

Every adapter calls the services that the owner CLI uses. Results contain selected fields:
paths, worker identities, lease details, fingerprints, stored error text and provider scope
names stay out of agent responses. The gateway delegates scoped execution to agent_execution.
"""

import json
import re
import sqlite3
from dataclasses import replace
from datetime import datetime

from akb import agent_execution, inbox, queue_service, queue_watch, queue_worker, records, scheduler
from akb.access_paths import allowed_import, outside
from akb.agent_operations import Invocation, bounded, identifier, public_url
from akb.collections import pagination
from akb.errors import RequestError
from akb.paths import source_platform
from akb.queue_contracts import CONTRACTS
from akb.storage import checkpointed, database, now, queued
from akb.watch_resources import ResourceObserver

MAX_INSPECTED = 50
ERROR_CODE = re.compile(r"[a-z0-9_]{1,64}")
INPUTS = ("url", "text", "path", "source_id")
READY = frozenset({"ready", "ready_local"})
# Repeated status requests reuse recent measurements for watch.resource_seconds.
OBSERVER = ResourceObserver()

JOB_FIELDS = (
    "id",
    "source_id",
    "submission_id",
    "job_type",
    "state",
    "priority",
    "created_at",
    "updated_at",
    "eligible_at",
    "attempts",
    "max_attempts",
    "cancel_requested",
)
SUBMISSION_FIELDS = (
    "id",
    "submission_type",
    "status",
    "source_id",
    "job_id",
    "origin",
    "runtime_channel",
    "title",
    "collection_name",
    "requested_operation",
    "registration_outcome",
    "staged_bytes",
    "created_at",
)
PROVIDER_FIELDS = (
    "provider_id",
    "availability",
    "cooldown_active",
    "cooldown_until",
    "cooldown_source",
    "retry_time_known",
    "owner_action_required",
    "consecutive_failures",
    "last_success_at",
    "last_failure_at",
    "observed_at",
)
PLAN_FIELDS = (
    "job_id",
    "source_id",
    "job_type",
    "state",
    "priority",
    "decision",
    "next_eligible_at",
    "owner_action_required",
    "required_providers",
    "reusable_checkpoints",
)

RUN = "akb queue run --job {job}"
# decision: (explanation, what the owner can do)
DECISIONS = {
    "ready_local": (
        "An active owner monitor can run this job with the local provider.",
        f"Run it once with '{RUN} --no-download', or start 'akb queue watch'.",
    ),
    "already_completed": ("The job finished.", ""),
    "running": ("A worker holds this job.", ""),
    "paused": ("The job is paused until it is resumed.", "akb queue resume {job}"),
    "canceled": ("The job was canceled.", "akb queue retry {job}"),
    "permanently_failed": (
        "The job failed and will not run again by itself.",
        "Review 'akb queue attempts {job}', then use 'akb queue retry {job}'.",
    ),
    "deferred_eligible_at": ("The job waits for its next eligible time.", ""),
    "deferred_cooldown": (
        "A cached provider cooldown is in force.",
        "Wait, or review 'akb providers runtime'.",
    ),
    "deferred_budget": (
        "The owner's daily external request allowance has been reached.",
        "Wait for the next UTC day reset, or ask the owner to review "
        "providers.unattended_max_requests_per_day.",
    ),
    "deferred_schedule": (
        "The owner's processing window is closed.",
        f"Wait for the window, or run '{RUN} --no-download'.",
    ),
    "deferred_network": (
        "The network is unreachable. The job stays queued and uses up no attempt.",
        "Check the internet connection. The monitor continues by itself.",
    ),
    "deferred_resources": (
        "Available resources are below the owner's threshold, or could not be measured.",
        "Free resources, or review the watch.min_* settings.",
    ),
    "blocked_staged_file": (
        "The stored copy of the submitted file is missing or changed.",
        "Submit the original file again.",
    ),
    "blocked_reconciliation": (
        "An earlier attempt has an uncertain outcome. Only the owner can settle it.",
        "akb queue reconcile {reconcile}",
    ),
    "blocked_authorization": (
        "The job needs external processing that only the owner can authorize, for one bounded run.",
        f"Review 'akb queue plan --job {{job}}', then run '{RUN} --authorize-external <provider> "
        "--max-requests <n>', or choose local routing.",
    ),
    "blocked_experimental_supervision": (
        "The selected provider works only in a run that the owner supervises.",
        f"{RUN} --authorize-external <provider> --max-requests <n>",
    ),
    "blocked_authentication": (
        "The provider needs the owner to sign in.",
        "Restore the provider's sign-in, then use 'akb providers clear-cooldown <provider>'.",
    ),
    "blocked_billing": (
        "The provider reported a billing problem.",
        "Resolve billing, then use 'akb providers clear-cooldown <provider>'.",
    ),
    "blocked_configuration": (
        "The provider configuration cannot run this job.",
        "Review 'akb providers list' and the configured routing.",
    ),
    "blocked_provider_unavailable": (
        "The provider is unavailable until the owner acts.",
        "akb providers runtime",
    ),
}


def run(ctx: Invocation, action: str, args: dict) -> dict:
    contract = CONTRACTS[action]
    contract.check(args)
    try:
        if contract.write:
            return _write(ctx, action, args)
        return _read(ctx, action, args)
    except sqlite3.OperationalError as error:
        if error.sqlite_errorcode in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
            raise RequestError("Database is busy; retry shortly.", "database_busy") from None
        raise


def _code(value) -> str:
    """Stored codes are labels. Anything else could carry provider or file text."""
    if not value:
        return ""
    return value if ERROR_CODE.fullmatch(value) else "unrecognized_code"


def _job(job: dict | None, conn=None) -> dict | None:
    if job is None:
        return None
    result = {key: job[key] for key in JOB_FIELDS if key in job}
    for name in ("last_error_code", "blocked_reason"):
        if job.get(name):
            result[name] = _code(job[name])
    if job.get("outcome_summary"):
        result["outcome"] = _code(job["outcome_summary"])
    if job["state"] == "running":
        result["lease_expired"] = bool(job["lease_expires_at"] and job["lease_expires_at"] <= now())
    if conn is not None:
        result["reconciliation_required"] = queue_service.needs_reconciliation(conn, job)
        grant = queue_service.execution_grant(conn, job["id"])
        if grant is not None:
            result["agent_execution"] = agent_execution.status(grant)
    return result


def _submission(conn, item: dict) -> dict:
    result = {key: item[key] for key in SUBMISSION_FIELDS}
    result["has_staged_file"] = bool(item["staged_path"])
    if item["submission_type"] == "url":
        result["url"] = public_url(item["normalized_ref"])
    if item["error_code"]:
        result["error_code"] = _code(item["error_code"])
    row = conn.execute("SELECT * FROM processing_jobs WHERE id = ?", (item["job_id"],)).fetchone()
    result["job"] = (
        {"state": row["state"], "outcome": _code(row["outcome_summary"])} if row else None
    )
    return result


def _read(ctx, action, args):
    if action == "resources.status":
        return _resources(ctx, args)
    with ctx.read() as conn:
        if action == "monitor.status":
            return _monitor(ctx, conn)
        if action == "providers.runtime":
            return _providers(conn, args.get("provider"))
        conn = queue_service.require_queue_schema(conn)
        if action == "inbox.list":
            page = ctx.page(args)
            filters = {key: args[key] for key in args if key not in page}
            found = inbox.list_submissions(conn, include_held=False, **filters, **page)
            items = [_submission(conn, item) for item in found["submissions"]]
            return {"submissions": items, "page": _page(page, found["total"], items)}
        if action == "inbox.get":
            found = inbox.get_submission(conn, args["submission_id"], include_held=False)
            return {**_submission(conn, found), "note": found["note"]}
        if action == "inbox.stats":
            return inbox.inbox_stats(conn, include_held=False)
        if action == "queue.list":
            conn.execute("BEGIN")
            page = ctx.page(args)
            filters = {key: args[key] for key in args if key not in page}
            found = queue_service.list_jobs(conn, **filters, **page)
            items = [_job(job, conn) for job in found["jobs"]]
            return {"jobs": items, "page": _page(page, found["total"], items)}
        if action == "queue.get":
            conn.execute("BEGIN")
            return _job(queue_service.get_job(conn, args["job_id"]), conn)
        if action == "queue.stats":
            return queue_service.queue_status(conn)
        if action == "queue.plan":
            return _plan(ctx, conn, args)
        if action == "queue.attempts":
            return _attempts(ctx, conn, args)
        if action == "queue.checkpoints":
            return _checkpoints(ctx, conn, args)
    raise AssertionError("Read operation has no adapter")


def _page(page, total, items):
    return pagination(page["limit"], page["offset"], total, len(items))


def _seconds(start, end) -> float | None:
    try:
        return (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()
    except (TypeError, ValueError):
        return None


def _worker(owner_id: str) -> str:
    return "monitor" if owner_id.startswith("watch-") else "manual_run"


def _attempts(ctx, conn, args):
    page = ctx.page(args)
    found = queue_service.job_attempts(conn, args["job_id"], **page)
    total = conn.execute(
        "SELECT count(*) FROM processing_attempts WHERE job_id = ?", (args["job_id"],)
    ).fetchone()[0]
    items = [
        {
            "attempt_number": item["attempt_number"],
            "worker": _worker(item["owner_id"]),
            "started_at": item["started_at"],
            "finished_at": item["finished_at"] or None,
            "duration_seconds": _seconds(item["started_at"], item["finished_at"]),
            "outcome": item["outcome"],
            "error_code": _code(item["error_code"]),
        }
        for item in found["attempts"]
    ]
    return {"job_id": args["job_id"], "attempts": items, "page": _page(page, total, items)}


def _checkpoints(ctx, conn, args):
    page = ctx.page(args)
    found = queue_worker.inspect_checkpoints(conn, ctx.config, args["job_id"])
    job = queue_service.get_job(conn, args["job_id"])
    stages = [
        {
            **{key: item[key] for key in ("stage", "status", "completed_at", "valid", "reason")},
            "reusable": item["reusable"],
            "provider_id": item["provider_id"],
            "model_id": item["model_id"],
            "error_code": _code(item["error_code"]),
        }
        for item in found["checkpoints"]
    ]
    markers = found["dispatch_markers"]
    shown = [
        {
            **{key: item[key] for key in ("operation", "provider_id", "model_id", "status")},
            "quota_uncertain": bool(item["quota_uncertain"]),
            "created_at": item["created_at"],
            "updated_at": item["updated_at"],
        }
        for item in markers[page["offset"] : page["offset"] + page["limit"]]
    ]
    published = any(item["stage"] == "knowledge_published" and item["valid"] for item in stages)
    return {
        "job_id": job["id"],
        "source_id": job["source_id"],
        "checkpoints": stages,
        "knowledge_published": published,
        "finalization_only": published and job["state"] != "completed",
        "reconciliation_required": queue_service.needs_reconciliation(conn, job),
        "dispatches": shown,
        "dispatch_page": _page(page, len(markers), shown),
    }


def _inspects_resources(ctx) -> bool:
    return "resources.inspect" in ctx.policy.permissions


def _plan(ctx, conn, args):
    config = ctx.config
    maximum = min(CONTRACTS["queue.plan"].fields["limit"]["maximum"], ctx.policy.limit("results"))
    limit = bounded(args, "limit", maximum, min(10, maximum))
    # An agent plan describes the owner's unattended local monitor. It never looks for an
    # external authorization, probes a provider client, or assumes a download.
    found = scheduler.build_schedule_plan(
        conn,
        config,
        limit=MAX_INSPECTED,
        job_id=args.get("job_id"),
        no_download=True,
        unattended=True,
        max_inspect=MAX_INSPECTED,
    )
    window = queue_watch.window_open(config.watch.window, datetime.now().astimezone())
    ready, waiting = [], []
    for entry in (*found["selected"], *found["skipped"]):
        entry = _admitted(ctx, entry, window)
        (ready if entry["decision"] in READY else waiting).append(entry)
    total = conn.execute(
        """SELECT count(*) FROM processing_jobs
        WHERE state IN ('queued','deferred','retry_wait','blocked')"""
    ).fetchone()[0]
    return {
        "mode": "owner_monitor_local_only",
        "intelligence_mode": found["intelligence_mode"],
        "window_open": window,
        "resource_admission": "measured" if _inspects_resources(ctx) else "not_permitted",
        "provider_state": "cached",
        "waiting_jobs": total,
        "inspected": len(ready) + len(waiting),
        "inspection_complete": found["inspection_complete"],
        "ready_count": len(ready),
        "waiting_count": len(waiting),
        "ready": [_explained(conn, config, entry) for entry in ready[:limit]],
        "waiting": [_explained(conn, config, entry) for entry in waiting[:limit]],
    }


def _admitted(ctx, entry, window):
    if entry["decision"] not in READY:
        return entry
    if entry["missing_artifacts"]:
        return {
            **entry,
            "decision": "blocked_staged_file",
            "reason_code": entry["missing_artifacts"][0].partition(":")[0],
            "owner_action_required": True,
        }
    if not window:
        return {
            **entry,
            "decision": "deferred_schedule",
            "reason_code": "processing_window_closed",
        }
    if _inspects_resources(ctx):
        return queue_watch.admit(ctx.config, OBSERVER, entry, write_note=False)
    return entry


def _explained(conn, config, entry):
    explanation, owner = DECISIONS[entry["decision"]]
    result = {key: entry[key] for key in PLAN_FIELDS}
    result["reason_code"] = _code(entry["reason_code"])
    result["explanation"] = explanation
    result["owner_option"] = owner.format(
        job=entry["job_id"], reconcile=entry.get("reconcile_job_id", entry["job_id"])
    )
    if entry["known_cooldowns"]:
        result["cooldowns"] = [
            {
                **{key: item[key] for key in ("provider_id", "availability", "cooldown_until")},
                "retry_time_known": item["retry_time_known"],
            }
            for item in entry["known_cooldowns"]
        ]
    if entry["job_type"] != "reassess" and (missing := _unacquired(conn, entry)):
        result["missing_content"] = missing
    return result


def _unacquired(conn, entry) -> str:
    """Describe what a registered URL still lacks. Registration is not acquisition."""
    row = conn.execute("SELECT payload FROM sources WHERE id = ?", (entry["source_id"],)).fetchone()
    post = json.loads(row["payload"]) if row else {}
    platform = source_platform(post)
    if platform in (None, "manual"):
        return ""
    if (
        platform in {"instagram", "tiktok"}
        and entry["state"] != "completed"
        and not entry["remaining_work"]["visual_media"]
        and not entry["reusable_checkpoints"]
        and entry["decision"] in READY | {"deferred_schedule", "deferred_resources"}
    ):
        return (
            "The media has not been downloaded. Without it, processing uses stored text only. "
            "Only the owner can allow a download, with 'akb queue run' or "
            "'akb queue watch --allow-download'."
        )
    if not post.get("captions"):
        return "The page content has not been acquired. Only the owner can acquire it."
    return ""


def _monitor(ctx, conn):
    active = queue_watch.monitor_status(ctx.config.workspace)["active"]
    result = {
        "active": active,
        "checked_at": now(),
        "method": "session_lock",
        "not_recorded": ["started_at", "session_counts", "stop_reason"],
    }
    if "queue.read" in ctx.policy.permissions and queued(conn):
        result["current_job"] = _current_job(conn)
    return result


def _current_job(conn):
    row = conn.execute(
        """SELECT id, source_id, owner_id, lease_expires_at, cancel_requested
        FROM processing_jobs WHERE state = 'running' ORDER BY updated_at DESC, id LIMIT 1"""
    ).fetchone()
    if row is None:
        return None
    stage = None
    if checkpointed(conn):
        stage = conn.execute(
            """SELECT stage FROM job_checkpoints WHERE job_id = ?
            ORDER BY completed_at DESC, rowid DESC LIMIT 1""",
            (row["id"],),
        ).fetchone()
    return {
        "job_id": row["id"],
        "source_id": row["source_id"],
        "worker": _worker(row["owner_id"]),
        "last_checkpoint": stage["stage"] if stage else None,
        "cancel_requested": bool(row["cancel_requested"]),
        # An expired lease means that nothing proves this work is still running.
        "lease_expired": row["lease_expires_at"] <= now(),
    }


def _resources(ctx, args):
    work = {"inference": True, "visual_media": True, "video_media": True}
    scope = "all_local_work"
    if "job_id" in args:
        with ctx.read() as conn:
            job = queue_service.get_job(conn, args["job_id"])
            work = scheduler.evaluate_job_schedule(
                conn, ctx.config, job, no_download=True, unattended=True
            )["remaining_work"]
            scope = "job"
    measured = OBSERVER.snapshot(ctx.config)
    condition = OBSERVER.evaluate(ctx.config, work, write_note=False)
    observations = {item["resource"]: item for item in (*condition["observations"], *measured)}
    return {
        "scope": scope,
        "ready": condition["ready"],
        "reason_code": condition["reason_code"],
        "cache_seconds": ctx.config.watch.resource_seconds,
        "observations": [
            {key: item[key] for key in ("resource", "available_mib", "minimum_mib", "measurement")}
            | {"observed_at": item["observed_at"], "enforced": item["minimum_mib"] > 0}
            for item in observations.values()
        ],
    }


def _providers(conn, provider):
    found = scheduler.get_provider_runtime(conn, provider)
    return {
        "observation": "cached",
        "live_probed": False,
        "checked_at": found["checked_at"],
        "providers": [
            {
                **{key: item[key] for key in PROVIDER_FIELDS},
                "consecutive_failures": int(item["consecutive_failures"]),
                "cooldown_reason": _code(item["cooldown_reason"]),
                "last_error_code": _code(item["last_error_code"]),
            }
            for item in found["states"][:MAX_INSPECTED]
        ],
    }


def _write(ctx, action, args):
    dry_run = args.get("dry_run", False)
    if action in {"inbox.submit", "queue.reprocess", "queue.reassess"}:
        return _submit(ctx, action, args, dry_run)
    with ctx.read() as conn:
        # Changing a job never creates a workspace database.
        queue_service.get_job(conn, args["job_id"])
    with database(ctx.config.database, readonly=dry_run) as conn:
        options = {"dry_run": dry_run, "guard": _guard(ctx, action)}
        key = args["job_id"]
        if action == "queue.priority":
            result = queue_service.set_priority(conn, key, args["priority"], **options)
        elif action == "queue.pause":
            result = queue_service.pause_job(conn, key, **options)
        elif action == "queue.resume":
            result = queue_service.resume_job(conn, key, keep_eligibility=True, **options)
        elif action == "queue.cancel":
            result = queue_service.cancel_job(conn, key, **options)
        elif action == "queue.retry":
            result = queue_service.retry_job(conn, key, **options)
        else:
            raise AssertionError("Write operation has no adapter")
        if dry_run:
            return result
        job = _job(result["job"], conn)
    response = {"dry_run": False, "job": job}
    if action == "queue.cancel":
        requested = result.get("action") == "cancel_requested"
        response["result"] = "cancellation_requested" if requested else "canceled"
        if requested:
            response["note"] = (
                "The request is recorded. The worker stops at a safe point, or the job may "
                "finish first. Check the job state."
            )
    return response


def _guard(ctx, action):
    """Conditions an agent cannot override, checked in the same transaction as the change."""

    def check(conn, job):
        if queue_service.needs_reconciliation(conn, job):
            raise RequestError(
                f"Job '{job['id']}' has an uncertain outcome. Only the owner can settle it, with "
                f"'akb queue reconcile {job['id']}'.",
                "reconciliation_required",
            )
        if action not in {"queue.resume", "queue.retry"}:
            return
        if action == "queue.retry" and job["state"] == "retry_wait":
            raise RequestError(
                "The job already retries by itself after its backoff.", "retry_not_permitted"
            )
        if job["attempts"] >= job["max_attempts"] and (
            action == "queue.resume" or job["state"] in queue_service.RETRYABLE_STATES
        ):
            raise queue_service.attempt_limit_error(job["id"])
        if not job["blocked_reason"]:
            return
        # The block must be gone. Requeueing neither grants authority nor ends a cooldown.
        current = scheduler.evaluate_job_schedule(
            conn,
            ctx.config,
            {**job, "state": "queued", "eligible_at": now()},
            no_download=True,
            unattended=True,
            scoped_job=True,
        )
        if current["decision"] not in READY:
            raise RequestError(
                f"The job is still blocked ({current['decision']}, "
                f"{_code(current['reason_code'])}). Use queue planning for the owner's options.",
                "owner_action_required",
            )

    return check


def _submit(ctx, action, args, dry_run):
    config = ctx.config
    common = {
        "priority": args.get("priority"),
        "title": args.get("title", ""),
        "note": args.get("note", ""),
        "collection_id": args.get("collection_id", ""),
        # Provenance comes from this channel. Request data cannot set it.
        "origin": inbox.AGENT_CHANNEL,
        "runtime_channel": inbox.AGENT_CHANNEL,
    }
    if action != "inbox.submit":
        option = {"reprocess": True} if action == "queue.reprocess" else {"reassess": True}
        source = identifier(args, "source_id")

        def submit(conn, preview):
            return inbox.submit_source(conn, config, source, dry_run=preview, **option, **common)

    else:
        submit = _submission_input(ctx, args, common)
    # The preview performs every check before a writable database exists or a file is staged.
    with ctx.read() as conn:
        result = submit(conn, True)
        decision = records.decision_for(conn, result["source_id"]) if conn is not None else None
    if not dry_run:
        with database(config.database) as conn:
            result = submit(conn, False)
            submission = _submission(conn, result["submission"])
            job = _job(result["job"], conn)
        response = {"submission": submission, "job_action": result["job_action"], "job": job}
    else:
        response = {
            "job_action": result["job"]["action"],
            "job": _job(result["job"]["job"]),
        }
    response.update(
        dry_run=dry_run,
        source_id=result["source_id"] if dry_run else submission["source_id"],
        acquired=False,
        processed=False,
    )
    if decision is not None:
        response["manual_relevance"] = decision["decision"]
    if not dry_run and job is not None and job["state"] != "completed":
        if job["reconciliation_required"]:
            response["next_step"] = (
                "An earlier attempt has an uncertain outcome. Nothing more runs for this source "
                f"until the owner settles it with 'akb queue reconcile {job['id']}'."
            )
        else:
            response["next_step"] = (
                f"The job is {job['state']}. It runs only when the owner's monitor or a bounded "
                "owner run processes it. Use queue planning to check readiness."
            )
    return response


def _submission_input(ctx, args, common):
    config = ctx.config
    supplied = [name for name in INPUTS if name in args]
    if len(supplied) != 1:
        raise RequestError(
            "Supply exactly one of url, text, path, or source_id.", "invalid_request"
        )
    allowed = min(config.inbox.max_submission_bytes, ctx.policy.limit("import_bytes"))
    config = replace(config, inbox=replace(config.inbox, max_submission_bytes=allowed))
    kind = supplied[0]
    if kind == "url":
        return lambda conn, preview: inbox.submit_url(
            conn, config, args["url"], dry_run=preview, **common
        )
    if kind == "source_id":
        source = identifier(args, "source_id")
        return lambda conn, preview: inbox.submit_source(
            conn, config, source, dry_run=preview, **common
        )
    if kind == "text":
        if len(args["text"].encode("utf-8")) > allowed:
            raise RequestError(
                "Text exceeds the authorized size limit.", "operation_limit_exceeded"
            )
        return lambda conn, preview: inbox.submit_text(
            conn, config, args["text"], dry_run=preview, **common
        )
    path, boundary = allowed_import(args["path"], ctx.policy.imports)
    if path == ctx.config_file or ctx.workspace.path in path.parents:
        raise outside()
    return lambda conn, preview: inbox.submit_file(
        conn, config, path, boundary=boundary, dry_run=preview, **common
    )
