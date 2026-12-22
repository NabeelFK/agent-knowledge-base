import json
import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from akb.errors import AKBError
from akb.paths import source_key

# Links copied from a profile carry the account name first: /name/reel/code/.
POST_PATH = re.compile(
    r"/(?:(?!share/)[A-Za-z0-9._]{1,30}/)?(reel|reels|p|tv)/([A-Za-z0-9_-]{1,64})/?"
)
# The code in a share link is not the post's code. Finding the post needs one request.
SHARE_PATH = re.compile(r"/share/((?:(?:reel|p|tv)/)?[A-Za-z0-9_-]{1,64})/?")
HOSTS = {"instagram.com", "www.instagram.com", "m.instagram.com"}
TAG = re.compile(r"(?<![\w#])#(\w+)")
DM_GATE = re.compile(
    r"\b(?:comment|dm|message|send)\b.{0,100}\b(?:link|template|prompt|resource)\b", re.I
)

MOJIBAKE = re.compile(r"[\x80-\x9f]|Ã.|Â.|â[\x80-\x9f€‚ƒ„…†‡ˆ‰Š‹ŒŽ‘’“”•–—˜™š›œžŸ]|ð.")


@dataclass(frozen=True)
class InstagramURL:
    shortcode: str
    kind: str

    @property
    def canonical(self) -> str:
        return f"https://www.instagram.com/{self.kind}/{self.shortcode}/"


def normalize_url(value: str) -> InstagramURL:
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("Invalid Instagram URL.")
    parts = urlsplit(value)
    match = POST_PATH.fullmatch(parts.path)
    if parts.scheme not in {"http", "https"} or parts.netloc.lower() not in HOSTS or not match:
        raise ValueError("Invalid Instagram post URL.")
    kind, shortcode = match.groups()
    return InstagramURL(shortcode, "reel" if kind == "reels" else kind)


def normalize_text(text: str) -> str:
    # Reverse single-byte misdecoding only when the whole value decodes strictly
    # and the characteristic corruption decreases. Original values are retained.
    score = len(MOJIBAKE.findall(text))
    if score:
        for encoding in ("latin-1", "cp1252"):
            try:
                candidate = text.encode(encoding).decode("utf-8")
            except UnicodeError:
                continue
            if len(MOJIBAKE.findall(candidate)) < score:
                text = candidate
                break
    return unicodedata.normalize("NFC", text)


def objects(value: object) -> list[dict]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def fields(row: dict) -> list[dict]:
    return objects(row.get("label_values", row.get("dict")))


def strings(entries: list[dict], name: str, key: str = "value") -> list[str]:
    return [
        entry[key]
        for entry in entries
        if entry.get("label") == name and isinstance(entry.get(key), str)
    ]


def group(entries: list[dict], title: str) -> list[dict]:
    return [member for entry in entries if entry.get("title") == title for member in fields(entry)]


