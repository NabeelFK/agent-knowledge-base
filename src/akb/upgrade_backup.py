"""Save a verified copy of the database before a schema upgrade that older AKB cannot undo."""

import hashlib
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from akb.errors import AKBError
from akb.paths import managed_child

FOLDER = "backups"
PARTIAL = "upgrade.partial"
FAILED = (
    "AKB did not upgrade its database because it could not save a verified backup first. "
    "Your database is unchanged. Check the free disk space and your access to the 'backups' "
    "folder in the AKB workspace, then try again."
)


def save(database: Path, version: int) -> Path:
    """Copy the committed state while the caller holds SQLite's write lock.

    The lock keeps other writers and other upgrades out, so the partial file has one owner. The
    name comes from the contents. A repeated attempt finds its earlier copy, and different
    contents never share a name.
    """
    try:
        folder = managed_child(database.parent, FOLDER)
        folder.mkdir(mode=0o777 if os.name == "nt" else 0o700, exist_ok=True)
        partial = managed_child(folder, PARTIAL)
        discard(partial)
        os.close(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        try:
            copy(database, partial, version)
            digest = checksum(partial)
            name = f"state-schema-{version}-{digest[:16]}"
            for attempt in range(1, 100):
                suffix = "" if attempt == 1 else f"-{attempt}"
                target = managed_child(folder, f"{name}{suffix}.sqlite3")
                if not target.exists():
                    os.rename(partial, target)
                    return target
                if target.is_file() and checksum(target) == digest:
                    return target
            raise AKBError(FAILED)
        finally:
            discard(partial)
    except (OSError, sqlite3.Error, AKBError) as error:
        raise AKBError(FAILED) from error


def copy(database: Path, target: Path, version: int) -> None:
    # A second connection reads the last commit, including one that is still in the WAL.
    with (
        closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as source,
        closing(sqlite3.connect(target)) as copied,
    ):
        source.backup(copied)
        # A copied WAL setting would need sidecar files. One file is easier to restore.
        copied.execute("PRAGMA journal_mode = DELETE").fetchone()
        expected = row_counts(source)
    with target.open("r+b") as handle:
        os.fsync(handle.fileno())
    with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)) as saved:
        if (
            saved.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
            or saved.execute("PRAGMA user_version").fetchone()[0] != version
            or row_counts(saved) != expected
        ):
            raise AKBError(FAILED)


def row_counts(connection: sqlite3.Connection) -> dict[str, int]:
    names = [
        row[0]
        for row in connection.execute(
            """SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
            AND sql NOT LIKE 'CREATE VIRTUAL%'"""
        )
    ]
    return {
        name: connection.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0] for name in names
    }


def checksum(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def discard(partial: Path) -> None:
    """Remove an unfinished copy. An old journal beside a new copy would damage it."""
    for suffix in ("", "-journal", "-wal", "-shm"):
        managed_child(partial.parent, partial.name + suffix).unlink(missing_ok=True)
