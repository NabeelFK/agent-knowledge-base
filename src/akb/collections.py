"""User-managed collection metadata and associations in the workspace database."""

import hashlib
import json
import re
import sqlite3
import unicodedata
from uuid import uuid4

from akb.errors import RequestError
from akb.storage import now, organized

COLLECTION_ID = re.compile(r"collection-[a-f0-9]{32}")
MAX_MEMBERS = 200
COUNTS = """
SELECT c.id, c.name, c.description, c.created_at, c.updated_at,
       (SELECT count(*) FROM collection_members m WHERE m.collection_id = c.id
        AND m.kind = 'source') AS source_count,
       (SELECT count(*) FROM collection_members m JOIN records r ON r.source_id = m.item_id
        JOIN record_files f ON f.source_id = r.source_id
        WHERE m.collection_id = c.id AND m.kind = 'source' AND r.status = 'complete') AS knowledge_count,
       (SELECT count(*) FROM collection_members m WHERE m.collection_id = c.id
        AND m.kind = 'resource') AS resource_count
FROM knowledge_collections c
"""


def text(value: str, limit: int, *, required=False) -> str:
    if not isinstance(value, str):
        raise RequestError("Use text for the collection name and description.")
    value = value.strip()
    if (
        (required and not value)
        or len(value) > limit
        or any(
            unicodedata.category(char) in {"Cc", "Cs"} and not (char == "\n" and not required)
            for char in value
        )
    ):
        raise RequestError(f"Use valid collection text of at most {limit} characters.")
    return value


def name_key(name: str) -> str:
    return unicodedata.normalize("NFC", name.casefold())


def name_values(name: str) -> tuple[str, str]:
    name = text(name, 120, required=True)
    key = name_key(name)
    if COLLECTION_ID.fullmatch(key):
        raise RequestError("Choose a name that differs from a collection ID.")
    return name, key


def resolve(conn: sqlite3.Connection | None, identity: str) -> str:
    identity = text(identity, 120, required=True)
    key = name_key(identity)
    column = "id" if COLLECTION_ID.fullmatch(key) else "name_key"
    if organized(conn):
        row = conn.execute(
            f"SELECT id FROM knowledge_collections WHERE {column} = ?", (key,)
        ).fetchone()
        if row:
            return row["id"]
    raise RequestError("No knowledge collection matches that ID or name.", "not_found")


def pagination(limit: int, offset: int, total: int, returned: int) -> dict:
    return {
        "limit": limit,
        "offset": offset,
        "total": total,
        "returned": returned,
        "next_offset": offset + returned if returned and offset + returned < total else None,
    }


def bounds(limit: int, offset: int) -> None:
    if (
        type(limit) is not int
        or type(offset) is not int
        or not 1 <= limit <= 100
        or not 0 <= offset <= 100_000
    ):
        raise RequestError("Use a limit of 1 to 100 and an offset of 0 to 100000.")


def list_collections(conn: sqlite3.Connection | None, *, limit=20, offset=0) -> dict:
    bounds(limit, offset)
    if not organized(conn):
        return {"collections": [], "page": pagination(limit, offset, 0, 0)}
    entries = [
        dict(row)
        for row in conn.execute(
            COUNTS + " ORDER BY c.name_key, c.id LIMIT ? OFFSET ?", (limit, offset)
        )
    ]
    total = conn.execute("SELECT count(*) FROM knowledge_collections").fetchone()[0]
    return {"collections": entries, "page": pagination(limit, offset, total, len(entries))}


def collection(conn: sqlite3.Connection | None, identity: str) -> dict:
    key = resolve(conn, identity)
    return dict(conn.execute(COUNTS + " WHERE c.id = ?", (key,)).fetchone())


def create(conn: sqlite3.Connection, name: str, description: str = "") -> dict:
    name, normalized = name_values(name)
    description = text(description, 1000)
    stamp = now()
    key = "collection-" + uuid4().hex
    with conn:
        inserted = conn.execute(
            "INSERT INTO knowledge_collections VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(name_key) DO NOTHING",
            (key, name, normalized, description, stamp, stamp),
        )
        if not inserted.rowcount:
            raise RequestError("A collection already uses that name.", "duplicate_collection")
    return collection(conn, key)


