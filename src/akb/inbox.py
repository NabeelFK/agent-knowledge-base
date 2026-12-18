"""Durable local inbox submission, safe immutable file staging, and deduplication service."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from akb import collections, ingestion, search
from akb.access_paths import Boundary, read_bounded
from akb.config import Config
from akb.errors import AKBError, RequestError
from akb.intelligence.providers import _matches_image_signature
from akb.paths import managed_child
from akb.queue_service import (
    _enqueue_job_in_tx,
    enqueue_job,
    get_job,
    require_queue_schema,
    sanitize_metadata,
)
from akb.storage import database, json_text, now, queued

INBOX_SCHEMA_VERSION = 1
# Set by the agent gateway adapter, never by a caller. The CLI always records its own channel.
AGENT_CHANNEL = "agent"
# Set by the capture service. A capture file proves nothing about who wrote it, so it cannot raise
# the priority of existing work or replace a job that used all of its attempts.
CAPTURE_CHANNEL = "capture"
TELEGRAM_CHANNEL = "telegram"
LIMITED_CHANNELS = frozenset({AGENT_CHANNEL, CAPTURE_CHANNEL})
TEXT_SUFFIXES = frozenset({".txt", ".md", ".markdown"})
IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp"})
SUPPORTED_FILE_SUFFIXES = TEXT_SUFFIXES | IMAGE_SUFFIXES
SUBMISSION_TYPES = frozenset({"url", "file", "text", "source_ref"})
SUBMISSION_STATUSES = frozenset({"accepted", "deduplicated", "rejected", "staged_missing"})


@dataclass(frozen=True)
class Delivery:
    """A submission that can arrive more than once. The same ID always means the same event."""

    submission_id: str
    digest: str
    content: str  # The URL, or the SHA-256 of the text or file.
    provenance: dict[str, str]
    resumable_file: bool = False


def find_delivery(conn: sqlite3.Connection | None, delivery: Delivery) -> dict[str, Any] | None:
    """Return the submission recorded for this event, or refuse different content for its ID."""
    if not queued(conn):
        return None
    row = conn.execute(
        "SELECT * FROM inbox_submissions WHERE id = ?", (delivery.submission_id,)
    ).fetchone()
    if row is None:
        return None
    entry = conn.execute(
        """SELECT json_extract(entry.value, '$.capture_sha256') AS digest
        FROM sources, json_each(sources.payload, '$.provenance') AS entry
        WHERE sources.id = ? AND json_extract(entry.value, '$.submission_id') = ?
        AND digest IS NOT NULL""",
        (row["source_id"], delivery.submission_id),
    ).fetchone()
    if entry is not None:
        same = entry["digest"] == delivery.digest
    else:
        # Another command can replace source metadata at the same moment. The content still decides.
        content = row["content_sha256"] or row["original_ref"]
        same = content == sanitize_metadata(delivery.content, max_len=512)
    if not same:
        raise RequestError(
            "This capture ID was already accepted with different content.", "capture_id_conflict"
        )
    return _row_to_submission(row)


def _repeated(db: sqlite3.Connection, delivery: Delivery | None) -> dict[str, Any] | None:
    """Describe an event that is already recorded. Nothing changes for it."""
    if delivery is None or (submission := find_delivery(db, delivery)) is None:
        return None
    return {
        "dry_run": False,
        "submission": submission,
        "job": get_job(db, submission["job_id"]) if submission["job_id"] else None,
        "job_action": "already_delivered",
        "network_accessed": False,
    }


def _keep_provenance(db: sqlite3.Connection, source_id: str, delivery: Delivery | None) -> None:
    """Store the event with its source in the same transaction as the submission."""
    if delivery is None:
        return
    row = db.execute("SELECT payload FROM sources WHERE id = ?", (source_id,)).fetchone()
    payload = json.loads(row["payload"])
    payload.setdefault("provenance", []).append(
        {**delivery.provenance, "added_at": now(), "submission_id": delivery.submission_id}
        | {"capture_sha256": delivery.digest}
    )
    db.execute("UPDATE sources SET payload = ? WHERE id = ?", (json_text(payload), source_id))


def _keep_searchable(db: sqlite3.Connection, config: Config, source_id: str) -> None:
    """Index finished knowledge again, because recording another submission marks it as changed.

    The submission is already stored. If this fails, the entry waits for the next index update.
    """
    try:
        if db.execute("SELECT 1 FROM search_pending WHERE entry_id = ?", (source_id,)).fetchone():
            search.update(db, config)
    except (AKBError, sqlite3.DatabaseError):
        pass


def _is_reparse_point(st: os.stat_result) -> bool:
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _check_safe_local_file(
    path: Path, *, max_bytes: int, boundary: Boundary | None = None, suffix: str | None = None
) -> tuple[bytes, str, str]:
    """Validate and read a single supported regular local file without following unsafe links."""
    if boundary is not None:
        ext = suffix or path.suffix.lower()
        if ext not in SUPPORTED_FILE_SUFFIXES:
            raise RequestError("Unsupported inbox file type.", "unsupported_source_type")
        return _validated_file_bytes(read_bounded(path, boundary, max_bytes), ext, max_bytes)
    raw_str = os.fspath(path)
    if not raw_str.strip() or any(ord(c) < 32 or ord(c) == 127 for c in raw_str):
        raise RequestError("Invalid file path.", "invalid_submission")
    if os.name == "nt" and raw_str.replace("\\", "/").startswith("//"):
        raise RequestError(
            "Network share paths are not accepted for inbox staging.", "invalid_submission"
        )
    # Walk ancestors to reject symlinks/junctions on the path
    resolved_target = path.expanduser()
    try:
        lst = os.lstat(resolved_target)
    except FileNotFoundError:
        raise RequestError("Submitted file does not exist.", "missing_source") from None
    except OSError:
        raise RequestError("Submitted file could not be inspected.", "invalid_submission") from None
    if stat.S_ISLNK(lst.st_mode) or _is_reparse_point(lst):
        raise RequestError(
            "Symlinks and junctions are not accepted for inbox staging.", "invalid_submission"
        )
    if not stat.S_ISREG(lst.st_mode):
        raise RequestError(
            "Only regular files are accepted (directories are rejected).", "invalid_submission"
        )
    if lst.st_nlink != 1:
        raise RequestError(
            "Hard-linked files are not accepted for inbox staging.", "invalid_submission"
        )

    ext = suffix or resolved_target.suffix.lower()
    if ext not in SUPPORTED_FILE_SUFFIXES:
        raise RequestError(
            f"Unsupported file type '{ext or '(none)'}'. Supported: {', '.join(sorted(SUPPORTED_FILE_SUFFIXES))}.",
            "unsupported_source_type",
        )
    if lst.st_size == 0:
        raise RequestError("Submitted file is empty.", "invalid_submission")
    if lst.st_size > max_bytes:
        raise RequestError(
            f"Submitted file exceeds maximum inbox staging size ({max_bytes} bytes).",
            "storage_limit_exceeded",
        )

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(resolved_target, flags)
    except OSError:
        raise RequestError(
            "Submitted file could not be opened safely.", "invalid_submission"
        ) from None
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_nlink != 1:
            raise RequestError(
                "Submitted file changed or is not a regular file.", "invalid_submission"
            )
        if fst.st_ino and lst.st_ino and (fst.st_dev != lst.st_dev or fst.st_ino != lst.st_ino):
            raise RequestError(
                "Submitted file was replaced during validation.", "changed_file_content"
            )
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read(max_bytes + 1)
    finally:
        if fd != -1:
            os.close(fd)

    return _validated_file_bytes(data, ext, max_bytes)


def _validated_file_bytes(data: bytes, ext: str, max_bytes: int) -> tuple[bytes, str, str]:
    if not data:
        raise RequestError("Submitted file is empty.", "invalid_submission")
    if len(data) > max_bytes:
        raise RequestError(
            f"Submitted file exceeds maximum inbox staging size ({max_bytes} bytes).",
            "storage_limit_exceeded",
        )
    if ext in IMAGE_SUFFIXES:
        if not _matches_image_signature(data, ext):
            raise RequestError(
                f"Submitted image header does not match '{ext}' format.",
                "invalid_submission",
            )
    else:
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise RequestError(
                "Submitted text/Markdown file must be valid UTF-8.", "invalid_submission"
            ) from None

    digest = hashlib.sha256(data).hexdigest()
    return data, ext, digest


def _staging_path(config: Config, filename: str, *, folder: str = "staged") -> Path:
    staged_dir = managed_child(config.workspace, "inbox")
    staged_dir = managed_child(staged_dir, folder)
    return managed_child(staged_dir, filename)


def _prior_staged_file(conn: sqlite3.Connection, digest: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT id, staged_path, content_sha256 FROM inbox_submissions WHERE content_sha256 = ? "
        "AND runtime_channel != ? AND staged_path != '' "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (digest, TELEGRAM_CHANNEL),
    ).fetchone()


def resume_delivery_file(
    config: Config,
    delivery: Delivery,
    ext: str,
    *,
    conn: sqlite3.Connection | None = None,
    folder: str = "staged",
) -> bytes | None:
    """Recover verified bytes and discard an incomplete write under the caller's delivery lock."""
    target = _staging_path(config, delivery.submission_id + ext, folder=folder)
    temp = managed_child(target.parent, f".{target.name}.tmp")
    try:
        data, _, digest = _check_safe_local_file(
            target, max_bytes=config.inbox.max_submission_bytes
        )
    except RequestError as error:
        if error.code != "missing_source":
            raise
        try:
            data, _, digest = _check_safe_local_file(
                temp, max_bytes=config.inbox.max_submission_bytes, suffix=ext
            )
        except RequestError:
            pass
        else:
            if digest == delivery.content:
                os.replace(temp, target)
                return data
        temp.unlink(missing_ok=True)
        prior = _prior_staged_file(conn, delivery.content) if conn is not None else None
        if prior is None:
            return None
        parts = Path(prior["staged_path"]).parts
        if len(parts) != 3 or parts[:2] != ("inbox", "staged"):
            return None
        other = _staging_path(config, parts[2])
        try:
            data, _, digest = _check_safe_local_file(
                other, max_bytes=config.inbox.max_submission_bytes
            )
        except RequestError:
            return None
        return data if digest == delivery.content else None
    temp.unlink(missing_ok=True)
    if digest != delivery.content:
        raise RequestError("The staged capture checksum changed.", "changed_file_content")
    return data


