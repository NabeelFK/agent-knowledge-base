"""Remove reproducible material on request, and only inside the AKB workspace."""

import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from akb.config import RETENTION, Config
from akb.errors import AKBError
from akb.paths import SOURCE_ID, linked, managed_child, managed_file
from akb.processing import removed_media
from akb.records import current_record, decisions, job_path, save_record
from akb.storage import now, upgraded

CHECKPOINT = re.compile(
    r"(?:(?:media-|visual-)?topic|route|ocr|speech|(?:media-)?synthesis-\d+|vision-[a-z]+-\d+)\.json"
)
EVIDENCE = re.compile(r"(?:evidence(?:-[a-f0-9]{24})?|candidates)\.json")
KNOWLEDGE = re.compile(r"(?:knowledge|review)\.json")
HISTORY = re.compile(r"knowledge-[a-f0-9]{24}\.json")
MEDIA = {
    "video": re.compile(r"video\.(?:mp4|webm|mkv)"),
    "audio": re.compile(r"audio\.wav"),
    "frames": re.compile(r"frame_\d{6}\.png"),
}


@dataclass(frozen=True)
class Item:
    category: str
    source: str
    path: str
    size: int


@dataclass
class Plan:
    items: list[Item]
    skipped: dict[str, str]


def members(folder: Path, pattern: re.Pattern) -> list[Path]:
    """List regular files that match an AKB name. Anything else in the folder is left alone."""
    if not folder.is_dir() or linked(folder):
        return []
    return sorted(
        path
        for path in folder.iterdir()
        if pattern.fullmatch(path.name) and not linked(path) and path.is_file()
    )


def category_files(conn: sqlite3.Connection, config: Config, category: str, key: str) -> list[Path]:
    job = job_path(config, key)
    if category in MEDIA:
        found = []
        for folder in (
            managed_child(job, "media"),
            managed_child(managed_child(config.workspace, "artifacts"), key),
        ):
            target = managed_child(folder, "frames") if category == "frames" else folder
            found.extend(members(target, MEDIA[category]))
        return found
    if category == "checkpoints":
        return members(job, CHECKPOINT)
    if category == "evidence":
        return members(job, EVIDENCE)
    if category == "knowledge":
        return members(job, KNOWLEDGE) + members(managed_child(job, "history"), HISTORY)
    # Frames in use stay. Only rejected frames and frames that a newer selection replaced qualify.
    unused = conn.execute(
        "SELECT file FROM visuals WHERE source_id = ? AND (review = 'rejected' "
        "OR (selected = 0 AND review != 'verified')) ORDER BY file",
        (key,),
    )
    found = (managed_file(config.workspace, row["file"]) for row in unused)
    return [path for path in found if path.is_file()]


def blocked(
    category: str,
    key: str,
    record: dict | None,
    decision: str | None,
    config: Config,
    rejected: set[str],
) -> str | None:
    """Explain why a category must stay for this source, or return None."""
    if category in {"evidence", "knowledge"}:
        if key.startswith("manual-"):
            return "imported material is never removed"
        return None if decision == "irrelevant" else "only sources you marked irrelevant qualify"
    if category == "visuals":
        return None
    if record is None or record.get("status") not in {"complete", "irrelevant"}:
        return "extraction is not finished"
    if (
        category == "frames"
        and record["status"] == "complete"
        and config.visual_references
        and "visual_references" not in record
    ):
        return "reprocess first so that visual references are retained"
    if category == "frames" and any(
        not managed_file(config.workspace, item["file"]).is_file() and item["id"] not in rejected
        for item in record.get("visual_references", [])
    ):
        return "a retained visual reference is missing, so reprocess first to restore it"
    return None


def plan(
    conn: sqlite3.Connection | None,
    config: Config,
    categories: dict[str, int],
    source: str | None = None,
) -> Plan:
    """List what a cleanup would remove. Values are the minimum age in days."""
    if unknown := categories.keys() - set(RETENTION):
        raise AKBError(f"Unknown retention category: {sorted(unknown)[0]}.")
    if source is not None and not SOURCE_ID.fullmatch(source):
        raise AKBError("Invalid source ID. Copy an ID from a dry-run preview.")
    if conn is None or not upgraded(conn):
        raise AKBError("Run akb sync once before removing stored material.")
    chosen = decisions(conn)
    rows = conn.execute(
        "SELECT id FROM sources WHERE (? IS NULL OR id = ?) ORDER BY rowid", (source, source)
    ).fetchall()
    if source is not None and not rows:
        raise AKBError("No imported source matches that ID.")
    result = Plan([], {})
    rejected = {
        row["id"] for row in conn.execute("SELECT id FROM visuals WHERE review = 'rejected'")
    }
    for row in rows:
        key = row["id"]
        job = job_path(config, key)
        record = current_record(job) if job.is_dir() else None
        final = managed_child(job, "knowledge.json")
        finished = final.stat().st_mtime if final.is_file() else None
        decision = chosen.get(key, {}).get("decision")
        for category in RETENTION:
            files = category_files(conn, config, category, key) if category in categories else []
            if not files:
                continue
            reason = blocked(category, key, record, decision, config, rejected)
            days = categories[category]
            if reason is None and days:
                if finished is None or time.time() - finished < days * 86400:
                    reason = f"finished less than {days} days ago"
            if reason is not None:
                result.skipped[f"{key} {category}"] = reason
                continue
            for path in files:
                relative = path.relative_to(config.workspace).as_posix()
                result.items.append(Item(category, key, relative, path.stat().st_size))
    return result


def apply(config: Config, selected: Plan) -> int:
    """Delete exactly the planned files. Hold the workspace lock while calling this."""
    folders: dict[Path, set[str]] = {}
    for item in selected.items:
        if item.category in MEDIA:
            path = managed_file(config.workspace, item.path)
            folder = path.parent.parent if item.category == "frames" else path.parent
            folders.setdefault(folder, set()).add(item.category)
    for folder, categories in folders.items():
        # Record the intent first, so an interrupted cleanup still reads as deliberate.
        removed = {name: now() for name in sorted(categories | removed_media(folder))}
        save_record(managed_child(folder, "retention.json"), {"removed": removed})
    count = 0
    for item in selected.items:
        path = managed_file(config.workspace, item.path)
        if path.is_file():
            path.unlink()
            count += 1
    return count
