"""Queue worker, durable checkpoints, lease heartbeat, and recovery."""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from akb import (
    connectivity,
    external_usage,
    inbox,
    library,
    notes,
    queries,
    reassessment,
    records,
    scheduler,
    search,
)
from akb.config import Config, load_config
from akb.config_service import relevance_scope_fingerprint
from akb.errors import AKBError, LocalServiceError, ProcessingError, RequestError
from akb.intelligence import pipeline
from akb.intelligence.providers import (
    PROVIDER_SPECS,
    ProviderError,
    ProviderRouter,
    WorkloadAuthorization,
    intelligence_mode,
    model_for_provider,
)
from akb.paths import managed_child, source_platform
from akb.process_control import cancellation_check
from akb.processing import next_request
from akb.queue_service import (
    claim_job_by_id,
    complete_attempt,
    config_routing_fingerprint,
    get_job,
    reclaim_expired_leases,
    renew_lease,
    require_queue_schema,
    sanitize_error,
    verify_active_ownership,
)
from akb.storage import checkpointed, database, json_text, now, processor_lock

CHECKPOINT_STAGES = (
    "source_validated",
    "staged_verified",
    "provider_authorized",
    "evidence_extracted",
    "knowledge_published",
    "derived_finalized",
)

MAX_REPORTED_SKIPS = 200
CLAIM_RACES = frozenset(
    {"job_already_claimed", "job_not_eligible", "not_found", "reconciliation_required"}
)
# An incomplete result with one of these flags lacks an answer that a later attempt can supply.
RETRY_FLAGS = (
    "routing_backend_failed",
    "synthesis_retry_required",
    "speech_backend_unavailable",
    "ocr_backend_unavailable",
    "vision_backend_unavailable",
    "vision_frame_failed",
)

STAGE_DEPENDENCIES: dict[str, tuple[str, ...]] = {
    "source_validated": (),
    "staged_verified": ("source_validated",),
    "provider_authorized": ("source_validated",),
    "evidence_extracted": ("source_validated", "staged_verified"),
    "knowledge_published": ("source_validated", "evidence_extracted"),
    "derived_finalized": ("knowledge_published",),
}


def require_checkpoint_schema(conn: sqlite3.Connection | None) -> sqlite3.Connection:
    db = require_queue_schema(conn)
    if not checkpointed(db):
        raise RequestError(
            "Workspace database requires schema migration (v6) for checkpoints and recovery. "
            "Run a writable queue command to upgrade additively.",
            "migration_required",
        )
    return db


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _artifact_sha256(workspace: Path, rel_path: str) -> tuple[bool, str]:
    if not rel_path:
        return True, ""
    try:
        parts = Path(rel_path).parts
        target = workspace
        for part in parts:
            target = managed_child(target, part)
        if not target.is_file():
            return False, ""
        return True, records.file_digest(target)
    except (AKBError, OSError):
        return False, ""


def _stage_config_fingerprint(config: Config, stage: str) -> str:
    if stage in {"source_validated", "staged_verified", "derived_finalized"}:
        return "deterministic-v2"
    if stage == "evidence_extracted":
        ocr_dict = {k: str(v) if isinstance(v, Path) else v for k, v in asdict(config.ocr).items()}
        return _sha256_text(
            json_text(
                {
                    "ocr": ocr_dict,
                    "whisper": {
                        "language": config.language,
                        "multilingual": config.multilingual,
                        "model_sha256": config.model_sha256 or "",
                    },
                    "vision": config.intelligence.vision,
                }
            )
        )[:16]
    return _sha256_text(
        json_text(
            {
                "routing": config_routing_fingerprint(config),
                "scope": relevance_scope_fingerprint(config),
            }
        )
    )[:16]


def record_checkpoint(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    attempt_id: str,
    source_id: str,
    stage: str,
    status: str,
    input_digest: str = "",
    artifact_path: str = "",
    artifact_sha256: str = "",
    config_fingerprint: str = "",
    provider_id: str = "",
    model_id: str = "",
    error_code: str = "",
    error_summary: str = "",
) -> dict[str, Any]:
    """Durably upsert a stage checkpoint (metadata + artifact hash only, never raw evidence)."""
    db = require_checkpoint_schema(conn)
    chk_id = f"chk-{uuid.uuid4().hex[:24]}"
    stamp = now()
    with db:
        db.execute(
            """INSERT INTO job_checkpoints (
                id, job_id, attempt_id, source_id, stage, status,
                input_digest, artifact_path, artifact_sha256,
                config_fingerprint, provider_id, model_id, pipeline_version,
                error_code, error_summary, completed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_id, stage) DO UPDATE SET
                attempt_id = excluded.attempt_id,
                status = excluded.status,
                input_digest = excluded.input_digest,
                artifact_path = excluded.artifact_path,
                artifact_sha256 = excluded.artifact_sha256,
                config_fingerprint = excluded.config_fingerprint,
                provider_id = excluded.provider_id,
                model_id = excluded.model_id,
                pipeline_version = excluded.pipeline_version,
                error_code = excluded.error_code,
                error_summary = excluded.error_summary,
                completed_at = excluded.completed_at""",
            (
                chk_id,
                job_id,
                attempt_id,
                source_id,
                stage,
                status,
                input_digest,
                artifact_path,
                artifact_sha256,
                config_fingerprint,
                sanitize_error(provider_id, max_len=64),
                sanitize_error(model_id, max_len=128),
                pipeline.SCHEMA_VERSION,
                sanitize_error(error_code, max_len=64),
                sanitize_error(error_summary),
                stamp,
            ),
        )
    row = db.execute(
        "SELECT * FROM job_checkpoints WHERE job_id = ? AND stage = ?", (job_id, stage)
    ).fetchone()
    return dict(row)


def list_checkpoints(conn: sqlite3.Connection | None, job_id: str) -> dict[str, Any]:
    db = require_checkpoint_schema(conn)
    job = get_job(db, job_id)
    rows = db.execute(
        "SELECT * FROM job_checkpoints WHERE job_id = ? ORDER BY completed_at ASC, stage ASC",
        (job_id,),
    ).fetchall()
    dispatches = db.execute(
        "SELECT * FROM job_dispatch_markers WHERE job_id = ? ORDER BY created_at DESC",
        (job_id,),
    ).fetchall()
    return {
        "job_id": job["id"],
        "source_id": job["source_id"],
        "checkpoints": [dict(r) for r in rows],
        "dispatch_markers": [dict(r) for r in dispatches],
    }


def inspect_checkpoints(
    conn: sqlite3.Connection | None, config: Config, job_id: str
) -> dict[str, Any]:
    """List checkpoints with the reuse decision that the next attempt would make now."""
    db = require_checkpoint_schema(conn)
    found = list_checkpoints(db, job_id)
    row = db.execute("SELECT payload FROM sources WHERE id = ?", (found["source_id"],)).fetchone()
    digest = _sha256_text(json_text(json.loads(row["payload"]))) if row is not None else ""
    for item in found["checkpoints"]:
        stage = item["stage"]
        valid, reason = validate_checkpoint(
            config,
            item,
            expected_input_digest=digest,
            # Published knowledge remains reusable when only provider routing changed.
            expected_config_fingerprint=None
            if stage == "knowledge_published"
            else _stage_config_fingerprint(config, stage),
        )
        item.update(valid=valid, reason=reason, reusable=valid and stage == "knowledge_published")
    return found


