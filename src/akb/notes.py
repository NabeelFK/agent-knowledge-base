"""Publish generated Obsidian content while leaving everything the user wrote alone."""

import hashlib
import json
import os
import re
import sqlite3
import tempfile
import unicodedata
from collections.abc import Iterator
from pathlib import Path

from akb.collections import member_entries
from akb.config import Config
from akb.errors import AKBError
from akb.intelligence.presentation import (
    CATEGORY_FOLDERS,
    creator_name,
    markdown,
    properties,
    render,
)
from akb.intelligence.spans import display_text
from akb.intelligence.visuals import save_visuals, share_file, visuals_for
from akb.paths import SOURCE_ID, linked, managed_child, managed_file
from akb.records import (
    assessment,
    current_record,
    decision_for,
    effective_status,
    index_record,
    job_path,
    read_record,
)
from akb.resources import listing, register, unresolved
from akb.storage import organized

BEGIN = "%% akb:begin %%"
END = re.compile(
    r"^%% akb:end properties=(?P<properties>[a-f0-9]{16}) content=(?P<content>[a-f0-9]{16}) %%$",
    re.M,
)
ATTACHMENTS = ("99 - System", "Attachments", "AKB")
RESOURCES = "06 - Resources"
MISSING_INDEX = (RESOURCES, "Missing and gated resources.md")
REGISTRY_INDEX = (RESOURCES, "Resource registry.md")
COLLECTION_INDEX = (RESOURCES, "Knowledge collections.md")
# Earlier vaults kept these indexes elsewhere. They move once, with any edits the user made.
LEGACY_INDEXES = {
    MISSING_INDEX: ("07 - Pending DM Requests", "Missing and gated resources.md"),
    REGISTRY_INDEX: ("06 - Tools and Resources", "Resource registry.md"),
}
RESERVED_NAMES = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"{d}{n}" for d in ("com", "lpt") for n in range(10)),
}
TYPE_FOLDERS = {
    "prompt": "02 - Prompts",
    "skill": "03 - Agent Skills",
    "mcp-server": "04 - MCP Servers",
    "repository": "05 - GitHub Repositories",
}
ACCESS = {
    "comment-dm": "Comment or message the creator",
    "profile-bio": "Linked from the creator's profile",
    "not-provided": "Mentioned but not provided",
}


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "backslashreplace")).hexdigest()[:16]


def compose(meta: dict, body: str, *, before: str = "\n", after: str = "\n") -> str:
    head = properties(meta)
    content = f"{body.strip()}\n"
    return (
        f"{head}{before}{BEGIN}\n{content}"
        f"%% akb:end properties={digest(head)} content={digest(content)} %%{after}"
    )


def updated(existing: str, meta: dict, body: str) -> str | None:
    """Replace untouched generated parts. Return None when the generated content was edited."""
    start = existing.find(f"{BEGIN}\n")
    endings = list(END.finditer(existing))
    if start < 0 or not endings or endings[-1].start() < start:
        return None
    ending = endings[-1]
    if digest(existing[start + len(BEGIN) + 1 : ending.start()]) != ending["content"]:
        return None
    front = re.match(r"---\n.*?\n---\n", existing, re.S)
    head = front.group() if front and front.end() <= start else ""
    fresh = compose(meta, body, before=existing[len(head) : start], after=existing[ending.end() :])
    if digest(head) == ending["properties"]:
        return fresh
    # Edited properties belong to the user. The old digest keeps marking them as edited.
    generated = properties(meta)
    return (head + fresh[len(generated) :]).replace(
        f"%% akb:end properties={digest(generated)} ",
        f"%% akb:end properties={ending['properties']} ",
    )