def distinct(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


def timestamp(value: object) -> int | None:
    if type(value) is int:
        try:
            datetime.fromtimestamp(value, timezone.utc)
        except (ValueError, OSError, OverflowError):
            return None
        return value
    return None


def read_export(path: Path, key: str) -> list:
    def invalid_constant(value: str) -> None:
        raise ValueError(f"Invalid JSON constant {value}.")

    def finite_float(value: str) -> float:
        parsed = float(value)
        if not math.isfinite(parsed):
            raise ValueError("JSON number is outside the supported range.")
        return parsed

    try:
        data = json.loads(
            path.read_text(encoding="utf-8-sig"),
            parse_constant=invalid_constant,
            parse_float=finite_float,
        )
    except (UnicodeError, ValueError, RecursionError):
        raise AKBError(f"{key}: expected valid UTF-8 JSON.") from None
    if isinstance(data, dict):
        data = data.get(key)
    if not isinstance(data, list):
        raise AKBError(f"{key}: expected an export list.")
    return data


@dataclass
class ImportResult:
    posts: list[dict[str, Any]]
    collections: list[dict[str, Any]]
    counts: Counter[str] = field(default_factory=Counter)


def parse_post(row: dict) -> dict | None:
    entries = fields(row)
    legacy = objects(row.get("string_list_data"))
    urls = distinct(
        [
            *strings(entries, "URL", "href"),
            *strings(entries, "URL"),
            *(item["href"] for item in legacy if isinstance(item.get("href"), str)),
        ]
    )
    parsed = []
    for url in urls:
        try:
            parsed.append(normalize_url(url))
        except ValueError:
            continue
    if not parsed:
        return None
    location = parsed[0]
    if any(url.shortcode != location.shortcode for url in parsed):
        return None
    location = next((url for url in parsed if url.kind == "reel"), location)
    original = distinct(strings(entries, "Caption"))
    captions = distinct([normalize_text(value) for value in original])
    owner_entries = [entry for owner in group(entries, "Owner") for entry in fields(owner)]
    creators = {
        label.lower(): distinct([normalize_text(value) for value in strings(owner_entries, label)])
        for label in ("Name", "Username", "URL")
    }
    if not creators["username"] and legacy and isinstance(row.get("title"), str):
        creators["username"] = [normalize_text(row["title"])]
    hashtags = [
        normalize_text(value).lstrip("#")
        for tag in group(entries, "Hashtags")
        for value in strings(fields(tag), "Name")
    ]
    return {
        "id": source_key(location.shortcode),
        "shortcode": location.shortcode,
        "platform": "instagram",
        "kind": location.kind,
        "url": location.canonical,
        "original_urls": urls,
        "saved_at": timestamp(row.get("timestamp", legacy[0].get("timestamp") if legacy else None)),
        "captions_original": original,
        "captions": captions,
        "creator": creators,
        "hashtags": distinct(
            [tag for tag in hashtags if tag]
            + [tag for caption in captions for tag in TAG.findall(caption)]
        ),
        "collections": [],
        "follow_up": ["possible_dm_gate"] if any(DM_GATE.search(text) for text in captions) else [],
        "original_entries": [row],
    }


def merge_post(old: dict, new: dict) -> None:
    # A source that was captured as a link has none of the fields that only an export provides.
    for key in ("original_urls", "captions_original", "captions", "hashtags", "follow_up"):
        old[key] = distinct((old.get(key) or []) + new[key])
    creator = old.get("creator") or {}
    old["creator"] = creator | {
        key: distinct(creator.get(key, []) + values) for key, values in new["creator"].items()
    }
    for key in ("original_entries", "collections"):
        kept = old.setdefault(key, [])
        kept.extend(item for item in new[key] if item not in kept)
    if old.get("saved_at") is None:
        old["saved_at"] = new["saved_at"]
    if new["kind"] == "reel":
        old["url"], old["kind"] = new["url"], new["kind"]


def parse_export(
    posts_path: Path,
    collections_path: Path | None = None,
    since: date | None = None,
    until: date | None = None,
) -> ImportResult:
    if since and until and since >= until:
        raise AKBError("--since must be earlier than --until.")
    result = ImportResult([], [])
    posts: dict[str, dict] = {}

    def add(row: object, membership: dict | None = None) -> None:
        post = parse_post(row) if isinstance(row, dict) else None
        if post is None:
            result.counts["skipped_entries"] += 1
            return
        if membership is not None:
            post["collections"].append(membership)
        key = post["id"]
        if key in posts:
            if membership is None:
                result.counts["duplicate_posts"] += 1
            merge_post(posts[key], post)
        else:
            posts[key] = post

    for row in read_export(posts_path, "saved_saved_media"):
        add(row)
    if collections_path is not None:
        for row in read_export(collections_path, "saved_collections"):
            entries = fields(row) if isinstance(row, dict) else []
            names = strings(entries, "Name")
            if not names or not names[0].strip():
                result.counts["skipped_collections"] += 1
                continue
            metadata = {
                "name": normalize_text(names[0]),
                "original_name": names[0],
                "created_at": timestamp(row.get("timestamp")),
                "original_fields": [item for item in entries if item.get("title") != "Media"],
            }
            result.collections.append(metadata)
            membership = {key: metadata[key] for key in ("name", "original_name", "created_at")}
            for member in group(entries, "Media"):
                add(member, membership)

    lower = datetime.combine(since, time.min, timezone.utc).timestamp() if since else None
    upper = datetime.combine(until, time.min, timezone.utc).timestamp() if until else None
    for post in posts.values():
        saved = post["saved_at"]
        if lower is not None and (saved is None or saved < lower):
            continue
        if upper is not None and (saved is None or saved >= upper):
            continue
        result.posts.append(post)
    result.counts["filtered_posts"] = len(posts) - len(result.posts)
    return result