def validate_checkpoint(
    config: Config,
    checkpoint: dict[str, Any] | None,
    *,
    expected_input_digest: str,
    expected_config_fingerprint: str | None = None,
    dependency_valid: bool = True,
) -> tuple[bool, str]:
    """Validate whether a stored checkpoint may be safely reused."""
    if checkpoint is None:
        return False, "missing"
    if not dependency_valid:
        return False, "dependency_invalidated"
    if checkpoint.get("status") not in {"completed", "reused", "skipped"}:
        return False, f"status_{checkpoint.get('status', 'unknown')}"
    if checkpoint.get("pipeline_version") != pipeline.SCHEMA_VERSION:
        return False, "pipeline_version_changed"
    if checkpoint.get("input_digest") != expected_input_digest:
        return False, "input_changed"
    if (
        expected_config_fingerprint is not None
        and checkpoint.get("config_fingerprint") != expected_config_fingerprint
    ):
        return False, "config_changed"
    rel = checkpoint.get("artifact_path") or ""
    if rel:
        exists, actual_sha = _artifact_sha256(config.workspace, rel)
        if not exists:
            return False, "artifact_missing"
        expected_sha = checkpoint.get("artifact_sha256") or ""
        if not expected_sha or actual_sha != expected_sha:
            return False, "artifact_corrupted"
    return True, "valid"


def record_dispatch_intent(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    attempt_id: str,
    operation: str,
    provider_id: str = "",
    model_id: str = "",
) -> str:
    """Persist a non-secret dispatch-intent marker before an externally observable call."""
    db = require_checkpoint_schema(conn)
    marker_id = f"dsp-{uuid.uuid4().hex[:24]}"
    stamp = now()
    with db:
        db.execute(
            """INSERT INTO job_dispatch_markers (
                id, job_id, attempt_id, operation, provider_id, model_id,
                status, quota_uncertain, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'dispatched', 0, ?, ?)""",
            (
                marker_id,
                job_id,
                attempt_id,
                sanitize_error(operation, max_len=64),
                sanitize_error(provider_id, max_len=64),
                sanitize_error(model_id, max_len=128),
                stamp,
                stamp,
            ),
        )
    return marker_id


def update_dispatch_marker(
    conn: sqlite3.Connection,
    marker_id: str,
    *,
    status: str,
    quota_uncertain: bool = False,
) -> None:
    db = require_checkpoint_schema(conn)
    with db:
        db.execute(
            """UPDATE job_dispatch_markers
            SET status = ?, quota_uncertain = ?, updated_at = ?
            WHERE id = ?""",
            (status, int(quota_uncertain), now(), marker_id),
        )


class _LeaseHeartbeat:
    """Background lease renewer using its own SQLite connection (never holds write locks)."""

    def __init__(
        self,
        db_path: Path,
        job_id: str,
        owner_id: str,
        lease_token: str,
        *,
        lease_seconds: int,
        renew_interval: float,
    ) -> None:
        self.db_path = db_path
        self.job_id = job_id
        self.owner_id = owner_id
        self.lease_token = lease_token
        self.lease_seconds = lease_seconds
        self.renew_interval = max(0.05, float(renew_interval))
        self.stop_event = threading.Event()
        self.ownership_lost = threading.Event()
        self.cancel_observed = threading.Event()
        self.renew_count = 0
        self.last_error = ""
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self._thread.join(timeout=2.0)

    def _loop(self) -> None:
        while not self.stop_event.wait(self.renew_interval):
            try:
                with database(self.db_path) as hconn:
                    if hconn is None:
                        continue
                    hconn.execute("PRAGMA busy_timeout = 3000")
                    row = hconn.execute(
                        "SELECT cancel_requested FROM processing_jobs WHERE id = ?",
                        (self.job_id,),
                    ).fetchone()
                    if row is not None and bool(row["cancel_requested"]):
                        self.cancel_observed.set()
                    renew_lease(
                        hconn,
                        self.job_id,
                        self.owner_id,
                        self.lease_token,
                        lease_seconds=self.lease_seconds,
                    )
                    self.renew_count += 1
            except RequestError as exc:
                self.last_error = exc.code
                if exc.code == "job_ownership_mismatch":
                    self.ownership_lost.set()
                    return
            except Exception as exc:
                self.last_error = sanitize_error(str(exc), max_len=80)


def _retry_reason(record: dict[str, Any]) -> str:
    """Name the failed operation behind an incomplete result, if trying again can help."""
    if record.get("status") != "incomplete":
        return ""
    flags = set(record.get("review_flags") or ())
    return next((flag for flag in RETRY_FLAGS if flag in flags), "")


def _retry_delay(conn: sqlite3.Connection, config: Config, attempts: int, code: str = "") -> int:
    """Back off between attempts, and wait for the shared media pause when it caused the stop."""
    settings = config.inbox
    delay = settings.retry_backoff_seconds * 2 ** max(0, attempts - 1)
    delay = min(delay, settings.max_retry_backoff_seconds)
    if code in {"rate_limited", "request_cooldown"}:
        delay = max(delay, math.ceil(next_request(conn) - time.time()))
    return delay


# Attempts of one job that look like a lost connection but are not confirmed as one. A single host
# that never answers still ends in an ordinary failure. A confirmed outage has no such limit.
OFFLINE_ATTEMPTS = 5


def _offline(
    conn: sqlite3.Connection, config: Config, job_id: str, source_id: str, code: str
) -> bool:
    """Report whether an attempt failed because this computer had no connection."""
    if code not in connectivity.NETWORK_CODES | {"download_transient"}:
        return False
    if connectivity.confirmed_outage(config.workspace, connectivity.source_host(source_id)):
        return True
    if code == "download_transient":
        return False
    if code != "download_dns" and not connectivity.Gate().suspected(config.workspace):
        return False
    marks = ",".join("?" * len(connectivity.NETWORK_CODES))
    earlier = conn.execute(
        f"SELECT COUNT(*) FROM processing_attempts WHERE job_id = ? AND error_code IN ({marks})",
        (job_id, *sorted(connectivity.NETWORK_CODES)),
    ).fetchone()[0]
    return earlier < OFFLINE_ATTEMPTS


