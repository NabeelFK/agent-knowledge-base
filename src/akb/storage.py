import json
import os
import sqlite3
import stat
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from akb.errors import AKBError
from akb.importers.instagram import ImportResult, merge_post
from akb.paths import managed_child

SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    eligible_at REAL NOT NULL DEFAULT 0,
    error TEXT,
    artifact TEXT
);
CREATE TABLE IF NOT EXISTS collections (
    identity TEXT PRIMARY KEY,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS processor (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    next_request REAL NOT NULL
);
INSERT OR IGNORE INTO processor VALUES (1, 0);
PRAGMA user_version = 1;
COMMIT;
"""
AKB_TABLES = {"sources", "collections", "processor"}
VERSION = 2
# Version 2 only adds tables. Rows written by version 1 stay untouched.
KNOWLEDGE_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY,
    source_id TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('relevant', 'irrelevant', 'review', 'clear')),
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS decisions_source ON decisions(source_id, id);
CREATE TABLE IF NOT EXISTS records (
    source_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    category TEXT NOT NULL,
    topic TEXT NOT NULL,
    tags TEXT NOT NULL,
    status TEXT NOT NULL,
    automated TEXT NOT NULL DEFAULT '',
    review_status TEXT NOT NULL,
    record TEXT NOT NULL,
    evidence TEXT NOT NULL,
    note TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS resources (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    name TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT '',
    availability TEXT NOT NULL,
    acquisition TEXT NOT NULL DEFAULT 'not-acquired',
    verification TEXT NOT NULL DEFAULT 'unverified',
    user_fields TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS resource_references (
    resource_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    access TEXT NOT NULL,
    keyword TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL,
    current INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    PRIMARY KEY (resource_id, source_id)
);
CREATE INDEX IF NOT EXISTS references_source ON resource_references(source_id);
CREATE TABLE IF NOT EXISTS attachments (
    id TEXT PRIMARY KEY,
    resource_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('file', 'url')),
    value TEXT NOT NULL,
    filename TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL DEFAULT '',
    method TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    added_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS attachments_resource ON attachments(resource_id);
CREATE TABLE IF NOT EXISTS visuals (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    file TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    seconds REAL NOT NULL,
    selected INTEGER NOT NULL DEFAULT 1,
    review TEXT NOT NULL DEFAULT 'automatic'
        CHECK (review IN ('automatic', 'verified', 'rejected')),
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS visuals_source ON visuals(source_id);
PRAGMA user_version = 2;
COMMIT;
"""
KNOWLEDGE_TABLES = {
    "decisions",
    "records",
    "resources",
    "resource_references",
    "attachments",
    "visuals",
}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def upgraded(connection: sqlite3.Connection) -> bool:
    """Report whether the knowledge tables exist. Read-only previews can open older files."""
    return connection.execute("PRAGMA user_version").fetchone()[0] >= VERSION


def json_text(value: object) -> str:
    # Round-trip isolated surrogates from malformed exports while emitting valid UTF-8 bytes.
    return (
        json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
        .encode("utf-8", "backslashreplace")
        .decode("utf-8")
    )


def write_json(path: Path, value: object) -> None:
    path.write_text(json_text(value) + "\n", encoding="utf-8", newline="\n")


@contextmanager
def database(path: Path, *, readonly: bool = False) -> Iterator[sqlite3.Connection | None]:
    path = managed_child(path.parent, path.name)
    if readonly and not path.exists():
        yield None
        return
    for suffix in ("", "-journal", "-wal", "-shm"):
        file = managed_child(path.parent, path.name + suffix)
        try:
            metadata = file.stat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise AKBError("Database files must be regular files owned by one workspace.")
    if not readonly:
        path.parent.mkdir(parents=True, exist_ok=True)
    connection = (
        sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) if readonly else sqlite3.connect(path)
    )
    try:
        connection.row_factory = sqlite3.Row
        schema = connection.execute(
            """SELECT user_version, type, name FROM pragma_user_version
            LEFT JOIN sqlite_schema ON name NOT LIKE 'sqlite_%'"""
        ).fetchall()
        version = schema[0]["user_version"]
        tables = {row["name"] for row in schema if row["type"] == "table"}
        if version == 0 and schema[0]["name"] is None and not readonly:
            connection.executescript(SCHEMA + KNOWLEDGE_SCHEMA)
        elif version not in (1, VERSION) or not AKB_TABLES.issubset(tables):
            raise AKBError("File is not a supported AKB database.")
        elif version == 1 and not readonly:
            connection.executescript(KNOWLEDGE_SCHEMA)
        elif version == VERSION and not KNOWLEDGE_TABLES.issubset(tables):
            raise AKBError("File is not a supported AKB database.")
        yield connection
    finally:
        connection.close()


def save_import(connection: sqlite3.Connection, result: ImportResult) -> tuple[int, int]:
    inserted = 0
    with connection:
        for post in result.posts:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO sources(id, payload) VALUES (?, ?)",
                (post["id"], json_text(post)),
            )
            inserted += cursor.rowcount
            if cursor.rowcount == 0:
                stored = connection.execute(
                    "SELECT payload FROM sources WHERE id = ?", (post["id"],)
                ).fetchone()
                old = json.loads(stored["payload"])
                merge_post(old, post)
                connection.execute(
                    "UPDATE sources SET payload = ? WHERE id = ?", (json_text(old), post["id"])
                )
        for collection in result.collections:
            identity = json_text([collection["original_name"], collection["created_at"]])
            connection.execute(
                "INSERT OR REPLACE INTO collections VALUES (?, ?)",
                (identity, json_text(collection)),
            )
    return inserted, len(result.posts) - inserted


def candidates(connection: sqlite3.Connection, limit: int, now: float) -> list[sqlite3.Row]:
    return connection.execute(
        """SELECT * FROM sources
        WHERE state = 'running' OR (state IN ('pending', 'retry') AND eligible_at <= ?)
        ORDER BY CASE state WHEN 'running' THEN 0 ELSE 1 END, rowid LIMIT ?""",
        (now, limit),
    ).fetchall()


@contextmanager
def processor_lock(workspace: Path) -> Iterator[None]:
    workspace.mkdir(parents=True, exist_ok=True)
    path = managed_child(workspace, "process.lock")
    with path.open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise AKBError(
                "Another process or cleanup command is active in this workspace."
            ) from None
        # The OS releases the lock on close, including after interruption.
        yield
