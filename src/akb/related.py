"""Find knowledge that belongs together, and say why.

Every reason is something that the reader can check: a shared resource, shared tags, shared words
or a similar meaning. The last one uses stored vectors only, so this module never runs a model.
"""

import math
import sqlite3

from akb import retrieval, semantic
from akb import search as index
from akb.config import Config
from akb.errors import RequestError
from akb.records import decisions

POOL = 50
# A shared link or prompt says more than shared wording.
SHARES = {"resource": 1.5, "source": 1.0, "meaning": 1.0, "tags": 0.7, "words": 0.7}
# Both entries need this many words in common before wording counts as a reason.
MIN_WORDS = 2
# Any two notes are more alike than a question and its answer, so they need a closer meaning.
MARGIN = 0.2
MAX_VALUES = 5
# Tags are compared on their own, and most entries share a category.
COMPARED = ("title", "summary", "statements")


def document(conn: sqlite3.Connection, key: str) -> sqlite3.Row:
    """Find the search entry of a source or resource. A registered import shares its resource's."""
    row = conn.execute(
        "SELECT * FROM documents WHERE entry_id = ? OR entry_id IN ("
        "SELECT resource_id FROM resource_references WHERE source_id = ? AND current = 1 "
        "AND access = 'user-supplied') ORDER BY entry_id = ? DESC LIMIT 1",
        (key, key, key),
    ).fetchone()
    if row is None:
        if key.startswith("res-"):
            retrieval.resource_item(conn, key)
        else:
            retrieval.source_row(conn, key)
        raise RequestError("This entry has no searchable knowledge yet.", "not_found")
    return row


def linked(conn: sqlite3.Connection, key: str) -> tuple[set[str], dict, dict]:
    """Return direct neighbors, entries that share a resource and resources of the same source."""
    direct, shared, beside = set(), {}, {}
    if key.startswith("res-"):
        sources = [
            row["source_id"]
            for row in conn.execute(
                "SELECT source_id FROM resource_references WHERE resource_id = ? AND current = 1",
                (key,),
            )
        ]
        direct.update(sources)
        for source in sources:
            for row in conn.execute(
                "SELECT resource_id, title FROM resource_references x LEFT JOIN records r "
                "ON r.source_id = x.source_id WHERE x.source_id = ? AND x.current = 1 "
                "AND resource_id != ?",
                (source, key),
            ):
                beside.setdefault(row["resource_id"], []).append(row["title"] or source)
        return direct, shared, beside
    for row in conn.execute(
        "SELECT mine.resource_id, r.name, r.type, other.source_id FROM resource_references mine "
        "JOIN resources r ON r.id = mine.resource_id LEFT JOIN resource_references other "
        "ON other.resource_id = mine.resource_id AND other.current = 1 AND other.source_id != ? "
        "WHERE mine.source_id = ? AND mine.current = 1 ORDER BY r.name, other.source_id",
        (key, key),
    ):
        direct.add(row["resource_id"])
        if row["source_id"]:
            shared.setdefault(row["source_id"], []).append(row["name"])
    return direct, shared, beside


def tags(conn: sqlite3.Connection, document_id: int, allowed: dict[str, int]) -> dict:
    """Compare tags. A tag that most entries carry says nothing."""
    total = max(len(allowed), 1)
    scores: dict[str, float] = {}
    found: dict[str, list[str]] = {}
    for tag in conn.execute(
        "SELECT value FROM document_facets WHERE document = ? AND name = 'tag' ORDER BY value",
        (document_id,),
    ).fetchall():
        holders = [
            row["entry_id"]
            for row in conn.execute(
                "SELECT d.entry_id FROM document_facets f JOIN documents d ON d.id = f.document "
                "WHERE f.name = 'tag' AND f.value = ? AND d.active = 1",
                (tag["value"],),
            )
        ]
        if len(holders) > max(total / 2, 10):
            continue
        for key in holders:
            if key in allowed:
                scores[key] = scores.get(key, 0.0) + math.log(1 + total / len(holders))
                found.setdefault(key, []).append(tag["value"])
    best = sorted(scores, key=lambda key: (-scores[key], key))[:POOL]
    return {key: found[key] for key in best}


def vocabulary(conn: sqlite3.Connection, document_id: int) -> dict[str, str]:
    """Return the telling words of an entry by a rough stem, in reading order."""
    row = conn.execute(
        f"SELECT {', '.join(COMPARED)} FROM {index.TABLE} WHERE rowid = ?", (document_id,)
    ).fetchone()
    words: dict[str, str] = {}
    for text in row or ():
        for word in index.WORD.findall(text.casefold()):
            if len(word) > 3 and word not in index.COMMON and not word.isdigit():
                words.setdefault(word.removesuffix("s"), word)
    return words


