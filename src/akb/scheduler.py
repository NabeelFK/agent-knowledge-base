"""Provider-aware scheduling, error classification, cooldowns, and live authorization."""

from __future__ import annotations

import json
import sqlite3
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

from akb import inbox, records
from akb.config import Config
from akb.errors import RequestError
from akb.intelligence.providers import (
    PROVIDER_SPECS,
    WorkloadAuthorization,
    WorkloadRoute,
    intelligence_mode,
    model_for_provider,
    provider_readiness,
)
from akb.queue_service import (
    CLAIMABLE_STATES,
    RECONCILIATION_REASONS,
    needs_reconciliation,
    require_queue_schema,
    sanitize_error,
    unreconciled_job,
)
from akb.storage import agent_execution_enabled, checkpointed, now, scheduled

RATE_LIMIT_CODES = frozenset({"rate_limited", "http_429"})
SUBSCRIPTION_LIMIT_CODES = frozenset({"subscription_limit", "usage_limit_reached"})
QUOTA_CODES = frozenset({"quota_exhausted"})
AUTH_CODES = frozenset(
    {
        "authentication_required",
        "authentication_expired",
        "authentication_rejected",
        "missing_credentials",
        "permission_denied",
    }
)
BILLING_CODES = frozenset({"billing_required", "insufficient_credits", "payment_required"})
TEMP_FAILURE_CODES = frozenset(
    {"temporary_failure", "service_unavailable", "connection_failed", "http_503", "http_502"}
)
UNCERTAIN_CODES = frozenset({"timeout", "external_outcome_uncertain", "ambiguous_transport"})
CONFIG_CODES = frozenset(
    {
        "invalid_configuration",
        "unsupported_model",
        "unsupported_operation",
        "missing_executable",
        "retired_provider",
    }
)
AUTHZ_CODES = frozenset(
    {
        "authorization_required",
        "authorization_expired",
        "authorization_revoked",
        "authorization_budget_exhausted",
        "external_consent_required",
        "external_image_consent_required",
        "external_reassessment_consent_required",
        "experimental_disabled",
        "acknowledgement_required",
        "acknowledgement_stale",
        "unattended_execution_denied",
    }
)
SECURITY_CODES = frozenset({"unexpected_tool_event", "invalid_response"})