def _atomic_stage_bytes(
    config: Config,
    sub_id: str,
    ext: str,
    data: bytes,
    *,
    resumable: bool = False,
    folder: str = "staged",
) -> str:
    """Atomically publish immutable staged bytes into <workspace>/inbox/staged/<sub_id><ext>."""
    dest = _staging_path(config, sub_id + ext, folder=folder)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if resumable:
        tmp_name = managed_child(dest.parent, f".{dest.name}.tmp")
        fd = os.open(
            tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600
        )
    else:
        fd, tmp_name = tempfile.mkstemp(prefix=".akb-stage-", suffix=".tmp", dir=dest.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, dest)
    except BaseException:
        if fd != -1:
            os.close(fd)
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return f"inbox/{folder}/{sub_id}{ext}"


def verify_staged_file(config: Config, submission: dict[str, Any]) -> dict[str, Any]:
    """Verify a staged inbox file still exists inside workspace and matches its recorded SHA-256."""
    rel = submission.get("staged_path") or ""
    expected_sha = submission.get("content_sha256") or ""
    if not rel:
        return {"verified": True, "has_staged_file": False}
    parts = Path(rel).parts
    folders = {"staged"}
    if submission.get("runtime_channel") == TELEGRAM_CHANNEL:
        folders.add("telegram-held")
    if len(parts) != 3 or parts[0] != "inbox" or parts[1] not in folders:
        raise RequestError("Invalid staged file locator.", "invalid_submission")
    target = _staging_path(config, parts[2], folder=parts[1])
    try:
        lst = os.lstat(target)
    except FileNotFoundError:
        raise RequestError(
            f"Staged file for submission '{submission['id']}' is missing.", "staged_missing"
        ) from None
    if (
        stat.S_ISLNK(lst.st_mode)
        or _is_reparse_point(lst)
        or not stat.S_ISREG(lst.st_mode)
        or lst.st_nlink != 1
    ):
        raise RequestError("Staged file failed integrity checks.", "changed_file_content")
    data = target.read_bytes()
    actual_sha = hashlib.sha256(data).hexdigest()
    if not expected_sha or actual_sha != expected_sha:
        raise RequestError(
            f"Staged file content hash mismatch or missing integrity metadata for submission '{submission['id']}'.",
            "changed_file_content",
        )
    return {"verified": True, "has_staged_file": True, "bytes": len(data), "sha256": actual_sha}


