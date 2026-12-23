"""Register resources that sources mention, link, withhold or provide."""

import hashlib
import json
import re
import sqlite3
from urllib.parse import urlsplit

from akb.errors import AKBError
from akb.intelligence.candidates import UNNAMED, resource_name
from akb.records import assessment_sql, decisions, indexed_status
from akb.storage import json_text, now, storable, upgraded

TYPES = (
    "prompt",
    "skill",
    "mcp-server",
    "repository",
    "library",
    "framework",
    "tool",
    "template",
    "documentation",
    "design-resource",
    "other",
)
AVAILABILITY = ("included", "visible-link", "local", "gated", "missing", "referenced")
NAMED_TYPES = {
    "prompt": "prompt",
    "skill": "skill",
    "template": "template",
    "repository": "repository",
    "tool": "tool",
    "guide": "documentation",
    "checklist": "documentation",
    "playbook": "documentation",
    "cheat sheet": "documentation",
    "cheatsheet": "documentation",
    "tutorial": "documentation",
    "course": "documentation",
    "mcp server": "mcp-server",
}
FRAMEWORKS = {"swiftui", "react native", "react", "expo", "flutter", "tailwind"}
FORGES = {"github.com", "gitlab.com", "codeberg.org"}
PACKAGE_HOSTS = {"pypi.org", "npmjs.com", "www.npmjs.com", "crates.io"}
# A source can discuss an artifact that it never shows. Only its own wording counts as support.
WITHHELD = {"prompt": re.compile(r"\bprompts?\b", re.I)}


