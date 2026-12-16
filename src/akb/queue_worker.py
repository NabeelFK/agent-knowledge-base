"""Phase 8.2 manual queue worker, durable checkpoints, lease heartbeat, and recovery."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from akb import inbox, library, notes, queries, records
from akb.config import Config
from akb.config_service import relevance_scope_fingerprint
from akb.errors import AKBError, ProcessingError, RequestError
from akb.intelligence import pipeline
from akb.intelligence.providers import (
    ProviderError,
    ProviderRouter,
    WorkloadAuthorization,
    intelligence_mode,
    provider_readiness,
)
from akb.paths import managed_child
from akb.queue_service import (
    CLAIMABLE_STATES,
    RECONCILIATION_REASONS,
    claim_job_by_id,
    claim_next_job,
    complete_attempt,
    config_routing_fingerprint,
    get_job,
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


def validate_checkpoint(
    config: Config,
    checkpoint: dict[str, Any] | None,
    *,
    expected_input_digest: str,
    expected_config_fingerprint: str,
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
    if checkpoint.get("config_fingerprint") != expected_config_fingerprint:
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
            ORDER BY created_at DESC LIMIT 1""",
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

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class _FencedTrackingClient:
    """Proxy enforcing live fencing, per-operation authorization, and per-call dispatch markers."""

    supports_operation = True

    def __init__(
        self,
        inner: Any,
        *,
        conn: sqlite3.Connection,
        config: Config,
        job_id: str,
        attempt_id: str,
        fence: Callable[[], None],
        workload_auth: WorkloadAuthorization | None,
    ) -> None:
        self._inner = inner
        self._conn = conn
        self._config = config
        self._job_id = job_id
        self._attempt_id = attempt_id
        self._fence = fence
        self._workload_auth = workload_auth
        self.active_dispatch_ids: list[str] = []
        self.completed_dispatch_ids: list[str] = []

    @property
    def checked(self) -> dict:
        return getattr(self._inner, "checked", {})

    @property
    def provenance_history(self) -> list:
        return getattr(self._inner, "provenance_history", [])

    @property
    def last_metrics(self) -> dict:
        return getattr(self._inner, "last_metrics", {})

    def selected_for(self, operation: str = "default") -> str:
        if hasattr(self._inner, "selected_for"):
            return self._inner.selected_for(operation)
        return intelligence_mode(self._config)["operations"].get(operation, "ollama")

    def model_for(self, operation: str = "default", *, vision: bool = False) -> str:
        if hasattr(self._inner, "model_for"):
            return self._inner.model_for(operation, vision=vision)
        return ""

    def check(self, model: str, *, vision: bool = False, operation: str = "default") -> dict:
        self._fence()
        return self._inner.check(model, vision=vision, operation=operation)

    def chat(self, *args, **kwargs) -> dict:
        self._fence()
        op = kwargs.get("operation") or ("vision" if kwargs.get("images") else "synthesis")
        mode = intelligence_mode(self._config)
        prov_id = mode["operations"].get(op, self.selected_for(op))
        marker_id: str | None = None
        if prov_id != "ollama":
            # Re-check live authorization before EVERY external dispatch (never rely on past checkpoint).
            ok_auth, auth_code, auth_msg, _ = _check_execution_authorization(
                self._config,
                needs_vision=(op == "vision" or bool(kwargs.get("images"))),
                workload_auth=self._workload_auth,
                operations=(op,),
            )
            if not ok_auth:
                raise _WorkerAbort(auth_code, auth_msg)
            model_id = self.model_for(op, vision=(op == "vision"))
            marker_id = record_dispatch_intent(
                self._conn,
                job_id=self._job_id,
                attempt_id=self._attempt_id,
                operation=f"external_{op}",
                provider_id=prov_id,
                model_id=model_id,
            )
            self.active_dispatch_ids.append(marker_id)
        try:
            response = self._inner.chat(*args, **kwargs)
        except BaseException:
            if marker_id is not None:
                update_dispatch_marker(
                    self._conn, marker_id, status="uncertain", quota_uncertain=True
                )
            raise
        if marker_id is not None:
            update_dispatch_marker(
                self._conn, marker_id, status="response_received", quota_uncertain=False
            )
            self.active_dispatch_ids.remove(marker_id)
            self.completed_dispatch_ids.append(marker_id)
        return response


