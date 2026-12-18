"""Versioned capture files and their repeatable delivery into the inbox."""

import hashlib
import json
import os
import re
import sqlite3
import stat
import tempfile
import time
import uuid
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path

from akb import collections, inbox
from akb.access_paths import opened_identity
from akb.config import Config
from akb.config_file import signature
from akb.errors import AKBError, RequestError
from akb.paths import file_lock, linked, managed_child
from akb.storage import database, json_text

FORMAT = 1
MAX_CAPTURE_BYTES = 1024 * 1024
MAX_ENTRIES = 100_000
BATCH = 50
RETRY_SECONDS = 30
MAX_UNCHANGED_RETRIES = 3
STALLED_SECONDS = 24 * 3600
REJECTED = "rejected"
# Synchronization tools add their conflict marks before or after the last extension.
NAME = re.compile(r"[^.~].*\.akb[^/\\]*\.json(?: ?\(\d+\))?", re.I | re.S)
IDENTITY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{15,63}")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}")
DIGEST = re.compile(r"[A-Fa-f0-9]{64}")
CONTENT = ("url", "text", "attachment")
LIMITS = {"url": 2048, "title": 200, "note": 1000, "collection": 120, "source_app": 64}
FIELDS = {"akb_capture", "id", "created_at", "client", "priority", *CONTENT, *LIMITS}
# Windows marks files whose content a synchronization client still has to fetch. Reading one starts
# a download. macOS uses a flag of its own for the same state.
NOT_LOCAL = 0x1000 | 0x40000 | 0x400000
DATALESS = 0x40000000
CLOUD_TAG, CLOUD_MASK = 0x9000001A, 0xFFFF0FFF


class Waiting(RequestError):
    """A capture that can still become deliverable. Its file stays where it is."""


class Rejected(RequestError):
    """A capture that cannot be delivered as written."""


# These refusals come from other services and depend on the workspace, not on the capture.
TEMPORARY = {
    "attempt_limit_reached",
    "database_busy",
    "duplicate_active_job",
    "migration_required",
    "reconciliation_required",
    "workspace_unavailable",
}
# These require a change on disk. Retry incomplete content in case a writer fills a
# preallocated file without changing its visible metadata.
UNTIL_CHANGED = {
    "attachment_missing",
    "cloud_placeholder",
}
INCOMPLETE = {"attachment_incomplete", "incomplete_capture"}


@dataclass(frozen=True)
class Attachment:
    file: str
    sha256: str


def delivery_id(identity: str, namespace: str = "akb-capture") -> str:
    return f"sub-{hashlib.sha256(f'{namespace}:{identity}'.encode()).hexdigest()[:24]}"


@dataclass(frozen=True)
class Capture:
    id: str
    created_at: str
    url: str = ""
    text: str = ""
    attachment: Attachment | None = None
    title: str = ""
    note: str = ""
    collection: str = ""
    priority: int | None = None
    client: str = ""
    source_app: str = ""

    def delivery(self, provenance: dict[str, str] | None = None) -> inbox.Delivery:
        """Derive the submission ID from the capture ID, and cover every field with one digest."""
        basis = {"akb_capture": FORMAT, **asdict(self)}
        if provenance:
            basis["provenance"] = provenance
        content = self.url
        if self.attachment:
            content = self.attachment.sha256
        elif self.text:
            content = hashlib.sha256(self.text.strip().encode()).hexdigest()
        details = {
            "origin": inbox.CAPTURE_CHANNEL,
            "capture_id": self.id,
            "captured_at": self.created_at,
            "client": self.client,
            "source_app": self.source_app,
        }
        namespace = (
            "akb-capture:discord"
            if provenance and "discord_message_id" in provenance
            else "akb-capture"
        )
        return inbox.Delivery(
            delivery_id(self.id, namespace),
            hashlib.sha256(json_text(basis).encode()).hexdigest(),
            content,
            {key: value for key, value in details.items() if value} | (provenance or {}),
            resumable_file=namespace == "akb-capture:discord",
        )