def _ensure_manual_source_ready(
    conn: sqlite3.Connection,
    config: Config,
    source_id: str,
    post: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    """Verify staged file (if any) and normalize manual source payload for pipeline.run_source."""
    staged_info = post.get("staged_file")
    verified_staged = False
    if staged_info and isinstance(staged_info, dict):
        sub_row = conn.execute(
            """SELECT * FROM inbox_submissions
            WHERE source_id = ? AND staged_path != ''
            ORDER BY created_at DESC, rowid DESC LIMIT 1""",
            (source_id,),
        ).fetchone()
        if sub_row is None:
            raise RequestError(
                f"Staged submission metadata missing for source '{source_id}'.",
                "staged_missing",
            )
        sub_dict = dict(sub_row)
        inbox.verify_staged_file(config, sub_dict)
        verified_staged = True
        rel_staged = sub_dict["staged_path"]
        staged_file = config.workspace
        for part in Path(rel_staged).parts:
            staged_file = managed_child(staged_file, part)
        data = staged_file.read_bytes()
        name = staged_info.get("name") or staged_file.name
        supplied = library.supplied_file(Path(name), data)
        lib_rel = library.store(config.workspace, supplied)
        post = {
            **post,
            "file": {
                "path": lib_rel,
                "name": supplied.name or name,
                "sha256": supplied.digest,
                "bytes": len(supplied.data),
            },
        }
    if post.get("platform") == "manual":
        post.setdefault("hashtags", [])
        post.setdefault("category", "")
        post.setdefault("creator", "")
        post.setdefault("type", "")
        post.setdefault("description", "")
        post.setdefault("origin_url", "")
        post.setdefault("proposed_title", post.get("title") or source_id)
        post.setdefault("file", None)
        post.setdefault("provenance", [])
        with conn:
            conn.execute(
                "UPDATE sources SET payload = ? WHERE id = ?",
                (json_text(post), source_id),
            )
    return post, verified_staged


class _WorkerAbort(Exception):
    """Internal control-flow abort that bypasses pipeline AKBError handlers."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        defer_until: str = "",
        retryable: bool = False,
        counted: bool = True,
        before_dispatch: bool = False,
    ) -> None:
        super().__init__(message)
        # Nothing was sent, and the pipeline had saved every earlier answer of this source.
        self.before_dispatch = before_dispatch
        self.code = code
        self.message = message
        self.counted = counted
        self.defer_until = defer_until
        self.retryable = retryable


@dataclass
class _RequestBudget:
    requests_used: int = 0
    failures_seen: int = 0
    sources: set[str] = field(default_factory=set)


class _FencedTrackingClient:
    """Proxy enforcing live fencing, per-operation authorization, request accounting, and dispatch markers."""

    supports_operation = True

    def __init__(
        self,
        inner: Any,
        *,
        conn: sqlite3.Connection,
        config: Config,
        job_id: str,
        attempt_id: str,
        source_id: str,
        fence: Callable[[], None],
        workload_auth: WorkloadAuthorization | None,
        unattended: bool = False,
        now_iso: str | None = None,
        config_file: Path | None = None,
        budget: _RequestBudget | None = None,
        owner_fence: Callable[[], None] | None = None,
    ) -> None:
        self._inner = inner
        self._owner_fence = owner_fence or fence
        self._conn = conn
        self._config = config
        self._config_file = config_file
        self._job_id = job_id
        self._attempt_id = attempt_id
        self._source_id = source_id
        self._fence = fence
        self._workload_auth = workload_auth
        self._unattended = unattended
        self._now_iso = now_iso
        self.budget = budget if budget is not None else _RequestBudget()
        self.active_dispatch_ids: list[str] = []
        self.completed_dispatch_ids: list[str] = []
        self._dispatch_stack: list[tuple[str | None, str, str]] = []
        self._last_failure: tuple[ProviderError, dict[str, Any]] | None = None
        self._local_seen = False
        self._uses_router_hooks = isinstance(inner, ProviderRouter)
        if self._uses_router_hooks:
            inner.workload_authorization = workload_auth
            inner._dispatch_managed = True
            inner._before_dispatch = self._hook_before_dispatch
            inner._after_dispatch = self._hook_after_dispatch

    def _hook_before_dispatch(self, prov_id: str, op: str, model_id: str, has_images: bool) -> None:
        self._fence()
        marker_id: str | None = None
        if prov_id != "ollama":
            live_cfg = self._live_config()
            configured = intelligence_mode(self._config)["operations"].get(op)
            fallback = prov_id != configured
            if (
                self._workload_auth
                and self._workload_auth.routes
                and (
                    intelligence_mode(live_cfg)["operations"].get(op) != configured
                    or model_for_provider(live_cfg, prov_id, vision=has_images, operation=op)
                    != model_id
                )
            ):
                raise _WorkerAbort(
                    "authorization_required", "The configured external route changed."
                )
            if fallback and (
                live_cfg.providers.fallback != "explicit_external"
                or (
                    PROVIDER_SPECS[prov_id].support_tier == "experimental_cli"
                    and not live_cfg.providers.allow_experimental_fallback
                )
            ):
                raise _WorkerAbort(
                    "authorization_required", "External fallback consent is unavailable."
                )
            ok_auth, auth_code, auth_msg = scheduler.authorize_dispatch(
                live_cfg,
                prov_id,
                op,
                source_id=self._source_id,
                model_id=model_id,
                has_images=has_images,
                fallback=fallback,
                workload_auth=self._workload_auth,
                requests_used=self.budget.requests_used,
                failures_seen=self.budget.failures_seen,
                unattended=self._unattended,
                now_iso=self._now_iso,
            )
            if not ok_auth:
                raise _WorkerAbort(auth_code, auth_msg)
            if fallback and (
                state := scheduler.active_cooldown_for(self._conn, prov_id, self._now_iso or now())
            ):
                raise _WorkerAbort(
                    "owner_intervention_required"
                    if state["owner_action_required"]
                    else "provider_cooldown",
                    "The authorized fallback provider is currently held by the scheduler.",
                )
            if (
                self._workload_auth is not None
                and self._source_id not in self.budget.sources
                and len(self.budget.sources) >= self._workload_auth.max_sources
            ):
                raise _WorkerAbort(
                    "authorization_budget_exhausted", "Workload source budget exhausted."
                )
            # Consume request budget BEFORE dispatch (never restored on uncertain outcome).
            with self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                self._fence()
                if self._unattended:
                    ubudget = scheduler.unattended_external_budget(
                        self._conn, live_cfg, now_iso=self._now_iso
                    )
                    if not ubudget["enabled"] or prov_id not in ubudget["allowed_providers"]:
                        raise _WorkerAbort(
                            "authorization_required",
                            "Unattended external processing is disabled or not permitted for this provider.",
                        )
                    if ubudget["daily_limit_reached"]:
                        raise _WorkerAbort(
                            "unattended_daily_request_limit_reached",
                            f"Unattended daily external request allowance reached "
                            f"({ubudget['requests_used_today']}/{ubudget['daily_request_limit']}).",
                            defer_until=ubudget["next_reset_at"],
                            retryable=True,
                            counted=False,
                            before_dispatch=True,
                        )
                    if ubudget["failure_limit_reached"]:
                        raise _WorkerAbort(
                            "unattended_failure_limit_reached",
                            f"Unattended external failure limit reached "
                            f"({ubudget['failures_last_hour']}/{ubudget['hourly_failure_limit']}).",
                            defer_until=scheduler._utc_after(600, base=self._now_iso or now()),
                            retryable=True,
                            counted=False,
                            before_dispatch=True,
                        )
                else:
                    today = external_usage.allowance(self._conn, live_cfg, self._now_iso)
                    if today["remaining"] <= 0:
                        raise _WorkerAbort(
                            external_usage.DAILY_LIMIT,
                            external_usage.reached_message(today),
                            defer_until=today["next_reset_at"],
                            retryable=True,
                            counted=False,
                            before_dispatch=True,
                        )
                marker_id = record_dispatch_intent(
                    self._conn,
                    job_id=self._job_id,
                    attempt_id=self._attempt_id,
                    operation=f"external_{op}",
                    provider_id=prov_id,
                    model_id=model_id,
                )
            self.budget.requests_used += 1
            self.budget.sources.add(self._source_id)
            self.active_dispatch_ids.append(marker_id)
        self._dispatch_stack.append((marker_id, prov_id, f"external_{op}"))

    def _hook_after_dispatch(
        self,
        prov_id: str,
        op: str,
        model_id: str,
        has_images: bool,
        error: BaseException | None,
    ) -> None:
        marker_id, rec_prov, _ = (
            self._dispatch_stack.pop()
            if self._dispatch_stack
            else (None, prov_id, f"external_{op}")
        )
        if error is None:
            if rec_prov != "ollama":
                scheduler.record_provider_success(self._conn, rec_prov, now_iso=self._now_iso)
            if marker_id is not None:
                update_dispatch_marker(
                    self._conn, marker_id, status="response_received", quota_uncertain=True
                )
                if marker_id in self.active_dispatch_ids:
                    self.active_dispatch_ids.remove(marker_id)
                self.completed_dispatch_ids.append(marker_id)
            return
        if marker_id is not None:
            self.budget.failures_seen += 1
        if isinstance(error, ProviderError):
            retry_after = getattr(error, "retry_after_seconds", None)
            reset_at = getattr(error, "reset_at", None)
            obs = scheduler.record_provider_failure(
                self._conn,
                self._config,
                error.provider or rec_prov,
                error_code=error.code,
                error_summary=str(error),
                retry_after_seconds=retry_after,
                reset_at=reset_at,
                now_iso=self._now_iso,
            )
            self._last_failure = (error, obs)
            cls = obs["classification"]
            if marker_id is not None:
                is_uncertain = cls["category"] == "uncertain_external"
                update_dispatch_marker(
                    self._conn,
                    marker_id,
                    status="uncertain" if is_uncertain else "failed",
                    quota_uncertain=is_uncertain,
                )
                if not is_uncertain and marker_id in self.active_dispatch_ids:
                    self.active_dispatch_ids.remove(marker_id)
                if is_uncertain and self._workload_auth and self._workload_auth.routes:
                    raise _WorkerAbort(error.code, str(error))
            return
        if marker_id is not None:
            update_dispatch_marker(self._conn, marker_id, status="uncertain", quota_uncertain=True)

    def settle_received(self, fence: Callable[[], None] | None = None) -> None:
        """Close a finished response window without asserting individual acceptance."""
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            (fence or self._fence)()
            self._conn.executemany(
                """UPDATE job_dispatch_markers SET quota_uncertain = 0, updated_at = ?
                   WHERE id = ? AND status = 'response_received'""",
                [(now(), mid) for mid in self.completed_dispatch_ids],
            )
        self.completed_dispatch_ids.clear()

    def settle_saved(self) -> None:
        """Close the window of answers that a pipeline stage saved or refused.

        A later failure, such as a download, says nothing about them. A request without a known
        outcome is not among them and keeps its protection.
        """
        if self.completed_dispatch_ids:
            self.settle_received(self._owner_fence)

    def mark_unpersisted_uncertain(self) -> str | None:
        """Preserve uncertainty if a crash/abort occurs after response receipt before durable persistence."""
        last_id: str | None = None
        for mid in self.completed_dispatch_ids + self.active_dispatch_ids:
            update_dispatch_marker(self._conn, mid, status="uncertain", quota_uncertain=True)
            last_id = mid
        self.completed_dispatch_ids.clear()
        self.active_dispatch_ids.clear()
        return last_id

    def _live_config(self) -> Config:
        if self._config_file is None:
            return self._config
        try:
            return load_config(self._config_file, environ={})
        except Exception as exc:
            raise _WorkerAbort(
                "invalid_configuration",
                f"Live security-sensitive configuration reload failed (fail closed): {exc}",
            ) from None

    @property
    def checked(self) -> dict:
        return getattr(self._inner, "checked", {})

    @property
    def provenance_history(self) -> list:
        return getattr(self._inner, "provenance_history", [])

    @property
    def last_metrics(self) -> dict:
        return getattr(self._inner, "last_metrics", {})

    @property
    def last_provenance(self) -> dict:
        return getattr(self._inner, "last_provenance", {})

    def selected_for(self, operation: str = "default") -> str:
        if hasattr(self._inner, "selected_for"):
            return self._inner.selected_for(operation)
        return intelligence_mode(self._config)["operations"].get(operation, "ollama")

    def optional_request_allowed(self, operation: str) -> bool:
        """Tell an optional step whether one more request fits the owner's workload budget."""
        auth = self._workload_auth
        routed = intelligence_mode(self._config)["operations"].get(operation)
        provider = routed or self.selected_for(operation)
        if auth is None or provider == "ollama":
            return True
        if operation == "vision":
            model = self.model_for(operation, vision=True) or "(client-default)"
            if not auth.allow_images or (
                auth.routes and not auth.matching_route(provider, model, operation, fallback=False)
            ):
                return False
        return self.budget.requests_used < auth.max_requests

    def model_for(self, operation: str = "default", *, vision: bool = False) -> str:
        if hasattr(self._inner, "model_for"):
            return self._inner.model_for(operation, vision=vision)
        return ""

    def check(self, model: str, *, vision: bool = False, operation: str = "default") -> dict:
        self._fence()
        selected = self.selected_for("vision" if vision else operation)
        try:
            info = self._inner.check(model, vision=vision, operation=operation)
        except LocalServiceError as exc:
            # Nothing was asked of the model. Hold all local work instead of using up its attempts.
            observed = scheduler.record_provider_failure(
                self._conn,
                self._config,
                selected,
                error_code="service_unavailable",
                error_summary=str(exc),
                now_iso=self._now_iso,
            )
            raise _WorkerAbort(
                "service_unavailable",
                str(exc),
                defer_until=observed["cooldown_until"],
                retryable=True,
                counted=False,
            ) from None
        if selected == "ollama" and not self._local_seen:
            self._local_seen = True
            scheduler.clear_local_outage(self._conn, selected, now_iso=self._now_iso)
        return info

    def chat(self, *args, **kwargs) -> dict:
        self._fence()
        op = kwargs.get("operation") or ("vision" if kwargs.get("image") else "synthesis")
        mode = intelligence_mode(self._config)
        prov_id = mode["operations"].get(op, self.selected_for(op))
        model_id = self.model_for(op, vision=(op == "vision"))
        has_images = op == "vision" or bool(kwargs.get("image"))
        self._last_failure = None
        if not self._uses_router_hooks:
            self._hook_before_dispatch(prov_id, op, model_id, has_images)
        try:
            response = self._inner.chat(*args, **kwargs)
        except ProviderError as exc:
            if not self._uses_router_hooks:
                self._hook_after_dispatch(prov_id, op, model_id, has_images, exc)
            obs = (
                self._last_failure[1] if self._last_failure and self._last_failure[0] is exc else {}
            )
            cls = obs.get("classification") or scheduler.classify_provider_error(
                exc.code,
                str(exc),
                retry_after_seconds=getattr(exc, "retry_after_seconds", None),
                reset_at=getattr(exc, "reset_at", None),
            )
            cooldown_until = obs.get("cooldown_until") or ""
            if cls["retryable"] and cooldown_until:
                raise _WorkerAbort(
                    exc.code, str(exc), defer_until=cooldown_until, retryable=True
                ) from None
            if cls["category"] in {
                "auth_required",
                "billing_required",
                "config_invalid",
                "authorization_required",
                "security_violation",
                "uncertain_external",
            }:
                raise _WorkerAbort(exc.code, str(exc)) from None
            raise
        except BaseException as exc:
            if not self._uses_router_hooks:
                self._hook_after_dispatch(prov_id, op, model_id, has_images, exc)
            raise
        if not self._uses_router_hooks:
            self._hook_after_dispatch(prov_id, op, model_id, has_images, None)
        return response


def _check_execution_authorization(
    config: Config,
    *,
    needs_vision: bool,
    workload_auth: WorkloadAuthorization | None,
    operations: tuple[str, ...] | None = None,
    source_id: str = "",
    unattended: bool = False,
    now_iso: str | None = None,
) -> tuple[bool, str, str, list[dict[str, Any]]]:
    """Delegate execution authorization to scheduler.authorize_dispatch (single source of truth)."""
    mode = intelligence_mode(config)
    if operations is not None:
        ops = list(operations)
    else:
        ops = ["relevance", "synthesis"]
        if needs_vision and config.intelligence.vision:
            ops.append("vision")
    for op in ops:
        prov_id = mode["operations"].get(op, "ollama")
        ok, code, msg = scheduler.authorize_dispatch(
            config,
            prov_id,
            op,
            source_id=source_id,
            model_id=model_for_provider(config, prov_id, operation=op, vision=(op == "vision")),
            has_images=(op == "vision"),
            workload_auth=workload_auth,
            unattended=unattended,
            now_iso=now_iso,
        )
        if not ok:
            return False, code, msg, []
    return True, "", "", []


def plan_queue_run(
    conn: sqlite3.Connection | None,
    config: Config,
    *,
    limit: int | None = None,
    job_id: str | None = None,
    workload_auth: WorkloadAuthorization | None = None,
    no_download: bool = False,
    unattended: bool = False,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Read-only, zero-side-effect provider-aware dry-run execution plan."""
    return scheduler.build_schedule_plan(
        conn,
        config,
        limit=limit,
        job_id=job_id,
        workload_auth=workload_auth,
        no_download=no_download,
        unattended=unattended,
        now_iso=now_iso,
        owner_takeover=not unattended,
    )


def _classify_outcome(record: dict[str, Any]) -> str:
    status = record.get("status", "incomplete")
    flags = set(record.get("review_flags") or ())
    if status == "complete":
        if "referenced_resource_unavailable" in flags or (
            "resource_url" in (record.get("knowledge") or {}).get("missing", [])
        ):
            return "complete_missing_resources"
        return "knowledge_extracted"
    if status == "irrelevant":
        return "irrelevant"
    if status == "needs_review":
        return "needs_review"
    return "incomplete"


def _emit_progress(
    callback: Callable[[dict[str, Any]], None] | None,
    *,
    job_id: str,
    source_id: str,
    stage: str,
    status: str,
    reused: bool = False,
    elapsed_s: float = 0.0,
    outcome: str = "",
) -> None:
    if callback is None:
        return
    callback(
        {
            "job_id": job_id,
            "source_id": source_id,
            "stage": stage,
            "status": status,
            "reused": reused,
            "elapsed_s": round(elapsed_s, 3),
            "outcome": outcome,
        }
    )


def _execute_claimed_job(
    conn: sqlite3.Connection,
    config: Config,
    claim: dict[str, Any],
    *,
    owner_id: str,
    no_download: bool,
    write_note: bool,
    fresh: bool,
    workload_auth: WorkloadAuthorization | None,
    unattended: bool,
    now_iso: str | None,
    config_file: Path | None,
    client_factory: Callable[[Config, WorkloadAuthorization | None], Any] | None,
    on_progress: Callable[[dict[str, Any]], None] | None,
    budget: _RequestBudget,
    cancel: threading.Event | None,
    before_stage: Callable[[str], tuple[str, str] | None] | None,
    agent_fence: Callable[[sqlite3.Connection, str, str | None], None] | None = None,
) -> dict[str, Any]:
    job = claim["job"]
    job_id = job["id"]
    attempt_id = claim["attempt_id"]
    lease_token = claim["lease_token"]
    source_id = job["source_id"]
    started = time.perf_counter()

    heartbeat = _LeaseHeartbeat(
        config.database,
        job_id,
        owner_id,
        lease_token,
        lease_seconds=config.inbox.lease_seconds,
        renew_interval=config.inbox.lease_renew_seconds,
    )
    heartbeat.start()
    active_dispatch_id: str | None = None
    reused_stages: list[str] = []
    completed_stages: list[str] = []
    retry_reason = ""

    def _fence(*, check_cancel=True) -> None:
        if heartbeat.ownership_lost.is_set():
            raise _WorkerAbort("job_ownership_mismatch", "Worker ownership lost during execution.")
        if check_cancel and (heartbeat.cancel_observed.is_set() or (cancel and cancel.is_set())):
            raise _WorkerAbort("cancellation_requested", "Cancellation requested during execution.")
        try:
            verify_active_ownership(conn, job_id, owner_id, lease_token, check_cancel=check_cancel)
            if agent_fence is not None:
                agent_fence(conn, attempt_id, None)
        except RequestError as exc:
            raise _WorkerAbort(exc.code, str(exc)) from None

    @contextmanager
    def _media_dispatch() -> Iterator[None]:
        """Mark one media request from just before it starts until its outcome is known."""
        nonlocal active_dispatch_id
        _fence()
        if agent_fence is not None:
            try:
                agent_fence(conn, attempt_id, post.get("url", ""))
            except RequestError as exc:
                raise _WorkerAbort(exc.code, str(exc)) from None
        active_dispatch_id = record_dispatch_intent(
            conn,
            job_id=job_id,
            attempt_id=attempt_id,
            operation="media_acquisition",
            provider_id=source_platform(post) or "",
        )
        status = ""
        # A timeout or an interruption leaves the marker active, so it becomes uncertain.
        try:
            yield
            status = "persisted"
        except ProcessingError as exc:
            if exc.code == "download_timeout":
                raise
            status = "failed"
            raise
        finally:
            if status:
                update_dispatch_marker(conn, active_dispatch_id, status=status)
                active_dispatch_id = None

    cancellation_token = cancellation_check.set(_fence)
    try:
        _emit_progress(
            on_progress,
            job_id=job_id,
            source_id=source_id,
            stage="reassessment" if job["job_type"] == "reassess" else "source_validated",
            status="started",
            elapsed_s=time.perf_counter() - started,
        )
        # Stage 0: dedicated queued reassessment path using existing akb.reassessment service
        if job["job_type"] == "reassess":
            _fence()
            mode = intelligence_mode(config)
            prov_id = mode["operations"].get("reassessment", config.providers.default)
            ok_auth, auth_code, auth_msg = scheduler.authorize_dispatch(
                config,
                prov_id,
                "reassessment",
                source_id=source_id,
                model_id=model_for_provider(config, prov_id, operation="reassessment"),
                workload_auth=workload_auth,
                unattended=unattended,
                now_iso=now_iso,
            )
            if not ok_auth:
                blocked = complete_attempt(
                    conn,
                    job_id,
                    owner_id,
                    lease_token,
                    outcome="blocked",
                    error_code=auth_code,
                    error_summary=auth_msg,
                    blocked_reason=auth_code,
                )
                return {
                    "job": blocked["job"],
                    "outcome": auth_code,
                    "reused_stages": reused_stages,
                    "completed_stages": completed_stages,
                    "lease_renewals": heartbeat.renew_count,
                }
            raw_client = (
                client_factory(config, workload_auth)
                if client_factory is not None
                else ProviderRouter(config)
            )
            client = _FencedTrackingClient(
                raw_client,
                conn=conn,
                config=config,
                job_id=job_id,
                attempt_id=attempt_id,
                source_id=source_id,
                fence=_fence,
                workload_auth=workload_auth,
                unattended=unattended,
                now_iso=now_iso,
                config_file=config_file,
                budget=budget,
            )
            try:
                re_res = reassessment.execute_source_in_tx(
                    conn, config, source_id, client=client, fence=_fence
                )
            except BaseException as exc:
                if isinstance(exc, _WorkerAbort) and exc.before_dispatch:
                    client.settle_received(lambda: _fence(check_cancel=False))
                uncertain_id = client.mark_unpersisted_uncertain()
                if uncertain_id is not None:
                    active_dispatch_id = uncertain_id
                raise
            client.settle_received(lambda: _fence(check_cancel=False))
            _fence(check_cancel=False)
            outcome_label = f"reassessed:{re_res['outcome']}"
            failed = re_res["outcome"] == "failed"
            done = complete_attempt(
                conn,
                job_id,
                owner_id,
                lease_token,
                outcome="retry_wait" if failed else "completed",
                outcome_summary=outcome_label,
                error_code="reassessment_failed" if failed else "",
                retry_after_seconds=_retry_delay(conn, config, job["attempts"]),
            )
            return {
                "job": done["job"],
                "outcome": outcome_label,
                "reassessment": re_res,
                "reused_stages": reused_stages,
                "completed_stages": ["source_validated", "reassessment_completed"],
                "lease_renewals": heartbeat.renew_count,
            }

        # Stage 1: source_validated
        _fence()
        src_row = conn.execute("SELECT payload FROM sources WHERE id = ?", (source_id,)).fetchone()
        if src_row is None:
            raise RequestError(f"Source '{source_id}' was not found.", "missing_source")
        raw_payload = src_row["payload"]
        payload_digest = _sha256_text(raw_payload)
        post = json.loads(raw_payload)
        override = records.decision_for(conn, source_id)
        if override and override["decision"] == "irrelevant":
            record_checkpoint(
                conn,
                job_id=job_id,
                attempt_id=attempt_id,
                source_id=source_id,
                stage="source_validated",
                status="completed",
                input_digest=payload_digest,
                config_fingerprint=_stage_config_fingerprint(config, "source_validated"),
            )
            _fence()
            done = complete_attempt(
                conn,
                job_id,
                owner_id,
                lease_token,
                outcome="completed",
                outcome_summary="irrelevant_manual_override",
            )
            _emit_progress(
                on_progress,
                job_id=job_id,
                source_id=source_id,
                stage="source_validated",
                status="completed",
                elapsed_s=time.perf_counter() - started,
                outcome="irrelevant_manual_override",
            )
            return {
                "job": done["job"],
                "outcome": "irrelevant_manual_override",
                "reused_stages": reused_stages,
                "completed_stages": ["source_validated"],
                "lease_renewals": heartbeat.renew_count,
            }

        existing_chks = {
            r["stage"]: dict(r)
            for r in conn.execute(
                "SELECT * FROM job_checkpoints WHERE job_id = ?", (job_id,)
            ).fetchall()
        }
        record_checkpoint(
            conn,
            job_id=job_id,
            attempt_id=attempt_id,
            source_id=source_id,
            stage="source_validated",
            status="completed",
            input_digest=payload_digest,
            config_fingerprint=_stage_config_fingerprint(config, "source_validated"),
        )
        completed_stages.append("source_validated")

        # Stage 2: staged_verified
        _fence()
        post, had_staged = _ensure_manual_source_ready(conn, config, source_id, post)
        payload_digest = _sha256_text(json_text(post))
        record_checkpoint(
            conn,
            job_id=job_id,
            attempt_id=attempt_id,
            source_id=source_id,
            stage="staged_verified",
            status="completed" if had_staged else "skipped",
            input_digest=payload_digest,
            config_fingerprint=_stage_config_fingerprint(config, "staged_verified"),
        )
        completed_stages.append("staged_verified")

        # Check if knowledge_published checkpoint is already valid -> skip straight to derived_finalized!
        # Valid published knowledge can be finalized without repeating inference even if provider routing changed.
        kp_cfg_fp = _stage_config_fingerprint(config, "knowledge_published")
        kp_valid, _ = validate_checkpoint(
            config,
            existing_chks.get("knowledge_published"),
            expected_input_digest=payload_digest,
            expected_config_fingerprint=None,
        )
        rec = None
        if kp_valid and not fresh:
            rec = records.current_record(records.job_path(config, source_id))
        skip_inference = rec is not None

        if skip_inference:
            reused_stages.append("knowledge_published")
            _emit_progress(
                on_progress,
                job_id=job_id,
                source_id=source_id,
                stage="knowledge_published",
                status="reused",
                reused=True,
                elapsed_s=time.perf_counter() - started,
            )

        if not skip_inference:
            # Stage 3: provider_authorized
            _fence()
            needs_vision = bool(post.get("kind") == "image" or post.get("attached_images"))
            ok_auth, auth_code, auth_msg, _ = _check_execution_authorization(
                config,
                needs_vision=needs_vision,
                workload_auth=workload_auth,
                source_id=source_id,
                unattended=unattended,
                now_iso=now_iso,
            )
            if not ok_auth:
                record_checkpoint(
                    conn,
                    job_id=job_id,
                    attempt_id=attempt_id,
                    source_id=source_id,
                    stage="provider_authorized",
                    status="failed",
                    input_digest=payload_digest,
                    config_fingerprint=_stage_config_fingerprint(config, "provider_authorized"),
                    error_code=auth_code,
                    error_summary=auth_msg,
                )
                _fence()
                blocked = complete_attempt(
                    conn,
                    job_id,
                    owner_id,
                    lease_token,
                    outcome="blocked",
                    error_code=auth_code,
                    error_summary=auth_msg,
                    blocked_reason=auth_code,
                )
                return {
                    "job": blocked["job"],
                    "outcome": auth_code,
                    "reused_stages": reused_stages,
                    "completed_stages": completed_stages,
                    "lease_renewals": heartbeat.renew_count,
                }
            record_checkpoint(
                conn,
                job_id=job_id,
                attempt_id=attempt_id,
                source_id=source_id,
                stage="provider_authorized",
                status="completed",
                input_digest=payload_digest,
                config_fingerprint=_stage_config_fingerprint(config, "provider_authorized"),
            )
            completed_stages.append("provider_authorized")

            # Stage 4: extraction & knowledge publication through existing pipeline.run_source
            _fence()
            mode = intelligence_mode(config)
            if client_factory is not None:
                raw_client = client_factory(config, workload_auth)
            else:
                raw_client = ProviderRouter(config)
            client = _FencedTrackingClient(
                raw_client,
                conn=conn,
                config=config,
                job_id=job_id,
                attempt_id=attempt_id,
                source_id=source_id,
                fence=_fence,
                workload_auth=workload_auth,
                unattended=unattended,
                now_iso=now_iso,
                config_file=config_file,
                budget=budget,
                owner_fence=lambda: _fence(check_cancel=False),
            )

            def _stage_cb(msg: str) -> None:
                _fence()
                if before_stage is not None and (deferred := before_stage(msg)) is not None:
                    reason, when = deferred
                    raise _WorkerAbort(
                        reason,
                        "Resource pressure before processing stage.",
                        retryable=True,
                        defer_until=when,
                    )
                _emit_progress(
                    on_progress,
                    job_id=job_id,
                    source_id=source_id,
                    stage=msg,
                    status="running",
                    elapsed_s=time.perf_counter() - started,
                )

            try:
                scoped = {"scoped_download": not no_download} if agent_fence is not None else {}
                rec = pipeline.run_source(
                    conn,
                    config,
                    post,
                    client,
                    offline=no_download,
                    progress=_stage_cb,
                    reprocess=(job["job_type"] == "reprocess"),
                    fresh=fresh,
                    fence=_fence,
                    acquiring=_media_dispatch,
                    **scoped,
                )
            except BaseException as exc:
                if isinstance(exc, _WorkerAbort) and exc.before_dispatch:
                    client.settle_received(lambda: _fence(check_cancel=False))
                uncertain_id = client.mark_unpersisted_uncertain()
                if uncertain_id is not None:
                    active_dispatch_id = uncertain_id
                raise
            retry_reason = _retry_reason(rec)
            # Fence before recording publication checkpoints & derived SQLite updates
            _fence(check_cancel=False)
            job_dir = records.job_path(config, source_id)
            ev_rel = f"extractions/{source_id}/{rec.get('evidence', 'evidence.json')}"
            _, ev_sha = _artifact_sha256(config.workspace, ev_rel)
            record_checkpoint(
                conn,
                job_id=job_id,
                attempt_id=attempt_id,
                source_id=source_id,
                stage="evidence_extracted",
                status="completed",
                input_digest=payload_digest,
                artifact_path=ev_rel,
                artifact_sha256=ev_sha,
                config_fingerprint=_stage_config_fingerprint(config, "evidence_extracted"),
            )
            completed_stages.append("evidence_extracted")

            rec_name = (
                "knowledge.json"
                if managed_child(job_dir, "knowledge.json").is_file()
                else "review.json"
            )
            rec_rel = f"extractions/{source_id}/{rec_name}"
            _, rec_sha = _artifact_sha256(config.workspace, rec_rel)
            provs = rec.get("providers") or []
            last_prov = provs[-1] if provs and isinstance(provs[-1], dict) else {}
            # An unfinished result must not count as published, even if earlier knowledge exists.
            record_checkpoint(
                conn,
                job_id=job_id,
                attempt_id=attempt_id,
                source_id=source_id,
                stage="knowledge_published",
                status="failed" if retry_reason else "completed",
                input_digest=payload_digest,
                artifact_path=rec_rel,
                artifact_sha256=rec_sha,
                config_fingerprint=kp_cfg_fp,
                provider_id=str(last_prov.get("provider", mode["operations"].get("synthesis", ""))),
                model_id=str(last_prov.get("model", "")),
                error_code=retry_reason,
            )
            if not retry_reason:
                completed_stages.append("knowledge_published")
            client.settle_received(lambda: _fence(check_cancel=False))

        # Stage 5: derived_finalized (SQLite records, resources, visuals, FTS5, optional note)
        _fence()
        try:
            paths = notes.note_paths(config.vault) if write_note and config.vault else None
            note_outcome = notes.refresh(conn, config, source_id, vault=write_note, paths=paths)
            if agent_fence is None:
                queries.update_index(conn, config)
            else:
                # Leave unrelated pending entries and embeddings to normal index maintenance.
                resource_ids = conn.execute(
                    "SELECT DISTINCT resource_id FROM resource_references WHERE source_id = ? "
                    "ORDER BY resource_id LIMIT 255",
                    (source_id,),
                )
                search.update(conn, config, entries=(source_id, *(row[0] for row in resource_ids)))
            if write_note and config.vault:
                notes.refresh_indexes(conn, config)
        except RequestError:
            raise
        except Exception as exc:
            record_checkpoint(
                conn,
                job_id=job_id,
                attempt_id=attempt_id,
                source_id=source_id,
                stage="derived_finalized",
                status="failed",
                input_digest=payload_digest,
                config_fingerprint=_stage_config_fingerprint(config, "derived_finalized"),
                error_code="finalization_failed",
                error_summary=str(exc),
            )
            raise RequestError(
                f"Authoritative knowledge was preserved, but derived finalization failed: {exc}",
                "finalization_failed",
            ) from None
        record_checkpoint(
            conn,
            job_id=job_id,
            attempt_id=attempt_id,
            source_id=source_id,
            stage="derived_finalized",
            status="completed",
            input_digest=payload_digest,
            config_fingerprint=_stage_config_fingerprint(config, "derived_finalized"),
        )
        completed_stages.append("derived_finalized")

        outcome_label = _classify_outcome(rec)
        _fence(check_cancel=False)
        done = complete_attempt(
            conn,
            job_id,
            owner_id,
            lease_token,
            outcome="retry_wait" if retry_reason else "completed",
            outcome_summary=outcome_label,
            error_code=retry_reason,
            error_summary="A processing step gave no usable answer. Finished steps are kept."
            if retry_reason
            else "",
            retry_after_seconds=_retry_delay(conn, config, job["attempts"]),
        )
        _emit_progress(
            on_progress,
            job_id=job_id,
            source_id=source_id,
            stage="derived_finalized",
            status="completed",
            elapsed_s=time.perf_counter() - started,
            outcome=outcome_label,
        )
        return {
            "job": done["job"],
            "outcome": outcome_label,
            "note_outcome": note_outcome,
            "reused_stages": reused_stages,
            "completed_stages": completed_stages,
            "lease_renewals": heartbeat.renew_count,
        }

    except KeyboardInterrupt:
        if active_dispatch_id is not None:
            update_dispatch_marker(
                conn, active_dispatch_id, status="uncertain", quota_uncertain=True
            )
            try:
                complete_attempt(
                    conn,
                    job_id,
                    owner_id,
                    lease_token,
                    outcome="blocked",
                    error_code="external_outcome_uncertain",
                    error_summary="Interrupted by Ctrl+C during an external operation; outcome is uncertain.",
                    blocked_reason="external_outcome_uncertain",
                )
            except RequestError:
                pass
        else:
            try:
                complete_attempt(
                    conn,
                    job_id,
                    owner_id,
                    lease_token,
                    outcome="canceled",
                    error_code="interrupted",
                    error_summary="Worker interrupted by Ctrl+C between stages.",
                )
            except RequestError:
                pass
        raise

    except _WorkerAbort as exc:
        if active_dispatch_id is not None:
            update_dispatch_marker(
                conn, active_dispatch_id, status="uncertain", quota_uncertain=True
            )
        if exc.code == "job_ownership_mismatch":
            return {
                "job": get_job(conn, job_id),
                "outcome": "ownership_lost",
                "error_code": exc.code,
                "reused_stages": reused_stages,
                "completed_stages": completed_stages,
                "lease_renewals": heartbeat.renew_count,
            }
        if exc.code == "cancellation_requested":
            outcome = "blocked" if active_dispatch_id is not None else "canceled"
            blocked_reason = "cancellation_unconfirmed" if active_dispatch_id is not None else ""
            done = complete_attempt(
                conn,
                job_id,
                owner_id,
                lease_token,
                outcome=outcome,
                error_code=exc.code,
                error_summary=exc.message,
                blocked_reason=blocked_reason,
            )
            return {
                "job": done["job"],
                "outcome": "cancellation_unconfirmed" if blocked_reason else "canceled",
                "reused_stages": reused_stages,
                "completed_stages": completed_stages,
                "lease_renewals": heartbeat.renew_count,
            }
        if active_dispatch_id is None and exc.retryable and exc.defer_until:
            done = complete_attempt(
                conn,
                job_id,
                owner_id,
                lease_token,
                outcome="retry_wait",
                error_code=exc.code,
                error_summary=exc.message,
                now_iso=now_iso,
                eligible_at=exc.defer_until,
                counted=exc.counted,
            )
            deferred = done["job"]["state"] == "retry_wait"
            return {
                "job": done["job"],
                "outcome": "deferred_cooldown" if deferred else done["job"]["state"],
                "error_code": exc.code,
                "defer_until": exc.defer_until,
                "reused_stages": reused_stages,
                "completed_stages": completed_stages,
                "lease_renewals": heartbeat.renew_count,
            }
        # Live per-dispatch authorization revocation/expiry/consent denial -> blocked
        done = complete_attempt(
            conn,
            job_id,
            owner_id,
            lease_token,
            outcome="blocked",
            error_code=exc.code,
            error_summary=exc.message,
            blocked_reason=exc.code,
        )
        return {
            "job": done["job"],
            "outcome": exc.code,
            "reused_stages": reused_stages,
            "completed_stages": completed_stages,
            "lease_renewals": heartbeat.renew_count,
        }

    except RequestError as exc:
        if active_dispatch_id is not None:
            update_dispatch_marker(
                conn, active_dispatch_id, status="uncertain", quota_uncertain=True
            )
        if exc.code == "job_ownership_mismatch":
            return {
                "job": get_job(conn, job_id),
                "outcome": "ownership_lost",
                "error_code": exc.code,
                "reused_stages": reused_stages,
                "completed_stages": completed_stages,
                "lease_renewals": heartbeat.renew_count,
            }
        if exc.code == "cancellation_requested":
            outcome = "blocked" if active_dispatch_id is not None else "canceled"
            blocked_reason = "cancellation_unconfirmed" if active_dispatch_id is not None else ""
            done = complete_attempt(
                conn,
                job_id,
                owner_id,
                lease_token,
                outcome=outcome,
                error_code=exc.code,
                error_summary=str(exc),
                blocked_reason=blocked_reason,
            )
            return {
                "job": done["job"],
                "outcome": "cancellation_unconfirmed" if blocked_reason else "canceled",
                "reused_stages": reused_stages,
                "completed_stages": completed_stages,
                "lease_renewals": heartbeat.renew_count,
            }
        # Missing/corrupted staged files or missing source -> permanent failure (no blind retry)
        state = "failed"
        done = complete_attempt(
            conn,
            job_id,
            owner_id,
            lease_token,
            outcome=state,
            error_code=exc.code,
            error_summary=str(exc),
        )
        return {
            "job": done["job"],
            "outcome": exc.code,
            "reused_stages": reused_stages,
            "completed_stages": completed_stages,
            "lease_renewals": heartbeat.renew_count,
        }

    except (ProcessingError, ProviderError) as exc:
        code = getattr(exc, "code", "processing_error")
        retryable = bool(getattr(exc, "retryable", False))
        if active_dispatch_id is not None:
            update_dispatch_marker(
                conn, active_dispatch_id, status="uncertain", quota_uncertain=True
            )
            done = complete_attempt(
                conn,
                job_id,
                owner_id,
                lease_token,
                outcome="blocked",
                error_code=code,
                error_summary=str(exc),
                blocked_reason="external_outcome_uncertain",
            )
            return {
                "job": done["job"],
                "outcome": "external_outcome_uncertain",
                "reused_stages": reused_stages,
                "completed_stages": completed_stages,
                "lease_renewals": heartbeat.renew_count,
            }
        target = "retry_wait" if retryable else "failed"
        done = complete_attempt(
            conn,
            job_id,
            owner_id,
            lease_token,
            outcome=target,
            error_code=code,
            error_summary=str(exc),
            retry_after_seconds=_retry_delay(conn, config, job["attempts"], code),
            # The shared media pause stopped this source before it sent anything, and a lost
            # connection says nothing about the source.
            counted=code != "request_cooldown"
            and not _offline(conn, config, job_id, job["source_id"], code),
        )
        return {
            "job": done["job"],
            "outcome": target,
            "error_code": code,
            "reused_stages": reused_stages,
            "completed_stages": completed_stages,
            "lease_renewals": heartbeat.renew_count,
        }

    except Exception as exc:
        if active_dispatch_id is not None:
            update_dispatch_marker(
                conn, active_dispatch_id, status="uncertain", quota_uncertain=True
            )
            done = complete_attempt(
                conn,
                job_id,
                owner_id,
                lease_token,
                outcome="blocked",
                error_code="external_outcome_uncertain",
                error_summary=str(exc),
                blocked_reason="external_outcome_uncertain",
            )
            return {
                "job": done["job"],
                "outcome": "external_outcome_uncertain",
                "reused_stages": reused_stages,
                "completed_stages": completed_stages,
                "lease_renewals": heartbeat.renew_count,
            }
        storage_full = (
            getattr(exc, "errno", None) == errno.ENOSPC
            or getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL
        )
        error_code = "storage_full" if storage_full else "execution_failed"
        try:
            done = complete_attempt(
                conn,
                job_id,
                owner_id,
                lease_token,
                outcome="failed",
                error_code=error_code,
                error_summary=str(exc),
            )
            job_out = done["job"]
        except RequestError:
            job_out = get_job(conn, job_id)
        return {
            "job": job_out,
            "outcome": error_code,
            "reused_stages": reused_stages,
            "completed_stages": completed_stages,
            "lease_renewals": heartbeat.renew_count,
        }
    finally:
        cancellation_check.reset(cancellation_token)
        heartbeat.stop()


def run_queue(
    config: Config,
    *,
    limit: int | None = None,
    job_id: str | None = None,
    no_download: bool = False,
    write_note: bool = False,
    fresh: bool = False,
    dry_run: bool = False,
    owner_id: str | None = None,
    workload_auth: WorkloadAuthorization | None = None,
    unattended: bool = False,
    now_iso: str | None = None,
    config_file: Path | None = None,
    client_factory: Callable[[Config, WorkloadAuthorization | None], Any] | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    admit: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    stopping: Callable[[], bool] | None = None,
    cancel: threading.Event | None = None,
    before_stage: Callable[[str], tuple[str, str] | None] | None = None,
    grant_id: str | None = None,
    agent_fence: Callable[[sqlite3.Connection, str, str | None], None] | None = None,
) -> dict[str, Any]:
    """Manually execute a bounded batch of eligible queue jobs with provider-aware scheduling."""
    if write_note and config.vault is None:
        raise RequestError(
            "Configure paths.vault or AKB_VAULT before requesting --write-note.",
            "invalid_configuration",
        )
    if (grant_id is None) != (agent_fence is None) or (
        grant_id is not None and (job_id is None or admit is None or write_note or workload_auth)
    ):
        raise RequestError("Scoped processing requires one authorized local queue job.")
    if dry_run:
        with database(config.database, readonly=True) as rconn:
            return plan_queue_run(
                rconn,
                config,
                limit=limit,
                job_id=job_id,
                workload_auth=workload_auth,
                no_download=no_download,
                unattended=unattended,
                now_iso=now_iso,
            )

    eff_limit = 1 if job_id else (config.inbox.default_run_limit if limit is None else limit)
    if isinstance(eff_limit, bool) or not isinstance(eff_limit, int) or not 1 <= eff_limit <= 50:
        raise RequestError(
            "Execution limit must be an integer between 1 and 50.", "invalid_request"
        )

    worker_id = owner_id or f"worker-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    results: list[dict[str, Any]] = []
    skipped_schedule: list[dict[str, Any]] = []
    started = time.perf_counter()
    budget = _RequestBudget()

    with processor_lock(config.workspace), database(config.database) as conn:
        db = require_checkpoint_schema(conn)
        seen_skipped: set[str] = set()
        raced: set[str] = set()
        while len(results) < eff_limit:
            if stopping is not None and stopping():
                break
            stamp = now_iso or now()
            with db:
                reclaim_expired_leases(db, now_iso=stamp)
            options = dict(
                workload_auth=workload_auth,
                no_download=no_download,
                unattended=unattended,
                now_iso=stamp,
            )
            owner_takeover = job_id is not None and grant_id is None and not unattended
            chosen_id = None
            position = None
            while True:
                # Every page is bounded. Continue past blocked jobs until one can run.
                decisions, position = (
                    (
                        [
                            scheduler.evaluate_job_schedule(
                                db,
                                config,
                                get_job(db, job_id),
                                scoped_job=grant_id is not None or owner_takeover,
                                **options,
                            )
                        ],
                        None,
                    )
                    if job_id is not None
                    else scheduler.candidate_page(db, config, after=position, **options)
                )
                for ev in decisions:
                    if ev["job_id"] in raced:
                        continue
                    if admit is not None and ev["decision"] in scheduler.READY:
                        ev = admit(ev)
                    if ev["decision"] in scheduler.READY or (
                        job_id is not None
                        and admit is None
                        and ev["decision"]
                        not in {
                            "deferred_cooldown",
                            "deferred_budget",
                            "deferred_eligible_at",
                            "blocked_authentication",
                            "blocked_billing",
                        }
                    ):
                        chosen_id = ev["job_id"]
                        break
                    if ev["job_id"] not in seen_skipped:
                        seen_skipped.add(ev["job_id"])
                        if len(skipped_schedule) < MAX_REPORTED_SKIPS:
                            skipped_schedule.append(ev)
                if chosen_id or position is None or (stopping is not None and stopping()):
                    break
            if chosen_id is None or (stopping is not None and stopping()):
                break
            try:
                if agent_fence is not None:
                    agent_fence(db, "", None)
                claim = claim_job_by_id(
                    db,
                    chosen_id,
                    worker_id,
                    lease_seconds=config.inbox.lease_seconds,
                    now_iso=stamp,
                    grant_id=grant_id,
                    owner_takeover=owner_takeover,
                )
            except RequestError as exc:
                # Another connection changed this job after its evaluation. Use the next one.
                if job_id is not None or exc.code not in CLAIM_RACES:
                    raise
                raced.add(chosen_id)
                continue
            res = _execute_claimed_job(
                db,
                scheduler.local_fallback_config(config, ev.get("local_fallback_operations", [])),
                claim,
                owner_id=worker_id,
                no_download=no_download,
                write_note=write_note,
                fresh=fresh,
                workload_auth=workload_auth,
                unattended=unattended,
                now_iso=now_iso,
                config_file=config_file,
                client_factory=client_factory,
                on_progress=on_progress,
                budget=budget,
                cancel=cancel,
                before_stage=before_stage,
                agent_fence=agent_fence,
            )
            results.append(res)

    return {
        "dry_run": False,
        "worker_id": worker_id,
        "limit": eff_limit,
        "processed": len(results),
        "elapsed_s": round(time.perf_counter() - started, 4),
        "results": results,
        "skipped_schedule": skipped_schedule,
        "skipped_count": len(seen_skipped),
    }
