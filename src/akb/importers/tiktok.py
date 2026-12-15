"""Safe, bounded parser for official TikTok saved-content exports (JSON, TXT, and ZIP)."""

import json
import math
import re
import stat
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from akb.errors import AKBError, RequestError
from akb.network_safety import validate_public_url
from akb.paths import hashed_source_key

MAX_EXPORT_FILE_BYTES = 50 * 1024 * 1024
MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 2000
MAX_RECORDS = 50_000

TIKTOK_HOSTS = frozenset(
    {
        "tiktok.com",
        "www.tiktok.com",
        "m.tiktok.com",
        "vm.tiktok.com",
        "vt.tiktok.com",
    }
)
TIKTOK_SHORT_HOSTS = frozenset({"vm.tiktok.com", "vt.tiktok.com"})

_CANONICAL_PATH = re.compile(r"^/@([A-Za-z0-9._-]{1,64})/(video|photo)/([0-9]{1,32})/?$")
_DIRECT_VIDEO_PATH = re.compile(r"^/(?:v|video)/([0-9]{1,32})(?:\.html)?/?$")
_SHORT_PATH = re.compile(r"^/(?:t/)?([A-Za-z0-9_-]{4,64})/?$")
_RECOGNIZED_ZIP_NAMES = (
    "user_data_tiktok.json",
    "user_data.json",
    "favorite videos.txt",
    "favorite_videos.txt",
    "like list.txt",
    "like_list.txt",
)


@dataclass(frozen=True)
class TikTokURL:
    original: str
    canonical: str
    kind: str  # video | photo | short_unresolved
    video_id: str | None
    creator: str | None
    resolved: bool

    @property
    def source_id(self) -> str:
        if self.video_id:
            return f"tiktok-{self.video_id}"
        return hashed_source_key("tiktok-short", self.canonical)


def normalize_tiktok_url(value: str) -> TikTokURL:
    """Validate and normalize a TikTok URL offline without making network requests."""
    validated = validate_public_url(value, allowed_hosts=TIKTOK_HOSTS)
    host = validated.host
    path = validated.path
    if host in TIKTOK_SHORT_HOSTS or path.startswith("/t/"):
        match = _SHORT_PATH.fullmatch(path)
        if not match:
            raise RequestError("Invalid TikTok short URL.", "invalid_url")
        code = match.group(1)
        canon = f"https://{host}/t/{code}/" if path.startswith("/t/") else f"https://{host}/{code}/"
        return TikTokURL(
            original=validated.original,
            canonical=canon,
            kind="short_unresolved",
            video_id=None,
            creator=None,
            resolved=False,
        )
    match = _CANONICAL_PATH.fullmatch(path)
    if match:
        creator, kind, vid = match.groups()
        canon = f"https://www.tiktok.com/@{creator}/{kind}/{vid}"
        return TikTokURL(
            original=validated.original,
            canonical=canon,
            kind=kind,
            video_id=vid,
            creator=creator,
            resolved=True,
        )
    match_direct = _DIRECT_VIDEO_PATH.fullmatch(path)
    if match_direct:
        vid = match_direct.group(1)
        canon = f"https://www.tiktok.com/video/{vid}"
        return TikTokURL(
            original=validated.original,
            canonical=canon,
            kind="video",
            video_id=vid,
            creator=None,
            resolved=True,
        )
    raise RequestError("Unsupported or invalid TikTok URL path.", "invalid_url")