def _unique(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise Rejected("A field appears more than once.", "duplicate_field")
    return result


def _constant(_name: str):
    raise Rejected("Use ordinary JSON values.", "invalid_json")


def _decode(data: bytes) -> dict:
    """Parse one JSON object. A cut object cannot parse, so success also proves completeness."""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        raise Rejected("A capture must be UTF-8 JSON.", "invalid_json")
    if not data.strip() or b"\0" in data:
        raise Waiting("The file is not complete yet.", "incomplete_capture")
    text = ""
    try:
        text = data.decode("utf-8-sig")
        value = json.loads(text, object_pairs_hook=_unique, parse_constant=_constant)
    except UnicodeDecodeError as error:
        if error.reason == "unexpected end of data":
            raise Waiting("The file is not complete yet.", "incomplete_capture") from None
        raise Rejected("A capture must be UTF-8 JSON.", "invalid_json") from None
    except json.JSONDecodeError as error:
        # The rest is missing if the text ends at the error or inside a string, word or escape.
        tail = text.rstrip()[error.pos :]
        if (
            error.msg.startswith("Unterminated")
            or any(word.startswith(tail) for word in ("true", "false", "null", "-"))
            or ("escape" in error.msg and len(tail) < 7)
        ):
            raise Waiting("The file is not complete yet.", "incomplete_capture") from None
        raise Rejected("A capture must be one JSON object.", "invalid_json") from None
    except (RecursionError, ValueError):
        raise Rejected("A capture must be one simple JSON object.", "invalid_json") from None
    if not isinstance(value, dict):
        raise Rejected("A capture must be one JSON object.", "invalid_json")
    return value


def _string(fields: dict, name: str, limit: int, *, lines: bool = False) -> str:
    value = fields.get(name)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise Rejected(f"'{name}' must be text.", "invalid_field")
    allowed = "\t\n\r" if lines else ""
    if any((ord(c) < 32 and c not in allowed) or 127 <= ord(c) < 160 for c in value) or any(
        0xD800 <= ord(c) < 0xE000 for c in value
    ):
        raise Rejected(f"'{name}' contains unsupported characters.", "invalid_field")
    if len(value) > limit:
        raise Rejected(f"'{name}' exceeds {limit} characters.", "invalid_field")
    return value if name == "text" else value.strip()


def parse(data: bytes) -> Capture:
    """Check a capture against the format. Nothing in it can select paths, commands or permissions."""
    fields = _decode(data)
    version = fields.get("akb_capture")
    if type(version) is not int:
        raise Rejected("'akb_capture' must hold the format version.", "invalid_field")
    if version != FORMAT:
        raise Rejected(
            f"This version of AKB reads capture format {FORMAT}.", "unsupported_capture_version"
        )
    if unknown := fields.keys() - FIELDS:
        names = sorted(name for name in unknown if re.fullmatch(r"[a-z_]{1,32}", name))
        detail = f" Remove: {', '.join(names[:5])}." if names else ""
        raise Rejected(f"The capture has unsupported fields.{detail}", "unsupported_field")

    identity = _string(fields, "id", 64)
    if not IDENTITY.fullmatch(identity):
        raise Rejected("'id' needs 16 to 64 letters, digits or hyphens.", "invalid_field")
    try:
        created = datetime.fromisoformat(_string(fields, "created_at", 40))
        if created.tzinfo is None:
            raise ValueError
        stamp = created.astimezone(timezone.utc).isoformat(timespec="seconds")
    except (ValueError, OverflowError):
        raise Rejected(
            "'created_at' needs an ISO 8601 time with its zone.", "invalid_field"
        ) from None

    found = {name: _string(fields, name, limit) for name, limit in LIMITS.items() if name != "note"}
    found["note"] = _string(fields, "note", LIMITS["note"], lines=True)
    found["text"] = _string(fields, "text", MAX_CAPTURE_BYTES, lines=True)
    if not found["text"].strip():
        found["text"] = ""
    for name in ("client", "source_app"):
        found[name] = _string(fields, name, 64)
        if found[name] and not LABEL.fullmatch(found[name]):
            raise Rejected(f"'{name}' must be a short plain label.", "invalid_field")
    if found["collection"]:
        try:
            collections.name_values(found["collection"])
        except RequestError as error:
            raise Rejected(str(error), "invalid_field") from None

    priority = fields.get("priority")
    if priority is not None and (type(priority) is not int or not 0 <= priority <= 100):
        raise Rejected("'priority' must be a whole number from 0 to 100.", "invalid_field")

    attachment = fields.get("attachment")
    if attachment is not None:
        if not isinstance(attachment, dict) or attachment.keys() != {"file", "sha256"}:
            raise Rejected("'attachment' needs 'file' and 'sha256'.", "invalid_attachment")
        name, digest = _string(attachment, "file", 80), _string(attachment, "sha256", 64)
        suffix = Path(name).suffix
        # The name is derived from the ID. A capture therefore cannot refer to any other file.
        if (
            suffix.lower() not in inbox.SUPPORTED_FILE_SUFFIXES
            or name.lower() != (identity + suffix).lower()
        ):
            raise Rejected(
                "'attachment.file' must be the capture ID with a supported extension.",
                "invalid_attachment",
            )
        if not DIGEST.fullmatch(digest):
            raise Rejected("'attachment.sha256' must be a SHA-256 value.", "invalid_attachment")
        attachment = Attachment(name, digest.lower())
    if sum(map(bool, (found["url"], found["text"], attachment))) != 1:
        raise Rejected("Supply exactly one of 'url', 'text' or 'attachment'.", "invalid_content")
    return Capture(
        id=identity.lower(), created_at=stamp, priority=priority, attachment=attachment, **found
    )


def _plain(info: os.stat_result) -> bool:
    """Accept regular files, including those that a synchronization client manages."""
    tag = getattr(info, "st_reparse_tag", 0)
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and (not tag or tag & CLOUD_MASK == CLOUD_TAG)
    )