def _utc_after(seconds: int, *, base: str | None = None) -> str:
    if base:
        dt = datetime.fromisoformat(base.replace("Z", "+00:00")).astimezone(timezone.utc)
    else:
        dt = datetime.now(timezone.utc)
    return (dt + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def classify_provider_error(
    error_code: str,
    error_summary: str = "",
    *,
    retry_after_seconds: int | None = None,
    reset_at: str | None = None,
    consecutive_failures: int = 1,
    config: Config | None = None,
) -> dict[str, Any]:
    """Conservatively classify a provider error without fabricating quota or reset semantics."""
    code = (error_code or "unknown").strip().lower()
    base_backoff = config.inbox.retry_backoff_seconds if config else 60
    max_backoff = config.inbox.max_retry_backoff_seconds if config else 1800
    unknown_defer = config.inbox.unknown_reset_defer_seconds if config else 900

    if code in RATE_LIMIT_CODES:
        if reset_at:
            return {
                "category": "rate_limited",
                "availability": "rate_limited",
                "retryable": True,
                "owner_action_required": False,
                "cooldown_source": "provider_reset",
                "retry_time_known": True,
                "cooldown_until": reset_at,
                "cooldown_seconds": None,
            }
        if retry_after_seconds is not None and retry_after_seconds > 0:
            return {
                "category": "rate_limited",
                "availability": "rate_limited",
                "retryable": True,
                "owner_action_required": False,
                "cooldown_source": "retry_after",
                "retry_time_known": True,
                "cooldown_until": "",
                "cooldown_seconds": int(retry_after_seconds),
            }
        backoff = min(max_backoff, base_backoff * (2 ** max(0, consecutive_failures - 1)))
        return {
            "category": "rate_limited",
            "availability": "rate_limited",
            "retryable": True,
            "owner_action_required": False,
            "cooldown_source": "local_backoff",
            "retry_time_known": False,
            "cooldown_until": "",
            "cooldown_seconds": backoff,
        }

    if code in SUBSCRIPTION_LIMIT_CODES or code in QUOTA_CODES:
        if reset_at:
            return {
                "category": "subscription_limit"
                if code in SUBSCRIPTION_LIMIT_CODES
                else "quota_exhausted",
                "availability": "quota_exhausted",
                "retryable": True,
                "owner_action_required": False,
                "cooldown_source": "provider_reset",
                "retry_time_known": True,
                "cooldown_until": reset_at,
                "cooldown_seconds": None,
            }
        return {
            "category": "subscription_limit"
            if code in SUBSCRIPTION_LIMIT_CODES
            else "quota_exhausted",
            "availability": "quota_exhausted",
            "retryable": True,
            "owner_action_required": True,
            "cooldown_source": "unknown_reset",
            "retry_time_known": False,
            "cooldown_until": "",
            "cooldown_seconds": unknown_defer,
        }

    if code in AUTH_CODES:
        return {
            "category": "auth_required",
            "availability": "auth_required",
            "retryable": False,
            "owner_action_required": True,
            "cooldown_source": "none",
            "retry_time_known": False,
            "cooldown_until": "",
            "cooldown_seconds": 0,
        }

    if code in BILLING_CODES:
        return {
            "category": "billing_required",
            "availability": "billing_required",
            "retryable": False,
            "owner_action_required": True,
            "cooldown_source": "none",
            "retry_time_known": False,
            "cooldown_until": "",
            "cooldown_seconds": 0,
        }

    if code in TEMP_FAILURE_CODES:
        backoff = min(max_backoff, base_backoff * (2 ** max(0, consecutive_failures - 1)))
        return {
            "category": "temporary_failure",
            "availability": "unavailable",
            "retryable": True,
            "owner_action_required": False,
            "cooldown_source": "local_backoff",
            "retry_time_known": False,
            "cooldown_until": "",
            "cooldown_seconds": backoff,
        }

    if code in UNCERTAIN_CODES:
        return {
            "category": "uncertain_external",
            "availability": "unknown",
            "retryable": False,
            "owner_action_required": True,
            "cooldown_source": "none",
            "retry_time_known": False,
            "cooldown_until": "",
            "cooldown_seconds": 0,
        }

    if code in CONFIG_CODES:
        return {
            "category": "config_invalid",
            "availability": "unavailable",
            "retryable": False,
            "owner_action_required": True,
            "cooldown_source": "none",
            "retry_time_known": False,
            "cooldown_until": "",
            "cooldown_seconds": 0,
        }

    if code in AUTHZ_CODES:
        return {
            "category": "authorization_required",
            "availability": "unknown",
            "retryable": False,
            "owner_action_required": True,
            "cooldown_source": "none",
            "retry_time_known": False,
            "cooldown_until": "",
            "cooldown_seconds": 0,
        }

    if code in SECURITY_CODES:
        return {
            "category": "security_violation",
            "availability": "unavailable",
            "retryable": False,
            "owner_action_required": True,
            "cooldown_source": "none",
            "retry_time_known": False,
            "cooldown_until": "",
            "cooldown_seconds": 0,
        }

    return {
        "category": "unknown",
        "availability": "unknown",
        "retryable": False,
        "owner_action_required": True,
        "cooldown_source": "none",
        "retry_time_known": False,
        "cooldown_until": "",
        "cooldown_seconds": 0,
    }


def record_provider_success(
    conn: sqlite3.Connection,
    provider_id: str,
    *,
    scope_key: str = "default",
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Record a verified successful provider execution and clear transient failure counters."""
    if not scheduled(conn):
        return {"provider_id": provider_id, "recorded": False}
    stamp = now_iso or now()
    with conn:
        conn.execute(
            """INSERT INTO provider_runtime_state (
                provider_id, scope_key, availability, last_error_code, last_error_summary,
                last_success_at, last_failure_at, consecutive_failures,
                cooldown_until, cooldown_reason, cooldown_source,
                retry_time_known, owner_action_required, observed_at
            ) VALUES (?, ?, 'available', '', '', ?, '', 0, '', '', '', 0, 0, ?)
            ON CONFLICT(provider_id, scope_key) DO UPDATE SET
                availability = 'available',
                last_success_at = excluded.last_success_at,
                consecutive_failures = 0,
                cooldown_until = '',
                cooldown_reason = '',
                cooldown_source = '',
                retry_time_known = 0,
                owner_action_required = 0,
                observed_at = excluded.observed_at""",
            (provider_id, scope_key, stamp, stamp),
        )
    row = conn.execute(
        "SELECT * FROM provider_runtime_state WHERE provider_id = ? AND scope_key = ?",
        (provider_id, scope_key),
    ).fetchone()
    return dict(row)


def clear_local_outage(
    conn: sqlite3.Connection, provider_id: str, *, now_iso: str | None = None
) -> None:
    """End a recorded outage once the local service answers. Ordinary checks write nothing."""
    if (
        scheduled(conn)
        and conn.execute(
            """SELECT 1 FROM provider_runtime_state
        WHERE provider_id = ? AND scope_key = 'default' AND consecutive_failures > 0""",
            (provider_id,),
        ).fetchone()
    ):
        record_provider_success(conn, provider_id, now_iso=now_iso)


def record_provider_failure(
    conn: sqlite3.Connection,
    config: Config,
    provider_id: str,
    *,
    error_code: str,
    error_summary: str = "",
    scope_key: str = "default",
    retry_after_seconds: int | None = None,
    reset_at: str | None = None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Classify and persist a sanitized provider runtime failure and cooldown observation."""
    stamp = now_iso or now()
    prior_failures = 0
    if scheduled(conn):
        prior = conn.execute(
            "SELECT consecutive_failures FROM provider_runtime_state WHERE provider_id = ? AND scope_key = ?",
            (provider_id, scope_key),
        ).fetchone()
        if prior is not None:
            prior_failures = int(prior["consecutive_failures"])
    consecutive = prior_failures + 1
    info = classify_provider_error(
        error_code,
        error_summary,
        retry_after_seconds=retry_after_seconds,
        reset_at=reset_at,
        consecutive_failures=consecutive,
        config=config,
    )
    cooldown_until = info["cooldown_until"]
    if not cooldown_until and info["cooldown_seconds"]:
        cooldown_until = _utc_after(int(info["cooldown_seconds"]), base=stamp)
    clean_code = sanitize_error(error_code, max_len=64)
    clean_summary = sanitize_error(error_summary)
    if scheduled(conn):
        with conn:
            conn.execute(
                """INSERT INTO provider_runtime_state (
                    provider_id, scope_key, availability, last_error_code, last_error_summary,
                    last_success_at, last_failure_at, consecutive_failures,
                    cooldown_until, cooldown_reason, cooldown_source,
                    retry_time_known, owner_action_required, observed_at
                ) VALUES (?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(provider_id, scope_key) DO UPDATE SET
                    availability = excluded.availability,
                    last_error_code = excluded.last_error_code,
                    last_error_summary = excluded.last_error_summary,
                    last_failure_at = excluded.last_failure_at,
                    consecutive_failures = excluded.consecutive_failures,
                    cooldown_until = excluded.cooldown_until,
                    cooldown_reason = excluded.cooldown_reason,
                    cooldown_source = excluded.cooldown_source,
                    retry_time_known = excluded.retry_time_known,
                    owner_action_required = excluded.owner_action_required,
                    observed_at = excluded.observed_at""",
                (
                    provider_id,
                    scope_key,
                    info["availability"],
                    clean_code,
                    clean_summary,
                    stamp,
                    consecutive,
                    cooldown_until,
                    info["category"],
                    info["cooldown_source"],
                    int(info["retry_time_known"]),
                    int(info["owner_action_required"]),
                    stamp,
                ),
            )
    return {
        "provider_id": provider_id,
        "scope_key": scope_key,
        "classification": info,
        "cooldown_until": cooldown_until,
        "consecutive_failures": consecutive,
        "observed_at": stamp,
    }


def get_provider_runtime(
    conn: sqlite3.Connection | None,
    provider_id: str | None = None,
    *,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Read-only inspection of cached provider runtime state (zero quota, zero migration)."""
    stamp = now_iso or now()
    if conn is None or not scheduled(conn):
        return {
            "observation_origin": "cached_runtime",
            "live_probed": False,
            "checked_at": stamp,
            "states": [],
        }
    if provider_id:
        rows = conn.execute(
            "SELECT * FROM provider_runtime_state WHERE provider_id = ? ORDER BY scope_key ASC",
            (provider_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM provider_runtime_state ORDER BY provider_id ASC, scope_key ASC"
        ).fetchall()
    states = []
    for r in rows:
        item = dict(r)
        cd = item.get("cooldown_until") or ""
        item["cooldown_active"] = bool(cd and cd > stamp)
        item["retry_time_known"] = bool(item["retry_time_known"])
        item["owner_action_required"] = bool(item["owner_action_required"])
        item["observation_origin"] = "cached_runtime"
        states.append(item)
    return {
        "observation_origin": "cached_runtime",
        "live_probed": False,
        "checked_at": stamp,
        "states": states,
    }


def clear_provider_cooldown(
    conn: sqlite3.Connection | None,
    provider_id: str,
    *,
    scope_key: str = "default",
    note: str = "",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Explicitly clear a cached cooldown without granting auth or erasing failure history."""
    if conn is None or not scheduled(conn):
        raise RequestError(
            "Workspace database requires schema migration (v7) for provider runtime state.",
            "migration_required",
        )
    row = conn.execute(
        "SELECT * FROM provider_runtime_state WHERE provider_id = ? AND scope_key = ?",
        (provider_id, scope_key),
    ).fetchone()
    if row is None:
        raise RequestError(
            f"No cached runtime state found for provider '{provider_id}' (scope='{scope_key}').",
            "not_found",
        )
    preview = {
        "provider_id": provider_id,
        "scope_key": scope_key,
        "previous_cooldown_until": row["cooldown_until"],
        "previous_availability": row["availability"],
        "diagnostic_history_preserved": True,
        "grants_authorization": False,
    }
    if dry_run:
        return {"dry_run": True, **preview}
    stamp = now()
    reason = sanitize_error(f"manual_clear: {note}" if note.strip() else "manual_clear")
    with conn:
        conn.execute(
            """UPDATE provider_runtime_state
            SET cooldown_until = '', cooldown_reason = ?, cooldown_source = 'manual_clear',
                availability = CASE
                    WHEN availability IN ('rate_limited', 'quota_exhausted', 'unavailable')
                    THEN 'unknown' ELSE availability END,
                observed_at = ?
            WHERE provider_id = ? AND scope_key = ?""",
            (reason, stamp, provider_id, scope_key),
        )
    updated = conn.execute(
        "SELECT * FROM provider_runtime_state WHERE provider_id = ? AND scope_key = ?",
        (provider_id, scope_key),
    ).fetchone()
    return {"dry_run": False, **preview, "state": dict(updated)}


UNATTENDED_BUDGET_NOTICE = (
    "Daily request allowance bounds dispatch count only and is not a guaranteed "
    "monetary spending limit."
)


def unattended_external_budget(
    conn: sqlite3.Connection | None,
    config: Config,
    *,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Compute owner-authorized unattended external processing state and remaining daily requests."""
    stamp = now_iso or now()
    dt = datetime.fromisoformat(stamp)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    utc_dt = dt.astimezone(timezone.utc)
    day_start = utc_dt.strftime("%Y-%m-%dT00:00:00")
    next_reset = (
        datetime(utc_dt.year, utc_dt.month, utc_dt.day, tzinfo=timezone.utc) + timedelta(days=1)
    ).isoformat(timespec="seconds")
    hour_ago = (utc_dt - timedelta(hours=1)).isoformat(timespec="seconds")

    eligible_providers = [
        pid
        for pid in config.providers.allowed_external
        if pid in PROVIDER_SPECS and "unattended" in PROVIDER_SPECS[pid].supported_modes
    ]
    enabled = bool(
        config.providers.allow_external
        and config.providers.allow_unattended_external
        and eligible_providers
    )
    used_today = 0
    failures_hour = 0
    if conn is not None and checkpointed(conn):
        # Count both bare task names and the worker's external_<task> markers.
        # Downloads and other side effects share this table for reconciliation.
        inference = """operation IN ('relevance', 'synthesis', 'vision', 'reassessment',
                       'external_relevance', 'external_synthesis', 'external_vision',
                       'external_reassessment')
                       AND provider_id NOT IN ('', 'ollama')"""
        used_today = int(
            conn.execute(
                f"SELECT COUNT(*) FROM job_dispatch_markers WHERE {inference} AND created_at >= ?",
                (day_start,),
            ).fetchone()[0]
        )
        failures_hour = int(
            conn.execute(
                f"""SELECT COUNT(*) FROM job_dispatch_markers
                WHERE {inference} AND status IN ('failed', 'uncertain') AND created_at >= ?""",
                (hour_ago,),
            ).fetchone()[0]
        )
    daily_limit = int(config.providers.unattended_max_requests_per_day)
    hourly_failure_limit = int(config.providers.unattended_max_failures_per_hour)
    remaining = max(0, daily_limit - used_today)
    return {
        "enabled": enabled,
        "configured_opt_in": bool(config.providers.allow_unattended_external),
        "external_enabled": bool(config.providers.allow_external),
        "allowed_providers": eligible_providers,
        "daily_request_limit": daily_limit,
        "requests_used_today": used_today,
        "requests_remaining_today": remaining,
        "hourly_failure_limit": hourly_failure_limit,
        "failures_last_hour": failures_hour,
        "daily_limit_reached": enabled and remaining <= 0,
        "failure_limit_reached": enabled and failures_hour >= hourly_failure_limit,
        "next_reset_at": next_reset,
        "external_images_allowed": bool(config.providers.allow_external_images),
        "external_reassessment_allowed": bool(config.providers.allow_external_reassessment),
        "notice": UNATTENDED_BUDGET_NOTICE,
    }


def build_unattended_workload_auth(
    conn: sqlite3.Connection | None,
    config: Config,
    *,
    now_iso: str | None = None,
) -> tuple[WorkloadAuthorization | None, dict[str, Any]]:
    """Mint one ephemeral, bounded, single-job WorkloadAuthorization when owner opted in."""
    stamp = now_iso or now()
    budget = unattended_external_budget(conn, config, now_iso=stamp)
    if not budget["enabled"] or budget["daily_limit_reached"] or budget["failure_limit_reached"]:
        return None, budget

    mode = intelligence_mode(config)
    allowed_set = set(budget["allowed_providers"])
    routes: list[WorkloadRoute] = []
    seen_routes: set[tuple[str, str, str, bool]] = set()
    operations: list[str] = []

    for op in ("relevance", "vision", "synthesis", "reassessment"):
        pid = mode["operations"].get(op)
        if not pid or pid == "ollama" or pid not in allowed_set:
            continue
        if op == "vision" and not config.providers.allow_external_images:
            continue
        if op == "reassessment" and not config.providers.allow_external_reassessment:
            continue
        model = (
            model_for_provider(config, pid, operation=op, vision=op == "vision")
            or "(client-default)"
        )
        key = (pid, model, op, False)
        if key not in seen_routes:
            seen_routes.add(key)
            routes.append(WorkloadRoute(provider=pid, model=model, operation=op, fallback=False))
        if op not in operations:
            operations.append(op)

    if not routes:
        return None, budget

    primary = routes[0]
    distinct_providers = {route.provider for route in routes}
    distinct_models = {route.model for route in routes}
    evidence_categories = ("text", "image") if config.providers.allow_external_images else ("text",)
    ttl = max(300, int(config.providers.timeout * 4))
    max_requests = min(int(budget["requests_remaining_today"]), 15)
    max_failures = max(1, min(2, budget["hourly_failure_limit"] - budget["failures_last_hour"]))
    auth = WorkloadAuthorization(
        provider=primary.provider if len(distinct_providers) == 1 else "",
        model=primary.model if len(distinct_models) == 1 else "",
        operations=tuple(operations),
        evidence_categories=evidence_categories,
        source_ids=(),
        max_sources=1,
        max_requests=max_requests,
        expires_at=_utc_after(ttl, base=stamp),
        acknowledgement_token="",
        allow_images=bool(config.providers.allow_external_images),
        max_failures=max_failures,
        max_retries=0,
        revoked=False,
        supervised=False,
        routes=tuple(routes),
    )
    return auth, budget


def authorize_dispatch(
    config: Config,
    provider_id: str,
    operation: str,
    *,
    source_id: str = "",
    model_id: str = "",
    has_images: bool = False,
    fallback: bool = False,
    workload_auth: WorkloadAuthorization | None = None,
    requests_used: int = 0,
    failures_seen: int = 0,
    unattended: bool = False,
    now_iso: str | None = None,
) -> tuple[bool, str, str]:
    """Evaluate live authorization for ONE actual provider dispatch (never reuses checkpoints)."""
    if provider_id == "ollama":
        return True, "", ""
    stamp = now_iso or now()
    spec = PROVIDER_SPECS.get(provider_id)
    if spec is None:
        return False, "retired_provider", f"Provider '{provider_id}' is unsupported or retired."
    if unattended and spec.support_tier == "experimental_cli":
        return False, "unattended_execution_denied", "This provider requires explicit supervision."
    if unattended and not config.providers.allow_unattended_external:
        return (
            False,
            "authorization_required",
            "Unattended external processing is disabled (providers.allow_unattended_external = false).",
        )
    if unattended and workload_auth is None:
        return False, "authorization_required", "Use a bounded manual run for external inference."

    # Check live config consent flags first
    if operation == "reassessment" and not config.providers.allow_external_reassessment:
        return (
            False,
            "external_reassessment_consent_required",
            f"External reassessment on '{provider_id}' requires providers.allow_external_reassessment = true.",
        )
    if (operation == "vision" or has_images) and not config.providers.allow_external_images:
        return (
            False,
            "external_image_consent_required",
            f"External image transmission on '{provider_id}' requires providers.allow_external_images = true.",
        )
    # Experimental providers remain strictly supervised-only
    experimental = spec.support_tier == "experimental_cli"
    if experimental and (
        unattended or (workload_auth is not None and not workload_auth.supervised)
    ):
        return (
            False,
            "unattended_execution_denied",
            f"Experimental provider '{provider_id}' is supervised-only and cannot run unattended.",
        )

    readiness = provider_readiness(
        config,
        provider_id,
        operation=operation,
        includes_images=has_images or operation == "vision",
        unattended=unattended,
        bulk=workload_auth is not None and workload_auth.max_sources > 1,
        has_workload_authorization=workload_auth is not None,
    )
    if not readiness["available"]:
        status = readiness["status"]
        code = {
            "external_transmission_denied": "authorization_required",
            "not_installed": "missing_executable",
            "not_authenticated": "authentication_required",
        }.get(status, readiness.get("denial_code") or status)
        return False, code, f"Provider '{provider_id}' is unavailable ({status})."
    if workload_auth is None:
        return (
            False,
            "authorization_required",
            f"External provider '{provider_id}' for '{operation}' requires explicit WorkloadAuthorization.",
        )
    if workload_auth.revoked:
        return False, "authorization_revoked", "WorkloadAuthorization has been revoked."
    try:
        expires = datetime.fromisoformat(workload_auth.expires_at)
        expired = expires.tzinfo is None or expires <= datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        expired = True
    if expired:
        return False, "authorization_expired", "WorkloadAuthorization has expired."
    route = workload_auth.matching_route(provider_id, model_id, operation, fallback=fallback)
    if workload_auth.routes and route is None:
        return False, "authorization_required", "This exact external route was not authorized."
    if not route and workload_auth.provider != provider_id:
        return (
            False,
            "authorization_required",
            f"WorkloadAuthorization is scoped to '{workload_auth.provider}', not '{provider_id}'.",
        )
    if experimental:
        version = readiness.get("installed_version")
        token = route.acknowledgement_token if route else workload_auth.acknowledgement_token
        if not version or token != spec.acknowledgement_token(
            installed_version=version, mode="supervised"
        ):
            return False, "acknowledgement_stale", "Workload client acknowledgement is stale."
    if workload_auth.operations and operation not in workload_auth.operations:
        return (
            False,
            "authorization_required",
            f"Operation '{operation}' is not included in WorkloadAuthorization.operations.",
        )
    if workload_auth.source_ids and source_id and source_id not in workload_auth.source_ids:
        return (
            False,
            "authorization_required",
            f"Source '{source_id}' is not included in WorkloadAuthorization.source_ids.",
        )
    if workload_auth.model and model_id and workload_auth.model != model_id:
        return (
            False,
            "authorization_required",
            f"Model '{model_id}' does not match WorkloadAuthorization.model ('{workload_auth.model}').",
        )
    req_cat = "image" if (operation == "vision" or has_images) else "text"
    if workload_auth.evidence_categories and req_cat not in workload_auth.evidence_categories:
        return (
            False,
            "authorization_required",
            f"Evidence category '{req_cat}' is not permitted by WorkloadAuthorization.",
        )
    if (operation == "vision" or has_images) and not workload_auth.allow_images:
        return (
            False,
            "external_image_consent_required",
            f"External vision on '{provider_id}' requires WorkloadAuthorization(allow_images=True).",
        )
    if requests_used >= workload_auth.max_requests:
        return (
            False,
            "authorization_budget_exhausted",
            f"WorkloadAuthorization request budget exhausted ({requests_used}/{workload_auth.max_requests}).",
        )
    if failures_seen >= workload_auth.max_failures:
        return (
            False,
            "authorization_budget_exhausted",
            f"WorkloadAuthorization failure limit reached ({failures_seen}/{workload_auth.max_failures}).",
        )
    return True, "", ""


def active_cooldown_for(
    conn: sqlite3.Connection | None, provider_id: str, stamp: str
) -> dict[str, Any] | None:
    if conn is None or not scheduled(conn):
        return None
    row = conn.execute(
        """SELECT * FROM provider_runtime_state
        WHERE provider_id = ? AND scope_key = 'default'""",
        (provider_id,),
    ).fetchone()
    if row is None:
        return None
    item = dict(row)
    cd = item.get("cooldown_until") or ""
    if cd and cd > stamp:
        return item
    if item["owner_action_required"]:
        return item
    return None


def local_fallback_config(config: Config, operations: list[str]) -> Config:
    """Resolve a job-local route without carrying cloud model IDs over to Ollama."""
    if not operations:
        return config
    updates = {op: "ollama" for op in operations}
    updates.update({f"{op}_model": None for op in operations})
    return replace(config, providers=replace(config.providers, **updates))


def evaluate_job_schedule(
    conn: sqlite3.Connection,
    config: Config,
    job: dict[str, Any],
    *,
    workload_auth: WorkloadAuthorization | None = None,
    no_download: bool = False,
    unattended: bool = False,
    now_iso: str | None = None,
    scoped_job: bool = False,
) -> dict[str, Any]:
    """Compute a deterministic, zero-quota scheduling decision for one queue job."""
    stamp = now_iso or now()
    job_id = job["id"]
    sid = job["source_id"]
    jtype = job["job_type"]
    state = job["state"]
    mode = intelligence_mode(config)

    base: dict[str, Any] = {
        "job_id": job_id,
        "source_id": sid,
        "job_type": jtype,
        "state": state,
        "priority": job["priority"],
        "required_providers": [],
        "effective_models": {},
        "reusable_checkpoints": [],
        "known_cooldowns": [],
        "next_eligible_at": job["eligible_at"],
        "owner_action_required": False,
        "potential_external_operations": [],
        "authorization_requirements": [],
        "remaining_work": {"inference": False, "visual_media": False, "video_media": False},
    }

    if state == "completed":
        return {**base, "decision": "already_completed", "reason_code": "completed"}
    if needs_reconciliation(conn, job):
        reason = job.get("blocked_reason")
        return {
            **base,
            "decision": "blocked_reconciliation",
            "reason_code": reason
            if reason in RECONCILIATION_REASONS
            else "external_outcome_uncertain",
            "owner_action_required": True,
            "reconcile_job_id": job_id,
        }
    if state == "paused":
        return {**base, "decision": "paused", "reason_code": "paused"}
    if state == "canceled":
        return {**base, "decision": "canceled", "reason_code": "canceled"}
    if state == "failed":
        return {
            **base,
            "decision": "permanently_failed",
            "reason_code": job.get("last_error_code") or "failed",
        }
    if state == "running":
        return {**base, "decision": "running", "reason_code": "already_claimed"}
    if state == "blocked":
        return {
            **base,
            "decision": "blocked_authorization",
            "reason_code": job.get("blocked_reason") or "blocked",
            "owner_action_required": True,
        }
    if (
        not scoped_job
        and agent_execution_enabled(conn)
        and conn.execute(
            "SELECT 1 FROM agent_execution_grants WHERE job_id = ?", (job_id,)
        ).fetchone()
    ):
        return {**base, "decision": "blocked_authorization", "reason_code": "agent_grant_reserved"}
    # Claims refuse a source while any of its jobs has an uncertain outcome.
    if (blocker := unreconciled_job(conn, sid)) is not None:
        return {
            **base,
            "decision": "blocked_reconciliation",
            "reason_code": "source_reconciliation_required",
            "owner_action_required": True,
            "reconcile_job_id": blocker,
        }
    if state in CLAIMABLE_STATES and job["eligible_at"] > stamp:
        return {
            **base,
            "decision": "deferred_eligible_at",
            "reason_code": "eligible_in_future",
            "next_eligible_at": job["eligible_at"],
        }

    # Inspect source & manual override & checkpoints to know ACTUAL required providers
    src = conn.execute("SELECT payload FROM sources WHERE id = ?", (sid,)).fetchone()
    if src is None:
        return {
            **base,
            "decision": "permanently_failed",
            "reason_code": "missing_source",
            "owner_action_required": True,
        }
    post = json.loads(src["payload"])
    override = records.decision_for(conn, sid)
    if jtype != "reassess" and override and override["decision"] == "irrelevant":
        return {
            **base,
            "decision": "ready_local",
            "reason_code": "manual_irrelevant_override",
        }

    # Check if valid knowledge_published checkpoint means ONLY derived finalization is left!
    if jtype != "reassess" and checkpointed(conn):
        kp = conn.execute(
            "SELECT * FROM job_checkpoints WHERE job_id = ? AND stage = 'knowledge_published'",
            (job_id,),
        ).fetchone()
        if kp is not None:
            from akb.queue_worker import _sha256_text, validate_checkpoint
            from akb.storage import json_text

            payload_digest = _sha256_text(json_text(post))
            ok_kp, _ = validate_checkpoint(
                config,
                dict(kp),
                expected_input_digest=payload_digest,
                expected_config_fingerprint=None,
            )
            if ok_kp:
                return {
                    **base,
                    "decision": "ready_local",
                    "reason_code": "finalization_only_checkpoint_valid",
                    "reusable_checkpoints": ["knowledge_published"],
                }

    # Determine required intelligence operations for THIS specific job
    if jtype == "reassess":
        req_ops = ["reassessment"]
        needs_vision = False
    else:
        needs_vision = bool(
            config.intelligence.vision
            and (post.get("kind") == "image" or post.get("attached_images"))
        )
        req_ops = ["synthesis"] if post.get("platform") == "manual" else ["relevance", "synthesis"]
        if needs_vision:
            req_ops.append("vision")
    video = jtype != "reassess" and (
        (post.get("platform") == "instagram" and post.get("kind") == "reel")
        or (post.get("platform") == "tiktok" and post.get("kind") == "video")
    )
    if video and no_download:
        from akb.paths import managed_child
        from akb.processing import published

        video = (
            managed_child(records.job_path(config, sid), "media").is_dir()
            or published(config.workspace, sid).is_dir()
        )
    base["remaining_work"] = {
        "inference": bool(req_ops),
        "visual_media": jtype != "reassess"
        and bool(video or post.get("kind") == "image" or post.get("attached_images")),
        "video_media": video,
    }

    unattended_budget = (
        unattended_external_budget(conn, config, now_iso=stamp)
        if unattended
        and (workload_auth is None or config.providers.fallback == "local_only")
        and config.providers.allow_external
        and config.providers.allow_unattended_external
        else None
    )
    if (
        unattended_budget
        and unattended_budget["failure_limit_reached"]
        and (workload_auth is None or not workload_auth.revoked)
        and config.providers.fallback == "local_only"
    ):
        # Decide before provider cooldowns, admission and authorization. The worker
        # uses the same routes for this claim only, including optional pipeline calls.
        routes = [
            op
            for op, pid in mode["operations"].items()
            if pid in unattended_budget["allowed_providers"]
            and (op != "vision" or config.providers.allow_external_images)
            and (op != "reassessment" or config.providers.allow_external_reassessment)
        ]
        base["local_fallback_operations"] = routes
        config = local_fallback_config(config, routes)
        mode = intelligence_mode(config)

    req_providers: list[str] = []
    eff_models: dict[str, str] = {}
    auth_reqs: list[str] = []
    pot_ext: list[str] = []
    cooldowns: list[dict[str, Any]] = []

    for op in req_ops:
        prov_id = mode["operations"].get(op, config.providers.default)
        if prov_id not in req_providers:
            req_providers.append(prov_id)
        eff_models[op] = model_for_provider(config, prov_id, operation=op, vision=op == "vision")
        if prov_id != "ollama":
            auth_reqs.append(f"{op}:{prov_id}")
            pot_ext.append(f"external_{op}:{prov_id}")

    if (
        jtype != "reassess"
        and not no_download
        and post.get("platform") in {"instagram", "tiktok"}
        and post.get("kind") in {"reel", "video"}
    ):
        pot_ext.append(f"media_acquisition:{post['platform']}")

    base["required_providers"] = req_providers
    base["effective_models"] = eff_models
    base["authorization_requirements"] = auth_reqs
    base["potential_external_operations"] = pot_ext

    # Check cached provider runtime state (cooldowns / auth / billing)
    for prov_id in req_providers:
        rt = active_cooldown_for(conn, prov_id, stamp)
        if rt is not None:
            cooldowns.append(
                {
                    "provider_id": prov_id,
                    "availability": rt["availability"],
                    "cooldown_until": rt["cooldown_until"],
                    "cooldown_reason": rt["cooldown_reason"],
                    "cooldown_source": rt["cooldown_source"],
                    "retry_time_known": bool(rt["retry_time_known"]),
                    "observed_at": rt["observed_at"],
                }
            )
            if rt["availability"] == "auth_required":
                return {
                    **base,
                    "decision": "blocked_authentication",
                    "reason_code": rt["last_error_code"] or "authentication_required",
                    "known_cooldowns": cooldowns,
                    "owner_action_required": True,
                }
            if rt["availability"] == "billing_required":
                return {
                    **base,
                    "decision": "blocked_billing",
                    "reason_code": rt["last_error_code"] or "billing_required",
                    "known_cooldowns": cooldowns,
                    "owner_action_required": True,
                }
            if rt["cooldown_until"] and rt["cooldown_until"] > stamp:
                return {
                    **base,
                    "decision": "deferred_cooldown",
                    "reason_code": rt["cooldown_reason"] or "rate_limited",
                    "known_cooldowns": cooldowns,
                    "next_eligible_at": rt["cooldown_until"],
                    "owner_action_required": bool(rt["owner_action_required"]),
                }
            if rt["owner_action_required"]:
                return {
                    **base,
                    "decision": "blocked_provider_unavailable",
                    "reason_code": rt["last_error_code"] or "owner_action_required",
                    "known_cooldowns": cooldowns,
                    "owner_action_required": True,
                }

    # Check live authorization & readiness per required operation
    for op in req_ops:
        prov_id = mode["operations"].get(op, config.providers.default)
        spec = PROVIDER_SPECS.get(prov_id)
        if (
            unattended_budget is not None
            and workload_auth is None
            and prov_id != "ollama"
            and spec is not None
            and "unattended" in spec.supported_modes
            and prov_id in unattended_budget["allowed_providers"]
            and (op != "vision" or config.providers.allow_external_images)
            and (op != "reassessment" or config.providers.allow_external_reassessment)
        ):
            if unattended_budget["daily_limit_reached"]:
                return {
                    **base,
                    "decision": "deferred_budget",
                    "reason_code": "unattended_daily_request_limit_reached",
                    "next_eligible_at": unattended_budget["next_reset_at"],
                    "owner_action_required": False,
                }
            if unattended_budget["failure_limit_reached"]:
                return {
                    **base,
                    "decision": "deferred_cooldown",
                    "reason_code": "unattended_failure_limit_reached",
                    "next_eligible_at": _utc_after(600, base=stamp),
                    "owner_action_required": True,
                }
        ok, code, _msg = authorize_dispatch(
            config,
            prov_id,
            op,
            source_id=sid,
            model_id=eff_models.get(op, ""),
            has_images=(op == "vision"),
            workload_auth=workload_auth,
            unattended=unattended,
            now_iso=stamp,
        )
        if not ok:
            if code == "unattended_execution_denied":
                dec = "blocked_experimental_supervision"
            elif code in CONFIG_CODES:
                dec = "blocked_configuration"
            elif code in AUTHZ_CODES:
                dec = "blocked_authorization"
            else:
                dec = "blocked_provider_unavailable"
            return {
                **base,
                "decision": dec,
                "reason_code": code,
                "owner_action_required": True,
            }

    all_local = all(p == "ollama" for p in req_providers)
    return {
        **base,
        "decision": "ready_local" if all_local else "ready",
        "reason_code": "eligible_local" if all_local else "eligible_authorized",
    }


READY = frozenset({"ready", "ready_local"})
# Evaluate a few candidates per read transaction. Releasing it between groups lets writers in, and
# grouping avoids one file lock for every statement.
EVALUATION_GROUP = 25


@contextmanager
def _reading(conn: sqlite3.Connection):
    """Hold one short read snapshot, unless the caller already has a transaction."""
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN")
    try:
        yield
    finally:
        conn.rollback()


def candidate_page(
    conn: sqlite3.Connection,
    config: Config,
    *,
    after: tuple | None = None,
    workload_auth: WorkloadAuthorization | None = None,
    no_download: bool = False,
    unattended: bool = False,
    now_iso: str | None = None,
) -> tuple[Iterator[dict[str, Any]], tuple | None]:
    """Return one bounded page of eligible jobs in priority order, and where the next page starts.

    The position is the sort key of the last job in the page. It is not stored and grants nothing.
    None means that no eligible job follows. Keep now_iso the same for all pages of one scan.
    """
    stamp = now_iso or now()
    size = 4 * config.inbox.max_schedule_inspect
    later = ""
    params: list[Any] = [stamp]
    if after is not None:
        later = """AND (priority < ? OR (priority = ?
            AND (eligible_at, created_at, id) > (?, ?, ?)))"""
        params += [after[0], *after]
    reserved = ""
    if agent_execution_enabled(conn):
        reserved = "AND id NOT IN (SELECT job_id FROM agent_execution_grants)"
    rows = conn.execute(
        f"""SELECT * FROM processing_jobs
        WHERE state IN ('queued','deferred','retry_wait') AND eligible_at <= ? {later} {reserved}
        ORDER BY priority DESC, eligible_at ASC, created_at ASC, id ASC
        LIMIT ?""",
        (*params, size + 1),
    ).fetchall()
    more = len(rows) > size
    rows = rows[:size]
    position = None
    if more:
        position = tuple(rows[-1][key] for key in ("priority", "eligible_at", "created_at", "id"))

    def evaluate():
        pending = deque(rows)
        while pending:
            found = []
            with _reading(conn):
                while pending and len(found) < EVALUATION_GROUP:
                    entry = evaluate_job_schedule(
                        conn,
                        config,
                        dict(pending.popleft()),
                        workload_auth=workload_auth,
                        no_download=no_download,
                        unattended=unattended,
                        now_iso=stamp,
                    )
                    found.append(entry)
                    if entry["decision"] in READY:
                        break
            # The caller may measure resources or claim the job, so no snapshot stays open.
            yield from found

    return evaluate(), position


def build_schedule_plan(
    conn: sqlite3.Connection | None,
    config: Config,
    *,
    limit: int | None = None,
    job_id: str | None = None,
    workload_auth: WorkloadAuthorization | None = None,
    no_download: bool = False,
    unattended: bool = False,
    now_iso: str | None = None,
    max_inspect: int | None = None,
    owner_takeover: bool = False,
) -> dict[str, Any]:
    """Read-only, zero-quota provider-aware scheduling plan and bounded workload disclosure."""
    eff_limit = config.inbox.default_run_limit if limit is None else limit
    if isinstance(eff_limit, bool) or not isinstance(eff_limit, int) or not 1 <= eff_limit <= 50:
        raise RequestError(
            "Execution limit must be an integer between 1 and 50.", "invalid_request"
        )
    stamp = now_iso or now()
    mode = intelligence_mode(config)
    if conn is None:
        return {
            "dry_run": True,
            "limit": eff_limit,
            "intelligence_mode": mode["mode"],
            "eligible_count": 0,
            "ready_count": 0,
            "deferred_count": 0,
            "blocked_count": 0,
            "inspected": 0,
            "waiting_jobs": 0,
            "inspection_complete": True,
            "selected": [],
            "skipped": [],
            "provider_runtime": get_provider_runtime(None, now_iso=stamp),
            "live_provider_verified": False,
        }
    db = require_queue_schema(conn)
    if job_id:
        row = db.execute("SELECT * FROM processing_jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise RequestError(f"Processing job '{job_id}' was not found.", "not_found")
        candidates = [dict(row)]
        waiting = 1
    else:
        inspect = min(config.inbox.max_schedule_inspect, max_inspect or 200)
        rows = db.execute(
            """SELECT * FROM processing_jobs
            WHERE state IN ('queued','deferred','retry_wait','blocked')
            ORDER BY priority DESC, eligible_at ASC, created_at ASC, id ASC
            LIMIT ?""",
            (inspect,),
        ).fetchall()
        candidates = [dict(r) for r in rows]
        waiting = db.execute(
            """SELECT COUNT(*) FROM processing_jobs
            WHERE state IN ('queued','deferred','retry_wait','blocked')"""
        ).fetchone()[0]

    selected: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    ready_count = 0
    deferred_count = 0
    blocked_count = 0

    for job in candidates:
        ev = evaluate_job_schedule(
            db,
            config,
            job,
            workload_auth=workload_auth,
            no_download=no_download,
            unattended=unattended,
            now_iso=stamp,
            scoped_job=bool(job_id and owner_takeover),
        )
        # Check missing staged file for disclosure
        sub = db.execute(
            "SELECT * FROM inbox_submissions WHERE source_id = ? AND staged_path != '' ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (job["source_id"],),
        ).fetchone()
        missing_artifacts: list[str] = []
        if sub is not None:
            try:
                inbox.verify_staged_file(config, dict(sub))
            except RequestError as exc:
                missing_artifacts.append(f"{exc.code}:{sub['staged_path']}")
        ev["missing_artifacts"] = missing_artifacts

        if ev["decision"] in READY:
            ready_count += 1
            if len(selected) < eff_limit:
                selected.append(ev)
        elif ev["decision"].startswith("deferred_"):
            deferred_count += 1
            skipped.append(ev)
        else:
            blocked_count += 1
            skipped.append(ev)

    return {
        "dry_run": True,
        "limit": eff_limit,
        "intelligence_mode": mode["mode"],
        "eligible_count": ready_count,
        "ready_count": ready_count,
        "deferred_count": deferred_count,
        "blocked_count": blocked_count,
        # An incomplete inspection says nothing about the jobs that follow.
        "inspected": len(candidates),
        "waiting_jobs": waiting,
        "inspection_complete": len(candidates) >= waiting,
        "selected": selected,
        "skipped": skipped,
        "provider_runtime": get_provider_runtime(db, now_iso=stamp),
        "live_provider_verified": False,
    }