def unedited(path: Path) -> bool:
    """Report whether a note still is exactly what AKB wrote, with nothing added around it."""
    try:
        text = path.read_bytes().decode("utf-8").replace("\r\n", "\n")
    except (OSError, UnicodeDecodeError):
        return False
    head, found, rest = text.partition(f"\n{BEGIN}\n")
    endings = list(END.finditer(rest))
    return bool(
        found
        and endings
        and digest(head) == endings[-1]["properties"]
        and digest(rest[: endings[-1].start()]) == endings[-1]["content"]
        and not rest[endings[-1].end() :].strip()
    )


def publish(path: Path, meta: dict, body: str) -> str:
    """Create or refresh one generated file and report what happened."""
    if path.exists():
        raw = path.read_bytes()
        try:
            existing = raw.decode("utf-8")
        except UnicodeDecodeError:
            return "kept"
        text = updated(existing.replace("\r\n", "\n"), meta, body)
        if text is None:
            return "kept"
        if text == existing.replace("\r\n", "\n"):
            return "unchanged"
    else:
        raw = None
        path.parent.mkdir(parents=True, exist_ok=True)
        text = compose(meta, body)
    with tempfile.TemporaryDirectory(prefix=".akb-note-", dir=path.parent) as directory:
        staged = Path(directory) / "note.md"
        staged.write_text(text, encoding="utf-8", errors="backslashreplace", newline="\n")
        if raw is None:
            try:
                path.hardlink_to(staged)
            except FileExistsError:
                return "kept"
            return "created"
        if path.read_bytes() != raw:
            return "kept"
        os.replace(staged, path)
    return "updated"


def vault_folder(vault: Path, *parts: str) -> Path:
    folder = vault
    for part in parts:
        folder = managed_child(folder, part)
    return folder


def index_path(vault: Path, parts: tuple[str, str]) -> Path:
    """Return where an index belongs, moving it there from an earlier layout once."""
    target = vault_folder(vault, *parts)
    if parts not in LEGACY_INDEXES:
        return target
    legacy = vault_folder(vault, *LEGACY_INDEXES[parts])
    if not target.exists() and legacy.is_file() and not linked(legacy):
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            legacy.rename(target)
        except OSError:
            return target
        try:
            # Only an empty folder goes. Anything the user put there stays.
            legacy.parent.rmdir()
        except OSError:
            pass
    return target


def vault_notes(vault: Path) -> Iterator[Path]:
    """Yield every Markdown file of the vault without following links or hidden folders."""
    for root, folders, names in os.walk(vault, followlinks=False):
        folder = Path(root)
        folders[:] = [
            name for name in folders if not name.startswith(".") and not linked(folder / name)
        ]
        for name in names:
            path = folder / name
            if name.endswith(".md") and not linked(path):
                yield path


def note_paths(vault: Path) -> dict[str, Path]:
    """Map source IDs to their notes, including notes the user moved or renamed."""
    found: dict[str, Path] = {}
    for path in vault_notes(vault):
        stem = path.name[:-3]
        key = stem.rpartition("--")[2]
        # A readable title can look like a short hexadecimal key, such as "facade".
        legacy = "--" in stem or len(key) >= 16
        for candidate in (key, f"instagram-{key}" if legacy else "", stem.removeprefix("AKB-")):
            if key and SOURCE_ID.fullmatch(candidate):
                found[candidate] = path
                break
        else:
            with path.open("rb") as handle:
                head = handle.read(8192).decode("utf-8", "replace")
            match = re.search(r'(?m)^source_id: "?([a-z0-9-]+)"?\s*$', head)
            if match and BEGIN in head and SOURCE_ID.fullmatch(match[1]):
                found.setdefault(match[1], path)
    return found


def category_key(name: str) -> str:
    normalized = unicodedata.normalize("NFKC", name).casefold()
    # Preserve meaningful language suffixes when comparing category names.
    normalized = re.sub(r"(?<=\w)#", " sharp", normalized).replace("++", " plus plus")
    words = re.findall(r"[^\W_]+", normalized)
    return "".join(word for word in words if word != "and")