def _read(path: Path, limit: int, too_large: str) -> tuple[bytes, os.stat_result]:
    """Read one stable, local, regular file without following links."""
    try:
        info = path.lstat()
        if not _plain(info):
            raise Rejected("Links and special files are not accepted.", "unsafe_file")
        if (
            getattr(info, "st_file_attributes", 0) & NOT_LOCAL
            or getattr(info, "st_flags", 0) & DATALESS
        ):
            raise Waiting("The file is not stored on this computer yet.", "cloud_placeholder")
        if info.st_size > limit:
            raise Rejected(f"The file exceeds {limit} bytes.", too_large)
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags | getattr(os, "O_NONBLOCK", 0)), "rb") as handle:
            same = opened_identity(os.fstat(handle.fileno())) == opened_identity(info)
            data = handle.read(limit + 1) if same else b""
        if not same or len(data) != info.st_size or signature(path.lstat()) != signature(info):
            raise Waiting("The file is still changing.", "file_changing")
    except OSError:
        raise Waiting("The file cannot be read at the moment.", "file_unavailable") from None
    return data, info


def deliver(
    conn: sqlite3.Connection | None,
    config: Config,
    path: Path,
    *,
    dry_run: bool = False,
    looks: dict[Path, tuple | None] | None = None,
    read: dict[Path, os.stat_result] | None = None,
) -> dict:
    """Record one capture file in the inbox. The result is durable when this returns.

    looks receives the state of each file before it was examined, and read the identity of each
    file whose content was read completely.
    """
    looks = {} if looks is None else looks
    read = {} if read is None else read
    looks[path] = _look(path)
    data, info = _read(path, MAX_CAPTURE_BYTES, "capture_too_large")
    read[path] = info
    capture = parse(data)
    delivery = capture.delivery()
    earlier = inbox.find_delivery(conn, delivery)
    content = None
    if capture.attachment:
        source = path.parent / capture.attachment.file
        looks[source] = _look(source)
        if not os.path.lexists(source):
            # The file can be gone because an earlier delivery was stored and cleaned up.
            if earlier is None:
                raise Waiting("The attachment has not arrived yet.", "attachment_missing")
        else:
            content, info = _read(source, config.inbox.max_submission_bytes, "attachment_too_large")
            if hashlib.sha256(content).hexdigest() != capture.attachment.sha256:
                raise Waiting(
                    "The attachment does not match its checksum yet.", "attachment_incomplete"
                )
            read[source] = info
    if earlier is not None:
        return {"state": "duplicate", "submission_id": earlier["id"], "job_id": earlier["job_id"]}

    return submit(conn, config, capture, content=content, dry_run=dry_run)


