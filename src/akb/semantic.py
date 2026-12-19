"""Optional search by meaning, beside the full-text index and never instead of it.

A local embedding model in Ollama turns short passages into vectors, which are derived data like
the rest of the index. The tables exist only after the owner asks for them. Without a model, a
server or vectors, every caller falls back to full-text search.
"""

import hashlib
import heapq
import math
import re
import sqlite3
from array import array
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, replace
from operator import mul

from akb import search as index
from akb.config import Config
from akb.errors import AKBError, RequestError
from akb.intelligence.ollama import Ollama
from akb.watch_resources import available_memory_mib

TABLES = (
    """CREATE TABLE IF NOT EXISTS semantic_index (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    model TEXT NOT NULL,
    digest TEXT NOT NULL,
    dimensions INTEGER NOT NULL,
    requested INTEGER NOT NULL,
    recipe TEXT NOT NULL
)""",
    """CREATE TABLE IF NOT EXISTS semantic_passages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id TEXT NOT NULL,
    hash TEXT NOT NULL,
    field TEXT NOT NULL,
    reference TEXT,
    title TEXT NOT NULL,
    text TEXT NOT NULL,
    signs BLOB,
    vector BLOB,
    UNIQUE (entry_id, hash)
)""",
    # The first pass reads only this index, so it never loads the much larger vectors.
    "CREATE INDEX IF NOT EXISTS semantic_signs ON semantic_passages(entry_id, id, signs)",
    "CREATE INDEX IF NOT EXISTS semantic_waiting ON semantic_passages(id) WHERE vector IS NULL",
)
MODES = ("keyword", "hybrid", "semantic")
# Query and passage wording from the model cards. Other models get plain text.
PROMPTS = {
    "embeddinggemma": ("task: search result | query: {text}", "title: {title} | text: {text}"),
    "qwen3-embedding": (
        "Instruct: Given a search query, retrieve saved notes that answer or illustrate it\n"
        "Query:{text}",
        "{title}\n{text}",
    ),
    "nomic-embed-text": ("search_query: {text}", "search_document: {title}\n{text}"),
}
PLAIN = ("{text}", "{title}\n{text}")
BATCH = 32
CHUNK = 800
# Compared exactly after the first pass. Smaller collections are always compared exactly.
RESCORE = 2000
# Reciprocal rank fusion. The constant keeps one list from dominating through its first places.
FUSION = 60
# Text that nobody verified, or that only names something, counts a little less.
WEIGHTS = {"unverified": 0.9, "quotation": 0.95, "title": 0.95}
VISIBLE_PASSAGE = """(p.reference IS NULL OR EXISTS (
    SELECT 1 FROM visuals v WHERE v.id = p.reference AND v.selected = 1 AND v.review != 'rejected'
))"""
CHANGED = "The embedding model or its settings changed. Run akb index embed."
SENTENCE = re.compile(r"(?<=[.!?。！？])\s+")


class Unavailable(RequestError):
    """Semantic search cannot run now. The message says what the user can do."""

    def __init__(self, message: str) -> None:
        super().__init__(message, "semantic_unavailable")


@dataclass(frozen=True)
class Passage:
    field: str
    text: str
    reference: str | None = None


@dataclass(frozen=True)
class Near:
    entry_id: str
    similarity: float
    field: str
    text: str
    frames: tuple[str, ...]


# Passages


