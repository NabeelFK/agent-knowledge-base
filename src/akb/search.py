"""Keep a derived SQLite FTS5 index of knowledge and resources, and query it."""

import json
import re
import sqlite3
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone

from akb.collections import resolve
from akb.config import Config
from akb.errors import AKBError, RequestError
from akb.paths import managed_file, source_platform
from akb.records import (
    assessment_sql,
    current_record,
    decisions,
    indexed_status,
    job_path,
    public_status,
    relevance,
)
from akb.resources import irrelevant, unresolved, view

# The order is also the order in which a matching excerpt is chosen.
COLUMNS = (
    "title",
    "summary",
    "statements",
    "technical",
    "content",
    "quotation",
    "unverified",
    "labels",
    "metadata",
    "terms",
)
# Each group gets its own BM25 score, which levels off as a word repeats. A long or repetitive
# text can therefore never collect more than its group allows.
RANKING = (
    (3.0, {"title": 10.0}),
    (2.0, {"labels": 5.0}),
    (
        1.0,
        {
            "summary": 2.0,
            "statements": 1.6,
            "technical": 1.2,
            "terms": 1.2,
            "content": 0.8,
            "metadata": 0.4,
            "quotation": 0.4,
            "unverified": 0.1,
        },
    ),
)
TABLE = "search_text"
CREATE = (
    f"CREATE VIRTUAL TABLE IF NOT EXISTS {TABLE} USING fts5({', '.join(COLUMNS)}, "
    "tokenize = 'porter unicode61 remove_diacritics 2')"
)
RANK = " + ".join(
    f"{share} * bm25({TABLE}, {', '.join(str(weights.get(name, 0.0)) for name in COLUMNS)})"
    for share, weights in RANKING
)
BATCH = 200
MAX_LIMIT = 100
MAX_OFFSET = 100_000
MAX_QUERY = 500
MAX_WORDS = 32
OPEN, CLOSE = "\x02", "\x03"
CONTROL = re.compile(r"[\x00-\x1f\x7f]+")
SYMBOLS = {"++": "plusplus", "#": "sharp"}
SYMBOL_NAME = re.compile(r"(?<![^\W_])([A-Za-z])(\+\+|#)(?![^\W_])")
DOT_NET = re.compile(r"(?<![^\W_])\.net(?![^\W_])", re.I)
JOINED = re.compile(r"(?<![^\W_])[^\W_]+(?:[.\-][^\W_]+){1,3}(?![^\W_])")
CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
WORD = re.compile(r"[^\W_]+")
# These scripts are written without spaces, so FTS5 would treat a whole sentence as one word.
UNSPACED = re.compile(r"[぀-ヿ㐀-䶿一-鿿豈-﫿]+")
# Separates derived phrases, so that the end of one and the start of the next never match.
BREAK = " akbbreak "
COMMON = frozenset(
    "a an and are as at be by do does for from how i in is it my of on or that the to was what "
    "when where which with".split()
)
UNAVAILABLE = (
    "This Python uses an SQLite build without FTS5, so search is unavailable. Other commands "
    "still work. Use a Python build with FTS5, such as the python.org installers, then run akb "
    "sync."
)


def available(conn: sqlite3.Connection) -> bool:
    return bool(
        conn.execute("SELECT 1 FROM pragma_module_list WHERE name = 'fts5' LIMIT 1").fetchone()
    )


def created(conn: sqlite3.Connection) -> bool:
    return bool(conn.execute("SELECT 1 FROM sqlite_schema WHERE name = ?", (TABLE,)).fetchone())


def clean(text: object) -> str:
    """Normalize text for indexing. Control characters never reach the index."""
    value = unicodedata.normalize("NFC", str(text))
    value = value.encode("utf-8", "replace").decode("utf-8")
    return " ".join(CONTROL.sub(" ", value).split())


def variants(text: str) -> list[str]:
    """Spell technical names in the ways that a plain word tokenizer would miss."""
    found = [f"{name[1]}{SYMBOLS[name[2]]}" for name in SYMBOL_NAME.finditer(text)]
    found.extend("dotnet" for _ in DOT_NET.finditer(text))
    found.extend(re.sub(r"[.\-]", "", name.group()) for name in JOINED.finditer(text))
    for word in WORD.finditer(text):
        parts = CAMEL.split(word.group())
        if 1 < len(parts) <= 6:
            found.append(" ".join(parts))
    found.extend(" ".join(run.group()) for run in UNSPACED.finditer(text))
    return list(dict.fromkeys(found))