def category_folder(vault: Path, category: str) -> tuple[str, ...]:
    key = category_key(category)
    if not key or key == "other":
        return CATEGORY_FOLDERS["other"]
    safe = note_name(re.sub(r"(?<=\w)#", " sharp", category))
    default = CATEGORY_FOLDERS.get(key, ("01 - Knowledge", safe))
    root = vault_folder(vault, default[0])
    aliases = {key, category_key(default[-1])}
    if root.is_dir():
        matches = sorted(
            entry.name
            for entry in root.iterdir()
            if not entry.name.startswith(".")
            and not linked(entry)
            and entry.is_dir()
            and category_key(entry.name) in aliases
        )
        if matches:
            return root.name, next((x for x in matches if x == category), matches[0])
    return default


def note_path(vault: Path, record: dict) -> Path:
    imported = record.get("imported") or {}
    kind = imported.get("type")
    if kind:
        parts = (TYPE_FOLDERS[kind],) if kind in TYPE_FOLDERS else (RESOURCES, "Tools")
    else:
        parts = category_folder(vault, record["knowledge"]["category"])
    folder = vault_folder(vault, *parts)
    base = note_name(record["title"])
    # The source_id property identifies the note, so its name only has to be free.
    for number in range(1, 1000):
        path = managed_child(folder, f"{base}.md" if number == 1 else f"{base} ({number}).md")
        if not path.exists():
            return path
    raise AKBError("Too many notes share this title.")


def note_name(title: str) -> str:
    """Return a readable file name that Windows, macOS, Linux and Obsidian links accept."""
    text = unicodedata.normalize("NFC", title)
    text = re.sub(r'[<>:"/\\|?*#^\[\]\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]', " ", text)
    name = " ".join(text.split()).strip(" .")
    if len(name) > 80:
        name = name[:80].rsplit(" ", 1)[0]
    name = name.rstrip(" .") or "Source"
    if name.split(".")[0].casefold() in RESERVED_NAMES:
        name = f"{name} note"
    return name


def embed(vault: Path, source: Path, name: str, *, link: bool = True) -> str:
    """Make an image reachable from the vault and return its Obsidian embed."""
    folder = vault_folder(vault, *ATTACHMENTS)
    folder.mkdir(parents=True, exist_ok=True)
    share_file(source, managed_child(folder, name), link=link)
    return f"![[{'/'.join(ATTACHMENTS)}/{name}]]"


def library_item(config: Config, vault: Path, stored: str, name: str) -> dict:
    """Load an original file for display. Text is shown literally, never interpreted."""
    path = managed_file(config.workspace, stored)
    item = {"name": name, "uri": path.resolve().as_uri(), "text": None, "embed": None}
    if not path.is_file():
        return item
    if path.suffix in {".png", ".jpg", ".webp"}:
        # A copy keeps the original safe from image editors that write in place.
        item["embed"] = embed(vault, path, f"import-{path.stem[:32]}{path.suffix}", link=False)
    else:
        item["text"] = path.read_bytes().decode("utf-8-sig")
    return item


def write_note(vault: Path, record: dict, *, evidence_root: Path | None = None) -> bool:
    """Create a note for one complete record. Report whether a file was added."""
    if not SOURCE_ID.fullmatch(record["source_id"]):
        raise AKBError("Cannot write a note for an invalid source ID.")
    if record.get("status") != "complete" or record["source_id"] in note_paths(vault):
        return False
    meta, body = render(record, evidence_root=evidence_root)
    return publish(note_path(vault, record), meta, body) == "created"