def _parse_tiktok_timestamp(value: object) -> int | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            dt = datetime.strptime(text, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            continue
    return None


def _strict_json_loads(raw_text: str) -> Any:
    def _bad_const(val: str) -> None:
        raise ValueError(f"Invalid JSON constant {val}")

    def _finite(val: str) -> float:
        num = float(val)
        if not math.isfinite(num):
            raise ValueError("Non-finite float")
        return num

    try:
        return json.loads(raw_text, parse_constant=_bad_const, parse_float=_finite)
    except (ValueError, RecursionError):
        raise AKBError("TikTok export is not valid UTF-8 JSON.") from None


def _extract_favorite_entries(data: Any, *, include_liked: bool) -> list[tuple[dict, str]]:
    """Extract (entry_dict, origin_label) strictly separating favorites from likes."""
    entries: list[tuple[dict, str]] = []
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                entries.append((item, "tiktok_favorites_export"))
        return entries
    if not isinstance(data, dict):
        raise AKBError("TikTok JSON export must be an object or list.")
    activity = data.get("Activity") or data.get("Your Activity") or data
    if not isinstance(activity, dict):
        return entries

    fav_node = activity.get("Favorite Videos")
    fav_list = (
        fav_node.get("FavoriteVideoList", [])
        if isinstance(fav_node, dict)
        else (fav_node if isinstance(fav_node, list) else [])
    )
    for item in fav_list:
        if isinstance(item, dict):
            entries.append((item, "tiktok_favorites_export"))

    if include_liked:
        like_node = activity.get("Like List")
        like_list = (
            like_node.get("ItemFavoriteList", [])
            if isinstance(like_node, dict)
            else (like_node if isinstance(like_node, list) else [])
        )
        for item in like_list:
            if isinstance(item, dict):
                entries.append((item, "tiktok_liked_export"))
    return entries


def _parse_txt_export(raw_text: str, origin: str) -> list[tuple[dict, str]]:
    """Parse TikTok plain-text export (`Date: ...` / `Link: ...` blocks)."""
    entries: list[tuple[dict, str]] = []
    current: dict[str, str] = {}
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            if "link" in current:
                entries.append((current, origin))
                current = {}
            continue
        if stripped.lower().startswith("date:"):
            current["date"] = stripped.split(":", 1)[1].strip()
        elif stripped.lower().startswith("link:"):
            current["link"] = stripped.split(":", 1)[1].strip()
    if "link" in current:
        entries.append((current, origin))
    return entries


def _safe_read_zip(path: Path, *, include_liked: bool) -> list[tuple[dict, str]]:
    """Read ONLY explicitly recognized TikTok export files from a ZIP without extracting."""
    if path.stat().st_size > MAX_ARCHIVE_BYTES:
        raise RequestError("TikTok archive exceeds maximum size limit.", "invalid_request")
    entries: list[tuple[dict, str]] = []
    try:
        with zipfile.ZipFile(path, "r") as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ARCHIVE_ENTRIES:
                raise RequestError("TikTok archive exceeds maximum entry count.", "invalid_request")
            total_read = 0
            for info in infos:
                name = info.filename.replace("\\", "/")
                if name.startswith("/") or ".." in name.split("/"):
                    raise RequestError(
                        "TikTok archive contains unsafe path traversal.", "invalid_request"
                    )
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise RequestError("TikTok archive contains symbolic links.", "invalid_request")
                if info.is_dir():
                    continue
                base = name.rsplit("/", 1)[-1].lower()
                if base not in _RECOGNIZED_ZIP_NAMES:
                    continue
                if "like" in base and not include_liked:
                    continue
                if (
                    info.file_size > MAX_EXPORT_FILE_BYTES
                    or total_read + info.file_size > MAX_EXPORT_FILE_BYTES
                ):
                    raise RequestError(
                        "TikTok archive entry exceeds expanded size limit.", "invalid_request"
                    )
                raw = zf.read(info)
                total_read += len(raw)
                if len(raw) > MAX_EXPORT_FILE_BYTES:
                    raise RequestError(
                        "TikTok archive entry exceeded bounded read limit.", "invalid_request"
                    )
                text = raw.decode("utf-8-sig")
                if base.endswith(".json"):
                    entries.extend(
                        _extract_favorite_entries(
                            _strict_json_loads(text), include_liked=include_liked
                        )
                    )
                else:
                    origin = "tiktok_liked_export" if "like" in base else "tiktok_favorites_export"
                    entries.extend(_parse_txt_export(text, origin))
    except zipfile.BadZipFile:
        raise AKBError("TikTok archive is not a valid ZIP file.") from None
    except UnicodeDecodeError:
        raise AKBError("TikTok export inside archive is not valid UTF-8.") from None
    return entries


@dataclass
class TikTokImportResult:
    sources: list[dict[str, Any]]
    counts: Counter[str] = field(default_factory=Counter)


def parse_tiktok_export(path: Path, *, include_liked: bool = False) -> TikTokImportResult:
    """Parse a TikTok JSON, TXT, or ZIP export into normalized source records."""
    if not path.is_file():
        raise RequestError("TikTok export file does not exist.", "not_found")
    suffix = path.suffix.lower()
    if suffix == ".zip":
        raw_entries = _safe_read_zip(path, include_liked=include_liked)
    else:
        if path.stat().st_size > MAX_EXPORT_FILE_BYTES:
            raise RequestError("TikTok export file exceeds maximum size limit.", "invalid_request")
        try:
            text = path.read_text(encoding="utf-8-sig")
        except UnicodeError:
            raise AKBError("TikTok export is not valid UTF-8.") from None
        if suffix == ".txt":
            raw_entries = _parse_txt_export(text, "tiktok_favorites_export")
        else:
            raw_entries = _extract_favorite_entries(
                _strict_json_loads(text), include_liked=include_liked
            )

    counts: Counter[str] = Counter()
    by_id: dict[str, dict[str, Any]] = {}
    for idx, (row, origin) in enumerate(raw_entries):
        if idx >= MAX_RECORDS:
            counts["truncated_records"] += 1
            break
        link = row.get("link") or row.get("Link") or row.get("url") or row.get("URL")
        if not isinstance(link, str) or not link.strip():
            counts["skipped_missing_url"] += 1
            continue
        try:
            parsed = normalize_tiktok_url(link)
        except RequestError:
            counts["skipped_invalid_url"] += 1
            continue
        saved_ts = _parse_tiktok_timestamp(row.get("date") or row.get("Date"))
        sid = parsed.source_id
        if sid in by_id:
            counts["duplicate_in_export"] += 1
            existing = by_id[sid]
            if parsed.original not in existing["original_urls"]:
                existing["original_urls"].append(parsed.original)
            if saved_ts is not None and saved_ts not in existing["saved_timestamps"]:
                existing["saved_timestamps"].append(saved_ts)
            continue
        by_id[sid] = {
            "id": sid,
            "platform": "tiktok",
            "adapter": "tiktok",
            "kind": parsed.kind,
            "platform_id": parsed.video_id,
            "url": parsed.canonical,
            "original_urls": [parsed.original],
            "identity_resolved": parsed.resolved,
            "creator": parsed.creator,
            "captions": [],
            "captions_original": [],
            "hashtags": [],
            "saved_timestamps": [saved_ts] if saved_ts is not None else [],
            "availability": "registered",
            "evidence_state": "insufficient_evidence",
            "provenance": [
                {
                    "origin": origin,
                    "adapter": "tiktok",
                    "original_url": parsed.original,
                    "canonical_url": parsed.canonical,
                    "export_format": suffix.lstrip(".") or "json",
                }
            ],
        }
        counts["parsed"] += 1
    return TikTokImportResult(sources=list(by_id.values()), counts=counts)
