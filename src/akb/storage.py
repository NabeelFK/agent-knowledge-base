import json
import sqlite3
import stat
from collections.abc import Iterable
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from akb.errors import AKBError
from akb.importers.instagram import ImportResult, merge_post
from akb.paths import RESOLVE_ATTEMPTS, file_lock, managed_child
from akb.upgrade_backup import save as save_backup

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
VERSION = 13
# How long another process may take to back up and upgrade the same database, in seconds.
UPGRADE_WAIT = 120.0
KNOWLEDGE_VERSION = 2
ORGANIZATION_VERSION = 4
QUEUE_VERSION = 5
CHECKPOINT_VERSION = 6
SCHEDULER_VERSION = 7
REMOTE_VERSION = 8
REQUEST_LEDGER_VERSION = 13
# Versions 2 and 3 only add tables and triggers. Existing rows stay untouched, and every statement
# can be repeated.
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
PENDING = """    INSERT INTO search_pending
        SELECT DISTINCT entry_id FROM ({entries})
        WHERE entry_id IS NOT NULL AND entry_id NOT IN (SELECT entry_id FROM search_pending);
"""
OF_SOURCE = (
    "SELECT {row}.{column} AS entry_id UNION ALL "
    "SELECT resource_id FROM resource_references WHERE source_id = {row}.{column}"
)
OF_REFERENCE = "SELECT {row}.resource_id AS entry_id UNION ALL SELECT {row}.source_id"


def trigger(table: str, event: str, rows: list[str], entries: str, **names: str) -> str:
    """Mark every search entry that a change can affect, inside the same transaction."""
    actions = "".join(PENDING.format(entries=entries.format(row=row, **names)) for row in rows)
    name = f"search_{table}_{event.split()[0].lower()}"
    return f"CREATE TRIGGER IF NOT EXISTS {name} AFTER {event} ON {table}\nBEGIN\n{actions}END;\n"