def submit(
    conn: sqlite3.Connection | None,
    config: Config,
    capture: Capture,
    *,
    content: bytes | None = None,
    dry_run: bool = False,
    provenance: dict[str, str] | None = None,
) -> dict:
    """Submit a validated capture and any verified attachment bytes through the inbox."""
    delivery = capture.delivery(provenance)
    common = {
        "title": capture.title,
        "note": capture.note,
        "collection_name": capture.collection,
        "priority": capture.priority,
        "origin": capture.client or inbox.CAPTURE_CHANNEL,
        "runtime_channel": inbox.CAPTURE_CHANNEL,
        "dry_run": dry_run,
        "delivery": delivery,
    }
    if capture.url:
        result = inbox.submit_url(conn, config, capture.url, **common)
    elif capture.text:
        result = inbox.submit_text(conn, config, capture.text, **common)
    else:
        if content is None:
            raise Waiting("The attachment has not arrived yet.", "attachment_missing")
        name = Path(capture.attachment.file)
        if provenance is not None:
            # The normalized file name can appear in evidence and agent retrieval.
            name = Path(delivery.submission_id + name.suffix)
        common["title"] = capture.title or f"Capture {capture.created_at[:10]}"
        result = inbox.submit_file(conn, config, name, content=content, **common)
    if dry_run:
        job = result["job"]["job"]
        return {
            "state": "accepted",
            "source_id": result["source_id"],
            "job_id": job["id"] if job else None,
            "job_action": result["job"]["action"],
        }
    return {
        "state": "duplicate" if result["job_action"] == "already_delivered" else "accepted",
        "submission_id": result["submission"]["id"],
        "source_id": result["submission"]["source_id"],
        "job_id": result["submission"]["job_id"],
        "job_action": result["job_action"],
    }


def attempt(
    conn, config: Config, path: Path, *, dry_run: bool, looks: dict | None = None, read=None
) -> dict:
    """Deliver one file and describe every expected problem instead of raising it."""
    try:
        return deliver(conn, config, path, dry_run=dry_run, looks=looks, read=read)
    except RequestError as error:
        temporary = isinstance(error, Waiting) or error.code in TEMPORARY
        return {
            "state": "waiting" if temporary else "rejected",
            "reason_code": error.code,
            "message": str(error),
        }
    except sqlite3.OperationalError as error:
        if error.sqlite_errorcode & 0xFF not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
            raise
        return {
            "state": "waiting",
            "reason_code": "database_busy",
            "message": "The database is busy.",
        }
    except OSError:
        return {
            "state": "waiting",
            "reason_code": "workspace_write_failed",
            "message": "The workspace could not store the attachment.",
        }


def folder(config: Config) -> Path:
    """Return the configured folder. A missing one can be an unmounted drive, so never create it."""
    path = config.capture.directory
    if path is None:
        raise RequestError(
            "Capture is off. Set a folder with 'akb config set capture.directory <folder>'.",
            "capture_not_configured",
        )
    if not path.is_dir() or linked(path):
        raise RequestError("The capture folder is not available.", "capture_unavailable")
    return path