@dataclass
class Entry:
    """The searchable form of one knowledge record or resource."""

    kind: str
    active: bool
    completed: bool = False
    text: dict[str, list[str]] = field(default_factory=dict)
    facets: set[tuple[str, str]] = field(default_factory=set)
    # Retained frames with the unverified description of each.
    frames: list[tuple[str, str]] = field(default_factory=list)

    def add(self, column: str, *values: object) -> None:
        """Add text once. Repetition would otherwise raise the rank of an entry."""
        stored = self.text.setdefault(column, [])
        known = {value.casefold() for value in stored}
        for item in values:
            value = clean(item) if item else ""
            if value and value.casefold() not in known:
                known.add(value.casefold())
                stored.append(value)

    def mark(self, name: str, *values: object) -> None:
        self.facets.update((name, facet(value)) for value in values if value and facet(value))

    def columns(self) -> list[str]:
        self.text["terms"] = variants(
            " \n ".join(value for values in self.text.values() for value in values)
        )
        return [(BREAK if name == "terms" else " · ").join(self.text.get(name, []))
                for name in COLUMNS]  # fmt: skip


def facet(value: object) -> str:
    return clean(value).casefold()


def saved_on(post: dict) -> str | None:
    """Return the UTC day on which the user saved or imported a source, if it is known."""
    stamp = post.get("saved_at")
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
        try:
            return datetime.fromtimestamp(stamp, timezone.utc).date().isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    added = [item["added_at"] for item in post.get("provenance", []) if item.get("added_at")]
    return min(added)[:10] if added else None


def creator_names(post: dict) -> list[str]:
    creator = post.get("creator") or {}
    if isinstance(creator, str):
        # Sources added by URL store one plain name.
        return [creator]
    return list(
        dict.fromkeys(
            name for key in ("display_name", "username", "name") for name in creator.get(key) or []
        )
    )


def describe_source(entry: Entry, post: dict, row: sqlite3.Row, decision: dict | None) -> None:
    """Add the filters that a source contributes to its own entry and to its resources."""
    entry.mark("platform", source_platform(post) or "unknown")
    entry.mark("source_type", post["kind"])
    entry.mark("category", row["category"])
    entry.mark("tag", *json.loads(row["tags"]))
    entry.mark("creator", *creator_names(post))
    entry.mark("status", public_status(indexed_status(row, decision)))
    entry.mark("relevance", relevance(row["source_id"], row, decision)["effective"])
    entry.mark("date", saved_on(post))


def describe_knowledge(entry: Entry, post: dict, row: sqlite3.Row, record: dict) -> None:
    """Add the text of one record. Raw transcripts and OCR lines stay in the evidence file."""
    knowledge = record["knowledge"]
    entry.add("title", record.get("title") or row["title"])
    entry.add("labels", *record.get("tags", []), row["category"], row["topic"])

    def wording(*fields: str) -> list[str]:
        return [
            value
            for name in fields
            for item in knowledge.get(name, [])
            for value in ((item.get("context") or {}).get("display"), item.get("display"))
        ]

    written = knowledge.get("synthesis") or {}

    def synthesized(*fields: str) -> list[str]:
        return [entry["text"] for name in fields for entry in written.get(name) or []]

    overview = written.get("overview") or {}
    entry.add("summary", overview.get("text"), *synthesized("takeaways"), *wording("summary"))
    entry.add("statements", *synthesized("applications"))
    # AKB's own suggestions are not source content, so they rank lowest.
    entry.add("unverified", *synthesized("suggestions"))
    entry.add("statements", *wording("recommendations", "concepts", "claims", "technical_list"))
    for name in ("prompts", "code"):
        entry.add("technical", *(item["quote"] for item in knowledge.get(name, [])))
    entry.add("unverified", *wording("screen_text"))
    entry.add("unverified", *(item["text"] for item in record.get("visual_observations", [])))
    if imported := record.get("imported"):
        entry.add("content", imported["description"], *post["captions_original"])
        entry.add("metadata", (imported["file"] or {}).get("name"))
    else:
        entry.add("quotation", *post["captions"])
    entry.add("metadata", *creator_names(post), post["url"])


