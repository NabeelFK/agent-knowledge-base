"""Automatic media acquisition for captured videos, once the owner has permitted downloads.

The queue monitor uses these helpers. They reuse the existing queue, short-link resolution and
request pacing. Nothing here downloads media: the pipeline does that inside a normal job.
"""

import json
import sqlite3
import time
from collections import Counter

from akb import collections, ingestion, queue_service, reassessment, records
from akb.config import Config
from akb.errors import AKBError, RequestError
from akb.paths import LockBusy, managed_child, supported_video
from akb.processing import defer_requests, next_request, published
from akb.storage import agent_execution_enabled, database, processor_lock, queued

# Earlier captures queued again in one pass. The rest follow in later passes.
RECOVERY_BATCH = 20
# A result with one of these flags already tried to obtain the media and could not.
ACQUISITION_FAILED = frozenset(
    {
        "access_unavailable",
        "download_auth_required",
        "video_missing",
        "media_type_unsupported",
        "source_identity_unresolved",
    }
)


def media_present(config: Config, source_id: str) -> bool:
    return (
        managed_child(records.job_path(config, source_id), "media").is_dir()
        or published(config.workspace, source_id).is_dir()
    )


def recoverable(config: Config, post: dict, record: dict | None) -> bool:
    """Whether a finished but unsettled result lacked only the permission to download.

    Results written before automatic acquisition existed carry no explicit flag. A video
    without a caption was left for review, and a video whose detail is in the media was left
    without it. A result that attempted the download is never queued again by this rule.
    """
    if record is None or record.get("status") not in queue_service.UNRESOLVED_OUTCOMES:
        return False
    if not supported_video(post) or media_present(config, post["id"]):
        return False
    flags = set(record.get("review_flags") or ())
    if "media_download_not_permitted" in flags:
        return True
    if flags & ACQUISITION_FAILED:
        return False
    if "media_evidence_unavailable" in flags:
        return True
    captioned = any(text.strip() for text in post.get("captions_original") or ())
    return not captioned and "caption_routing_unconfirmed" in flags