def _entries(directory: Path) -> tuple[list[Path], int]:
    """List capture files, oldest first, and count everything else without reading it."""
    found, others = [], 0
    try:
        with os.scandir(directory) as entries:
            for entry in islice(entries, MAX_ENTRIES):
                if NAME.fullmatch(entry.name) and not entry.is_dir(follow_symlinks=False):
                    try:
                        changed = entry.stat(follow_symlinks=False).st_mtime
                    except OSError:
                        continue
                    found.append((changed, entry.name))
                elif entry.name != REJECTED:
                    others += 1
    except OSError:
        raise RequestError("The capture folder is not available.", "capture_unavailable") from None
    return [directory / name for _, name in sorted(found)], others


def _look(path: Path) -> tuple | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    return (*signature(info), getattr(info, "st_file_attributes", 0))


@dataclass
class Memory:
    """What one session knows about waiting files and when to recheck them."""

    files: dict[Path, tuple[dict[Path, tuple | None], float, dict, int]]

    def __init__(self) -> None:
        self.files = {}

    def recall(self, path: Path, clock: float) -> dict | None:
        looks, retry_at, result, _ = self.files.get(path, ({}, 0.0, {}, 0))
        if not looks or clock >= retry_at or any(_look(p) != seen for p, seen in looks.items()):
            return None
        return result

    def keep(self, path: Path, looks: dict, result: dict, clock: float) -> None:
        code = result.get("reason_code")
        previous_looks, _, previous, retries = self.files.get(path, ({}, 0.0, {}, 0))
        unchanged = previous_looks == looks and previous.get("reason_code") == code
        # Truncated or checksum-mismatched inputs may never complete. A refused file that
        # cannot be moved aside must also stop retrying and emitting rejection events.
        bounded = code in INCOMPLETE or result["state"] == "rejected"
        retries = retries + 1 if bounded and unchanged else 0
        lasting = code in UNTIL_CHANGED or (bounded and retries >= MAX_UNCHANGED_RETRIES)
        retry_at = float("inf") if lasting else clock + RETRY_SECONDS
        self.files[path] = (looks, retry_at, result, retries)


def _remove(path: Path, info: os.stat_result) -> bool:
    """Delete a delivered file, unless something replaced it after it was read."""
    try:
        if signature(path.lstat()) != signature(info):
            return False
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        return False
    return True


def _set_aside(directory: Path, path: Path) -> bool:
    """Move a refused file into the rejected folder under a free name."""
    try:
        target = managed_child(directory, REJECTED)
        target.mkdir(exist_ok=True)
        for number in range(1, 1000):
            name = path.name if number == 1 else f"{path.stem}-{number}{path.suffix}"
            if not os.path.lexists(target / name):
                path.rename(target / name)
                return True
    except (OSError, AKBError):
        pass
    return False


def _finish(directory: Path, path: Path, result: dict, looks: dict, read: dict) -> None:
    """Acknowledge a result in the folder. The inbox already holds whatever is removed here."""
    if result["state"] in {"accepted", "duplicate"}:
        # The capture file goes last. Until then, another delivery finds the stored submission.
        done = all(_remove(p, info) for p, info in reversed(read.items()))
    else:
        done = _look(path) == looks[path] and _set_aside(directory, path)
        for other, before in looks.items():
            if done and other != path and before is not None and _look(other) == before:
                _set_aside(directory, other)
    if not done:
        result["cleanup_pending"] = True