def find_orphaned_staged_files(conn: sqlite3.Connection | None, config: Config) -> list[str]:
    """Identify files under <workspace>/inbox/staged/ not referenced by any inbox submission."""
    db = require_queue_schema(conn)
    staged_dir = managed_child(managed_child(config.workspace, "inbox"), "staged")
    if not staged_dir.is_dir():
        return []
    referenced = {
        row["staged_path"]
        for row in db.execute(
            "SELECT DISTINCT staged_path FROM inbox_submissions WHERE staged_path != ''"
        )
    }
    orphans: list[str] = []
    for entry in sorted(staged_dir.iterdir(), key=lambda p: p.name):
        if entry.name.startswith("."):
            continue
        rel = f"inbox/staged/{entry.name}"
        if rel not in referenced:
            orphans.append(rel)
    return orphans


def _row_to_submission(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "schema_version": row["schema_version"],
        "submission_type": row["submission_type"],
        "status": row["status"],
        "source_id": row["source_id"],
        "job_id": row["job_id"],
        "original_ref": row["original_ref"],
        "normalized_ref": row["normalized_ref"],
        "content_sha256": row["content_sha256"],
        "staged_path": row["staged_path"],
        "staged_bytes": row["staged_bytes"],
        "origin": row["origin"],
        "runtime_channel": row["runtime_channel"],
        "title": row["title"],
        "note": row["note"],
        "collection_name": row["collection_name"],
        "requested_operation": row["requested_operation"],
        "registration_outcome": row["registration_outcome"],
        "error_code": row["error_code"],
        "error_summary": row["error_summary"],
        "created_at": row["created_at"],
    }


