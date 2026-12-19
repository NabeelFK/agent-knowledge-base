"""Import material supplied by the user and keep the original bytes."""

import hashlib
import json
import os
import re
import sqlite3
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from akb.config import Config
from akb.errors import AKBError
from akb.paths import linked, managed_child
from akb.storage import json_text, now

TEXT_SUFFIXES = {
    ".md": ".md",
    ".markdown": ".md",
    ".txt": ".txt",
    ".prompt": ".txt",
    ".rst": ".rst",
    ".org": ".org",
    ".csv": ".csv",
}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
SUPPORTED_FILES = ", ".join(sorted(TEXT_SUFFIXES.keys() | IMAGE_SUFFIXES))
TEXT_LIMIT = 512 * 1024
IMAGE_LIMIT = 32 * 1024 * 1024
CONTROL = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True)
class Supplied:
    """One validated file, text or URL from the user."""

    kind: str
    data: bytes
    suffix: str = ""
    name: str = ""

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.data).hexdigest()

    @property
    def text(self) -> str:
        return self.data.decode("utf-8-sig")


def label(value: str | None, field: str, maximum: int = 200) -> str:
    value = (value or "").strip()
    if len(value) > maximum or CONTROL.search(value):
        raise AKBError(f"Use at most {maximum} printable characters on one line for {field}.")
    return value


