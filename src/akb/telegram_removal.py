"""Preview and remove what came from Telegram, leaving the owner's own work in place."""

import json
import os
import re
import shutil
from pathlib import Path

from akb import notes, resource_notes, search, telegram_privacy
from akb.errors import AKBError, RequestError
from akb.paths import SOURCE_ID, linked, managed_child
from akb.queue_service import unreconciled_job
from akb.resources import retire
from akb.storage import telegram_encrypted

# AKB adds these entries itself while it processes a source. Any other entry that Telegram did
# not cause means that the source was also added in another way.
DERIVED = {"url_resolution", "publisher_metadata", "github_public_api"}
EXPORTED = ("original_entries", "saved_at", "saved_timestamps", "collections")
CAPTURE_ID = re.compile(r"telegram-[0-9a-f]{24}")
IMAGE = re.compile(r"visual-[a-f0-9]{24}\.[a-z]{3,4}")
FOLDERS = ("extractions", "artifacts", "sources", "visuals")
TABLES = (
    "records",
    "record_files",
    "extraction_assessments",
    "reassessment_items",
    "decisions",
    "visuals",
    "processing_jobs",
    "inbox_submissions",
)


def _candidates(conn):
    """Return every source with a link that was released from Telegram."""
    return conn.execute(
        """SELECT id, payload FROM sources WHERE EXISTS (
        SELECT 1 FROM json_each(sources.payload, '$.provenance') AS entry
        WHERE json_extract(entry.value, '$.capture_id') GLOB 'telegram-*') ORDER BY rowid"""
    ).fetchall()


def _telegram_only(conn, key, payload):
    """Report whether nothing but Telegram added this source. Unknown origins count as others."""
    released = set()
    for entry in payload["provenance"]:
        if CAPTURE_ID.fullmatch(str(entry.get("capture_id", ""))):
            released.add(entry.get("submission_id"))
        elif entry.get("origin") not in {"telegram", *DERIVED} or "capture_id" in entry:
            return False
    if not released or any(payload.get(name) for name in EXPORTED):
        return False
    submissions = conn.execute("SELECT id FROM inbox_submissions WHERE source_id = ?", (key,))
    return all(row["id"] in released for row in submissions)


def _folders(config, key):
    found = (managed_child(managed_child(config.workspace, name), key) for name in FOLDERS)
    return [path for path in found if path.is_dir() and not linked(path)]


def plan(conn, config, *, locked=False):
    """List what a removal would take and what it would leave. Nothing is changed."""
    result = {"held_captures": [], "remove": [], "keep": []}
    if conn is None or not telegram_encrypted(conn):
        return result
    result["held_captures"] = [
        row[0] for row in conn.execute("SELECT message_key FROM telegram_captures ORDER BY seq")
    ]
    sources = _candidates(conn)
    if sources and config.vault is not None and not config.vault.is_dir():
        raise RequestError(
            "The vault folder is not available, so its notes cannot be checked. Nothing changed.",
            "vault_unavailable",
        )
    paths = notes.note_paths(config.vault) if sources and config.vault is not None else {}
    for row in sources:
        key = row["id"]
        payload = json.loads(row["payload"])
        item = {"source_id": key, "url": payload.get("url")}
        reason = None
        if not SOURCE_ID.fullmatch(key) or not _telegram_only(conn, key, payload):
            reason = "also added in another way"
        elif job := unreconciled_job(conn, key, processor_locked=locked):
            reason = f"run 'akb queue reconcile {job}' first"
        if reason:
            result["keep"].append(item | {"reason": reason})
            continue
        note = paths.get(key)
        result["remove"].append(
            item
            | {
                "files": sum(
                    len(names) for path in _folders(config, key) for *_, names in os.walk(path)
                ),
                "note": None
                if note is None
                else {
                    "path": note.relative_to(config.vault).as_posix(),
                    "action": "remove" if notes.unedited(note) else "keep, you edited it",
                },
            }
        )
    return result


def _forget(conn, key):
    """Delete every row of one source. Resources that the owner added to stay in the registry."""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        references = conn.execute(
            "SELECT resource_id FROM resource_references WHERE source_id = ?", (key,)
        ).fetchall()
        for row in references:
            retire(conn, row["resource_id"], key)
        conn.execute("DELETE FROM resource_references WHERE source_id = ?", (key,))
        conn.execute("DELETE FROM collection_members WHERE kind = 'source' AND item_id = ?", (key,))
        for table in TABLES:
            conn.execute(f"DELETE FROM {table} WHERE source_id = ?", (key,))
        conn.execute("DELETE FROM sources WHERE id = ?", (key,))