def canonical_url(url: str) -> str:
    """Normalize only the parts that cannot change which page a URL names."""
    parsed = urlsplit(url)
    scheme, host = parsed.scheme.lower(), (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError:
        return url
    path = parsed.path or "/"
    segments = path.strip("/").split("/")
    forge = host.removeprefix("www.")
    if port and port != {"http": 80, "https": 443}.get(scheme):
        host = f"{host}:{port}"
    elif forge in FORGES and len(segments) == 2 and not parsed.query:
        # Forges treat owner and repository names as case-insensitive.
        owner, name = (segment.casefold() for segment in segments)
        return f"https://{forge}/{owner}/{name.removesuffix('.git')}"
    query = f"?{parsed.query}" if parsed.query else ""
    fragment = f"#{parsed.fragment}" if parsed.fragment else ""
    return f"{scheme}://{host}{path}{query}{fragment}"


def resource_id(*identity: str) -> str:
    value = "\0".join(identity).encode("utf-8", "backslashreplace")
    return f"res-{hashlib.sha256(value).hexdigest()[:20]}"


def url_type(url: str) -> str:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if host.removeprefix("www.") in FORGES and len(parsed.path.strip("/").split("/")) >= 2:
        return "repository"
    if host in PACKAGE_HOSTS:
        return "library"
    if host.startswith("docs."):
        return "documentation"
    if host in {"figma.com", "www.figma.com"}:
        return "design-resource"
    return "other"


def entity(identity: tuple[str, ...], kind: str, name: str, availability: str, **fields) -> dict:
    return {
        "id": resource_id(*identity),
        "type": kind,
        "name": storable(name),
        "availability": availability,
        "url": "",
        "access": "",
        "keyword": "",
        "evidence": [],
        **fields,
    }


def linked_resource(url: str, evidence: list[dict]) -> dict:
    parsed = urlsplit(url)
    kind = url_type(url)
    path = parsed.path.strip("/").removesuffix(".git")
    name = path if kind == "repository" else f"{parsed.hostname}/{path}".rstrip("/")
    return entity(
        ("url", canonical_url(url)),
        kind,
        name[:200],
        "visible-link",
        url=url,
        access="literal-url",
        evidence=evidence,
    )


def classify(name: str, references: list[dict], evidence: dict | None = None) -> tuple[str, str]:
    """Return the type and name of a withheld resource from the wording that offers it.

    Only stored source text decides. Wording that names several kinds of artifact changes nothing.
    """
    texts = {item["id"]: item["raw"] for item in (evidence or {}).get("text", [])}
    names = set()
    for ref in references:
        quote = ref.get("quote")
        if not quote and ref.get("length"):
            quote = texts.get(ref["evidence_id"], "")[ref["offset"] :][: ref["length"]]
        if quote:
            names.add(resource_name(quote))
    if len(names) > 1:
        names.discard(UNNAMED)
    if len(names) == 1:
        name = names.pop()
    return NAMED_TYPES.get(name.casefold(), "other"), name


def found_resources(record: dict, evidence: dict | None) -> list[dict]:
    """Derive registry entries from one validated record."""
    source = record["source_id"]
    knowledge = record["knowledge"]
    found: list[dict] = []
    # Types under the recorded names, so that a better classification retires no earlier entry.
    recorded = set()
    imported = record.get("imported")
    if imported and imported["type"] and imported["kind"] != "url":
        found.append(
            entity(
                ("import", source),
                imported["type"],
                record["title"],
                "local",
                access="user-supplied",
                evidence=[{"evidence_id": "imported-file"}],
            )
        )
    for item in knowledge.get("resources", []):
        refs = item.get("references") or [
            {
                "evidence_id": item["evidence_id"],
                "offset": item.get("offset", 0),
                "length": len(item["quote"]),
            }
        ]
        quoted = [{**refs[0], "quote": item["quote"]}, *refs[1:]]
        if item.get("url"):
            entry = linked_resource(item["url"], quoted)
            if imported and imported["kind"] == "url" and item["url"] == record["source_url"]:
                entry["type"] = imported["type"] or entry["type"]
                entry["name"] = imported["title"] or entry["name"]
                entry["access"] = "user-supplied"
            found.append(entry)
            continue
        name = item["name"]
        kind = NAMED_TYPES.get(name.casefold(), "other")
        access = item["availability"].replace("_", "-")
        keyword = item.get("keyword", "")
        # The recorded name keeps the ID stable when a later version classifies the wording better.
        identity = ("gated", source, kind, access, keyword.casefold())
        recorded.add(kind)
        kind, name = classify(name, quoted, evidence)
        found.append(
            entity(
                identity,
                kind,
                name,
                "gated",
                access=access,
                keyword=keyword,
                evidence=quoted,
            )
        )
    for item in knowledge.get("prompts", []):
        digest = hashlib.sha256(item["quote"].encode("utf-8", "backslashreplace")).hexdigest()
        reference = {key: item[key] for key in ("evidence_id", "offset", "length", "quote")}
        found.append(
            entity(
                ("prompt", digest),
                "prompt",
                f"Prompt from {record['title']}"[:200],
                "included",
                access="source-text",
                evidence=[reference],
            )
        )
    for item in record.get("candidates", []):
        if item["kind"] == "tool" and item["status"] == "confirmed_source":
            name = item["text"].casefold()
            found.append(
                entity(
                    ("name", name),
                    "framework" if name in FRAMEWORKS else "tool",
                    item["text"],
                    "referenced",
                    access="mentioned",
                    evidence=[{**ref, "quote": item["text"]} for ref in item["references"][:8]],
                )
            )
    recorded.update(item["type"] for item in found if item["availability"] != "gated")
    for kind, pattern in WITHHELD.items():
        if kind in knowledge.get("missing", []) and kind not in recorded:
            if quote := mention(evidence, pattern):
                found.append(
                    entity(
                        ("missing", source, kind),
                        kind,
                        kind,
                        "missing",
                        access="not-provided",
                        evidence=[quote],
                    )
                )
    unique: dict[str, dict] = {}
    for item in found:
        unique.setdefault(item["id"], item)
    return list(unique.values())


def mention(evidence: dict | None, pattern: re.Pattern) -> dict | None:
    for item in (evidence or {}).get("text", []):
        if item["kind"] not in {"caption", "speech_group"}:
            continue
        for line in re.finditer(r"[^\r\n]+", item["raw"]):
            if pattern.search(line.group()):
                return {
                    "evidence_id": item["id"],
                    "offset": line.start(),
                    "length": len(line.group()),
                    "quote": line.group(),
                }
    return None


def register(conn: sqlite3.Connection, record: dict, evidence: dict | None = None) -> int:
    """Synchronize the registry with one record. Repeating this changes nothing."""
    source = record["source_id"]
    found = found_resources(record, evidence)
    stamp = now()
    with conn:
        known = {
            row["resource_id"]: row
            for row in conn.execute(
                "SELECT x.*, r.type, r.name, r.availability FROM resource_references x "
                "JOIN resources r ON r.id = x.resource_id WHERE source_id = ?",
                (source,),
            )
        }
        found_ids = {item["id"] for item in found}
        kept = set()
        for item in found:
            if item["availability"] == "gated" and item["id"] not in known:
                # A repeated extraction can recover or lose the keyword of the same invitation, and
                # a newer version can classify it better. The same quoted line is the same offer.
                free = {
                    key: row
                    for key, row in known.items()
                    if row["availability"] == "gated"
                    and row["access"] == item["access"]
                    and key not in found_ids | kept
                }
                places = {(ref["evidence_id"], ref.get("offset")) for ref in item["evidence"]}
                twins = [
                    key
                    for key, row in free.items()
                    if (
                        not (row["keyword"] and item["keyword"])
                        or row["keyword"].casefold() == item["keyword"].casefold()
                    )
                    and any(
                        (ref["evidence_id"], ref.get("offset")) in places
                        for ref in json.loads(row["evidence"])
                    )
                ] or [
                    key
                    for key, row in free.items()
                    if row["type"] == item["type"] and not (row["keyword"] and item["keyword"])
                ]
                if len(twins) == 1:
                    item["id"] = twins[0]
                    item["keyword"] = item["keyword"] or known[twins[0]]["keyword"]
            kept.add(item["id"])
            synchronize(conn, item, known.get(item["id"]), source, stamp)
        for key in known.keys() - kept:
            retire(conn, key, source)
    return len(found)


def synchronize(
    conn: sqlite3.Connection, item: dict, old: sqlite3.Row | None, source: str, stamp: str
) -> None:
    key = item["id"]
    stored = conn.execute("SELECT * FROM resources WHERE id = ?", (key,)).fetchone()
    detected = {name: item[name] for name in ("type", "name", "url", "availability")}
    if stored is None:
        conn.execute(
            "INSERT INTO resources(id, type, name, url, availability, acquisition, created_at, "
            "updated_at) VALUES (:id, :type, :name, :url, :availability, :acquisition, :at, :at)",
            {
                **detected,
                "id": key,
                "acquisition": "acquired" if item["availability"] == "local" else "not-acquired",
                "at": stamp,
            },
        )
    elif item["access"] == "user-supplied" and any(
        stored[name] != detected[name] for name in ("type", "name")
    ):
        # Metadata that the user typed is more specific than a name taken from a URL.
        conn.execute(
            "UPDATE resources SET type = ?, name = ?, updated_at = ? WHERE id = ?",
            (item["type"], item["name"], stamp, key),
        )
    elif item["availability"] == "gated" == stored["availability"] and any(
        stored[name] != detected[name] for name in ("type", "name")
    ):
        # Detected values only. The user's own corrections are stored apart and still win.
        conn.execute(
            "UPDATE resources SET type = ?, name = ?, updated_at = ? WHERE id = ?",
            (item["type"], item["name"], stamp, key),
        )
    values = (item["access"], item["keyword"], item["url"], json_text(item["evidence"]))
    if old is None:
        conn.execute(
            "INSERT INTO resource_references(access, keyword, url, evidence, resource_id, "
            "source_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (*values, key, source, stamp),
        )
    elif (*values, 1) != tuple(
        old[name] for name in ("access", "keyword", "url", "evidence", "current")
    ):
        conn.execute(
            "UPDATE resource_references SET access = ?, keyword = ?, url = ?, evidence = ?, "
            "current = 1 WHERE resource_id = ? AND source_id = ?",
            (*values, key, source),
        )


def reclassifications(conn: sqlite3.Connection | None, load_evidence) -> list[dict]:
    """List withheld resources whose stored wording supports another type than the recorded one.

    load_evidence returns the stored evidence of one source, or None. Nothing is changed here.
    """
    if conn is None or not upgraded(conn):
        return []
    changes = []
    rows = conn.execute(
        "SELECT r.id, r.type, r.name, r.user_fields, x.source_id, x.evidence FROM resources r "
        "JOIN resource_references x ON x.resource_id = r.id "
        "WHERE r.availability = 'gated' AND x.current = 1 ORDER BY r.id"
    )
    for row in rows.fetchall():
        references = json.loads(row["evidence"])
        partial = any(not ref.get("quote") for ref in references)
        evidence = load_evidence(row["source_id"]) if partial else None
        kind, name = classify(row["name"], references, evidence)
        if (kind, name) != (row["type"], row["name"]):
            changes.append(
                {
                    "resource_id": row["id"],
                    "source_id": row["source_id"],
                    "from": row["type"],
                    "to": kind,
                    "from_name": row["name"],
                    "to_name": name,
                    "corrected_by_user": "type" in json.loads(row["user_fields"]),
                }
            )
    return changes


def reclassify(conn: sqlite3.Connection, changes: list[dict]) -> None:
    """Store detected types and names. IDs, references, attachments and corrections stay."""
    stamp = now()
    with conn:
        conn.executemany(
            "UPDATE resources SET type = :to, name = :to_name, updated_at = :stamp "
            "WHERE id = :resource_id AND availability = 'gated' AND type = :from",
            [{**item, "stamp": stamp} for item in changes],
        )


def retire(conn: sqlite3.Connection, key: str, source: str) -> None:
    """Drop a reference the source no longer supports, unless the user added something to it."""
    row = conn.execute("SELECT * FROM resources WHERE id = ?", (key,)).fetchone()
    touched = (
        row["user_fields"] != "{}"
        or row["verification"] != "unverified"
        or row["acquisition"] != "not-acquired"
        or conn.execute("SELECT 1 FROM attachments WHERE resource_id = ?", (key,)).fetchone()
    )
    pair = (key, source)
    if touched:
        conn.execute(
            "UPDATE resource_references SET current = 0 WHERE resource_id = ? AND source_id = ?",
            pair,
        )
        return
    conn.execute("DELETE FROM resource_references WHERE resource_id = ? AND source_id = ?", pair)
    conn.execute(
        "DELETE FROM resources WHERE id = ? AND id NOT IN "
        "(SELECT resource_id FROM resource_references)",
        (key,),
    )


def view(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    """Combine detected fields with the user's corrections."""
    item = {key: row[key] for key in row.keys() if key != "user_fields"}
    corrections = json.loads(row["user_fields"])
    item["detected"] = {key: item[key] for key in corrections}
    item.update(corrections)
    item["references"] = [
        {**dict(ref), "evidence": json.loads(ref["evidence"])}
        for ref in conn.execute(
            "SELECT * FROM resource_references WHERE resource_id = ? ORDER BY created_at, source_id",
            (item["id"],),
        )
    ]
    item["attachments"] = [
        dict(found)
        for found in conn.execute(
            "SELECT * FROM attachments WHERE resource_id = ? ORDER BY added_at, id", (item["id"],)
        )
    ]
    return item


def unresolved(item: dict) -> bool:
    return item["availability"] in {"gated", "missing"} and item["acquisition"] != "acquired"


def irrelevant(item: dict, hidden: set[str]) -> bool:
    """Report whether only irrelevant sources mention a resource that the user never completed."""
    sources = {ref["source_id"] for ref in item["references"]}
    return bool(sources) and sources <= hidden and not item["attachments"]


def listing(
    conn: sqlite3.Connection | None,
    *,
    missing: bool = False,
    kind: str | None = None,
    source: str | None = None,
) -> list[dict]:
    if conn is None or not upgraded(conn):
        return []
    chosen = decisions(conn)
    fields, joins = assessment_sql(conn, "r.source_id")
    # Sources judged irrelevant keep their registry rows but stop asking for attention.
    hidden = {
        row["source_id"]
        for row in conn.execute(
            f"SELECT r.source_id, r.status, r.automated, {fields} FROM records r {joins}"
        )
        if indexed_status(row, chosen.get(row["source_id"])) == "irrelevant"
    }
    result = []
    rows = conn.execute(
        "SELECT * FROM resources WHERE ? IS NULL OR id IN "
        "(SELECT resource_id FROM resource_references WHERE source_id = ?) "
        "ORDER BY type, name COLLATE NOCASE, id",
        (source, source),
    )
    for row in rows:
        item = view(conn, row)
        if (
            (missing and not unresolved(item))
            or (kind and item["type"] != kind)
            or (not source and irrelevant(item, hidden))
        ):
            continue
        result.append(item)
    return result


def resource(conn: sqlite3.Connection | None, key: str) -> dict:
    row = None
    if conn is not None and upgraded(conn):
        row = conn.execute("SELECT * FROM resources WHERE id = ?", (key,)).fetchone()
    if row is None:
        raise AKBError("No registered resource matches that ID.")
    return view(conn, row)


def correct(conn: sqlite3.Connection, key: str, changes: dict) -> bool:
    """Store the user's corrections beside the detected values."""
    resource(conn, key)
    row = conn.execute("SELECT * FROM resources WHERE id = ?", (key,)).fetchone()
    fields = json.loads(row["user_fields"])
    for name in ("name", "type", "availability"):
        if value := changes.get(name):
            if value in {"detected", row[name]}:
                fields.pop(name, None)
            else:
                fields[name] = value
    values = {
        "user_fields": json_text(fields),
        "verification": changes.get("verification") or row["verification"],
        "acquisition": changes.get("acquisition") or row["acquisition"],
    }
    if all(row[name] == value for name, value in values.items()):
        return False
    with conn:
        conn.execute(
            "UPDATE resources SET user_fields = :user_fields, verification = :verification, "
            "acquisition = :acquisition, updated_at = :stamp WHERE id = :id",
            {**values, "stamp": now(), "id": key},
        )
    return True


def attach(
    conn: sqlite3.Connection,
    key: str,
    kind: str,
    value: str,
    *,
    method: str,
    filename: str = "",
    digest: str = "",
    description: str = "",
) -> bool:
    """Link acquired material without changing what the source said about the resource."""
    item = resource(conn, key)
    identifier = "att-" + hashlib.sha256(f"{key}\0{value}".encode()).hexdigest()[:20]
    with conn:
        created = conn.execute(
            "INSERT OR IGNORE INTO attachments(id, resource_id, kind, value, filename, sha256, "
            "method, description, added_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (identifier, key, kind, value, filename, digest, method, description, now()),
        ).rowcount
        if created and item["acquisition"] != "acquired":
            conn.execute(
                "UPDATE resources SET acquisition = ?, updated_at = ? WHERE id = ?",
                ("acquired" if kind == "file" else "link-supplied", now(), key),
            )
    return bool(created)


def detach(conn: sqlite3.Connection, identifier: str) -> str:
    """Unlink an attachment. The stored file stays in the library."""
    row = conn.execute("SELECT * FROM attachments WHERE id = ?", (identifier,)).fetchone()
    if row is None:
        raise AKBError("No attachment matches that ID.")
    key = row["resource_id"]
    with conn:
        conn.execute("DELETE FROM attachments WHERE id = ?", (identifier,))
        kinds = {
            other["kind"]
            for other in conn.execute("SELECT kind FROM attachments WHERE resource_id = ?", (key,))
        }
        detected = conn.execute(
            "SELECT availability FROM resources WHERE id = ?", (key,)
        ).fetchone()["availability"]
        state = "link-supplied" if kinds else "not-acquired"
        if "file" in kinds or detected == "local":
            state = "acquired"
        conn.execute(
            "UPDATE resources SET acquisition = ?, updated_at = ? WHERE id = ?", (state, now(), key)
        )
    return key