def chunks(text: str) -> Iterable[str]:
    """Divide a long text at sentence ends, or at words if a sentence is too long."""
    current = ""
    for sentence in SENTENCE.split(text):
        while len(sentence) > CHUNK:
            if current:
                yield current
                current = ""
            cut = sentence.rfind(" ", CHUNK // 2, CHUNK)
            cut = cut if cut > 0 else CHUNK
            yield sentence[:cut].strip()
            sentence = sentence[cut:].strip()
        if current and len(current) + len(sentence) >= CHUNK:
            yield current
            current = ""
        current = f"{current} {sentence}".strip()
    if current:
        yield current


def passages(entry: index.Entry, limit: int) -> list[Passage]:
    """Choose what represents an entry, most informative first, so a limit drops the least."""
    title = " ".join(entry.text.get("title", []))
    named = " · ".join(text for text in (title, *entry.text.get("labels", [])) if text)
    found = [Passage("title", named)] if named else []

    def add(*names: str) -> None:
        for name in names:
            for text in entry.text.get(name, []):
                found.extend(Passage(name, part) for part in chunks(text))

    add("summary", "statements", "technical")
    found.extend(
        Passage("unverified", next(iter(chunks(text))), key) for key, text in entry.frames if text
    )
    add("content", "quotation")
    return list(dict.fromkeys(found))[:limit]


def created(conn: sqlite3.Connection) -> bool:
    return bool(
        conn.execute("SELECT 1 FROM sqlite_schema WHERE name = 'semantic_passages'").fetchone()
    )


def replace_passages(
    conn: sqlite3.Connection, config: Config, key: str, entry: index.Entry | None
) -> None:
    """Follow a change of the full-text index. Unchanged passages keep their vectors."""
    if not created(conn):
        return
    wanted = {}
    if entry is not None and (entry.active or entry.completed):
        title = " ".join(entry.text.get("title", []))
        for item in passages(entry, config.search.passages):
            identity = "\0".join((item.field, item.reference or "", title, item.text))
            digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
            wanted[digest] = (item.field, item.reference, title, item.text)
    known = {
        row["hash"]
        for row in conn.execute("SELECT hash FROM semantic_passages WHERE entry_id = ?", (key,))
    }
    conn.executemany(
        "DELETE FROM semantic_passages WHERE entry_id = ? AND hash = ?",
        [(key, digest) for digest in known - wanted.keys()],
    )
    conn.executemany(
        "INSERT INTO semantic_passages(entry_id, hash, field, reference, title, text) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [(key, digest, *values) for digest, values in wanted.items() if digest not in known],
    )


def prune(conn: sqlite3.Connection) -> None:
    if created(conn):
        conn.execute(
            "DELETE FROM semantic_passages WHERE entry_id NOT IN (SELECT entry_id FROM documents)"
        )


# Model


def pack(vector: list[float]) -> tuple[bytes, bytes]:
    """Return the signs, which allow a fast first pass, and the vector itself."""
    signs = 0
    for value in vector:
        signs = signs << 1 | (value > 0)
    return signs.to_bytes((len(vector) + 7) // 8, "big"), array("f", vector).tobytes()


def unpack(data: bytes) -> array:
    vector = array("f")
    vector.frombytes(data)
    return vector


def unit(vector: Iterable[float]) -> list[float]:
    values = [float(value) for value in vector]
    length = math.sqrt(sum(value * value for value in values))
    if not length or not math.isfinite(length):
        raise AKBError("The embedding model returned an unusable vector.")
    return [value / length for value in values]


def multiplied(left: list[float], right: array) -> float:
    return sum(map(mul, left, right))


# Python 3.12 added a faster version.
product = getattr(math, "sumprod", multiplied)


def prompts(model: str) -> tuple[str, str]:
    return PROMPTS.get(model.rsplit("/", 1)[-1].split(":", 1)[0].casefold(), PLAIN)


def configured(config: Config) -> str:
    if not config.search.semantic:
        raise Unavailable("Semantic search is off. Set search.semantic to true to use it.")
    if not config.search.embedding_model:
        raise Unavailable("Set search.embedding_model to an embedding model installed in Ollama.")
    return config.search.embedding_model


def local_model(
    config: Config, *, timeout: float | None = None, known: str | None = None
) -> tuple[Ollama, dict]:
    """Check that the configured model is local and creates embeddings."""
    model = configured(config)
    client = Ollama(replace(config.ollama, retries=0, timeout=timeout or config.ollama.timeout))
    try:
        info = client.check(model, known=known)
    except AKBError as error:
        raise Unavailable(str(error)) from None
    if isinstance(info["capabilities"], list) and "embedding" not in info["capabilities"]:
        raise Unavailable(f"{model} does not create embeddings. Choose an embedding model.")
    return client, info


def vectors(client: Ollama, config: Config, texts: list[str]) -> list[list[float]]:
    wanted = config.search.dimensions
    found = client.embed(
        configured(config),
        texts,
        dimensions=wanted or None,
        gpu=config.search.gpu,
        keep_alive=config.search.keep_alive,
    )
    # An older server ignores the requested size.
    return [unit(vector[:wanted] if wanted else vector) for vector in found]


def stored(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM semantic_index").fetchone() if created(conn) else None


def signature(config: Config, info: dict) -> tuple:
    """Vectors of different models, sizes or wording cannot be compared."""
    return (
        info["name"],
        str(info["digest"]),
        config.search.dimensions,
        "\n".join(prompts(info["name"])),
    )


def usable(config: Config, info: dict, row: sqlite3.Row) -> bool:
    return signature(config, info) == (
        row["model"],
        row["digest"],
        row["requested"],
        row["recipe"],
    )


def prepare(conn: sqlite3.Connection, config: Config) -> list[str]:
    """Create the tables and collect the passages. The caller holds the processor lock."""
    if not index.available(conn):
        raise AKBError(index.UNAVAILABLE)
    if not created(conn):
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            for statement in TABLES:
                conn.execute(statement)
            index.mark_all(conn)
    elif index.created(conn):
        # Earlier indexes omitted finished records whose effective relevance hid them.
        # Queue only those missing documents. The existing vectors keep their fingerprints.
        where, values = index.scope(conn, index.Filters(completed=True))
        with conn:
            conn.execute(
                "INSERT OR IGNORE INTO search_pending(entry_id) SELECT d.entry_id FROM documents d "
                f"WHERE d.active = 0 AND {where} AND NOT EXISTS ("
                "SELECT 1 FROM semantic_passages p WHERE p.entry_id = d.entry_id)",
                values,
            )
    return index.update(conn, config)


def embed(
    conn: sqlite3.Connection,
    config: Config,
    *,
    limit: int | None = None,
    renew: bool = False,
    progress: Callable[[int, int], None] | None = None,
) -> int:
    """Add missing vectors in small batches. An interruption keeps the finished batches.

    Vectors of another model or size are replaced only on request, because that takes long.
    """
    model = configured(config)
    if needed := config.watch.min_memory_mib:
        free = available_memory_mib()
        if free is not None and free < needed:
            raise Unavailable(f"Only {free} MiB of memory is free, below watch.min_memory_mib.")
    if not created(conn):
        raise Unavailable("The semantic index does not exist yet. Run akb index embed.")
    client, info = local_model(config)
    row = stored(conn)
    if row is not None and not usable(config, info, row):
        if not renew:
            raise Unavailable(CHANGED)
        with conn:
            conn.execute("UPDATE semantic_passages SET vector = NULL, signs = NULL")
            conn.execute("DELETE FROM semantic_index")
        row = None
    size = row["dimensions"] if row is not None else None
    template = prompts(model)[1]
    done = 0
    try:
        while limit is None or done < limit:
            batch = conn.execute(
                "SELECT id, title, text FROM semantic_passages WHERE vector IS NULL ORDER BY id LIMIT ?",
                (BATCH if limit is None else min(BATCH, limit - done),),
            ).fetchall()
            if not batch:
                break
            found = vectors(
                client,
                config,
                [
                    template.format(title=item["title"] or "none", text=item["text"])
                    for item in batch
                ],
            )
            size = size or len(found[0])
            if any(len(vector) != size for vector in found):
                raise AKBError("The embedding model returned vectors of different sizes.")
            name, digest, requested, recipe = signature(config, info)
            with conn:
                conn.execute(
                    "INSERT OR IGNORE INTO semantic_index VALUES (1, ?, ?, ?, ?, ?)",
                    (name, digest, size, requested, recipe),
                )
                # A passage that was replaced meanwhile no longer exists, because IDs are never reused.
                conn.executemany(
                    "UPDATE semantic_passages SET signs = ?, vector = ? WHERE id = ?",
                    [
                        (*pack(vector), item["id"])
                        for vector, item in zip(found, batch, strict=True)
                    ],
                )
            done += len(batch)
            if progress:
                progress(done, waiting(conn))
    finally:
        if done:
            # The next job may need the memory for a larger model. Only searches keep this one.
            with suppress(AKBError):
                client.release(model)
    return done


def remove(conn: sqlite3.Connection) -> None:
    with conn:
        conn.execute("DROP TABLE IF EXISTS semantic_passages")
        conn.execute("DROP TABLE IF EXISTS semantic_index")


def waiting(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT count(*) FROM semantic_passages WHERE vector IS NULL").fetchone()[0]


def state(conn: sqlite3.Connection, config: Config) -> dict:
    """Describe the semantic index from the database and the settings alone."""
    total = missing = 0
    row = stored(conn)
    if created(conn):
        total = conn.execute("SELECT count(*) FROM semantic_passages").fetchone()[0]
        missing = waiting(conn)
    settings = config.search
    if not settings.semantic:
        name = "off"
    elif not settings.embedding_model:
        name = "no_model"
    elif row is None:
        name = "not_created"
    elif (row["model"], row["requested"]) != (settings.embedding_model, settings.dimensions):
        name = "outdated"
    else:
        name = "waiting" if missing else "ready"
    return {
        "state": name,
        "model": settings.embedding_model,
        "indexed_model": row["model"] if row is not None else None,
        "dimensions": row["dimensions"] if row is not None else None,
        "passages": total,
        "waiting": missing,
    }


# Queries


def query_vector(
    conn: sqlite3.Connection, config: Config, text: str, *, timeout: float | None = None
) -> list[float]:
    """Embed one request, or explain why semantic search cannot answer it."""
    configured(config)
    row = stored(conn)
    if row is None:
        raise Unavailable("The semantic index does not exist yet. Run akb index embed.")
    client, info = local_model(
        config,
        timeout=min(timeout or math.inf, config.search.timeout),
        known=row["digest"] if row["model"] == config.search.embedding_model else None,
    )
    if not usable(config, info, row):
        raise Unavailable(CHANGED)
    try:
        vector = vectors(client, config, [prompts(info["name"])[0].format(text=text)])[0]
    except AKBError as error:
        raise Unavailable(str(error)) from None
    if len(vector) != row["dimensions"]:
        raise Unavailable(CHANGED)
    return vector


def nearest(
    conn: sqlite3.Connection,
    config: Config,
    vector: list[float],
    where: str,
    values: list[object],
    *,
    floor: float | None = None,
    visuals: bool = False,
) -> list[Near]:
    """Return the closest entries among those the filters allow, best first."""
    floor = config.search.min_similarity if floor is None else floor
    signs = int.from_bytes(pack(vector)[0], "big")
    distances = (
        ((signs ^ int.from_bytes(row[1], "big")).bit_count(), row[0])
        for row in conn.execute(
            "SELECT p.id, p.signs FROM semantic_passages p WHERE p.signs IS NOT NULL AND "
            f"{VISIBLE_PASSAGE} AND p.entry_id IN (SELECT d.entry_id FROM documents d WHERE {where})",
            values,
        )
    )
    chosen = [key for _, key in heapq.nsmallest(RESCORE, distances)]
    best: dict[str, list[tuple]] = {}
    for start in range(0, len(chosen), 500):
        part = chosen[start : start + 500]
        for row in conn.execute(
            "SELECT id, entry_id, field, reference, text, vector FROM semantic_passages p "
            f"WHERE length(vector) = ? AND id IN ({', '.join('?' * len(part))}) AND {VISIBLE_PASSAGE}",
            (4 * len(vector), *part),
        ):
            weight = 1.0 if visuals and row["reference"] else WEIGHTS.get(row["field"], 1.0)
            similarity = weight * product(vector, unpack(row["vector"]))
            if similarity >= floor:
                best.setdefault(row["entry_id"], []).append(
                    (-similarity, row["id"], row["field"], row["text"], row["reference"])
                )
    result = []
    for key, found in best.items():
        found.sort()
        # The title is already visible, so prefer a passage that adds something.
        shown = next((item for item in found if item[2] != "title"), found[0])
        frames = tuple(dict.fromkeys(item[4] for item in found if item[4]))
        result.append(Near(key, -found[0][0], shown[2], shown[3], frames))
    result.sort(key=lambda item: (-item.similarity, item.entry_id))
    return result[: config.search.candidates]


def fuse(lists: Iterable[tuple[float, Iterable[str]]]) -> dict[str, float]:
    """Combine ranked lists by position, because their scores have no common scale."""
    scores: dict[str, float] = {}
    for weight, keys in lists:
        for rank, key in enumerate(keys, 1):
            scores[key] = scores.get(key, 0.0) + weight / (FUSION + rank)
    return scores


def find(
    conn: sqlite3.Connection,
    config: Config,
    text: str,
    query: index.Query,
    filters: index.Filters,
    limit: int,
    offset: int,
    *,
    words_too: bool = True,
    timeout: float | None = None,
) -> index.Matches:
    """Rank entries by meaning, and by words as well unless the request excludes them."""
    where, values = index.scope(conn, filters)
    vector = query_vector(conn, config, index.clean(text.replace('"', " ")), timeout=timeout)
    near = {
        item.entry_id: item
        for item in nearest(conn, config, vector, where, values, visuals=filters.visuals)
    }
    words, mode, expression = {}, "meaning", ""
    if words_too:
        ranked = index.ranked(conn, query, filters, -1, 0)
        if ranked.rows:
            words = {row["entry_id"]: row for row in ranked.rows}
            mode, expression = ranked.mode, ranked.expression
    if mode == "all":
        scores = fuse([(1.0, words), (1.0, near)])
        order = sorted(scores, key=lambda key: (-scores[key], key))
    else:
        # A few shared words, often ordinary ones, say less than a close meaning.
        order = list(dict.fromkeys([*near, *words]))
    page = order[offset : offset + limit]
    excerpts = index.matching_text(
        conn, expression, [words[key]["id"] for key in page if key in words]
    )
    hits = []
    for key in page:
        item, row = near.get(key), words.get(key)
        if row is not None and (item is None or mode == "all"):
            field, excerpt = excerpts[row["id"]]
        else:
            field, excerpt = item.field, item.text
        hits.append(
            index.Hit(
                key,
                "resource" if key.startswith("res-") else "knowledge",
                field,
                excerpt,
                (*(["words"] if row else []), *(["meaning"] if item else [])),
                item.frames if item else (),
            )
        )
    return index.Matches(hits, len(order), mode)