def scan(
    config: Config,
    *,
    dry_run: bool = False,
    limit: int | None = None,
    memory: Memory | None = None,
    stopping: Callable[[], bool] = lambda: False,
    clock: Callable[[], float] = time.monotonic,
) -> dict:
    """Deliver the captures in the configured folder, at most limit files in one call.

    remaining counts files that this call did not reach. A dry run writes nothing anywhere.
    """
    directory = folder(config)
    memory = Memory() if memory is None else memory
    paths, others = _entries(directory)
    memory.files = {path: memory.files[path] for path in paths if path in memory.files}
    results, fresh = [], []
    for path in paths:
        known = memory.recall(path, clock())
        if known is None:
            fresh.append(path)
        elif known["state"] == "waiting":
            results.append(known)
    chosen = fresh if limit is None else fresh[:limit]
    handled = 0
    if chosen:
        if not dry_run:
            config.workspace.mkdir(parents=True, exist_ok=True)
        lock = (
            nullcontext()
            if dry_run
            else file_lock(
                managed_child(config.workspace, "capture.lock"), "Another capture scan is active."
            )
        )
        with lock, database(config.database, readonly=dry_run) as conn:
            for path in chosen:
                if stopping():
                    break
                looks: dict[Path, tuple | None] = {}
                read: dict[Path, os.stat_result] = {}
                result = attempt(conn, config, path, dry_run=dry_run, looks=looks, read=read)
                handled += 1
                result = {"file": path.name, **result}
                if result["state"] == "waiting":
                    if (before := looks.get(path)) is not None:
                        age = max(0, int(time.time() - max(before[4], before[5]) / 1e9))
                        result["waiting_seconds"] = age
                        result["stalled"] = age >= STALLED_SECONDS
                elif not dry_run:
                    _finish(directory, path, result, looks, read)
                if result["state"] == "waiting" or result.get("cleanup_pending"):
                    memory.keep(path, looks, result, clock())
                else:
                    memory.files.pop(path, None)
                results.append(result)
    counts = {state: 0 for state in ("accepted", "duplicate", "rejected", "waiting")}
    for result in results:
        counts[result["state"]] += 1
    return {
        "dry_run": dry_run,
        **counts,
        "remaining": len(fresh) - handled,
        "other_files": others,
        "results": results,
    }


def rejected(config: Config, limit: int = 50) -> tuple[int, list[dict]]:
    """Count the files that were set aside, and check the first ones again for their reason."""
    directory = folder(config) / REJECTED
    if not directory.is_dir() or linked(directory):
        return 0, []
    paths, _ = _entries(directory)
    found = []
    with database(config.database, readonly=True) as conn:
        for path in paths[:limit]:
            result = attempt(conn, config, path, dry_run=True)
            found.append({"file": path.name, **result})
    return len(paths), found


def _publish(path: Path, data: bytes) -> None:
    """Write a complete file under a name that no scan reads, then give it its real name."""
    fd, temporary = tempfile.mkstemp(prefix=".akb-capture-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def create(config: Config, directory: Path, *, file: Path | None = None, **fields) -> dict:
    """Write one capture file, as any other client would. This does not open the workspace."""
    if not directory.is_dir():
        raise RequestError("The capture folder does not exist.", "capture_unavailable")
    identity = str(uuid.uuid4())
    document = {
        "akb_capture": FORMAT,
        "id": identity,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **{name: value for name, value in fields.items() if value not in (None, "")},
    }
    data = b""
    if file is not None:
        inbox.reject_held_path(config, file)
        data, suffix, digest = inbox._check_safe_local_file(
            file, max_bytes=config.inbox.max_submission_bytes
        )
        document["attachment"] = {"file": identity + suffix, "sha256": digest}
    encoded = (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8", "replace")
    if len(encoded) > MAX_CAPTURE_BYTES:
        raise RequestError("Use a file for text of this size.", "capture_too_large")
    capture = parse(encoded)
    if capture.url:
        inbox.submit_url(None, config, capture.url, dry_run=True)
    if capture.attachment:
        _publish(directory / capture.attachment.file, data)
    target = directory / f"{identity}.akb.json"
    _publish(target, encoded)
    return {"id": identity, "file": target.name, "directory": str(directory)}
