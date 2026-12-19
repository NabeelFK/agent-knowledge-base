"""Durable authorization for one attempt by the existing local queue worker."""

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from threading import Event, Lock, Thread
from uuid import uuid4

from akb import adapters, inbox, queue_service, queue_watch, queue_worker, scheduler
from akb.access_paths import Boundary
from akb.errors import AKBError, RequestError
from akb.intelligence.ollama import loopback_endpoint, validate_model_name
from akb.intelligence.providers import intelligence_mode, model_for_provider
from akb.paths import LockBusy
from akb.queue_contracts import CONTRACTS
from akb.storage import agent_execution_enabled, database, now
from akb.watch_resources import ResourceObserver

REQUEST_SECONDS = 900


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def requirements(download: bool) -> frozenset[str]:
    operation = "queue.acquire" if download else "queue.start"
    return frozenset(CONTRACTS[operation].permission.split())


def local_routing(config, policy) -> None:
    mode = intelligence_mode(config)
    if mode["mode"] != "fully_local" or config.providers.fallback == "explicit_external":
        raise RequestError("Agent execution requires local routing.", "external_access_denied")
    loopback_endpoint(config.ollama.endpoint)
    for operation, provider in mode["operations"].items():
        if provider:
            validate_model_name(
                model_for_provider(
                    config, provider, operation=operation, vision=operation == "vision"
                )
            )
    if config.ollama.timeout > policy.limit("local_timeout"):
        raise RequestError(
            "The configured model timeout exceeds the agent limit.", "operation_limit_exceeded"
        )


def status(row) -> dict:
    return {
        "state": row["state"],
        "expires_at": row["expires_at"],
        "download_authorized": bool(row["download_digest"]),
        "download_used": bool(row["download_used"]),
        "outcome": row["outcome"],
    }


def expire_requests(conn, stamp) -> None:
    """Retire abandoned requests while keeping their jobs reserved from automatic runs."""
    conn.execute(
        """UPDATE agent_execution_grants AS grant_row SET state = 'finished', outcome = CASE
           WHEN state = 'running' THEN 'interrupted'
           WHEN expires_at <= ? THEN 'agent_grant_expired' ELSE 'job_not_eligible' END
           WHERE (state = 'pending' AND (expires_at <= ? OR EXISTS (
                    SELECT 1 FROM processing_jobs j WHERE j.id = grant_row.job_id
                    AND j.state NOT IN ('queued', 'deferred', 'retry_wait'))))
              OR (state = 'running' AND EXISTS (
                    SELECT 1 FROM processing_jobs j WHERE j.id = grant_row.job_id
                    AND (j.state != 'running' OR j.lease_expires_at <= ?)))""",
        (stamp, stamp, stamp),
    )


def target(conn, config, job, *, download):
    key = job["source_id"]
    row = conn.execute("SELECT payload FROM sources WHERE id = ?", (key,)).fetchone()
    if row is None:
        raise RequestError("No registered source matches this job.", "missing_source")
    post = json.loads(row["payload"])
    if post.get("id") != key:
        raise RequestError("The job's source has an inconsistent identity.", "invalid_request")
    staged = post.get("staged_file")
    if staged:
        latest = conn.execute(
            "SELECT staged_path FROM inbox_submissions WHERE source_id = ? AND staged_path != '' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (key,),
        ).fetchone()
        if latest:
            inbox.reject_held_path(config, config.workspace / latest["staged_path"], conn)
    if not download:
        return ""
    if job["job_type"] not in {"extract", "reprocess"} or post.get("attached_images"):
        raise RequestError(
            "Choose a video extraction or reprocessing job.", "unsupported_source_type"
        )
    _, normalized = adapters.detect_url(post.get("url") or "")
    if (
        not normalized.identity_resolved
        or not post.get("identity_resolved", True)
        or normalized.source_id != key
        or normalized.kind not in {"reel", "video"}
        or normalized.platform not in {"instagram", "tiktok"}
        or normalized.kind != post.get("kind")
    ):
        raise RequestError(
            "Choose a resolved public Instagram Reel or TikTok video.", "unsupported_source_type"
        )
    return digest(post["url"])