def validate_url(value: str) -> str:
    """Accept a literal web URL without requesting it."""
    problem = "Supply an http or https URL without credentials, spaces or control characters."
    if len(value) > 2048 or re.search(r"[\s\x00-\x1f\x7f<>\"'\x60\\{}|^]", value):
        raise AKBError(problem)
    try:
        parsed = urlsplit(value)
        port_is_valid = parsed.port is None or parsed.port > 0
    except ValueError:
        raise AKBError(problem) from None
    if (
        not port_is_valid
        or parsed.scheme.lower() not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise AKBError(problem)
    return value


def image_suffix(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


def read_file(path: Path) -> Supplied:
    """Read one regular file. Its extension and content must agree."""
    path = path.expanduser()
    suffix = path.suffix.lower()
    if suffix not in TEXT_SUFFIXES and suffix not in IMAGE_SUFFIXES:
        raise AKBError(f"Unsupported file type. Use one of: {SUPPORTED_FILES}.")
    limit = TEXT_LIMIT if suffix in TEXT_SUFFIXES else IMAGE_LIMIT
    try:
        if linked(path) or not stat.S_ISREG(path.stat().st_mode):
            raise AKBError("Supply a regular file, not a directory or link.")
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
    except (OSError, ValueError):
        raise AKBError("The supplied file does not exist or cannot be read.") from None
    return supplied_file(path, data)


def supplied_file(path: Path, data: bytes) -> Supplied:
    """Validate bytes already read from a file authorized by the caller."""
    suffix = path.suffix.lower()
    if suffix not in TEXT_SUFFIXES and suffix not in IMAGE_SUFFIXES:
        raise AKBError(f"Unsupported file type. Use one of: {SUPPORTED_FILES}.")
    limit = TEXT_LIMIT if suffix in TEXT_SUFFIXES else IMAGE_LIMIT
    if len(data) > limit:
        raise AKBError(f"The supplied file exceeds {limit // 1024} KiB.")
    name = CONTROL.sub("", path.name)
    if suffix in IMAGE_SUFFIXES:
        actual = image_suffix(data)
        if actual is None or actual != {".jpeg": ".jpg"}.get(suffix, suffix):
            raise AKBError("The file content does not match its image extension.")
        return Supplied("image", data, actual, name)
    return checked_text(data, TEXT_SUFFIXES[suffix], name)


def checked_text(data: bytes, suffix: str = ".txt", name: str = "") -> Supplied:
    supplied = Supplied("text", data, suffix, name)
    try:
        text = supplied.text
    except UnicodeDecodeError:
        raise AKBError("Text imports must use UTF-8.") from None
    if len(data) > TEXT_LIMIT or "\x00" in text or not text.strip():
        raise AKBError("Text imports must be nonempty, without NUL, and at most 512 KiB.")
    return supplied


def store(workspace: Path, supplied: Supplied) -> str:
    """Keep one copy of the original bytes, addressed by content."""
    folder = managed_child(workspace, "library")
    folder.mkdir(parents=True, exist_ok=True)
    name = supplied.digest + supplied.suffix
    target = managed_child(folder, name)
    if target.exists():
        if hashlib.sha256(target.read_bytes()).hexdigest() != supplied.digest:
            raise AKBError("A stored library file no longer matches its recorded content.")
        return f"library/{name}"
    with tempfile.NamedTemporaryFile(prefix=".akb-import-", dir=folder, delete=False) as output:
        staged = Path(output.name)
        try:
            output.write(supplied.data)
        except BaseException:
            output.close()
            staged.unlink(missing_ok=True)
            raise
    try:
        os.replace(staged, target)
    finally:
        staged.unlink(missing_ok=True)
    return f"library/{name}"


def manual_key(supplied: Supplied) -> str:
    domain = b"url\0" if supplied.kind == "url" else b"content\0"
    return f"manual-{hashlib.sha256(domain + supplied.data).hexdigest()[:24]}"


def proposed_title(supplied: Supplied) -> str:
    """Take a title from the material itself."""
    if supplied.kind == "url":
        parsed = urlsplit(supplied.text)
        return f"{parsed.hostname}{parsed.path.rstrip('/')}"[:120]
    stem = re.sub(r"[-_\s]+", " ", Path(supplied.name).stem).strip()
    if supplied.kind == "image":
        return stem or "Imported image"
    text = supplied.text
    front = re.match(r"---\r?\n(.*?)\r?\n---", text, re.S)
    for found in (
        re.search(r"(?m)^(?:title|name):[ \t]*[\"']?([^\r\n\"']+)", front[1]) if front else None,
        re.search(r"(?m)^#[ \t]+([^\r\n]+)", text),
    ):
        if found and found[1].strip():
            return CONTROL.sub("", found[1]).strip()[:120]
    first = next(line for line in text.splitlines() if line.strip())
    return stem or CONTROL.sub("", first).strip()[:120]


def import_source(
    conn: sqlite3.Connection, config: Config, supplied: Supplied, details: dict
) -> tuple[dict, bool]:
    """Create a manual source, or merge new metadata into the existing one."""
    key = manual_key(supplied)
    origin = {"method": supplied.kind, "name": supplied.name, "added_at": now()}
    row = conn.execute("SELECT payload FROM sources WHERE id = ?", (key,)).fetchone()
    if row is not None:
        post = json.loads(row["payload"])
        post["hashtags"] = list(dict.fromkeys([*post["hashtags"], *details["tags"]]))
        for field in ("title", "category", "type", "description", "origin_url"):
            if details[field]:
                post[field] = details[field]
        if details["origin_url"] and supplied.kind != "url":
            post["url"] = details["origin_url"]
        if details["creator"]:
            post["creator"] = {"name": [details["creator"]]}
        known = {(item["method"], item["name"]) for item in post["provenance"]}
        if (origin["method"], origin["name"]) not in known:
            post["provenance"].append(origin)
        if json_text(post) != row["payload"]:
            with conn:
                conn.execute("UPDATE sources SET payload = ? WHERE id = ?", (json_text(post), key))
        return post, False
    text = supplied.text if supplied.kind != "image" else ""
    post = {
        "id": key,
        "platform": "manual",
        "kind": supplied.kind,
        "type": details["type"],
        "title": details["title"],
        "category": details["category"],
        "description": details["description"],
        "origin_url": details["origin_url"],
        "proposed_title": proposed_title(supplied),
        "url": text if supplied.kind == "url" else details["origin_url"],
        "file": None
        if supplied.kind == "url"
        else {
            "path": store(config.workspace, supplied),
            "sha256": supplied.digest,
            "name": supplied.name,
            "bytes": len(supplied.data),
        },
        "captions_original": [text] if text else [],
        "captions": [text] if text else [],
        "creator": {"name": [details["creator"]]} if details["creator"] else {},
        "hashtags": list(dict.fromkeys(details["tags"])),
        "collections": [],
        "follow_up": [],
        "saved_at": None,
        "provenance": [origin],
    }
    with conn:
        # The media queue ignores this state, so a batch never claims manual sources.
        conn.execute(
            "INSERT INTO sources(id, payload, state) VALUES (?, ?, 'manual')",
            (key, json_text(post)),
        )
    return post, True