def update(conn: sqlite3.Connection, identity: str, *, name=None, description=None) -> dict:
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        current = collection(conn, identity)
        name, normalized = name_values(current["name"] if name is None else name)
        description = current["description"] if description is None else text(description, 1000)
        try:
            conn.execute(
                "UPDATE knowledge_collections SET name = ?, name_key = ?, description = ?, updated_at = ? "
                "WHERE id = ? AND (name != ? OR description != ?)",
                (name, normalized, description, now(), current["id"], name, description),
            )
        except sqlite3.IntegrityError:
            raise RequestError(
                "A collection already uses that name.", "duplicate_collection"
            ) from None
    return collection(conn, current["id"])


def members(conn: sqlite3.Connection | None, identity: str, *, limit=20, offset=0) -> dict:
    bounds(limit, offset)
    current = collection(conn, identity)
    entries = member_entries(conn, current["id"], limit, offset)
    return {
        "collection": current,
        "members": entries,
        "page": pagination(
            limit, offset, current["source_count"] + current["resource_count"], len(entries)
        ),
    }


def member_entries(conn: sqlite3.Connection, key: str, limit=-1, offset=0) -> list[dict]:
    rows = conn.execute(
        """SELECT m.kind, m.item_id AS id,
           CASE WHEN m.kind = 'resource' THEN r.name ELSE k.title END AS title,
           r.user_fields AS corrections,
           CASE WHEN m.kind = 'resource' THEN CASE WHEN r.id IS NULL THEN 'unavailable' ELSE 'registered' END
                WHEN k.source_id IS NOT NULL AND f.source_id IS NULL THEN 'record_removed'
                ELSE coalesce(k.status, s.state, 'unavailable') END AS status
        FROM collection_members m
        LEFT JOIN records k ON m.kind = 'source' AND k.source_id = m.item_id
        LEFT JOIN record_files f ON f.source_id = k.source_id
        LEFT JOIN sources s ON m.kind = 'source' AND s.id = m.item_id
        LEFT JOIN resources r ON m.kind = 'resource' AND r.id = m.item_id
        WHERE m.collection_id = ? ORDER BY m.kind, m.item_id LIMIT ? OFFSET ?""",
        (key, limit, offset),
    )
    entries = []
    for row in rows:
        entry = dict(row)
        if corrections := entry.pop("corrections"):
            entry["title"] = json.loads(corrections).get("name", entry["title"])
        entries.append(entry)
    return entries


def import_instagram(conn: sqlite3.Connection) -> dict:
    """Copy imported Instagram folders and their memberships into user collections."""
    mapping = {}
    mapped = created = 0
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        stamp = now()
        for row in conn.execute("SELECT identity, payload FROM collections ORDER BY identity"):
            folder = json.loads(row["payload"])
            key = (
                "collection-"
                + hashlib.sha256(("instagram\0" + row["identity"]).encode()).hexdigest()[:32]
            )
            if not conn.execute(
                "SELECT 1 FROM knowledge_collections WHERE id = ?", (key,)
            ).fetchone():
                name = " ".join(
                    "".join(
                        char
                        for char in folder["name"]
                        if unicodedata.category(char) not in {"Cc", "Cs"}
                    ).split()
                )
                base = f"Instagram · {name or 'Saved items'}"
                name = base[:120].rstrip()
                ordinal = 1
                while conn.execute(
                    "SELECT 1 FROM knowledge_collections WHERE name_key = ?", (name_key(name),)
                ).fetchone():
                    ordinal += 1
                    suffix = f" ({ordinal})"
                    name = base[: 120 - len(suffix)].rstrip() + suffix
                conn.execute(
                    "INSERT INTO knowledge_collections VALUES (?, ?, ?, ?, ?, ?)",
                    (key, name, name_key(name), "Imported Instagram collection", stamp, stamp),
                )
                created += 1
            mapping[(folder["original_name"], folder["created_at"])] = key
        if mapping:
            for source in conn.execute(
                "SELECT id, payload FROM sources WHERE id LIKE 'instagram-%'"
            ):
                for member in json.loads(source["payload"]).get("collections", []):
                    key = mapping.get((member.get("original_name"), member.get("created_at")))
                    if key is None:
                        continue
                    added = conn.execute(
                        "INSERT INTO collection_members VALUES (?, 'source', ?) ON CONFLICT DO NOTHING",
                        (key, source["id"]),
                    ).rowcount
                    if added:
                        conn.execute(
                            "UPDATE knowledge_collections SET updated_at = ? WHERE id = ?",
                            (stamp, key),
                        )
                        mapped += 1
    return {"collections_created": created, "memberships_added": mapped}