def _unsettled_videos(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Video sources whose latest extraction job finished unsettled and that have no active job."""
    active = ", ".join(f"'{state}'" for state in sorted(queue_service.ACTIVE_STATES))
    unresolved = ", ".join(f"'{name}'" for name in queue_service.UNRESOLVED_OUTCOMES)
    owner_jobs = ""
    if agent_execution_enabled(conn):
        owner_jobs = "AND j.id NOT IN (SELECT job_id FROM agent_execution_grants)"
    return conn.execute(
        f"""SELECT j.source_id, s.payload FROM processing_jobs AS j
        JOIN sources AS s ON s.id = j.source_id
        WHERE j.job_type = 'extract' AND j.state = 'completed' {owner_jobs}
          AND j.outcome_summary IN ({unresolved})
          AND coalesce(json_extract(s.payload, '$.platform'), '') IN ('', 'instagram', 'tiktok')
          AND json_extract(s.payload, '$.kind') IN ('reel', 'video')
          AND j.id = (
            SELECT k.id FROM processing_jobs AS k
            WHERE k.source_id = j.source_id AND k.job_type = 'extract'
            ORDER BY k.created_at DESC, k.rowid DESC LIMIT 1)
          AND NOT EXISTS (
            SELECT 1 FROM processing_jobs AS a
            WHERE a.source_id = j.source_id AND a.state IN ({active}))
        ORDER BY j.updated_at, j.id"""
    ).fetchall()


def _candidates(conn: sqlite3.Connection, config: Config) -> list[str]:
    found = []
    for row in _unsettled_videos(conn):
        key = row["source_id"]
        decision = records.decision_for(conn, key)
        if decision is not None and decision["decision"] == "irrelevant":
            continue
        try:
            record = records.current_record(records.job_path(config, key))
        except (AKBError, OSError):
            continue
        if recoverable(config, json.loads(row["payload"]), record):
            found.append(key)
    return found


def recover(config: Config, *, permitted: bool) -> dict:
    """Queue earlier captures that stopped only for lack of download permission.

    Without permission, only count them, so that the monitor can say why they wait.
    """
    if not config.database.exists():
        return {}
    if not permitted:
        with database(config.database, readonly=True, timeout=0.25) as conn:
            if not queued(conn):
                return {}
            waiting = len(_candidates(conn, config))
        return {"waiting_for_download_permission": waiting} if waiting else {}
    requeued, codes = 0, set()
    with database(config.database, timeout=0.25) as conn:
        if not queued(conn):
            return {}
        for key in _candidates(conn, config)[:RECOVERY_BATCH]:
            try:
                result = queue_service.enqueue_job(
                    conn, config, key, job_type="extract", requested_operation="extract"
                )
            except RequestError as exc:
                # An uncertain earlier job holds the source until the owner reconciles it.
                codes.add(exc.code)
                continue
            requeued += result["action"] == "created_job"
    details = {"requeued": requeued} if requeued else {}
    if codes:
        details["reason_codes"] = sorted(codes)
    return details


BATCH_RELEVANCE = ("review", "undecided", "relevant")
MAX_BATCH = 100


def _examined(config: Config, post: dict) -> bool:
    """Whether an earlier run already used the video, or tried to and could not get it."""
    if media_present(config, post["id"]):
        return True
    record = records.current_record(records.job_path(config, post["id"]))
    flags = set((record or {}).get("review_flags") or ())
    return bool(flags & (ACQUISITION_FAILED | {"media_relevance_unconfirmed"}))


def queue_batch(
    conn: sqlite3.Connection,
    config: Config,
    *,
    collection: str | None = None,
    relevance: str = "review",
    limit: int = 20,
    priority: int | None = None,
    dry_run: bool = False,
) -> dict:
    """Queue a group of imported sources for ordinary processing.

    This records no relevance decision. An uncertain source is judged from its video later, and
    only under the download permission that applies to the run that processes it.
    """
    if relevance not in BATCH_RELEVANCE:
        raise RequestError(f"Choose a relevance of {', '.join(BATCH_RELEVANCE)}.")
    if type(limit) is not int or not 1 <= limit <= MAX_BATCH:
        raise RequestError(f"Use a batch limit of 1 to {MAX_BATCH}.")
    members = None
    if collection is not None:
        key = collections.resolve(conn, collection)
        members = {
            row["item_id"]
            for row in conn.execute(
                "SELECT item_id FROM collection_members WHERE collection_id = ? AND kind = 'source'",
                (key,),
            )
        }
    chosen = records.decisions(conn)
    held = queue_service.held_sources(conn)
    skipped: Counter = Counter()
    sources, matched, remaining = [], 0, 0
    for row in reassessment.source_rows(conn, None).fetchall():
        key = row["id"]
        if members is not None and key not in members:
            continue
        decision = chosen.get(key)
        if decision and decision["decision"] in {"review", "irrelevant"}:
            # The owner set this source aside, so a batch does not take it up again.
            skipped["owner_decision"] += 1
            continue
        if records.relevance(key, row, decision)["effective"] != relevance:
            continue
        matched += 1
        if key in held:
            skipped["needs_reconciliation"] += 1
            continue
        try:
            post = json.loads(reassessment.payload(conn, key))
            if relevance == "review" and not supported_video(post):
                skipped["no_supported_video"] += 1
                continue
            if _examined(config, post):
                skipped["already_examined"] += 1
                continue
            preview = queue_service.enqueue_job(conn, config, key, dry_run=True)
        except RequestError as exc:
            skipped[exc.code] += 1
            continue
        except (AKBError, OSError, ValueError, TypeError):
            skipped["unreadable"] += 1
            continue
        if preview["action"] != "would_create_job":
            skipped["already_queued" if "active" in preview["action"] else "already_completed"] += 1
            continue
        if len(sources) >= limit:
            remaining += 1
            continue
        if not dry_run:
            result = queue_service.enqueue_job(conn, config, key, priority=priority)
            if result["action"] != "created_job":
                skipped["already_queued"] += 1
                continue
        sources.append(key)
    return {
        "dry_run": dry_run,
        "relevance": relevance,
        "matched": matched,
        "queued": 0 if dry_run else len(sources),
        "sources": sources,
        "remaining": remaining,
        "skipped": dict(sorted(skipped.items())),
        "monitor_may_download": config.automatic_download,
    }


def resolve_link(config: Config, source_id: str) -> str:
    """Resolve the short or share link of a queued source before its first job runs.

    Returns not_needed, resolved, wait (pacing, lock or database), or the error code of a
    resolution that failed. The request keeps the pacing that media downloads use.
    """
    try:
        with (
            processor_lock(config.workspace),
            database(config.database, timeout=0.25) as conn,
        ):
            row = conn.execute("SELECT payload FROM sources WHERE id = ?", (source_id,)).fetchone()
            if row is None:
                return "not_needed"
            post = json.loads(row["payload"])
            if post.get("identity_resolved", True):
                return "not_needed"
            if next_request(conn) > time.time():
                return "wait"
            defer_requests(conn, time.time() + config.pace_seconds)
            try:
                ingestion.resolve_source(conn, source_id, workspace=config.workspace)
            except RequestError as exc:
                return exc.code
            return "resolved"
    except LockBusy:
        return "wait"
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", 0) & 0xFF not in {
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
        }:
            raise
        return "wait"