def _check_execution_authorization(
    config: Config,
    *,
    needs_vision: bool,
    workload_auth: WorkloadAuthorization | None,
    operations: tuple[str, ...] | None = None,
) -> tuple[bool, str, str, list[dict[str, Any]]]:
    """Check Phase 6.1 provider readiness & authorization without initializing unused Ollama."""
    mode = intelligence_mode(config)
    if operations is not None:
        ops = list(operations)
    else:
        ops = ["relevance", "synthesis"]
        if needs_vision and config.intelligence.vision:
            ops.append("vision")
    readiness_list: list[dict[str, Any]] = []
    for op in ops:
        prov_id = mode["operations"].get(op, "ollama")
        r = provider_readiness(config, prov_id, operation=op)
        readiness_list.append(r)
        if prov_id == "ollama":
            continue
        state = r.get("state", "unknown")
        if state in {"ready", "available_supervised"}:
            if workload_auth is None:
                return (
                    False,
                    "authorization_required",
                    f"External provider '{prov_id}' for '{op}' requires explicit supervised WorkloadAuthorization.",
                    readiness_list,
                )
            if workload_auth.revoked:
                return (
                    False,
                    "authorization_revoked",
                    "WorkloadAuthorization has been revoked.",
                    readiness_list,
                )
            if workload_auth.expires_at and workload_auth.expires_at <= now():
                return (
                    False,
                    "authorization_expired",
                    "WorkloadAuthorization has expired.",
                    readiness_list,
                )
            if op == "vision" and not workload_auth.allow_images:
                return (
                    False,
                    "external_image_consent_required",
                    f"External vision on '{prov_id}' requires WorkloadAuthorization(allow_images=True).",
                    readiness_list,
                )
        elif state in {
            "disabled",
            "consent_required",
            "experimental_disabled",
            "acknowledgement_required",
            "acknowledgement_stale",
            "unattended_denied",
        }:
            return (
                False,
                "authorization_required",
                r.get("reason") or f"Provider '{prov_id}' is blocked ({state}).",
                readiness_list,
            )
        else:
            return (
                False,
                "provider_unavailable",
                r.get("reason") or f"Provider '{prov_id}' is not ready ({state}).",
                readiness_list,
            )
    return True, "", "", readiness_list


