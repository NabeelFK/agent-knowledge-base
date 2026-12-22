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
from akb.storage import json_text, now, organized, storable, upgraded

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
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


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
    if conn is None or not upgraded(conn):
        return None
    row = conn.execute(
        "SELECT decision, reason, created_at FROM decisions WHERE source_id = ? ORDER BY id DESC LIMIT 1",
        (key,),
    ).fetchone()
    return dict(row) if row is not None and row["decision"] != "clear" else None


def assessment_sql(conn: sqlite3.Connection, source: str = "s.id") -> tuple[str, str]:
    """Columns and joins for relevance provenance. The source expression is internal SQL."""
    if not organized(conn):
        return (
            "NULL AS reassessed, NULL AS assessment_scope, NULL AS assessment_run, NULL AS assessment_ns",
            "",
        )
    return (
        "ra.decision AS reassessed, coalesce(rr.scope_fingerprint, xa.scope) AS assessment_scope, "
        "ra.run_id AS assessment_run, coalesce(ra.assessed_ns, xa.assessed_ns) AS assessment_ns",
        f" LEFT JOIN extraction_assessments xa ON xa.source_id = {source}"
        " LEFT JOIN reassessment_items ra ON ra.rowid = ("
        "SELECT i.rowid FROM reassessment_items i "
        f"WHERE i.source_id = {source} AND i.decision IS NOT NULL "
        "AND i.assessed_ns > coalesce(xa.assessed_ns, 0) ORDER BY i.assessed_ns DESC LIMIT 1)"
        " LEFT JOIN reassessment_runs rr ON rr.id = ra.run_id",
    )


def assessment(conn: sqlite3.Connection, key: str) -> dict:
    fields, joins = assessment_sql(conn)
    row = conn.execute(f"SELECT {fields} FROM sources s {joins} WHERE s.id = ?", (key,)).fetchone()
    return dict(row) if row else {}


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


def attributed(record: dict) -> list[dict]:
    """Return the frame descriptions of a record with the provider and model that wrote them.

    Some records name the configured local model although another provider answered. The record's
    own provenance settles it. The stored file is not changed, and nothing is guessed when several
    models took part.
    """
    origins = {
        (item["provider"], item.get("model"))
        for item in record.get("providers") or ()
        if item.get("operation") == "vision" and item.get("provider")
    }
    result = []
    for item in record.get("visual_observations") or ():
        if "provider" not in item and origins:
            provider, model = next(iter(origins)) if len(origins) == 1 else (None, None)
            digest = item.get("model_digest") if provider == "ollama" else None
            item = {**item, "provider": provider, "model": model, "model_digest": digest}
        result.append(item)
    return result


def automated(record: dict) -> dict:
    """Return the relevance outcome reached without the reader's decision."""
    return record.get("automated_relevance") or record.get("routing") or {}


def effective_status(
    record: dict | None, decision: dict | None, reassessed: str | None = None
) -> str:
    """Combine the stored result with the reader's decision."""
    choice = decision["decision"] if decision else reassessed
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
        }
        if row["status"] is not None
        else None,
        decision,
        row["reassessed"] if "reassessed" in row.keys() else None,
    )


def public_status(status: str) -> str:
    """Name a status the way commands and filters do."""
    return "review" if status == "needs_review" else status


def relevance(key: str, row: sqlite3.Row | None, decision: dict | None) -> dict:
    """Keep the automated outcome, the reader's decision and the one in force apart."""
    outcome = None
    if row is not None and row["status"] is not None:
        stored = row["automated"] or row["status"]
        outcome = {"irrelevant": "irrelevant", "uncertain": "review", "needs_review": "review"}.get(
            stored, "relevant"
        )
    if row is not None and "reassessed" in row.keys() and row["reassessed"]:
        outcome = row["reassessed"]
    chosen = decision["decision"] if decision else None
    effective = chosen or outcome or "undecided"
    # Nobody assessed a manual import. The user chose to add it.
    imported = key.startswith("manual-")
    return {"automated": None if imported else outcome, "yours": chosen, "effective": effective}


def eligible_reassessment(row: sqlite3.Row, decision: dict | None) -> bool:
    return (
        row["reassessed"] == "relevant"
        and row["status"] != "complete"
        and (decision is None or decision["decision"] == "relevant")
    )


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
        if (provenance := record.get("relevance_assessment")) and organized(conn):
            conn.execute(
                "INSERT INTO extraction_assessments VALUES (?, ?, ?) "
                "ON CONFLICT(source_id) DO UPDATE SET scope = excluded.scope, "
                "assessed_ns = excluded.assessed_ns WHERE excluded.assessed_ns > assessed_ns",
                (key, provenance["scope_fingerprint"], provenance["assessed_ns"]),
            )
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