class AgentExecution:
    """Wake a local worker for existing requests. The gateway lock is free while it runs."""

    def __init__(self, policy_loader, config_path):
        self.policy_loader = policy_loader
        self.authority = digest(os.path.normcase(str(config_path)))
        self.stop = Event()
        self.lock = Lock()
        self.worker = None

    def reserve(self, ctx, job_id: str, *, download: bool) -> dict:
        local_routing(ctx.config, ctx.policy)
        with ctx.read() as conn:
            queue_service.get_job(conn, job_id)
        with database(ctx.config.database) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            stamp = now()
            expire_requests(conn, stamp)
            job = queue_service.get_job(conn, job_id)
            queue_service.require_source_reconciled(conn, job["source_id"])
            url = target(conn, ctx.config, job, download=download)
            config_hash = digest(repr(ctx.config))
            active = conn.execute(
                "SELECT * FROM agent_execution_grants WHERE state IN ('pending', 'running')"
            ).fetchone()
            if (
                active is not None
                and active["authority"] == self.authority
                and active["state"] == "pending"
                and (
                    active["policy_revision"] != ctx.policy.revision
                    or active["config_digest"] != config_hash
                )
            ):
                conn.execute(
                    "UPDATE agent_execution_grants SET state = 'finished', outcome = 'agent_grant_revoked' WHERE id = ?",
                    (active["id"],),
                )
                active = None
            if active is not None:
                if (
                    active["job_id"] == job_id
                    and active["authority"] == self.authority
                    and active["policy_revision"] == ctx.policy.revision
                    and active["config_digest"] == config_hash
                    and active["download_digest"] == url
                ):
                    return {"job_id": job_id, "execution": status(active)}
                raise RequestError(
                    "A scoped request is already active in this workspace.", "agent_execution_busy"
                )
            if job["state"] not in queue_service.CLAIMABLE_STATES:
                raise RequestError("The requested job is not eligible to run.", "job_not_eligible")
            if job["attempts"] >= job["max_attempts"]:
                raise queue_service.attempt_limit_error(job_id)
            expires = (datetime.now(timezone.utc) + timedelta(seconds=REQUEST_SECONDS)).isoformat(
                timespec="seconds"
            )
            conn.execute(
                """INSERT OR REPLACE INTO agent_execution_grants
                   (job_id, id, source_id, authority, policy_revision, config_digest,
                    expires_at, download_digest, state)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')""",
                (
                    job_id,
                    uuid4().hex,
                    job["source_id"],
                    self.authority,
                    ctx.policy.revision,
                    config_hash,
                    expires,
                    url,
                ),
            )
            return {
                "job_id": job_id,
                "execution": status(queue_service.execution_grant(conn, job_id)),
            }

    def _fence(self, db, grant, attempt_id, url):
        if self.stop.is_set():
            raise RequestError("The local agent session stopped.", "cancellation_requested")
        if grant["expires_at"] <= now():
            raise RequestError("The scoped request expired.", "agent_grant_expired")
        try:
            config, _, _, policy = self.policy_loader()
            boundary = Boundary.capture(config.workspace)
        except (AKBError, OSError, ValueError):
            raise RequestError(
                "The originating authorization is no longer valid.", "agent_grant_revoked"
            ) from None
        if (
            policy.revision != grant["policy_revision"]
            or digest(repr(config)) != grant["config_digest"]
            or boundary.identity != policy.workspace_identity
            or boundary.kind != "directory"
            or not requirements(bool(grant["download_digest"])) <= policy.permissions
        ):
            raise RequestError("The originating authorization changed.", "agent_grant_revoked")
        job = queue_service.get_job(db, grant["job_id"])
        current = queue_service.execution_grant(db, job["id"])
        if (
            current is None
            or current["id"] != grant["id"]
            or current["authority"] != self.authority
            or current["state"] != ("running" if attempt_id else "pending")
            or current["attempt_id"] != attempt_id
            or job["source_id"] != grant["source_id"]
        ):
            raise RequestError("The request no longer matches this attempt.", "agent_grant_revoked")
        if url is not None:
            approved = grant["download_digest"]
            if (
                not approved
                or digest(url) != approved
                or target(db, config, job, download=True) != approved
            ):
                raise RequestError(
                    "The media URL is outside the scoped grant.", "external_access_denied"
                )
            with db:
                used = db.execute(
                    "UPDATE agent_execution_grants SET download_used = 1 WHERE id = ? AND state = 'running' AND download_used = 0",
                    (grant["id"],),
                ).rowcount
                if not used:
                    raise RequestError(
                        "This request already used its media dispatch.",
                        "authorization_budget_exhausted",
                    )

    def wake(self) -> None:
        with self.lock:
            if self.stop.is_set() or (self.worker is not None and self.worker.is_alive()):
                return
            self.worker = Thread(target=self._serve, name="akb-agent-execution", daemon=True)
            self.worker.start()

    def close(self) -> None:
        self.stop.set()
        if self.worker is not None:
            self.worker.join(timeout=5)

    def _pending(self, config):
        with database(config.database, readonly=True) as db:
            if agent_execution_enabled(db):
                return db.execute(
                    "SELECT * FROM agent_execution_grants WHERE authority = ? AND state = 'pending'",
                    (self.authority,),
                ).fetchone()
        return None

    def _serve(self) -> None:
        try:
            config, _, _, _ = self.policy_loader()
            observer = ResourceObserver()
            while not self.stop.is_set():
                # Synchronize the empty-queue check with wake() so a request cannot lose its wake-up.
                with self.lock:
                    grant = self._pending(config)
                    if grant is None:
                        self.worker = None
                        return
                outcome = self._run(config, grant, observer)
                if outcome is None:
                    self.stop.wait(1)
                    continue
                with database(config.database) as db, db:
                    db.execute(
                        "UPDATE agent_execution_grants SET state = 'finished', outcome = ? WHERE id = ? AND state = 'pending'",
                        (outcome, grant["id"]),
                    )
        except (AKBError, OSError, sqlite3.Error):
            # A durable pending grant survives an unavailable database or session.
            return

    def _run(self, config, grant, observer):
        def fence(db, attempt_id, url):
            self._fence(db, grant, attempt_id, url)

        def admit(entry):
            if not queue_watch.window_open(config.watch.window, datetime.now().astimezone()):
                return {
                    **entry,
                    "decision": "deferred_resources",
                    "reason_code": "processing_window_closed",
                }
            return queue_watch.admit(config, observer, entry, write_note=False)

        def before_stage(stage):
            work = queue_watch.stage_work(stage)
            if work:
                admission = queue_watch.admit(
                    config,
                    observer,
                    {"decision": "ready_local", "remaining_work": work},
                    write_note=False,
                )
                if admission["decision"] not in scheduler.READY:
                    return admission["reason_code"], now()
            return None

        try:
            with database(config.database, readonly=True) as db:
                fence(db, "", None)
            result = queue_worker.run_queue(
                config,
                job_id=grant["job_id"],
                grant_id=grant["id"],
                agent_fence=fence,
                no_download=not grant["download_digest"],
                unattended=True,
                admit=admit,
                before_stage=before_stage,
                cancel=self.stop,
            )
        except LockBusy:
            return "agent_grant_expired" if grant["expires_at"] <= now() else None
        except RequestError as error:
            if self.stop.is_set() and error.code == "cancellation_requested":
                return None
            if error.code == "database_busy" and grant["expires_at"] > now():
                return None
            return error.code
        except (AKBError, OSError):
            return "operation_failed"
        if result["processed"]:
            return result["results"][0]["outcome"]
        if self.stop.is_set():
            return None
        with database(config.database, readonly=True) as db:
            try:
                fence(db, "", None)
            except RequestError as error:
                return error.code
        skipped = next(iter(result["skipped_schedule"]), {})
        if skipped.get("decision", "").startswith("deferred_"):
            return None
        return skipped.get("reason_code") or "job_not_eligible"