def describe_frames(conn: sqlite3.Connection, entry: Entry, key: str, record: dict) -> None:
    """Connect each description to the retained frame that it belongs to."""
    texts: dict[str, list[str]] = {}
    for item in record.get("visual_observations", []):
        texts.setdefault(item["frame_id"], []).append(clean(item["text"]))
    for row in conn.execute(
        "SELECT id, payload FROM visuals WHERE source_id = ? AND selected = 1 ORDER BY seconds, id",
        (key,),
    ):
        if found := texts.get(json.loads(row["payload"]).get("frame_id")):
            entry.frames.append((row["id"], " ".join(found)))


def absorbed(item: dict) -> list[str]:
    """Name the imports that are this resource, so that one thing has one search entry."""
    return [
        ref["source_id"]
        for ref in item["references"]
        if ref["current"] and ref["access"] == "user-supplied"
    ]


def source_parts(conn: sqlite3.Connection, config: Config, key: str) -> tuple | None:
    """Load the stored payload, the index row and the record of one source."""
    row = indexed_source(conn, key)
    if row is None:
        return None
    job = job_path(config, key)
    record = current_record(job) if job.is_dir() else None
    return (json.loads(row["payload"]), row, record)


def indexed_source(conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    fields, joins = assessment_sql(conn)
    return conn.execute(
        f"SELECT r.*, s.payload, {fields} FROM records r JOIN sources s ON s.id = r.source_id "
        f"{joins} WHERE r.source_id = ?",
        (key,),
    ).fetchone()


def knowledge_entry(
    conn: sqlite3.Connection, config: Config, key: str, chosen: dict[str, dict]
) -> Entry | None:
    parts = source_parts(conn, config, key)
    if parts is None or parts[2] is None:
        return None
    if conn.execute(
        "SELECT 1 FROM resource_references WHERE source_id = ? AND current = 1 "
        "AND access = 'user-supplied'",
        (key,),
    ).fetchone():
        return None
    post, row, record = parts
    entry = Entry(
        "knowledge", indexed_status(row, chosen.get(key)) == "complete", row["status"] == "complete"
    )
    entry.mark("kind", "knowledge")
    describe_source(entry, post, row, chosen.get(key))
    describe_knowledge(entry, post, row, record)
    describe_frames(conn, entry, key, record)
    return entry


def resource_entry(
    conn: sqlite3.Connection, config: Config, key: str, chosen: dict[str, dict]
) -> Entry | None:
    found = conn.execute("SELECT * FROM resources WHERE id = ?", (key,)).fetchone()
    if found is None:
        return None
    item = view(conn, found)
    entry = Entry("resource", True)
    entry.mark("kind", "resource")
    for name in ("type", "availability", "acquisition", "verification"):
        entry.mark(name, item[name])
    entry.add("title", item["name"])
    entry.add("labels", item["type"].replace("-", " "))
    if unresolved(item):
        entry.add("labels", item["availability"], "missing")
    entry.add("metadata", item["url"])
    own = set(absorbed(item))
    hidden = set()
    for ref in item["references"]:
        source = ref["source_id"]
        parts = source_parts(conn, config, source) if source in own else None
        if parts is None:
            row = indexed_source(conn, source)
            parts = (json.loads(row["payload"]), row, None) if row is not None else None
        if parts is None:
            hidden.add(source)
            continue
        post, row, record = parts
        decision = chosen.get(source)
        describe_source(entry, post, row, decision)
        if (
            ref["current"]
            and (source in own or not own)
            and row["status"] == "complete"
            and conn.execute("SELECT 1 FROM record_files WHERE source_id = ?", (source,)).fetchone()
        ):
            entry.completed = True
        if indexed_status(row, decision) != "complete":
            hidden.add(source)
        if record is not None:
            entry.mark("kind", "knowledge")
            describe_knowledge(entry, post, row, record)
            describe_frames(conn, entry, source, record)
        else:
            entry.add("metadata", row["title"], *creator_names(post))
        entry.add("metadata", ref["keyword"])
        # A quoted prompt is the resource itself. Any other quote only mentions it.
        column = "technical" if ref["access"] == "source-text" else "quotation"
        quotes = [found.get("quote") for found in ref["evidence"]]
        names = {item["url"], item["name"]}
        entry.add(column, *(quote for quote in quotes if quote and quote not in names))
    for attachment in item["attachments"]:
        entry.add("content", attachment["description"])
        entry.add("metadata", attachment["filename"])
        if attachment["kind"] == "url":
            entry.add("metadata", attachment["value"])
        else:
            entry.add("content", stored_text(config, attachment["value"]))
    # A resource that only unfinished or irrelevant sources mention is not an ordinary result.
    entry.active = not irrelevant(item, hidden)
    return entry


def stored_text(config: Config, stored: str) -> str | None:
    """Read a text file from the library. Images and missing files have no text."""
    path = managed_file(config.workspace, stored)
    from akb.library import TEXT_SUFFIXES

    if not stored.startswith("library/") or path.suffix not in TEXT_SUFFIXES.values():
        return None
    return path.read_bytes().decode("utf-8-sig") if path.is_file() else None


def replace_entry(conn: sqlite3.Connection, key: str, entry: Entry | None) -> None:
    old = conn.execute("SELECT id FROM documents WHERE entry_id = ?", (key,)).fetchone()
    if old is not None:
        conn.execute(f"DELETE FROM {TABLE} WHERE rowid = ?", (old["id"],))
        conn.execute("DELETE FROM document_facets WHERE document = ?", (old["id"],))
        if entry is None:
            conn.execute("DELETE FROM documents WHERE id = ?", (old["id"],))
    if entry is None:
        return
    document = conn.execute(
        "INSERT INTO documents(entry_id, kind, active) VALUES (?, ?, ?) "
        "ON CONFLICT(entry_id) DO UPDATE SET kind = excluded.kind, active = excluded.active "
        "RETURNING id",
        (key, entry.kind, int(entry.active)),
    ).fetchone()["id"]
    conn.execute(
        f"INSERT INTO {TABLE}(rowid, {', '.join(COLUMNS)}) "
        f"VALUES (?, {', '.join('?' * len(COLUMNS))})",
        (document, *entry.columns()),
    )
    conn.executemany(
        "INSERT INTO document_facets(document, name, value) VALUES (?, ?, ?)",
        [(document, name, value) for name, value in sorted(entry.facets)],
    )


def update(
    conn: sqlite3.Connection, config: Config, *, entries: tuple[str, ...] | None = None
) -> list[str]:
    """Index everything that changed. Return entries whose stored files could not be read.

    Each batch is one transaction. An interruption keeps finished batches and the remaining
    pending list, so the next call continues there.
    """
    from akb import semantic

    if not available(conn):
        return []
    if entries == ():
        return []
    restriction = " AND entry_id IN (" + ", ".join("?" for _ in entries) + ")" if entries else ""
    if not created(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(CREATE)
            conn.execute("DELETE FROM document_facets")
            conn.execute("DELETE FROM documents")
            mark_all(conn)
    failed: list[str] = []
    last = ""
    while True:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            keys = [
                row["entry_id"]
                for row in conn.execute(
                    f"SELECT entry_id FROM search_pending WHERE entry_id > ?{restriction} "
                    "ORDER BY entry_id LIMIT ?",
                    (last, *(entries or ()), BATCH),
                )
            ]
            if not keys:
                return failed
            chosen = decisions(conn)
            for key in keys:
                build = resource_entry if key.startswith("res-") else knowledge_entry
                try:
                    entry = build(conn, config, key, chosen)
                except (AKBError, OSError, KeyError, TypeError, ValueError, AttributeError):
                    # It stays pending, so search leaves it out instead of showing old text.
                    failed.append(key)
                    continue
                replace_entry(conn, key, entry)
                semantic.replace_passages(conn, config, key, entry)
                conn.execute("DELETE FROM search_pending WHERE entry_id = ?", (key,))
            last = keys[-1]


def touch(conn: sqlite3.Connection, keys: list[str]) -> None:
    """Mark sources and their resources after their stored files changed."""
    with conn:
        for key in keys:
            conn.execute(
                "INSERT OR IGNORE INTO search_pending SELECT ? UNION "
                "SELECT resource_id FROM resource_references WHERE source_id = ?",
                (key, key),
            )


def mark_all(conn: sqlite3.Connection) -> None:
    for query in (
        "SELECT source_id FROM records",
        "SELECT id FROM resources",
        "SELECT entry_id FROM documents",
    ):
        conn.execute(f"INSERT OR IGNORE INTO search_pending {query}")


def discard(conn: sqlite3.Connection) -> None:
    """Remove the full-text table, even when FTS5 refuses to open what is left of it."""
    try:
        conn.execute(f"DROP TABLE IF EXISTS {TABLE}")
        return
    except sqlite3.DatabaseError:
        pass
    for part in ("data", "idx", "content", "docsize", "config"):
        conn.execute(f"DROP TABLE IF EXISTS {TABLE}_{part}")
    # The remaining entry of a virtual table owns no pages, so only its definition is left.
    version = conn.execute("PRAGMA schema_version").fetchone()[0]
    conn.execute("PRAGMA writable_schema = ON")
    try:
        conn.execute("DELETE FROM sqlite_schema WHERE type = 'table' AND name = ?", (TABLE,))
        conn.execute(f"PRAGMA schema_version = {version + 1}")
    finally:
        conn.execute("PRAGMA writable_schema = RESET")


def rebuild(conn: sqlite3.Connection, config: Config) -> list[str]:
    """Discard the derived index and build it again. Nothing else in the database changes."""
    from akb import semantic

    if not available(conn):
        raise AKBError(UNAVAILABLE)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        mark_all(conn)
        discard(conn)
        conn.execute("DELETE FROM document_facets")
        conn.execute("DELETE FROM documents")
        conn.execute(CREATE)
    failed = update(conn, config)
    with conn:
        conn.execute(f"INSERT INTO {TABLE}({TABLE}) VALUES ('optimize')")
        semantic.prune(conn)
    return failed


def require(conn: sqlite3.Connection | None) -> sqlite3.Connection:
    """Return a connection that can be searched, or explain what is missing."""
    if conn is None:
        raise AKBError("There is no AKB database in this workspace yet. Import something first.")
    if not available(conn):
        raise AKBError(UNAVAILABLE)
    if conn.execute("PRAGMA user_version").fetchone()[0] < 3 or not created(conn):
        raise AKBError("The search index does not exist yet. Run akb sync once to build it.")
    return conn


def quoted(text: str) -> str:
    """Write one FTS5 string. Its content is always text and never query syntax."""
    return '"' + text.replace('"', '""') + '"'


def word_expression(word: str) -> str | None:
    prefix = word.endswith("*") and len(word) > 2
    word = word.rstrip("*")
    if not WORD.search(word):
        return None
    special = SYMBOL_NAME.search(word)
    if special or DOT_NET.fullmatch(word):
        return f"terms : {quoted(variants(word)[0])}"
    if prefix:
        return f"{quoted(word)} *"
    if run := UNSPACED.search(word):
        return f"({quoted(word)} OR terms : {quoted(' '.join(run.group()))})"
    choices = [word, *variants(word)]
    return f"({' OR '.join(quoted(choice) for choice in choices)})" if choices[1:] else quoted(word)


@dataclass(frozen=True)
class Query:
    """A parsed request. Both expressions contain only quoted text and FTS5 operators of ours."""

    words: tuple[str, ...]
    every: str
    some: str
    # A phrase or a word beginning asks for that wording, not for something similar.
    exact: bool = False


def parse(text: str) -> Query:
    """Turn ordinary words into a safe FTS5 expression. Double quotes mark an exact phrase."""
    if len(text) > MAX_QUERY:
        raise RequestError(f"Use at most {MAX_QUERY} characters in a search.", "invalid_query")
    text = clean(text.replace("“", '"').replace("”", '"'))
    pieces: list[tuple[str, str]] = []
    if text.count('"') % 2:
        # An unpaired quote is ordinary punctuation.
        position = text.rindex('"')
        text = f"{text[:position]} {text[position + 1 :]}"
    for index, part in enumerate(text.split('"')):
        if index % 2:
            if WORD.search(part):
                run = " ".join(" ".join(item) if UNSPACED.fullmatch(item) else item
                               for item in re.split(f"({UNSPACED.pattern})", part) if item)  # fmt: skip
                pieces.append((part, f"({quoted(part)} OR {quoted(run)})"))
        else:
            pieces.extend(
                (word, expression)
                for word in part.split()
                if (expression := word_expression(word)) is not None
            )
    if not pieces:
        raise RequestError(
            "The search needs at least one word or number, for example: akb search menu animation.",
            "invalid_query",
        )
    if len(pieces) > MAX_WORDS:
        raise RequestError(f"Use at most {MAX_WORDS} words in a search.", "invalid_query")
    useful = [item for item in pieces if item[0].casefold() not in COMMON] or pieces
    expressions = list(dict.fromkeys(expression for _, expression in useful))
    return Query(
        tuple(dict.fromkeys(word for word, _ in useful)),
        " AND ".join(expressions),
        " OR ".join(expressions),
        '"' in text or any(word.endswith("*") for word, _ in useful),
    )


@dataclass(frozen=True)
class Filters:
    """Values of one filter are alternatives. Different filters must all apply."""

    facets: dict[str, tuple[str, ...]] = field(default_factory=dict)
    since: str | None = None
    until: str | None = None
    visuals: bool = False
    collection: str | None = None
    completed: bool = False

    def __bool__(self) -> bool:
        return bool(
            any(self.facets.values())
            or self.since
            or self.until
            or self.visuals
            or self.collection
            or self.completed
        )

    def conditions(self, collection_id: str | None = None) -> tuple[list[str], list[object]]:
        sql = ["d.entry_id NOT IN (SELECT entry_id FROM search_pending)"]
        values: list[object] = []
        if self.completed:
            sql.append("""(
                (d.kind = 'knowledge' AND EXISTS (
                    SELECT 1 FROM records k JOIN record_files f ON f.source_id = k.source_id
                    WHERE k.source_id = d.entry_id AND k.status = 'complete'
                ))
                OR (d.kind = 'resource' AND EXISTS (
                    SELECT 1 FROM resource_references r JOIN records k ON k.source_id = r.source_id
                    JOIN record_files f ON f.source_id = k.source_id
                    WHERE r.resource_id = d.entry_id AND r.current = 1 AND k.status = 'complete'
                    AND (r.access = 'user-supplied' OR NOT EXISTS (
                        SELECT 1 FROM resource_references a WHERE a.resource_id = d.entry_id
                        AND a.current = 1 AND a.access = 'user-supplied'
                    ))
                ))
                OR (d.kind = 'resource' AND d.active = 1 AND NOT EXISTS (
                    SELECT 1 FROM resource_references r WHERE r.resource_id = d.entry_id
                    AND r.current = 1 AND r.access = 'user-supplied'
                ))
            )""")
        elif not {"status", "relevance"} & {name for name, found in self.facets.items() if found}:
            sql.append("d.active = 1")
        exists = "EXISTS (SELECT 1 FROM document_facets f WHERE f.document = d.id AND f.name = ?"
        for name, wanted in self.facets.items():
            if wanted:
                sql.append(f"{exists} AND f.value IN ({', '.join('?' * len(wanted))}))")
                values.extend([name, *(facet(value) for value in wanted)])
        if self.since or self.until:
            sql.append(f"{exists} AND f.value >= ? AND f.value < ?)")
            values.extend(["date", self.since or "0000", self.until or "9999-99"])
        if self.visuals:
            sql.append(
                "EXISTS (SELECT 1 FROM visuals v WHERE v.source_id = d.entry_id "
                "AND v.selected = 1 AND v.review != 'rejected')"
            )
        if collection_id is not None:
            # A registered manual import shares one document with its resource.
            # Its source membership can select that document without duplicating it.
            sql.append(
                """(
                EXISTS (SELECT 1 FROM collection_members m WHERE m.collection_id = ?
                    AND m.item_id = d.entry_id
                    AND m.kind = CASE d.kind WHEN 'knowledge' THEN 'source' ELSE 'resource' END)
                OR (d.kind = 'resource' AND EXISTS (
                    SELECT 1 FROM resource_references r JOIN collection_members m
                    ON m.kind = 'source' AND m.item_id = r.source_id AND m.collection_id = ?
                    WHERE r.resource_id = d.entry_id AND r.current = 1 AND r.access = 'user-supplied'
                )))"""
            )
            values.extend((collection_id, collection_id))
        return sql, values


@dataclass(frozen=True)
class Hit:
    entry_id: str
    kind: str
    field: str | None
    excerpt: str
    found_by: tuple[str, ...] = ("words",)
    # Retained frames whose description is close to the request, best first.
    frames: tuple[str, ...] = ()


@dataclass(frozen=True)
class Matches:
    hits: list[Hit]
    total: int
    mode: str


@dataclass(frozen=True)
class Ranked:
    rows: list[sqlite3.Row]
    total: int
    mode: str
    expression: str


@contextmanager
def readable():
    """Explain a failed full-text query instead of showing an SQLite message."""
    try:
        yield
    except sqlite3.DatabaseError as error:
        if "syntax error" in str(error):
            raise RequestError(
                "The search could not be understood. Use plain words, or a phrase in double "
                "quotes.",
                "invalid_query",
            ) from None
        raise AKBError(
            "The search index could not be read. Run akb index rebuild to create it again. "
            "Your knowledge is not stored in it."
        ) from None


def scope(conn: sqlite3.Connection, filters: Filters) -> tuple[str, list[object]]:
    """Return the condition on documents d that the filters describe."""
    collection_id = resolve(conn, filters.collection) if filters.collection is not None else None
    conditions, values = filters.conditions(collection_id)
    return " AND ".join(conditions), values


def find(
    conn: sqlite3.Connection, query: Query | None, filters: Filters, limit: int, offset: int
) -> Matches:
    """Rank entries by weighted BM25. Equal scores are ordered by ID."""
    if query is None:
        where, values = scope(conn, filters)
        total = conn.execute(f"SELECT count(*) FROM documents d WHERE {where}", values)
        newest = "(SELECT max(value) FROM document_facets WHERE document = d.id AND name = 'date')"
        rows = conn.execute(
            f"SELECT d.* FROM documents d WHERE {where} "
            f"ORDER BY {newest} DESC, d.entry_id LIMIT ? OFFSET ?",
            [*values, limit, offset],
        ).fetchall()
        return Matches(
            [Hit(row["entry_id"], row["kind"], None, "", ()) for row in rows],
            total.fetchone()[0],
            "browse",
        )
    found = ranked(conn, query, filters, limit, offset)
    excerpts = matching_text(conn, found.expression, [row["id"] for row in found.rows])
    return Matches(
        [Hit(row["entry_id"], row["kind"], *excerpts[row["id"]]) for row in found.rows],
        found.total,
        found.mode,
    )


def ranked(
    conn: sqlite3.Connection, query: Query, filters: Filters, limit: int, offset: int
) -> Ranked:
    """Return matching documents in order, without excerpts. A limit of -1 returns all of them."""
    where, values = scope(conn, filters)
    source = f"{TABLE} JOIN documents d ON d.id = {TABLE}.rowid WHERE {TABLE} MATCH ? AND {where}"
    mode, expression = "all", query.every
    with readable():
        total = conn.execute(f"SELECT count(*) FROM {source}", [expression, *values]).fetchone()[0]
        if not total and query.some != query.every:
            mode, expression = "any", query.some
            total = conn.execute(
                f"SELECT count(*) FROM {source}", [expression, *values]
            ).fetchone()[0]
        rows = conn.execute(
            f"SELECT d.* FROM {source} ORDER BY {RANK}, d.entry_id LIMIT ? OFFSET ?",
            [expression, *values, limit, offset],
        ).fetchall()
    return Ranked(rows, total, mode, expression)


def matching_text(
    conn: sqlite3.Connection, expression: str, documents: list[int]
) -> dict[int, tuple[str | None, str]]:
    """Choose the most useful excerpt that shows a match. The matched words are not marked."""
    names = [name for name in COLUMNS if name != "terms"]
    snippets = ", ".join(
        f"snippet({TABLE}, {index}, '{OPEN}', '{CLOSE}', '…', 28)"
        for index, name in enumerate(COLUMNS)
        if name != "terms"
    )
    result: dict[int, tuple[str | None, str]] = {}
    for document in documents:
        with readable():
            row = conn.execute(
                f"SELECT {snippets} FROM {TABLE} WHERE {TABLE} MATCH ? AND rowid = ?",
                (expression, document),
            ).fetchone()
        found = [(name, text) for name, text in zip(names, row, strict=True) if text]
        matched = [(name, text) for name, text in found if OPEN in text]
        # A title match is already visible, so prefer text that adds something.
        body = [item for item in matched if item[0] not in {"title", "labels", "metadata"}]
        fallback = [item for item in found if item[0] not in {"title", "labels", "metadata"}]
        name, text = (body or fallback or matched or found or [(None, "")])[0]
        result[document] = (name, text.replace(OPEN, "").replace(CLOSE, ""))
    return result


def known_values(conn: sqlite3.Connection, name: str, limit: int = 20) -> list[str]:
    return [
        row["value"]
        for row in conn.execute(
            "SELECT value, count(*) AS total FROM document_facets WHERE name = ? "
            "GROUP BY value ORDER BY total DESC, value LIMIT ?",
            (name, limit),
        )
    ]


def pending(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT count(*) FROM search_pending").fetchone()[0]