def refresh_note(
    conn: sqlite3.Connection,
    config: Config,
    record: dict,
    paths: dict[str, Path] | None = None,
) -> str | None:
    """Create or update the note of one source from its record, registry rows and decision."""
    vault = config.vault
    if vault is None:
        raise AKBError("Configure paths.vault or AKB_VAULT before requesting notes.")
    key = record["source_id"]
    decision = decision_for(conn, key)
    status = effective_status(record, decision, assessment(conn, key).get("reassessed"))
    existing = (paths if paths is not None else note_paths(vault)).get(key)
    if existing is None and (status != "complete" or record.get("status") != "complete"):
        return None
    visuals = [
        {**item, "embed": embed(vault, item["path"], item["path"].name)}
        for item in visuals_for(conn, config.workspace, key)
    ]
    registry = listing(conn, source=key)
    for item in registry:
        for found in item["attachments"]:
            if found["kind"] == "file":
                found["content"] = library_item(config, vault, found["value"], found["filename"])
    imported = record.get("imported")
    original = None
    if imported and imported["file"]:
        original = library_item(
            config, vault, imported["file"]["path"], imported["file"]["name"] or "Imported text"
        )
    meta, body = render(
        record,
        evidence_root=job_path(config, key),
        status=status,
        decision=decision,
        visuals=visuals,
        registry=registry,
        original=original,
    )
    path = existing or note_path(vault, record)
    outcome = publish(path, meta, body)
    relative = path.relative_to(vault).as_posix()
    with conn:
        conn.execute(
            "UPDATE records SET note = ? WHERE source_id = ? AND note IS NOT ?",
            (relative, key, relative),
        )
    if paths is not None:
        paths[key] = path
    return outcome


def refresh(
    conn: sqlite3.Connection,
    config: Config,
    key: str,
    *,
    vault: bool = False,
    paths: dict[str, Path] | None = None,
) -> str | None:
    """Bring the index, the registry and optionally the note in line with stored records."""
    job = job_path(config, key)
    record = current_record(job)
    if record is None:
        decision = decision_for(conn, key)
        with conn:
            if decision is None or decision["decision"] != "irrelevant":
                # A cleanup removed the record and its decision was cleared, so it is pending again.
                conn.execute("DELETE FROM records WHERE source_id = ?", (key,))
            conn.execute("DELETE FROM record_files WHERE source_id = ?", (key,))
        return None
    if record.get("source_id") != key:
        return None
    index_record(conn, config, record)
    evidence = managed_child(job, record.get("evidence", "evidence.json"))
    register(conn, record, read_record(evidence) if evidence.is_file() else None)
    if "visual_references" in record:
        save_visuals(conn, record)
    return refresh_note(conn, config, record, paths) if vault else None


def source_links(conn: sqlite3.Connection) -> dict[str, dict]:
    rows = conn.execute(
        "SELECT r.source_id, r.title, r.note, s.payload FROM records r "
        "JOIN sources s ON s.id = r.source_id"
    )
    result = {}
    for row in rows:
        title = markdown(row["title"])
        creator = creator_name(json.loads(row["payload"]).get("creator") or {})
        if row["note"]:
            alias = re.sub(r"[\[\]|#^\\]", " ", row["title"])
            title = f"[[{row['note'].removesuffix('.md')}|{' '.join(alias.split())}]]"
        result[row["source_id"]] = {"link": title, "creator": creator}
    return result


def resource_line(item: dict, links: dict[str, dict], note: str = "") -> list[str]:
    sources = []
    details = []
    for ref in item["references"]:
        source = links.get(ref["source_id"], {"link": f"\x60{ref['source_id']}\x60", "creator": ""})
        author = f" by {markdown(source['creator'])}" if source["creator"] else ""
        sources.append(f"{source['link']}{author}")
        if ref["keyword"]:
            details.append(f"keyword {markdown(ref['keyword'])}")
    name = markdown(item["name"])
    if note:
        alias = re.sub(r"[\[\]|#^\\]", " ", item["name"])
        name = f"[[{note.removesuffix('.md')}|{' '.join(alias.split())}]]"
    head = [f"**{name}**"]
    if item["type"] != item["name"]:
        head.append(item["type"])
    head.extend(dict.fromkeys(details))
    if unresolved(item) or item["acquisition"] != "not-acquired":
        head.append(item["acquisition"].replace("-", " "))
    if item["verification"] == "verified":
        head.append("verified by you")
    lines = [f"- {' · '.join(head)} · \x60{item['id']}\x60"]
    if item["url"]:
        lines.append(f"    - \x60{item['url']}\x60")
    lines.extend(f"    - {source}" for source in sources)
    return lines