def plan_queue_run(
    conn: sqlite3.Connection | None,
    config: Config,
    *,
    limit: int | None = None,
    job_id: str | None = None,
    no_download: bool = False,
) -> dict[str, Any]:
    """Read-only, zero-side-effect dry-run execution plan for pending queue jobs."""
    eff_limit = config.inbox.default_run_limit if limit is None else limit
    if isinstance(eff_limit, bool) or not isinstance(eff_limit, int) or not 1 <= eff_limit <= 50:
        raise RequestError(
            "Execution limit must be an integer between 1 and 50.", "invalid_request"
        )
    mode = intelligence_mode(config)
    if conn is None:
        return {
            "dry_run": True,
            "limit": eff_limit,
            "intelligence_mode": mode["mode"],
            "eligible_count": 0,
            "selected": [],
            "live_provider_verified": False,
        }
    db = require_queue_schema(conn)
    stamp = now()
    if job_id:
        row = db.execute("SELECT * FROM processing_jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise RequestError(f"Processing job '{job_id}' was not found.", "not_found")
        rows = [row]
        eligible_count = (
            1 if row["state"] in CLAIMABLE_STATES and row["eligible_at"] <= stamp else 0
        )
    else:
        eligible_count = db.execute(
            """SELECT COUNT(*) FROM processing_jobs
            WHERE state IN ('queued','deferred','retry_wait') AND eligible_at <= ?""",
            (stamp,),
        ).fetchone()[0]
        rows = db.execute(
            """SELECT * FROM processing_jobs
            WHERE state IN ('queued','deferred','retry_wait') AND eligible_at <= ?
            ORDER BY priority DESC, eligible_at ASC, created_at ASC, id ASC
            LIMIT ?""",
            (stamp, eff_limit),
        ).fetchall()

    selected: list[dict[str, Any]] = []
    has_chk = checkpointed(db)
    for row in rows:
        sid = row["source_id"]
        src = db.execute("SELECT payload FROM sources WHERE id = ?", (sid,)).fetchone()
        post = json.loads(src["payload"]) if src is not None else None
        blocked_conditions: list[str] = []
        missing_artifacts: list[str] = []
        if row["state"] == "blocked" and row["blocked_reason"] in RECONCILIATION_REASONS:
            blocked_conditions.append(f"reconciliation_required:{row['blocked_reason']}")
        elif row["state"] not in CLAIMABLE_STATES:
            blocked_conditions.append(f"not_eligible:{row['state']}")
        if post is None:
            missing_artifacts.append(f"source:{sid}")
        else:
            sub = db.execute(
                "SELECT * FROM inbox_submissions WHERE source_id = ? AND staged_path != '' ORDER BY created_at DESC LIMIT 1",
                (sid,),
            ).fetchone()
            if sub is not None:
                try:
                    inbox.verify_staged_file(config, dict(sub))
                except RequestError as exc:
                    missing_artifacts.append(f"{exc.code}:{sub['staged_path']}")
        chks = (
            [
                dict(r)
                for r in db.execute(
                    "SELECT stage, status, artifact_path FROM job_checkpoints WHERE job_id = ?",
                    (row["id"],),
                ).fetchall()
            ]
            if has_chk
            else []
        )
        needs_vision = bool(post and (post.get("kind") == "image" or post.get("attached_images")))
        auth_reqs = [
            f"{op}:{prov}"
            for op, prov in mode["operations"].items()
            if prov != "ollama"
            and (op != "vision" or (needs_vision and config.intelligence.vision))
        ]
        potential_external = list(auth_reqs)
        if (
            not no_download
            and post
            and post.get("platform") in {"instagram", "tiktok"}
            and post.get("kind") in {"reel", "video"}
        ):
            potential_external.append(f"media_download:{post['platform']}")
        selected.append(
            {
                "job_id": row["id"],
                "source_id": sid,
                "job_type": row["job_type"],
                "state": row["state"],
                "priority": row["priority"],
                "existing_checkpoints": chks,
                "planned_stages": list(CHECKPOINT_STAGES),
                "missing_artifacts": missing_artifacts,
                "authorization_requirements": auth_reqs,
                "potential_external_operations": potential_external,
                "blocked_conditions": blocked_conditions,
                "configured_providers": mode["operations"],
            }
        )
    return {
        "dry_run": True,
        "limit": eff_limit,
        "intelligence_mode": mode["mode"],
        "eligible_count": eligible_count,
        "selected": selected,
        "live_provider_verified": False,
    }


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
    client_factory: Callable[[Config, WorkloadAuthorization | None], Any] | None,
    on_progress: Callable[[dict[str, Any]], None] | None,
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

    def _fence() -> None:
        if heartbeat.ownership_lost.is_set():
            raise _WorkerAbort("job_ownership_mismatch", "Worker ownership lost during execution.")
        if heartbeat.cancel_observed.is_set():
            raise _WorkerAbort("cancellation_requested", "Cancellation requested during execution.")
        try:
            verify_active_ownership(conn, job_id, owner_id, lease_token)
        except RequestError as exc:
            raise _WorkerAbort(exc.code, str(exc)) from None

    try:
        # Stage 0: reject unsupported job types explicitly (e.g. reassess deferred to Phase 8.3)
        if job["job_type"] == "reassess":
            raise RequestError(
                "Reassessment jobs use 'akb reassess' and are not executed by 'akb queue run' "
                "(deferred to Phase 8.3).",
                "unsupported_operation",
            )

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
        kp_cfg_fp = _stage_config_fingerprint(config, "knowledge_published")
        kp_valid, _ = validate_checkpoint(
            config,
            existing_chks.get("knowledge_published"),
            expected_input_digest=payload_digest,
            expected_config_fingerprint=kp_cfg_fp,
        )
        skip_inference = kp_valid and not fresh and job["job_type"] != "reprocess"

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
            rec = records.current_record(records.job_path(config, source_id))
            if rec is None:
                skip_inference = False

        if not skip_inference:
            # Stage 3: provider_authorized
            _fence()
            needs_vision = bool(post.get("kind") == "image" or post.get("attached_images"))
            ok_auth, auth_code, auth_msg, _ = _check_execution_authorization(
                config, needs_vision=needs_vision, workload_auth=workload_auth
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
            if (
                not no_download
                and post.get("platform") in {"instagram", "tiktok"}
                and post.get("kind") in {"reel", "video"}
            ):
                active_dispatch_id = record_dispatch_intent(
                    conn,
                    job_id=job_id,
                    attempt_id=attempt_id,
                    operation="media_acquisition",
                    provider_id=post.get("platform", ""),
                )

            if client_factory is not None:
                raw_client = client_factory(config, workload_auth)
            else:
                raw_client = ProviderRouter(config, workload_authorization=workload_auth)
            client = _FencedTrackingClient(
                raw_client,
                conn=conn,
                config=config,
                job_id=job_id,
                attempt_id=attempt_id,
                fence=_fence,
                workload_auth=workload_auth,
            )

            def _stage_cb(msg: str) -> None:
                _emit_progress(
                    on_progress,
                    job_id=job_id,
                    source_id=source_id,
                    stage=msg,
                    status="running",
                    elapsed_s=time.perf_counter() - started,
                )

            try:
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
                )
            except BaseException:
                if client.active_dispatch_ids:
                    active_dispatch_id = client.active_dispatch_ids[-1]
                raise
            if active_dispatch_id is not None:
                update_dispatch_marker(
                    conn, active_dispatch_id, status="persisted", quota_uncertain=False
                )
                active_dispatch_id = None
            for mid in client.completed_dispatch_ids:
                update_dispatch_marker(conn, mid, status="persisted", quota_uncertain=False)

            # Fence before recording publication checkpoints & derived SQLite updates
            _fence()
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
            record_checkpoint(
                conn,
                job_id=job_id,
                attempt_id=attempt_id,
                source_id=source_id,
                stage="knowledge_published",
                status="completed",
                input_digest=payload_digest,
                artifact_path=rec_rel,
                artifact_sha256=rec_sha,
                config_fingerprint=kp_cfg_fp,
                provider_id=str(last_prov.get("provider", mode["operations"].get("synthesis", ""))),
                model_id=str(last_prov.get("model", "")),
            )
            completed_stages.append("knowledge_published")

        # Stage 5: derived_finalized (SQLite records, resources, visuals, FTS5, optional note)
        _fence()
        try:
            paths = notes.note_paths(config.vault) if write_note and config.vault else None
            note_outcome = notes.refresh(conn, config, source_id, vault=write_note, paths=paths)
            queries.update_index(conn, config)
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
        _fence()
        done = complete_attempt(
            conn,
            job_id,
            owner_id,
            lease_token,
            outcome="completed",
            outcome_summary=outcome_label,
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
        try:
            done = complete_attempt(
                conn,
                job_id,
                owner_id,
                lease_token,
                outcome="failed",
                error_code="execution_failed",
                error_summary=str(exc),
            )
            job_out = done["job"]
        except RequestError:
            job_out = get_job(conn, job_id)
        return {
            "job": job_out,
            "outcome": "execution_failed",
            "reused_stages": reused_stages,
            "completed_stages": completed_stages,
            "lease_renewals": heartbeat.renew_count,
        }
    finally:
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
    client_factory: Callable[[Config, WorkloadAuthorization | None], Any] | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Manually execute a bounded batch of eligible queue jobs with checkpoints and fencing."""
    if write_note and config.vault is None:
        raise RequestError(
            "Configure paths.vault or AKB_VAULT before requesting --write-note.",
            "invalid_configuration",
        )
    if dry_run:
        with database(config.database, readonly=True) as rconn:
            return plan_queue_run(
                rconn, config, limit=limit, job_id=job_id, no_download=no_download
            )

    eff_limit = 1 if job_id else (config.inbox.default_run_limit if limit is None else limit)
    if isinstance(eff_limit, bool) or not isinstance(eff_limit, int) or not 1 <= eff_limit <= 50:
        raise RequestError(
            "Execution limit must be an integer between 1 and 50.", "invalid_request"
        )

    worker_id = owner_id or f"worker-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    results: list[dict[str, Any]] = []
    started = time.perf_counter()

    with processor_lock(config.workspace), database(config.database) as conn:
        db = require_checkpoint_schema(conn)
        for _ in range(eff_limit):
            if job_id:
                claim = claim_job_by_id(
                    db, job_id, worker_id, lease_seconds=config.inbox.lease_seconds
                )
            else:
                claim = claim_next_job(db, worker_id, lease_seconds=config.inbox.lease_seconds)
            if claim is None:
                break
            res = _execute_claimed_job(
                db,
                config,
                claim,
                owner_id=worker_id,
                no_download=no_download,
                write_note=write_note,
                fresh=fresh,
                workload_auth=workload_auth,
                client_factory=client_factory,
                on_progress=on_progress,
            )
            results.append(res)
            if job_id:
                break

    return {
        "dry_run": False,
        "worker_id": worker_id,
        "limit": eff_limit,
        "processed": len(results),
        "elapsed_s": round(time.perf_counter() - started, 4),
        "results": results,
    }
