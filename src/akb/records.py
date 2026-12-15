"""Index structured records in SQLite and apply the reader's relevance decisions."""

import hashlib
import json
import os
import sqlite3
import tempfile
from pathlib import Path

from akb.config import Config
from akb.errors import AKBError
from akb.paths import SOURCE_ID, managed_child
from akb.storage import json_text, now, storable, upgraded

DECISIONS = ("relevant", "irrelevant", "review", "clear")


def read_record(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(value, dict):
            return value
    except (ValueError, RecursionError):
        pass
    raise AKBError("An extraction checkpoint is malformed.")


def save_record(path: Path, value: dict) -> None:
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        newline="\n",
        prefix=".akb-json-",
        dir=path.parent,
        delete=False,
    ) as output:
        staged = Path(output.name)
        try:
            output.write(json_text(value) + "\n")
        except BaseException:
            output.close()
            staged.unlink(missing_ok=True)
            raise
    try:
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def job_path(config: Config, key: str) -> Path:
    if not SOURCE_ID.fullmatch(key):
        raise AKBError("Invalid source ID. Copy an ID from a dry-run preview.")
    return managed_child(managed_child(config.workspace, "extractions"), key)


def source_payload(conn: sqlite3.Connection, key: str) -> dict:
    row = conn.execute("SELECT payload FROM sources WHERE id = ?", (key,)).fetchone()
    if row is None:
        raise AKBError("No imported source matches that ID.")
    post = json.loads(row["payload"])
    if not isinstance(post, dict) or post.get("id") != key:
        raise AKBError("An imported source has an inconsistent ID.")
    return post


def decisions(conn: sqlite3.Connection | None) -> dict[str, dict]:
    """Return the decision in force for each source. A cleared decision is absent."""
    if conn is None or not upgraded(conn):
        return {}
    rows = conn.execute(
        "SELECT source_id, decision, reason, created_at FROM decisions "
        "WHERE id IN (SELECT max(id) FROM decisions GROUP BY source_id)"
    )
    return {
        row["source_id"]: {key: row[key] for key in ("decision", "reason", "created_at")}
        for row in rows
        if row["decision"] != "clear"
    }


def decision_for(conn: sqlite3.Connection | None, key: str) -> dict | None:
    return decisions(conn).get(key)


def decide(conn: sqlite3.Connection, key: str, decision: str, reason: str = "") -> bool:
    """Append a decision. Repeating the one in force records nothing new."""
    if decision not in DECISIONS:
        raise AKBError("Choose relevant, irrelevant, review or clear.")
    source_payload(conn, key)
    current = decision_for(conn, key)
    in_force = current["decision"] if current else "clear"
    if in_force == decision and (not reason or (current and current["reason"] == reason)):
        return False
    with conn:
        conn.execute(
            "INSERT INTO decisions(source_id, decision, reason, created_at) VALUES (?, ?, ?, ?)",
            (key, decision, reason, now()),
        )
    return True


def current_record(job: Path) -> dict | None:
    """Prefer the finished record. An unfinished retry never hides an earlier result."""
    for name in ("knowledge.json", "review.json"):
        path = managed_child(job, name)
        if path.is_file():
            return read_record(path)
    return None


def automated(record: dict) -> dict:
    """Return the relevance outcome reached without the reader's decision."""
    return record.get("automated_relevance") or record.get("routing") or {}


def effective_status(record: dict | None, decision: dict | None) -> str:
    """Combine the stored result with the reader's decision."""
    choice = decision["decision"] if decision else None
    if choice == "irrelevant":
        return "irrelevant"
    if choice == "review":
        return "needs_review"
    if record is None:
        return "pending"
    status = record.get("status", "complete")
    if choice == "relevant":
        return "pending" if status in {"irrelevant", "needs_review"} else status
    if record.get("relevance_override"):
        # The override that produced this record was cleared, so the automated outcome applies.
        outcome = automated(record).get("decision")
        return {"irrelevant": "irrelevant", "uncertain": "needs_review"}.get(outcome, status)
    return status


def indexed_status(row: sqlite3.Row, decision: dict | None) -> str:
    """Apply the same rule to an indexed row without opening its record."""
    return effective_status(
        {
            "status": row["status"],
            "relevance_override": bool(row["automated"]),
            "automated_relevance": {"decision": row["automated"]},
        },
        decision,
    )


def public_status(status: str) -> str:
    """Name a status the way commands and filters do."""
    return "review" if status == "needs_review" else status


def relevance(key: str, row: sqlite3.Row | None, decision: dict | None) -> dict:
    """Keep the automated outcome, the reader's decision and the one in force apart."""
    outcome = None
    if row is not None:
        stored = row["automated"] or row["status"]
        outcome = {"irrelevant": "irrelevant", "uncertain": "review", "needs_review": "review"}.get(
            stored, "relevant"
        )
    chosen = decision["decision"] if decision else None
    effective = chosen or outcome or "undecided"
    # Nobody assessed a manual import. The user chose to add it.
    imported = key.startswith("manual-")
    return {"automated": None if imported else outcome, "yours": chosen, "effective": effective}


def index_record(conn: sqlite3.Connection, config: Config, record: dict) -> None:
    """Store the searchable summary of a record. Unchanged records keep their timestamp."""
    key = record["source_id"]
    job = job_path(config, key)
    name = "knowledge.json" if managed_child(job, "knowledge.json").is_file() else "review.json"
    root = f"extractions/{key}"
    values = {
        "title": storable(record.get("title") or "Untitled source"),
        "category": record["knowledge"].get("category", "other"),
        "topic": (record.get("routing") or {}).get("topic") or "",
        "tags": json_text(record.get("tags", [])),
        "status": record.get("status", "complete"),
        "automated": (automated(record).get("decision") or "")
        if record.get("relevance_override")
        else "",
        "review_status": record.get("review_status", "needs_review"),
        "record": f"{root}/{name}",
        "evidence": f"{root}/{record.get('evidence', 'evidence.json')}",
    }
    digest = file_digest(managed_child(job, name))
    with conn:
        conn.execute(
            "INSERT INTO record_files(source_id, digest) VALUES (?, ?) "
            "ON CONFLICT(source_id) DO UPDATE SET digest = excluded.digest "
            "WHERE digest != excluded.digest",
            (key, digest),
        )
    stored = conn.execute("SELECT * FROM records WHERE source_id = ?", (key,)).fetchone()
    if stored is not None and all(stored[name] == value for name, value in values.items()):
        return
    with conn:
        conn.execute(
            """INSERT INTO records(source_id, title, category, topic, tags, status, automated,
            review_status, record, evidence, updated_at) VALUES (:source_id, :title, :category,
            :topic, :tags, :status, :automated, :review_status, :record, :evidence, :updated_at)
            ON CONFLICT(source_id) DO UPDATE SET title = :title, category = :category,
            topic = :topic, tags = :tags, status = :status, automated = :automated,
            review_status = :review_status, record = :record, evidence = :evidence,
            updated_at = :updated_at""",
            {**values, "source_id": key, "updated_at": now()},
        )