def refresh_indexes(conn: sqlite3.Connection, config: Config) -> dict[str, str]:
    """Rebuild the generated resource and collection pages from SQLite."""
    if config.vault is None:
        raise AKBError("Configure paths.vault or AKB_VAULT before requesting notes.")
    from akb import resource_notes

    links = source_links(conn)
    items = listing(conn)
    own = resource_notes.refresh(conn, config, items, links)
    pending = [item for item in items if unresolved(item)]
    body = [
        "# Missing and gated resources",
        "",
        "Resources that a source mentions without providing them. AKB never requests them for you. "
        "Attach one after you obtain it with \x60akb resources attach\x60.",
    ]
    for access, heading in ACCESS.items():
        group = [
            item
            for item in pending
            if (item["references"][0]["access"] if item["references"] else "not-provided") == access
        ]
        if group:
            body.extend(["", f"## {heading}", ""])
            for item in group:
                body.extend(resource_line(item, links))
                # A resource can outlive the source that mentioned it.
                evidence = item["references"][0]["evidence"] if item["references"] else []
                quote = evidence[0].get("quote", "") if evidence else ""
                if quote.strip():
                    body.append(f"    - Source wording: {markdown(display_text(quote)[:300])}")
    others = [
        item
        for item in pending
        if item["references"] and item["references"][0]["access"] not in ACCESS
    ]
    if others:
        body.extend(["", "## Unavailable links", ""])
        for item in others:
            body.extend(resource_line(item, links))
    if not pending:
        body.extend(["", "Nothing is missing."])
    result = {
        "missing": publish_index(
            config.vault,
            MISSING_INDEX,
            {"title": "Missing and gated resources", "generated_by": "akb"},
            "\n".join(body),
        )
    }
    body = [
        "# Resource registry",
        "",
        "Links come from the sources. AKB has not opened or checked them.",
    ]
    for kind in dict.fromkeys(item["type"] for item in items):
        body.extend(["", f"## {kind.replace('-', ' ').capitalize()}", ""])
        for item in items:
            if item["type"] == kind:
                body.extend(resource_line(item, links, own.get(item["id"], "")))
    if not items:
        body.extend(["", "No resources are registered."])
    result["registry"] = publish_index(
        config.vault,
        REGISTRY_INDEX,
        {"title": "Resource registry", "generated_by": "akb"},
        "\n".join(body),
    )
    if organized(conn):
        groups = conn.execute(
            "SELECT id, name, description FROM knowledge_collections ORDER BY name_key"
        )
        body = ["# Knowledge collections"]
        for group in groups:
            body.extend(["", f"## {markdown(group['name'])}", ""])
            if group["description"]:
                body.extend([markdown(" ".join(group["description"].split())), ""])
            for item in member_entries(conn, group["id"]):
                title = markdown(item["title"] or item["id"])
                source = links.get(item["id"]) if item["kind"] == "source" else None
                if source and item["status"] == "complete":
                    title = source["link"]
                status = item["status"].replace("_", " ")
                body.append(f"- {title} · {item['kind']} · {status}")
        if len(body) > 1 or index_path(config.vault, COLLECTION_INDEX).exists():
            result["collections"] = publish_index(
                config.vault, COLLECTION_INDEX, {"title": "Knowledge collections"}, "\n".join(body)
            )
    return result


def publish_index(vault: Path, parts: tuple[str, str], meta: dict, body: str) -> str:
    """Write one index page. A page that another program holds open waits for the next sync."""
    try:
        return publish(index_path(vault, parts), meta, body)
    except OSError:
        return "skipped"