def wording(
    conn: sqlite3.Connection, document_id: int, filters: index.Filters, allowed: dict[str, int]
) -> dict:
    own = vocabulary(conn, document_id)
    chosen = list(own.values())[: index.MAX_WORDS]
    if not chosen:
        return {}
    expression = " OR ".join(index.quoted(word) for word in chosen)
    query = index.Query(tuple(chosen), expression, expression)
    found = {}
    for row in index.ranked(conn, query, filters, POOL + 1, 0).rows:
        if row["entry_id"] in allowed:
            other = vocabulary(conn, row["id"])
            common = [own[stem] for stem in own if stem in other]
            if len(common) >= MIN_WORDS:
                found[row["entry_id"]] = common
    return found


def meaning(
    conn: sqlite3.Connection, config: Config, entry: str, filters: index.Filters
) -> dict[str, semantic.Near]:
    """Compare the average of the stored vectors of one entry with the passages of others."""
    if semantic.state(conn, config)["state"] not in {"ready", "waiting"}:
        return {}
    rows = [
        semantic.unpack(row["vector"])
        for row in conn.execute(
            "SELECT vector FROM semantic_passages WHERE entry_id = ? AND vector IS NOT NULL",
            (entry,),
        )
    ]
    total = [sum(values) for values in zip(*rows, strict=True)]
    if not any(total):
        return {}
    where, values = index.scope(conn, filters)
    near = semantic.nearest(
        conn,
        config,
        semantic.unit(total),
        f"{where} AND d.entry_id != ?",
        [*values, entry],
        floor=config.search.min_similarity + MARGIN,
    )
    return {item.entry_id: item for item in near}


def related(
    conn: sqlite3.Connection | None,
    config: Config,
    key: str,
    filters: index.Filters | None = None,
    *,
    limit: int | None = None,
    offset: int = 0,
) -> dict:
    """List entries related to a source or resource, with the reasons for each."""
    filters = filters or index.Filters()
    limit = config.search.results if limit is None else limit
    retrieval.bounds(limit, offset)
    conn = index.require(conn)
    own = document(conn, key)
    direct, shared, beside = linked(conn, key)
    if own["entry_id"] != key:
        # An import and its resource are one entry, so both contribute their links.
        more, also, others = linked(conn, own["entry_id"])
        direct, shared, beside = direct | more, {**also, **shared}, {**others, **beside}
    where, values = index.scope(conn, filters)
    allowed = {
        row["entry_id"]: row["id"]
        for row in conn.execute(f"SELECT d.id, d.entry_id FROM documents d WHERE {where}", values)
        if row["entry_id"] not in {own["entry_id"], key} | direct
    }
    near = {
        name: item
        for name, item in meaning(conn, config, own["entry_id"], filters).items()
        if name in allowed
    }
    signals = {
        "resource": {name: found for name, found in shared.items() if name in allowed},
        "source": {name: found for name, found in beside.items() if name in allowed},
        "meaning": {name: [] for name in near},
        "tags": tags(conn, own["id"], allowed),
        "words": wording(conn, own["id"], filters, allowed),
    }
    for name in ("resource", "source"):
        ranked = sorted(signals[name], key=lambda item: (-len(signals[name][item]), item))
        signals[name] = {item: signals[name][item] for item in ranked[:POOL]}
    scores = semantic.fuse((SHARES[name], found) for name, found in signals.items())
    order = sorted(scores, key=lambda name: (-scores[name], name))
    page = order[offset : offset + limit]
    chosen = decisions(conn)
    results = []
    for name in page:
        item = near.get(name)
        hit = index.Hit(
            name,
            "resource" if name.startswith("res-") else "knowledge",
            item.field if item else None,
            item.text if item else "",
            (),
        )
        results.append(
            {
                **retrieval.result(conn, config, hit, chosen),
                "reasons": [
                    {
                        "kind": kind,
                        "values": list(dict.fromkeys(found[name]))[:MAX_VALUES],
                    }
                    for kind, found in signals.items()
                    if name in found
                ],
            }
        )
    waiting = index.pending(conn)
    return {
        "id": key,
        "entry_id": own["entry_id"],
        "page": retrieval.page(len(order), limit, offset, len(results)),
        "notes": [f"{waiting} changed entries are left out until you run akb sync."]
        if waiting
        else [],
        "results": results,
    }