TRIGGERS = "".join(
    [
        trigger("decisions", "INSERT", ["NEW"], OF_SOURCE, column="source_id"),
        trigger("records", "INSERT", ["NEW"], OF_SOURCE, column="source_id"),
        trigger(
            "records",
            "UPDATE OF title, category, topic, tags, status, automated, review_status",
            ["NEW"],
            OF_SOURCE,
            column="source_id",
        ),
        trigger("records", "DELETE", ["OLD"], OF_SOURCE, column="source_id"),
        trigger("record_files", "INSERT", ["NEW"], OF_SOURCE, column="source_id"),
        trigger("record_files", "UPDATE", ["NEW"], OF_SOURCE, column="source_id"),
        trigger("resources", "INSERT", ["NEW"], "SELECT {row}.id AS entry_id"),
        trigger("resources", "UPDATE", ["NEW"], "SELECT {row}.id AS entry_id"),
        trigger("resources", "DELETE", ["OLD"], "SELECT {row}.id AS entry_id"),
        trigger("resource_references", "INSERT", ["NEW"], OF_REFERENCE),
        trigger("resource_references", "UPDATE", ["NEW", "OLD"], OF_REFERENCE),
        trigger("resource_references", "DELETE", ["OLD"], OF_REFERENCE),
        trigger("attachments", "INSERT", ["NEW"], "SELECT {row}.resource_id AS entry_id"),
        trigger("attachments", "UPDATE", ["NEW"], "SELECT {row}.resource_id AS entry_id"),
        trigger("attachments", "DELETE", ["OLD"], "SELECT {row}.resource_id AS entry_id"),
        # A source without a record has nothing to search yet.
        trigger("sources", "UPDATE OF payload", ["NEW"], OF_SOURCE, column="id").replace(
            "\nBEGIN",
            "\nWHEN OLD.payload != NEW.payload"
            " AND EXISTS (SELECT 1 FROM records WHERE source_id = NEW.id)\nBEGIN",
        ),
    ]
)
# The full-text table itself is created separately, because SQLite can be built without FTS5.
SEARCH_SCHEMA = f"""
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS record_files (
    source_id TEXT PRIMARY KEY,
    digest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY,
    entry_id TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK (kind IN ('knowledge', 'resource')),
    active INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS document_facets (
    document INTEGER NOT NULL,
    name TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (document, name, value)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS facets_value ON document_facets(name, value, document);
CREATE TABLE IF NOT EXISTS search_pending (entry_id TEXT PRIMARY KEY) WITHOUT ROWID;
{TRIGGERS}
INSERT OR IGNORE INTO search_pending SELECT source_id FROM records;
INSERT OR IGNORE INTO search_pending SELECT id FROM resources;
PRAGMA user_version = 3;
COMMIT;
"""
SEARCH_TABLES = {"record_files", "documents", "document_facets", "search_pending"}
KNOWLEDGE_TABLES = {
    "decisions",
    "records",
    "resources",
    "resource_references",
    "attachments",
    "visuals",
}
ORGANIZATION_TABLES = {
    "knowledge_collections",
    "collection_members",
    "extraction_assessments",
    "reassessment_runs",
    "reassessment_items",
}
REASSESSMENT_TRIGGER = trigger(
    "reassessment_items", "UPDATE OF decision", ["NEW"], OF_SOURCE, column="source_id"
).replace("\nBEGIN", "\nWHEN NEW.decision IS NOT NULL\nBEGIN", 1)
ORGANIZATION_SCHEMA = f"""
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS knowledge_collections (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    name_key TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS collection_members (
    collection_id TEXT NOT NULL REFERENCES knowledge_collections(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('source', 'resource')),
    item_id TEXT NOT NULL,
    PRIMARY KEY (collection_id, kind, item_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS collection_member_item
    ON collection_members(kind, item_id, collection_id);
CREATE TABLE IF NOT EXISTS extraction_assessments (
    source_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    assessed_ns INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS reassessment_runs (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    scope TEXT NOT NULL,
    scope_fingerprint TEXT NOT NULL,
    settings_fingerprint TEXT NOT NULL,
    model TEXT NOT NULL,
    plan TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reassessment_items (
    run_id TEXT NOT NULL REFERENCES reassessment_runs(id),
    source_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    source_digest TEXT NOT NULL,
    baseline TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'classified', 'insufficient', 'failed', 'skipped', 'changed')),
    decision TEXT CHECK (decision IN ('relevant', 'irrelevant', 'review')),
    assessed_ns INTEGER,
    result TEXT,
    PRIMARY KEY (run_id, source_id),
    UNIQUE (run_id, ordinal)
);
CREATE INDEX IF NOT EXISTS reassessed_source
    ON reassessment_items(source_id, assessed_ns DESC) WHERE decision IS NOT NULL;
{REASSESSMENT_TRIGGER}
{trigger("extraction_assessments", "INSERT", ["NEW"], OF_SOURCE, column="source_id")}
{trigger("extraction_assessments", "UPDATE", ["NEW"], OF_SOURCE, column="source_id")}
{trigger("record_files", "DELETE", ["OLD"], OF_SOURCE, column="source_id")}
PRAGMA user_version = 4;
COMMIT;
"""
QUEUE_TABLES = {"inbox_submissions", "processing_jobs", "processing_attempts"}
QUEUE_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS inbox_submissions (
    id TEXT PRIMARY KEY,
    schema_version INTEGER NOT NULL DEFAULT 1,
    submission_type TEXT NOT NULL
        CHECK (submission_type IN ('url', 'file', 'text', 'source_ref')),
    status TEXT NOT NULL
        CHECK (status IN ('accepted', 'deduplicated', 'rejected', 'staged_missing')),
    source_id TEXT NOT NULL DEFAULT '',
    job_id TEXT NOT NULL DEFAULT '',
    original_ref TEXT NOT NULL DEFAULT '',
    normalized_ref TEXT NOT NULL DEFAULT '',
    content_sha256 TEXT NOT NULL DEFAULT '',
    staged_path TEXT NOT NULL DEFAULT '',
    staged_bytes INTEGER NOT NULL DEFAULT 0,
    origin TEXT NOT NULL DEFAULT 'cli',
    runtime_channel TEXT NOT NULL DEFAULT 'cli',
    title TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    collection_name TEXT NOT NULL DEFAULT '',
    requested_operation TEXT NOT NULL DEFAULT 'extract',
    registration_outcome TEXT NOT NULL DEFAULT '',
    error_code TEXT NOT NULL DEFAULT '',
    error_summary TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS inbox_source
    ON inbox_submissions(source_id, created_at DESC);
CREATE INDEX IF NOT EXISTS inbox_hash
    ON inbox_submissions(content_sha256) WHERE content_sha256 != '';
CREATE INDEX IF NOT EXISTS inbox_created
    ON inbox_submissions(created_at DESC, id);
CREATE TABLE IF NOT EXISTS processing_jobs (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    submission_id TEXT NOT NULL DEFAULT '',
    job_type TEXT NOT NULL DEFAULT 'extract'
        CHECK (job_type IN ('extract', 'reprocess', 'ingest_file', 'reassess')),
    requested_operation TEXT NOT NULL DEFAULT 'extract',
    state TEXT NOT NULL DEFAULT 'queued'
        CHECK (state IN (
            'queued', 'deferred', 'running', 'paused',
            'retry_wait', 'blocked', 'completed', 'failed', 'canceled'
        )),
    priority INTEGER NOT NULL DEFAULT 50 CHECK (priority BETWEEN 0 AND 100),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    eligible_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    last_error_code TEXT NOT NULL DEFAULT '',
    last_error_summary TEXT NOT NULL DEFAULT '',
    blocked_reason TEXT NOT NULL DEFAULT '',
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    owner_id TEXT NOT NULL DEFAULT '',
    lease_token TEXT NOT NULL DEFAULT '',
    lease_expires_at TEXT NOT NULL DEFAULT '',
    config_fingerprint TEXT NOT NULL DEFAULT '',
    outcome_summary TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS jobs_queue_order
    ON processing_jobs(state, priority DESC, eligible_at ASC, created_at ASC, id);
CREATE INDEX IF NOT EXISTS jobs_source
    ON processing_jobs(source_id, state);
CREATE UNIQUE INDEX IF NOT EXISTS jobs_active_unique
    ON processing_jobs(source_id, job_type)
    WHERE state IN ('queued', 'deferred', 'running', 'paused', 'retry_wait', 'blocked');
CREATE TABLE IF NOT EXISTS processing_attempts (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES processing_jobs(id) ON DELETE CASCADE,
    attempt_number INTEGER NOT NULL,
    owner_id TEXT NOT NULL,
    lease_token TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT 'running'
        CHECK (outcome IN (
            'running', 'completed', 'retry_wait', 'blocked',
            'failed', 'canceled', 'lease_expired'
        )),
    error_code TEXT NOT NULL DEFAULT '',
    error_summary TEXT NOT NULL DEFAULT '',
    UNIQUE (job_id, attempt_number)
);
CREATE INDEX IF NOT EXISTS attempts_job
    ON processing_attempts(job_id, attempt_number DESC);
PRAGMA user_version = 5;
COMMIT;
"""
CHECKPOINT_TABLES = {"job_checkpoints", "job_dispatch_markers"}
CHECKPOINT_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS job_checkpoints (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES processing_jobs(id) ON DELETE CASCADE,
    attempt_id TEXT NOT NULL DEFAULT '',
    source_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('completed', 'reused', 'skipped', 'failed', 'invalidated')),
    input_digest TEXT NOT NULL DEFAULT '',
    artifact_path TEXT NOT NULL DEFAULT '',
    artifact_sha256 TEXT NOT NULL DEFAULT '',
    config_fingerprint TEXT NOT NULL DEFAULT '',
    provider_id TEXT NOT NULL DEFAULT '',
    model_id TEXT NOT NULL DEFAULT '',
    pipeline_version INTEGER NOT NULL DEFAULT 2,
    error_code TEXT NOT NULL DEFAULT '',
    error_summary TEXT NOT NULL DEFAULT '',
    completed_at TEXT NOT NULL,
    UNIQUE (job_id, stage)
);
CREATE INDEX IF NOT EXISTS checkpoints_job ON job_checkpoints(job_id, completed_at DESC);
CREATE INDEX IF NOT EXISTS checkpoints_source ON job_checkpoints(source_id, stage);
CREATE TABLE IF NOT EXISTS job_dispatch_markers (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES processing_jobs(id) ON DELETE CASCADE,
    attempt_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    provider_id TEXT NOT NULL DEFAULT '',
    model_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL
        CHECK (status IN ('dispatched', 'response_received', 'validated', 'persisted', 'uncertain', 'failed')),
    quota_uncertain INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS dispatch_job ON job_dispatch_markers(job_id, created_at DESC);
PRAGMA user_version = 6;
COMMIT;
"""
SCHEDULER_TABLES = {"provider_runtime_state"}
SCHEDULER_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS provider_runtime_state (
    provider_id TEXT NOT NULL,
    scope_key TEXT NOT NULL DEFAULT 'default',
    availability TEXT NOT NULL DEFAULT 'unknown'
        CHECK (availability IN (
            'unknown', 'available', 'rate_limited', 'quota_exhausted',
            'auth_required', 'billing_required', 'unavailable'
        )),
    last_error_code TEXT NOT NULL DEFAULT '',
    last_error_summary TEXT NOT NULL DEFAULT '',
    last_success_at TEXT NOT NULL DEFAULT '',
    last_failure_at TEXT NOT NULL DEFAULT '',
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    cooldown_until TEXT NOT NULL DEFAULT '',
    cooldown_reason TEXT NOT NULL DEFAULT '',
    cooldown_source TEXT NOT NULL DEFAULT '',
    retry_time_known INTEGER NOT NULL DEFAULT 0,
    owner_action_required INTEGER NOT NULL DEFAULT 0,
    observed_at TEXT NOT NULL,
    PRIMARY KEY (provider_id, scope_key)
);
CREATE INDEX IF NOT EXISTS provider_runtime_cooldown
    ON provider_runtime_state(cooldown_until) WHERE cooldown_until != '';
PRAGMA user_version = 7;
COMMIT;
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# Version 8 belonged to the retired Discord capture. It stays in the upgrade chain, and its tables
# and rows are kept, so earlier workspaces still upgrade and nothing recorded is lost.
# Message and channel IDs fit into a signed 64-bit integer, so SQLite compares them as numbers.
# `walk_top` and `walk_before` describe an unfinished walk through older pages.
REMOTE_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS remote_channels (
    channel_id INTEGER PRIMARY KEY,
    setup_id INTEGER NOT NULL,
    start_id INTEGER NOT NULL,
    cursor_id INTEGER NOT NULL CHECK (cursor_id >= start_id),
    walk_top INTEGER,
    walk_before INTEGER,
    senders TEXT NOT NULL,
    reason TEXT,
    failures INTEGER NOT NULL DEFAULT 0,
    eligible_at REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_success_at TEXT,
    CHECK ((walk_top IS NULL) = (walk_before IS NULL))
);
CREATE TABLE IF NOT EXISTS remote_messages (
    channel_id INTEGER NOT NULL REFERENCES remote_channels(channel_id),
    message_id INTEGER NOT NULL,
    state TEXT NOT NULL
        CHECK (state IN ('waiting', 'submitted', 'unsupported', 'failed', 'ignored')),
    sender_id INTEGER,
    sender_type TEXT CHECK (sender_type IN ('webhook', 'user')),
    payload TEXT,
    reason TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    eligible_at REAL NOT NULL DEFAULT 0,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (channel_id, message_id)
);
CREATE INDEX IF NOT EXISTS remote_messages_state
    ON remote_messages(channel_id, state, message_id);
PRAGMA user_version = 8;
COMMIT;
"""
REMOTE_TABLES = {"remote_channels", "remote_messages"}

TELEGRAM_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS telegram_connection (
    slot INTEGER PRIMARY KEY CHECK (slot = 1),
    bot_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    next_offset INTEGER,
    offset_at REAL NOT NULL DEFAULT 0,
    eligible_at REAL NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS telegram_messages (
    bot_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    sent_at INTEGER NOT NULL,
    parts TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending', 'receipt', 'sent', 'failed', 'receipt_failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    eligible_at REAL NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (bot_id, user_id, message_id)
);
CREATE INDEX IF NOT EXISTS telegram_pending
    ON telegram_messages(bot_id, user_id, state, eligible_at, message_id);
PRAGMA user_version = 9;
COMMIT;
"""
TELEGRAM_TABLES = {"telegram_connection", "telegram_messages"}

TELEGRAM_LIFECYCLE_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS telegram_privacy (
    slot INTEGER PRIMARY KEY CHECK (slot = 1),
    consent_user_id INTEGER,
    notice TEXT,
    consented_at REAL,
    replay_before REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS telegram_tombstones (
    capture_key TEXT PRIMARY KEY,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS telegram_tombstone_expiry ON telegram_tombstones(expires_at);
CREATE TABLE IF NOT EXISTS telegram_cleanup (submission_id TEXT PRIMARY KEY);
PRAGMA user_version = 10;
COMMIT;
"""
TELEGRAM_LIFECYCLE_TABLES = {"telegram_privacy", "telegram_tombstones", "telegram_cleanup"}


# Schema 11 keeps Telegram content encrypted. The schema 9 and 10 tables stay so that older
# plaintext data can be detected and purged, but nothing new is written to them.
TELEGRAM_ENCRYPTED_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS telegram_vault (
    slot INTEGER PRIMARY KEY CHECK (slot = 1),
    workspace_id TEXT NOT NULL,
    key_check TEXT,
    created_at REAL NOT NULL DEFAULT 0,
    erase_pending INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS telegram_link (
    slot INTEGER PRIMARY KEY CHECK (slot = 1),
    bot_key TEXT NOT NULL,
    user_key TEXT NOT NULL,
    cursor BLOB,
    eligible_at REAL NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS telegram_captures (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    message_key TEXT NOT NULL UNIQUE,
    expires_at INTEGER NOT NULL,
    submissions TEXT NOT NULL,
    payload BLOB NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending', 'receipt', 'sent', 'failed', 'receipt_failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    eligible_at REAL NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS telegram_capture_due ON telegram_captures(state, eligible_at, seq);
CREATE INDEX IF NOT EXISTS telegram_capture_expiry ON telegram_captures(expires_at);
PRAGMA user_version = 11;
COMMIT;
"""
TELEGRAM_ENCRYPTED_TABLES = {"telegram_vault", "telegram_link", "telegram_captures"}

AGENT_EXECUTION_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS agent_execution_grants (
    job_id TEXT PRIMARY KEY REFERENCES processing_jobs(id) ON DELETE CASCADE,
    id TEXT NOT NULL UNIQUE,
    source_id TEXT NOT NULL,
    authority TEXT NOT NULL,
    policy_revision TEXT NOT NULL,
    config_digest TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    download_digest TEXT NOT NULL DEFAULT '',
    download_used INTEGER NOT NULL DEFAULT 0 CHECK (download_used IN (0, 1)),
    state TEXT NOT NULL CHECK (state IN ('pending', 'running', 'finished')),
    attempt_id TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_agent_execution
    ON agent_execution_grants ((1)) WHERE state IN ('pending', 'running');
PRAGMA user_version = 12;
COMMIT;
"""
# External AI requests that belong to no queue job. Job requests stay in job_dispatch_markers.
# When a job is removed, its external requests move here, so that today's count stays right.
REQUEST_LEDGER_SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS external_requests (
    id TEXT PRIMARY KEY,
    origin TEXT NOT NULL,
    operation TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    model_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL
        CHECK (status IN ('dispatched', 'response_received', 'validated', 'persisted', 'uncertain', 'failed')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS external_request_day ON external_requests(created_at);
CREATE TRIGGER IF NOT EXISTS keep_external_requests AFTER DELETE ON job_dispatch_markers
WHEN OLD.provider_id NOT IN ('', 'ollama') AND OLD.operation != 'media_acquisition'
BEGIN
    INSERT OR IGNORE INTO external_requests VALUES (
        OLD.id, 'removed_job', OLD.operation, OLD.provider_id, OLD.model_id, OLD.status,
        OLD.created_at, OLD.updated_at
    );
END;
PRAGMA user_version = 13;
COMMIT;
"""


def agent_execution_enabled(connection: sqlite3.Connection | None) -> bool:
    return connection is not None and connection.execute("PRAGMA user_version").fetchone()[0] >= 12


def request_ledger(connection: sqlite3.Connection | None) -> bool:
    """Report whether external requests without a queue job can be recorded."""
    return connection is not None and (
        connection.execute("PRAGMA user_version").fetchone()[0] >= REQUEST_LEDGER_VERSION
    )


def telegram_encrypted(connection: sqlite3.Connection | None) -> bool:
    return connection is not None and connection.execute("PRAGMA user_version").fetchone()[0] >= 11


def telegram_lifecycle(connection: sqlite3.Connection | None) -> bool:
    return connection is not None and connection.execute("PRAGMA user_version").fetchone()[0] >= 10


def upgraded(connection: sqlite3.Connection) -> bool:
    """Report whether the knowledge tables exist. Read-only previews can open older files."""
    return connection.execute("PRAGMA user_version").fetchone()[0] >= KNOWLEDGE_VERSION


def organized(connection: sqlite3.Connection | None) -> bool:
    return connection is not None and (
        connection.execute("PRAGMA user_version").fetchone()[0] >= ORGANIZATION_VERSION
    )


def queued(connection: sqlite3.Connection | None) -> bool:
    """Report whether the v5 inbox and durable queue tables exist."""
    return connection is not None and (
        connection.execute("PRAGMA user_version").fetchone()[0] >= QUEUE_VERSION
    )


def checkpointed(connection: sqlite3.Connection | None) -> bool:
    """Report whether the v6 checkpoint and dispatch-marker tables exist."""
    return connection is not None and (
        connection.execute("PRAGMA user_version").fetchone()[0] >= CHECKPOINT_VERSION
    )


def scheduled(connection: sqlite3.Connection | None) -> bool:
    """Report whether the v7 provider runtime state table exists."""
    return connection is not None and (
        connection.execute("PRAGMA user_version").fetchone()[0] >= SCHEDULER_VERSION
    )


def remote(connection: sqlite3.Connection | None) -> bool:
    """Report whether the v8 tables for remote capture exist."""
    return connection is not None and (
        connection.execute("PRAGMA user_version").fetchone()[0] >= REMOTE_VERSION
    )


def json_text(value: object) -> str:
    # Round-trip isolated surrogates from malformed exports while emitting valid UTF-8 bytes.
    return (
        json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
        .encode("utf-8", "backslashreplace")
        .decode("utf-8")
    )


def storable(text: str) -> str:
    """Replace halves of surrogate pairs, which SQLite cannot store."""
    return text.encode("utf-8", "replace").decode("utf-8")


def write_json(path: Path, value: object) -> None:
    path.write_text(json_text(value) + "\n", encoding="utf-8", newline="\n")


def upgrade(connection: sqlite3.Connection, path: Path, timeout: float) -> None:
    """Bring a new or older database to VERSION in one transaction, after a verified backup.

    The write lock comes first, so a second process waits and then finds the work done. A failure
    or an interruption leaves the version and rows that were there before.
    """
    scripts = (
        SCHEMA,
        KNOWLEDGE_SCHEMA,
        SEARCH_SCHEMA,
        ORGANIZATION_SCHEMA,
        QUEUE_SCHEMA,
        CHECKPOINT_SCHEMA,
        SCHEDULER_SCHEMA,
        REMOTE_SCHEMA,
        TELEGRAM_SCHEMA,
        TELEGRAM_LIFECYCLE_SCHEMA,
        TELEGRAM_ENCRYPTED_SCHEMA,
        AGENT_EXECUTION_SCHEMA,
        REQUEST_LEDGER_SCHEMA,
    )
    connection.execute(f"PRAGMA busy_timeout = {int(max(timeout, UPGRADE_WAIT) * 1000)}")
    connection.execute("BEGIN IMMEDIATE")
    try:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if 0 < version < VERSION:
            save_backup(path, version)
        for script in scripts[version:]:
            for statement in statements(script):
                connection.execute(statement)
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    connection.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")


def statements(script: str) -> Iterator[str]:
    """Split a schema script. Its own transaction is left out because the caller has one."""
    statement = ""
    for piece in script.split(";")[:-1]:
        statement += piece + ";"
        if sqlite3.complete_statement(statement):
            if statement.strip() not in {"BEGIN IMMEDIATE;", "COMMIT;"}:
                yield statement
            statement = ""
    if statement:
        raise AKBError("The database upgrade script is incomplete.")


@contextmanager
def database(
    path: Path, *, readonly: bool = False, timeout: float = 5.0
) -> Iterator[sqlite3.Connection | None]:
    path = managed_child(path.parent, path.name)
    if readonly and not path.exists():
        yield None
        return
    for suffix in ("", "-journal", "-wal", "-shm"):
        for _ in range(RESOLVE_ATTEMPTS):
            file = managed_child(path.parent, path.name + suffix)
            try:
                metadata = file.stat(follow_symlinks=False)
            except FileNotFoundError:
                break
            if stat.S_ISREG(metadata.st_mode):
                if metadata.st_nlink == 1:
                    break
                if suffix and metadata.st_nlink == 0:
                    # SQLite may unlink a sidecar after stat has resolved its inode.
                    # Recheck the name so a replacement must pass the same checks.
                    continue
            raise AKBError("Database files must be regular files owned by one workspace.")
        else:
            raise AKBError("A database sidecar kept changing while the workspace was opened.")
    if not readonly:
        path.parent.mkdir(parents=True, exist_ok=True)
    connection = (
        sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=timeout)
        if readonly
        else sqlite3.connect(path, timeout=timeout)
    )
    try:
        connection.row_factory = sqlite3.Row
        # Short-lived scratch data needs no writable system folder.
        connection.execute("PRAGMA temp_store = MEMORY")
        connection.execute("PRAGMA foreign_keys = ON")
        schema = connection.execute(
            """SELECT user_version, type, name FROM pragma_user_version
            LEFT JOIN sqlite_schema ON name NOT LIKE 'sqlite_%'"""
        ).fetchall()
        version = schema[0]["user_version"]
        tables = {row["name"] for row in schema if row["type"] == "table"}
        if version == 0 and schema[0]["name"] is None and not readonly:
            upgrade(connection, path, timeout)
        elif version not in range(1, VERSION + 1) or not AKB_TABLES.issubset(tables):
            raise AKBError("File is not a supported AKB database.")
        elif (
            (version >= 2 and not KNOWLEDGE_TABLES.issubset(tables))
            or (version >= 3 and not SEARCH_TABLES.issubset(tables))
            or (version >= 4 and not ORGANIZATION_TABLES.issubset(tables))
            or (version >= 5 and not QUEUE_TABLES.issubset(tables))
            or (version >= 6 and not CHECKPOINT_TABLES.issubset(tables))
            or (version >= 7 and not SCHEDULER_TABLES.issubset(tables))
            or (version >= 8 and not REMOTE_TABLES.issubset(tables))
            or (version >= 9 and not TELEGRAM_TABLES.issubset(tables))
            or (version >= 10 and not TELEGRAM_LIFECYCLE_TABLES.issubset(tables))
            or (version >= 11 and not TELEGRAM_ENCRYPTED_TABLES.issubset(tables))
            or (version >= 12 and "agent_execution_grants" not in tables)
            or (version >= 13 and "external_requests" not in tables)
        ):
            raise AKBError("File is not a supported AKB database.")
        elif version < VERSION and not readonly:
            upgrade(connection, path, timeout)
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


def candidates(
    connection: sqlite3.Connection, limit: int, now: float, *, held: Iterable[str] = ()
) -> list[sqlite3.Row]:
    """Choose sources for a media run, except those that another decision holds back."""
    return connection.execute(
        """SELECT * FROM sources
        WHERE (state = 'running' OR (state IN ('pending', 'retry') AND eligible_at <= ?))
        AND id NOT IN (SELECT value FROM json_each(?))
        ORDER BY CASE state WHEN 'running' THEN 0 ELSE 1 END, rowid LIMIT ?""",
        (now, json.dumps(sorted(held)), limit),
    ).fetchall()


@contextmanager
def processor_lock(workspace: Path) -> Iterator[None]:
    workspace.mkdir(parents=True, exist_ok=True)
    path = managed_child(workspace, "process.lock")
    with file_lock(path, "Another process or cleanup command is active in this workspace."):
        yield