def _remove_images(config, names):
    """Delete copied images that no remaining note or canvas shows."""
    folder = notes.vault_folder(config.vault, *notes.ATTACHMENTS)
    names = {name for name in names if IMAGE.fullmatch(name)}
    if not names or not folder.is_dir():
        return
    for root, folders, files in os.walk(config.vault, followlinks=False):
        folders[:] = [name for name in folders if not name.startswith(".")]
        for name in files:
            path = Path(root) / name
            if name.endswith((".md", ".canvas")) and not linked(path):
                names -= set(IMAGE.findall(path.read_bytes().decode("utf-8", "replace")))
    for name in names:
        managed_child(folder, name).unlink(missing_ok=True)


def apply(conn, config, confirmed, now):
    """Remove what the owner confirmed. Hold the Telegram and workspace locks while calling this.

    Each source keeps its database rows until its files are gone, so an interrupted or blocked
    removal is found again by the next one.
    """

    def failure(item):
        reason = "a file is in use, close it and repeat"
        return {"source_id": item["source_id"], "url": item["url"], "reason": reason}

    conn.execute("PRAGMA secure_delete=ON")
    current = plan(conn, config, locked=True)
    wanted = {item["source_id"] for item in confirmed["remove"]}
    captures = set(current["held_captures"]) & set(confirmed["held_captures"])
    cleanup = 0
    for key in captures:
        cleanup = telegram_privacy.maintain(conn, config, now, key=key)["pending_file_cleanup"]
    result = {
        "deleted_captures": len(captures),
        "pending_file_cleanup": cleanup,
        "removed_sources": [],
        "kept_notes": [],
        "kept_sources": [item for item in current["keep"] if item["source_id"] not in wanted],
        "failed_sources": [item for item in current["keep"] if item["source_id"] in wanted],
    }
    images, cleared = set(), []
    for item in current["remove"]:
        key, note = item["source_id"], item["note"]
        if key not in wanted:
            continue
        try:
            if note is not None:
                path = config.vault / note["path"]
                # The owner can edit the note while this runs, so it is read again here.
                if notes.unedited(path):
                    path.unlink()
                else:
                    result["kept_notes"].append(note["path"])
            for folder in _folders(config, key):
                shutil.rmtree(folder)
        except (OSError, AKBError):
            result["failed_sources"].append(failure(item))
            continue
        images.update(
            row["file"].rpartition("/")[2]
            for row in conn.execute("SELECT file FROM visuals WHERE source_id = ?", (key,))
        )
        cleared.append(item)
    try:
        if images and config.vault is not None:
            _remove_images(config, images)
    except (OSError, AKBError):
        result["failed_sources"].extend(map(failure, cleared))
        cleared = []
    registered = {row["id"] for row in conn.execute("SELECT id FROM resources")}
    for item in cleared:
        _forget(conn, item["source_id"])
        result["removed_sources"].append(item["source_id"])
    if cleared:
        search.update(conn, config)
        if config.vault is not None:
            registered -= {row["id"] for row in conn.execute("SELECT id FROM resources")}
            try:
                result["kept_notes"].extend(resource_notes.remove(config.vault, registered))
            except OSError:
                result["failed_sources"].extend(map(failure, cleared))
            notes.refresh_indexes(conn, config)
    return result


def describe(selected):
    """Write the preview that the owner confirms."""
    lines = [f"Held Telegram messages to delete: {len(selected['held_captures'])}"]
    lines.append(f"Sources to remove: {len(selected['remove'])}")
    for item in selected["remove"]:
        lines.append(f"  {item['source_id']}  {item['url']}")
        details = [f"{item['files']} stored file(s)"]
        if item["note"]:
            details.append(f'note "{item["note"]["path"]}": {item["note"]["action"]}')
        lines.append(f"    {', '.join(details)}")
    lines.append(f"Sources that stay: {len(selected['keep'])}")
    lines.extend(
        f"  {item['source_id']}  {item['url']}: {item['reason']}" for item in selected["keep"]
    )
    return "\n".join(lines)