def _attach_collection_in_tx(
    db: sqlite3.Connection, collection_name: str, source_id: str, *, collection_id: str = ""
) -> str:
    """Resolve an explicit existing ID or use the owner CLI's named collection workflow."""
    if collection_id:
        target = collections.collection(db, collection_id)
        col_id, name = target["id"], target["name"]
    else:
        name, normalized = collections.name_values(collection_name.strip())
        stamp = now()
        db.execute(
            "INSERT INTO knowledge_collections VALUES (?, ?, ?, '', ?, ?) "
            "ON CONFLICT(name_key) DO NOTHING",
            (f"collection-{uuid.uuid4().hex}", name, normalized, stamp, stamp),
        )
        col_id = collections.resolve(db, name)
    db.execute(
        "INSERT OR IGNORE INTO collection_members(collection_id, kind, item_id) VALUES (?, 'source', ?)",
        (col_id, source_id),
    )
    return name


def _record_submission_in_tx(
    db: sqlite3.Connection,
    *,
    sub_id: str,
    submission_type: str,
    status: str,
    source_id: str,
    job_id: str,
    original_ref: str,
    normalized_ref: str,
    content_sha256: str = "",
    staged_path: str = "",
    staged_bytes: int = 0,
    origin: str = "cli",
    runtime_channel: str = "cli",
    title: str = "",
    note: str = "",
    collection_name: str = "",
    requested_operation: str = "extract",
    registration_outcome: str = "",
) -> dict[str, Any]:
    stamp = now()
    db.execute(
        """INSERT INTO inbox_submissions (
            id, schema_version, submission_type, status, source_id, job_id,
            original_ref, normalized_ref, content_sha256, staged_path, staged_bytes,
            origin, runtime_channel, title, note, collection_name,
            requested_operation, registration_outcome, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            sub_id,
            INBOX_SCHEMA_VERSION,
            submission_type,
            status,
            source_id,
            job_id,
            sanitize_metadata(original_ref, max_len=512),
            sanitize_metadata(normalized_ref, max_len=512),
            content_sha256,
            staged_path,
            staged_bytes,
            sanitize_metadata(origin, max_len=64) or "cli",
            sanitize_metadata(runtime_channel, max_len=64) or "cli",
            sanitize_metadata(title, max_len=200),
            sanitize_metadata(note, max_len=1000),
            sanitize_metadata(collection_name, max_len=120),
            requested_operation,
            registration_outcome,
            stamp,
        ),
    )
    row = db.execute("SELECT * FROM inbox_submissions WHERE id = ?", (sub_id,)).fetchone()
    return _row_to_submission(row)


def telegram_staging_folder(config: Config, sub_id: str, ext: str) -> str:
    # Recover legacy schema 9 files that were published before the receipt row was committed.
    held = _staging_path(config, sub_id + ext, folder="telegram-held")
    legacy = _staging_path(config, sub_id + ext)
    if not held.exists() and not held.with_name(f".{held.name}.tmp").exists():
        if legacy.exists() or legacy.with_name(f".{legacy.name}.tmp").exists():
            return "staged"
    return "telegram-held"


def reject_held_path(config: Config, path: Path, conn: sqlite3.Connection | None = None) -> None:
    from akb import telegram_privacy

    try:
        relative = path.resolve().relative_to(config.workspace.resolve() / "inbox")
    except ValueError:
        return
    if relative.parts and relative.parts[0].lower() == "telegram-held":
        raise RequestError("The file is held for Telegram compliance.", "telegram_compliance_hold")
    if len(relative.parts) == 2 and relative.parts[0].lower() == "staged":
        if conn is None:
            with database(config.database, readonly=True) as existing:
                if existing is not None:
                    reject_held_path(config, path, existing)
        elif telegram_privacy.legacy_file_held(conn, relative.name.lower()):
            raise RequestError(
                "The file is held for Telegram compliance.", "telegram_compliance_hold"
            )


def hold_telegram(
    conn: sqlite3.Connection,
    config: Config,
    delivery: Delivery,
    kind: str,
    ext: str,
    data: bytes | None,
) -> str:
    """Accept a transport item without registering a source or queuing it for processing.

    The transport holds its single-writer lock and durably pins the checksum before calling.
    An interrupted staging write can be reused when the same delivery is tried again.
    """
    sub_id = delivery.submission_id
    row = conn.execute("SELECT * FROM inbox_submissions WHERE id = ?", (sub_id,)).fetchone()
    if row is not None:
        if (
            row["runtime_channel"] != TELEGRAM_CHANNEL
            or row["submission_type"] != kind
            or row["content_sha256"] != delivery.content
        ):
            raise RequestError(
                "The capture identity conflicts with the inbox.", "capture_id_conflict"
            )
        return sub_id
    folder = telegram_staging_folder(config, sub_id, ext)
    staged = resume_delivery_file(config, delivery, ext, folder=folder)
    publish = staged is None
    if publish:
        if data is None:
            raise RequestError("The staged capture is missing.", "staged_missing")
        staged = data
    _, _, digest = _validated_file_bytes(staged, ext, config.inbox.max_submission_bytes)
    if digest != delivery.content:
        raise RequestError("The capture checksum changed.", "changed_file_content")
    rel = f"inbox/{folder}/{sub_id}{ext}"
    if publish:
        rel = _atomic_stage_bytes(config, sub_id, ext, staged, resumable=True, folder=folder)
    with conn:
        _record_submission_in_tx(
            conn,
            sub_id=sub_id,
            submission_type=kind,
            status="accepted",
            source_id="",
            job_id="",
            original_ref="",
            normalized_ref="",
            content_sha256=digest,
            staged_path=rel,
            staged_bytes=len(staged),
            origin=TELEGRAM_CHANNEL,
            runtime_channel=TELEGRAM_CHANNEL,
            requested_operation="hold",
            registration_outcome="telegram_compliance_hold",
        )
    return sub_id


def submit_url(
    conn: sqlite3.Connection | None,
    config: Config,
    url: str,
    *,
    title: str = "",
    note: str = "",
    collection_name: str = "",
    collection_id: str = "",
    priority: int | None = None,
    reprocess: bool = False,
    origin: str = "cli",
    runtime_channel: str = "cli",
    dry_run: bool = False,
    delivery: Delivery | None = None,
) -> dict[str, Any]:
    """Validate, register offline via source adapters, and durably queue one URL."""
    job_type = "reprocess" if reprocess else "extract"
    if dry_run:
        if collection_id:
            collections.resolve(conn, collection_id)
        reg = ingestion.register_url(conn, url, dry_run=True, origin=origin or "cli")
        source_id = reg["source_id"]
        job_preview = enqueue_job(
            conn,
            config,
            source_id,
            job_type=job_type,
            priority=priority,
            dry_run=True,
            agent=runtime_channel in LIMITED_CHANNELS,
        )
        return {
            "dry_run": True,
            "submission_type": "url",
            "source_id": source_id,
            "registration": reg,
            "job": job_preview,
            "network_accessed": False,
        }

    db = require_queue_schema(conn)
    sub_id = delivery.submission_id if delivery else f"sub-{uuid.uuid4().hex[:24]}"
    try:
        db.execute("BEGIN IMMEDIATE")
        if repeated := _repeated(db, delivery):
            db.execute("ROLLBACK")
            return repeated
        reg = ingestion.register_url(db, url, origin=origin or "cli", in_transaction=True)
        source_id = reg["source_id"]
        job_res = _enqueue_job_in_tx(
            db,
            config,
            source_id,
            submission_id=sub_id,
            job_type=job_type,
            requested_operation=job_type,
            priority=priority,
            agent=runtime_channel in LIMITED_CHANNELS,
        )
        if collection_name.strip() or collection_id:
            collection_name = _attach_collection_in_tx(
                db, collection_name, source_id, collection_id=collection_id
            )
        _keep_provenance(db, source_id, delivery)
        dedup = reg["action"] == "reconciled" or job_res["action"] in {
            "reused_active_job",
            "already_completed",
        }
        job_id = job_res["job"]["id"] if job_res["job"] is not None else ""
        sub = _record_submission_in_tx(
            db,
            sub_id=sub_id,
            submission_type="url",
            status="deduplicated" if dedup else "accepted",
            source_id=source_id,
            job_id=job_id,
            original_ref=reg["original_url"],
            normalized_ref=reg["canonical_url"],
            origin=origin,
            runtime_channel=runtime_channel,
            title=title,
            note=note,
            collection_name=collection_name,
            requested_operation=job_type,
            registration_outcome=reg["action"],
        )
        db.execute("COMMIT")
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
    _keep_searchable(db, config, source_id)
    return {
        "dry_run": False,
        "submission": sub,
        "registration": reg,
        "job": job_res["job"],
        "job_action": job_res["action"],
        "network_accessed": False,
    }


def submit_file(
    conn: sqlite3.Connection | None,
    config: Config,
    path: Path,
    *,
    title: str = "",
    note: str = "",
    collection_name: str = "",
    collection_id: str = "",
    priority: int | None = None,
    reprocess: bool = False,
    origin: str = "cli",
    runtime_channel: str = "cli",
    dry_run: bool = False,
    delivery: Delivery | None = None,
    boundary: Boundary | None = None,
    content: bytes | None = None,
) -> dict[str, Any]:
    """Validate, atomically stage an immutable workspace copy, register source, and queue a local file.

    content holds bytes that the caller already read and verified. Then only the name of path counts.
    """
    if content is None:
        # Pre-read content comes from a caller that already checked its own location.
        reject_held_path(config, path, conn)
    limit = config.inbox.max_submission_bytes
    if content is None:
        data, ext, digest = _check_safe_local_file(path, max_bytes=limit, boundary=boundary)
    elif path.suffix.lower() in SUPPORTED_FILE_SUFFIXES:
        data, ext, digest = _validated_file_bytes(content, path.suffix.lower(), limit)
    else:
        raise RequestError("Unsupported inbox file type.", "unsupported_source_type")
    source_id = f"manual-{digest[:24]}"
    job_type = "reprocess" if reprocess else "ingest_file"
    kind = (
        "image" if ext in IMAGE_SUFFIXES else "markdown" if ext in {".md", ".markdown"} else "text"
    )

    if dry_run:
        if collection_id:
            collections.resolve(conn, collection_id)
        exists = False
        if conn is not None:
            exists = (
                conn.execute("SELECT 1 FROM sources WHERE id = ?", (source_id,)).fetchone()
                is not None
            )
        job_preview = enqueue_job(
            conn,
            config,
            source_id,
            job_type=job_type,
            priority=priority,
            dry_run=True,
            agent=runtime_channel in LIMITED_CHANNELS,
        )
        return {
            "dry_run": True,
            "submission_type": "file",
            "source_id": source_id,
            "kind": kind,
            "filename": path.name,
            "bytes": len(data),
            "content_sha256": digest,
            "registration_action": "would_reuse_existing" if exists else "would_create",
            "job": job_preview,
        }

    db = require_queue_schema(conn)
    sub_id = delivery.submission_id if delivery else f"sub-{uuid.uuid4().hex[:24]}"
    resumable = delivery is not None and delivery.resumable_file
    # Reuse existing staged file if identical content hash already staged & valid
    prior = _prior_staged_file(db, digest)
    staged_rel = ""
    if resumable and resume_delivery_file(config, delivery, ext) is not None:
        staged_rel = f"inbox/staged/{sub_id}{ext}"
    elif prior is not None:
        try:
            verify_staged_file(config, dict(prior))
            staged_rel = prior["staged_path"]
        except RequestError:
            staged_rel = ""
    if not staged_rel:
        # Unlocked folder deliveries use distinct names until their transactions settle.
        staged_name = f"sub-{uuid.uuid4().hex[:24]}" if delivery and not resumable else sub_id
        staged_rel = _atomic_stage_bytes(config, staged_name, ext, data, resumable=resumable)
        created_staged = not resumable
    else:
        created_staged = False

    stamp = now()
    payload = {
        "id": source_id,
        "platform": "manual",
        "kind": kind,
        "url": "",
        "title": title or path.stem,
        "captions_original": [data.decode("utf-8")] if ext in TEXT_SUFFIXES else [],
        "captions": [data.decode("utf-8")] if ext in TEXT_SUFFIXES else [],
        "staged_file": {
            "path": staged_rel,
            "name": path.name,
            "sha256": digest,
            "bytes": len(data),
        },
        "provenance": [{"origin": origin, "added_at": stamp, "submission_id": sub_id}],
    }
    try:
        db.execute("BEGIN IMMEDIATE")
        if repeated := _repeated(db, delivery):
            db.execute("ROLLBACK")
            if created_staged:
                (config.workspace / staged_rel).unlink(missing_ok=True)
            return repeated
        ex = db.execute("SELECT 1 FROM sources WHERE id = ?", (source_id,)).fetchone()
        if ex is None:
            db.execute(
                "INSERT INTO sources(id, payload) VALUES (?, ?)", (source_id, json_text(payload))
            )
            reg_outcome = "created"
        else:
            reg_outcome = "existing"

        job_res = _enqueue_job_in_tx(
            db,
            config,
            source_id,
            submission_id=sub_id,
            job_type=job_type,
            requested_operation=job_type,
            priority=priority,
            agent=runtime_channel in LIMITED_CHANNELS,
        )
        if collection_name.strip() or collection_id:
            collection_name = _attach_collection_in_tx(
                db, collection_name, source_id, collection_id=collection_id
            )
        _keep_provenance(db, source_id, delivery)
        dedup = reg_outcome == "existing" or job_res["action"] in {
            "reused_active_job",
            "already_completed",
        }
        job_id = job_res["job"]["id"] if job_res["job"] is not None else ""
        sub = _record_submission_in_tx(
            db,
            sub_id=sub_id,
            submission_type="file",
            status="deduplicated" if dedup else "accepted",
            source_id=source_id,
            job_id=job_id,
            original_ref=path.name,
            normalized_ref=f"sha256:{digest}",
            content_sha256=digest,
            staged_path=staged_rel,
            staged_bytes=len(data),
            origin=origin,
            runtime_channel=runtime_channel,
            title=title or path.stem,
            note=note,
            collection_name=collection_name,
            requested_operation=job_type,
            registration_outcome=reg_outcome,
        )
        db.execute("COMMIT")
    except sqlite3.OperationalError as exc:
        if db.in_transaction:
            db.execute("ROLLBACK")
        if created_staged:
            try:
                (config.workspace / staged_rel).unlink()
            except OSError:
                pass
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            raise RequestError("Database is busy; retry shortly.", "database_busy") from None
        raise
    except Exception:
        if db.in_transaction:
            db.execute("ROLLBACK")
        if created_staged:
            try:
                (config.workspace / staged_rel).unlink()
            except OSError:
                pass
        raise
    _keep_searchable(db, config, source_id)
    return {
        "dry_run": False,
        "submission": sub,
        "job": job_res["job"],
        "job_action": job_res["action"],
    }


def submit_text(
    conn: sqlite3.Connection | None,
    config: Config,
    text: str,
    *,
    title: str = "",
    note: str = "",
    collection_name: str = "",
    collection_id: str = "",
    priority: int | None = None,
    reprocess: bool = False,
    origin: str = "cli",
    runtime_channel: str = "cli",
    dry_run: bool = False,
    delivery: Delivery | None = None,
) -> dict[str, Any]:
    """Durably submit inline UTF-8 text into the inbox and processing queue."""
    cleaned = text.strip()
    if not cleaned:
        raise RequestError("Submitted text must be nonempty.", "invalid_submission")
    raw = cleaned.encode("utf-8")
    if len(raw) > config.inbox.max_submission_bytes:
        raise RequestError(
            f"Submitted text exceeds maximum inbox size ({config.inbox.max_submission_bytes} bytes).",
            "storage_limit_exceeded",
        )
    digest = hashlib.sha256(raw).hexdigest()
    source_id = f"manual-{digest[:24]}"
    job_type = "reprocess" if reprocess else "extract"

    if dry_run:
        if collection_id:
            collections.resolve(conn, collection_id)
        job_preview = enqueue_job(
            conn,
            config,
            source_id,
            job_type=job_type,
            priority=priority,
            dry_run=True,
            agent=runtime_channel in LIMITED_CHANNELS,
        )
        return {
            "dry_run": True,
            "submission_type": "text",
            "source_id": source_id,
            "bytes": len(raw),
            "content_sha256": digest,
            "job": job_preview,
        }

    db = require_queue_schema(conn)
    sub_id = delivery.submission_id if delivery else f"sub-{uuid.uuid4().hex[:24]}"
    stamp = now()
    payload = {
        "id": source_id,
        "platform": "manual",
        "kind": "text",
        "url": "",
        "title": title or cleaned[:80],
        "captions_original": [cleaned],
        "captions": [cleaned],
        "provenance": [{"origin": origin, "added_at": stamp, "submission_id": sub_id}],
    }
    try:
        db.execute("BEGIN IMMEDIATE")
        if repeated := _repeated(db, delivery):
            db.execute("ROLLBACK")
            return repeated
        ex = db.execute("SELECT 1 FROM sources WHERE id = ?", (source_id,)).fetchone()
        if ex is None:
            db.execute(
                "INSERT INTO sources(id, payload) VALUES (?, ?)", (source_id, json_text(payload))
            )
            reg_outcome = "created"
        else:
            reg_outcome = "existing"
        job_res = _enqueue_job_in_tx(
            db,
            config,
            source_id,
            submission_id=sub_id,
            job_type=job_type,
            requested_operation=job_type,
            priority=priority,
            agent=runtime_channel in LIMITED_CHANNELS,
        )
        if collection_name.strip() or collection_id:
            collection_name = _attach_collection_in_tx(
                db, collection_name, source_id, collection_id=collection_id
            )
        _keep_provenance(db, source_id, delivery)
        dedup = reg_outcome == "existing" or job_res["action"] in {
            "reused_active_job",
            "already_completed",
        }
        job_id = job_res["job"]["id"] if job_res["job"] is not None else ""
        sub = _record_submission_in_tx(
            db,
            sub_id=sub_id,
            submission_type="text",
            status="deduplicated" if dedup else "accepted",
            source_id=source_id,
            job_id=job_id,
            original_ref=cleaned[:120],
            normalized_ref=f"sha256:{digest}",
            content_sha256=digest,
            staged_bytes=len(raw),
            origin=origin,
            runtime_channel=runtime_channel,
            title=title or cleaned[:80],
            note=note,
            collection_name=collection_name,
            requested_operation=job_type,
            registration_outcome=reg_outcome,
        )
        db.execute("COMMIT")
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
    _keep_searchable(db, config, source_id)
    return {
        "dry_run": False,
        "submission": sub,
        "job": job_res["job"],
        "job_action": job_res["action"],
    }


def submit_source(
    conn: sqlite3.Connection | None,
    config: Config,
    source_id: str,
    *,
    title: str = "",
    note: str = "",
    collection_name: str = "",
    collection_id: str = "",
    priority: int | None = None,
    reprocess: bool = False,
    reassess: bool = False,
    origin: str = "cli",
    runtime_channel: str = "cli",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Queue an existing registered source_id for processing, reprocessing, or reassessment."""
    if reprocess and reassess:
        raise RequestError("Specify either reprocess or reassess, not both.", "invalid_request")
    if conn is None:
        raise RequestError("Workspace database does not exist yet.", "workspace_unavailable")
    row = conn.execute("SELECT 1 FROM sources WHERE id = ?", (source_id,)).fetchone()
    if row is None:
        raise RequestError(f"Source '{source_id}' was not found.", "missing_source")
    job_type = "reassess" if reassess else ("reprocess" if reprocess else "extract")
    if dry_run:
        if collection_id:
            collections.resolve(conn, collection_id)
        job_preview = enqueue_job(
            conn,
            config,
            source_id,
            job_type=job_type,
            priority=priority,
            dry_run=True,
            agent=runtime_channel in LIMITED_CHANNELS,
        )
        return {
            "dry_run": True,
            "submission_type": "source_ref",
            "source_id": source_id,
            "job": job_preview,
        }
    db = require_queue_schema(conn)
    sub_id = f"sub-{uuid.uuid4().hex[:24]}"
    try:
        db.execute("BEGIN IMMEDIATE")
        job_res = _enqueue_job_in_tx(
            db,
            config,
            source_id,
            submission_id=sub_id,
            job_type=job_type,
            requested_operation=job_type,
            priority=priority,
            agent=runtime_channel in LIMITED_CHANNELS,
        )
        if collection_name.strip() or collection_id:
            collection_name = _attach_collection_in_tx(
                db, collection_name, source_id, collection_id=collection_id
            )
        dedup = job_res["action"] in {"reused_active_job", "already_completed"}
        job_id = job_res["job"]["id"] if job_res["job"] is not None else ""
        sub = _record_submission_in_tx(
            db,
            sub_id=sub_id,
            submission_type="source_ref",
            status="deduplicated" if dedup else "accepted",
            source_id=source_id,
            job_id=job_id,
            original_ref=source_id,
            normalized_ref=source_id,
            origin=origin,
            runtime_channel=runtime_channel,
            title=title,
            note=note,
            collection_name=collection_name,
            requested_operation=job_type,
            registration_outcome="existing",
        )
        db.execute("COMMIT")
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
    return {
        "dry_run": False,
        "submission": sub,
        "job": job_res["job"],
        "job_action": job_res["action"],
    }


def list_submissions(
    conn: sqlite3.Connection | None,
    *,
    status: str | None = None,
    submission_type: str | None = None,
    source_id: str | None = None,
    job_id: str | None = None,
    origin: str | None = None,
    include_held: bool = True,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    db = require_queue_schema(conn)
    if status is not None and status not in SUBMISSION_STATUSES:
        raise RequestError(f"Unknown submission status '{status}'.", "invalid_request")
    if submission_type is not None and submission_type not in SUBMISSION_TYPES:
        raise RequestError(f"Unknown submission type '{submission_type}'.", "invalid_request")
    if not 1 <= limit <= 500 or offset < 0:
        raise RequestError("limit must be 1..500 and offset >= 0.", "invalid_request")
    clauses: list[str] = []
    params: list[Any] = []
    if not include_held:
        clauses.append("runtime_channel != ?")
        params.append(TELEGRAM_CHANNEL)
    if status:
        clauses.append("status = ?")
        params.append(status)
    if submission_type:
        clauses.append("submission_type = ?")
        params.append(submission_type)
    if source_id:
        clauses.append("source_id = ?")
        params.append(source_id)
    if job_id:
        clauses.append("job_id = ?")
        params.append(job_id)
    if origin:
        clauses.append("origin = ?")
        params.append(origin)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    total = db.execute(f"SELECT COUNT(*) FROM inbox_submissions{where}", params).fetchone()[0]
    rows = db.execute(
        f"SELECT * FROM inbox_submissions{where} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
        [*params, limit, offset],
    ).fetchall()
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "submissions": [_row_to_submission(r) for r in rows],
    }


def get_submission(
    conn: sqlite3.Connection | None, submission_id: str, *, include_held: bool = True
) -> dict[str, Any]:
    db = require_queue_schema(conn)
    row = db.execute("SELECT * FROM inbox_submissions WHERE id = ?", (submission_id,)).fetchone()
    if row is None or (not include_held and row["runtime_channel"] == TELEGRAM_CHANNEL):
        raise RequestError(f"Inbox submission '{submission_id}' was not found.", "not_found")
    return _row_to_submission(row)


def inbox_stats(conn: sqlite3.Connection | None, *, include_held: bool = True) -> dict[str, Any]:
    db = require_queue_schema(conn)
    excluded = "" if include_held else TELEGRAM_CHANNEL
    by_status = {s: 0 for s in sorted(SUBMISSION_STATUSES)}
    for row in db.execute(
        "SELECT status, COUNT(*) AS n FROM inbox_submissions WHERE (?='' OR runtime_channel!=?) GROUP BY status",
        (excluded, excluded),
    ):
        by_status[row["status"]] = row["n"]
    by_type = {t: 0 for t in sorted(SUBMISSION_TYPES)}
    for row in db.execute(
        "SELECT submission_type, COUNT(*) AS n FROM inbox_submissions "
        "WHERE (?='' OR runtime_channel!=?) GROUP BY submission_type",
        (excluded, excluded),
    ):
        by_type[row["submission_type"]] = row["n"]
    unique_staged = db.execute(
        """SELECT COUNT(*) AS files, COALESCE(SUM(bytes), 0) AS total_bytes
        FROM (
            SELECT staged_path, MAX(staged_bytes) AS bytes
            FROM inbox_submissions
            WHERE staged_path != '' AND (?='' OR runtime_channel!=?)
            GROUP BY staged_path
        )""",
        (excluded, excluded),
    ).fetchone()
    return {
        "total": sum(by_status.values()),
        "by_status": by_status,
        "by_type": by_type,
        "unique_staged_files": unique_staged["files"],
        "staged_bytes": unique_staged["total_bytes"],
    }