def item_collections(
    conn: sqlite3.Connection | None, kind: str, item_id: str, *, limit=20, offset=0
) -> dict:
    bounds(limit, offset)
    table, item_id = item_table(kind, item_id)
    if (
        conn is None
        or (
            kind == "resource"
            and not organized(conn)
            and conn.execute("PRAGMA user_version").fetchone()[0] < 2
        )
        or not conn.execute(f"SELECT 1 FROM {table} WHERE id = ?", (item_id,)).fetchone()
    ):
        if (
            not organized(conn)
            or not conn.execute(
                "SELECT 1 FROM collection_members WHERE kind = ? AND item_id = ?", (kind, item_id)
            ).fetchone()
        ):
            raise RequestError("No source or resource matches that ID.", "not_found")
    if not organized(conn):
        return {"collections": [], "page": pagination(limit, offset, 0, 0)}
    condition = " FROM collection_members WHERE kind = ? AND item_id = ?"
    params = kind, item_id
    total = conn.execute("SELECT count(*)" + condition, params).fetchone()[0]
    entries = [
        dict(row)
        for row in conn.execute(
            COUNTS
            + f" WHERE c.id IN (SELECT collection_id{condition}) ORDER BY c.name_key LIMIT ? OFFSET ?",
            (*params, limit, offset),
        )
    ]
    return {"collections": entries, "page": pagination(limit, offset, total, len(entries))}


def item_table(kind: str, item_id: str) -> tuple[str, str]:
    if kind not in {"source", "resource"}:
        raise RequestError("Use a source or resource membership.")
    return ("sources" if kind == "source" else "resources"), text(item_id, 160, required=True)


def change_members(conn: sqlite3.Connection, identity: str, items, *, add: bool) -> dict:
    entries = list(dict.fromkeys(items))
    if not 1 <= len(entries) <= MAX_MEMBERS:
        raise RequestError(f"Supply 1 to {MAX_MEMBERS} distinct members.")
    changed = 0
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        key = resolve(conn, identity)
        for kind, item in entries:
            table, item = item_table(kind, item)
            if add:
                if not conn.execute(f"SELECT 1 FROM {table} WHERE id = ?", (item,)).fetchone():
                    raise RequestError("No source or resource matches a supplied ID.", "not_found")
                changed += conn.execute(
                    "INSERT INTO collection_members VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                    (key, kind, item),
                ).rowcount
            else:
                changed += conn.execute(
                    "DELETE FROM collection_members WHERE collection_id = ? AND kind = ? AND item_id = ?",
                    (key, kind, item),
                ).rowcount
        if changed:
            conn.execute(
                "UPDATE knowledge_collections SET updated_at = ? WHERE id = ?", (now(), key)
            )
    return {"collection": collection(conn, key), "changed": changed}


def preview_delete(conn: sqlite3.Connection | None, identity: str) -> dict:
    return {"collection": collection(conn, identity), "deleted": False}


def deletion_state(conn: sqlite3.Connection, identity: str, maximum: int) -> tuple[dict, str]:
    current = collection(conn, identity)
    rows = conn.execute(
        "SELECT kind, item_id FROM collection_members WHERE collection_id = ? "
        "ORDER BY kind, item_id LIMIT ?",
        (current["id"], maximum + 1),
    ).fetchall()
    if len(rows) > maximum:
        raise RequestError(
            "The collection exceeds the authorized deletion limit.", "operation_limit_exceeded"
        )
    snapshot = json.dumps([current, [tuple(row) for row in rows]], sort_keys=True)
    return current, hashlib.sha256(snapshot.encode("utf-8")).hexdigest()


def delete(
    conn: sqlite3.Connection, identity: str, *, expected: str | None = None, maximum: int = 200
) -> dict:
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if expected is None:
            current = collection(conn, identity)
        else:
            current, revision = deletion_state(conn, identity, maximum)
            if revision != expected:
                raise RequestError(
                    "The collection changed. Request a new preview.", "approval_stale"
                )
        conn.execute("DELETE FROM collection_members WHERE collection_id = ?", (current["id"],))
        conn.execute("DELETE FROM knowledge_collections WHERE id = ?", (current["id"],))
    return {"collection": current, "deleted": True}
