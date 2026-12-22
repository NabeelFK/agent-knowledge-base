"""Unified, reusable source ingestion, deduplication, resolution, and acquisition services."""

import hashlib
import json
import sqlite3
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from akb.adapters import NormalizedSource, detect_url, get_adapter
from akb.config import Config
from akb.errors import AKBError, RequestError
from akb.importers.tiktok import parse_tiktok_export
from akb.library import IMAGE_SUFFIXES, read_file
from akb.network_safety import safe_fetch_public_bytes, safe_resolve_redirect
from akb.paths import SOURCE_ID, managed_child, source_platform
from akb.queue_service import ACTIVE_STATES, require_source_reconciled
from akb.storage import checkpointed, json_text, merge_post, now, queued, upgraded

GITHUB_API_HOSTS = frozenset({"api.github.com"})
MAX_ATTACH_IMAGES = 24
MAX_ATTACH_TOTAL_BYTES = 48 * 1024 * 1024


def _merge_source_payload(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """Conservatively reconcile duplicate source payloads without overwriting user decisions."""
    merged = dict(existing)
    if (
        existing.get("platform") == "instagram"
        and incoming.get("platform") == "instagram"
        and "follow_up" in existing
        and "follow_up" in incoming
        and isinstance(existing.get("creator"), dict)
        and isinstance(incoming.get("creator"), dict)
    ):
        merge_post(merged, incoming)
    # Merge original URLs and provenance monotonically
    orig_urls = list(merged.get("original_urls") or [])
    for url in incoming.get("original_urls") or []:
        if url not in orig_urls:
            orig_urls.append(url)
    if merged.get("url") and merged["url"] not in orig_urls:
        orig_urls.insert(0, merged["url"])
    merged["original_urls"] = orig_urls

    prov = list(merged.get("provenance") or [])
    for entry in incoming.get("provenance") or []:
        if entry not in prov:
            prov.append(entry)
    merged["provenance"] = prov

    if incoming.get("saved_timestamps"):
        ts = list(merged.get("saved_timestamps") or [])
        for stamp in incoming["saved_timestamps"]:
            if stamp not in ts:
                ts.append(stamp)
        merged["saved_timestamps"] = sorted(ts)

    if not merged.get("creator") and incoming.get("creator"):
        merged["creator"] = incoming["creator"]
    if not merged.get("title") and incoming.get("title"):
        merged["title"] = incoming["title"]
    if not merged.get("identity_resolved") and incoming.get("identity_resolved"):
        merged["identity_resolved"] = True
        merged["url"] = incoming.get("url", merged.get("url"))
        merged["platform_id"] = incoming.get("platform_id", merged.get("platform_id"))
        merged["kind"] = incoming.get("kind", merged.get("kind"))
        for key in ("shortcode", "urls", "creators"):
            if key in incoming:
                merged.setdefault(key, incoming[key])
    return merged


def _resolved_alias(conn: sqlite3.Connection | None, normalized: NormalizedSource) -> str | None:
    """Find the source that an earlier resolution of this exact short link led to."""
    if conn is None or normalized.identity_resolved:
        return None
    row = conn.execute(
        """SELECT id FROM sources WHERE id != ? AND instr(payload, ?) > 0
        AND json_extract(payload, '$.identity_resolved') = 1
        AND EXISTS (SELECT 1 FROM json_each(payload, '$.provenance') AS entry
            WHERE json_extract(entry.value, '$.resolved_from') = ?) LIMIT 1""",
        (normalized.source_id, normalized.source_id, normalized.source_id),
    ).fetchone()
    return row["id"] if row is not None else None


def _store_normalized(
    conn: sqlite3.Connection, payload: dict[str, Any], *, in_transaction: bool = False
) -> tuple[str, str]:
    """Insert or conservatively merge one source row. Returns (source_id, action)."""
    sid = payload["id"]
    with nullcontext() if in_transaction else conn:
        row = conn.execute("SELECT payload FROM sources WHERE id = ?", (sid,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO sources(id, payload) VALUES (?, ?)",
                (sid, json_text(payload)),
            )
            return sid, "created"
        existing = json.loads(row["payload"])
        merged = _merge_source_payload(existing, payload)
        conn.execute(
            "UPDATE sources SET payload = ? WHERE id = ?",
            (json_text(merged), sid),
        )
        return sid, "reconciled"


def register_url(
    conn: sqlite3.Connection | None,
    url: str,
    *,
    dry_run: bool = False,
    origin: str = "cli_url",
    in_transaction: bool = False,
) -> dict[str, Any]:
    """Validate, normalize, and optionally register one public URL offline (zero network)."""
    adapter, normalized = detect_url(url)
    imported_at = now()
    payload = normalized.to_payload(origin=origin, imported_at=imported_at)
    # A short link that was resolved before belongs to its canonical source.
    payload["id"] = _resolved_alias(conn, normalized) or normalized.source_id
    if dry_run or conn is None:
        exists = False
        if conn is not None:
            exists = (
                conn.execute("SELECT 1 FROM sources WHERE id = ?", (payload["id"],)).fetchone()
                is not None
            )
        return {
            "dry_run": True,
            "action": "would_reconcile" if exists else "would_create",
            "source_id": payload["id"],
            "platform": normalized.platform,
            "adapter": adapter.spec.id,
            "kind": normalized.kind,
            "original_url": normalized.original_url,
            "canonical_url": normalized.canonical_url,
            "identity_resolved": normalized.identity_resolved,
            "availability": payload["availability"],
            "network_accessed": False,
        }
    if in_transaction and not conn.in_transaction:
        raise ValueError("An existing registration transaction is required.")
    sid, action = _store_normalized(conn, payload, in_transaction=in_transaction)
    return {
        "dry_run": False,
        "action": action,
        "source_id": sid,
        "platform": normalized.platform,
        "adapter": adapter.spec.id,
        "kind": normalized.kind,
        "original_url": normalized.original_url,
        "canonical_url": normalized.canonical_url,
        "identity_resolved": normalized.identity_resolved or sid != normalized.source_id,
        "availability": payload["availability"],
        "network_accessed": False,
    }


def import_tiktok(
    conn: sqlite3.Connection | None,
    file_path: Path,
    *,
    dry_run: bool = False,
    include_liked: bool = False,
) -> dict[str, Any]:
    """Parse and optionally import an official TikTok export offline."""
    result = parse_tiktok_export(file_path, include_liked=include_liked)
    created = 0
    reconciled = 0
    if not dry_run and conn is not None:
        for payload in result.sources:
            _, action = _store_normalized(conn, payload)
            if action == "created":
                created += 1
            else:
                reconciled += 1
    return {
        "dry_run": dry_run,
        "platform": "tiktok",
        "include_liked": include_liked,
        "parsed": len(result.sources),
        "created": created,
        "reconciled": reconciled,
        "counts": dict(result.counts),
        "network_accessed": False,
    }


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


def _source_has_derived_state(
    conn: sqlite3.Connection, source_id: str, workspace: Path | None
) -> bool:
    """Return True if source_id has any extracted records, resources, visuals, history, or files."""
    for table, col in (
        ("records", "source_id"),
        ("resource_references", "source_id"),
        ("visuals", "source_id"),
        ("reassessment_items", "source_id"),
    ):
        if _has_table(conn, table):
            if conn.execute(
                f"SELECT 1 FROM {table} WHERE {col} = ? LIMIT 1", (source_id,)
            ).fetchone():
                return True
    if workspace is not None:
        for folder in ("extractions", "artifacts", "sources"):
            if (workspace / folder / source_id).exists():
                return True
    return False


def _move_queue_history(conn: sqlite3.Connection, old_id: str, new_id: str) -> None:
    """Keep jobs and submissions with their source when its ID changes.

    Job IDs, states, attempts and dispatch markers stay as they are. A checkpoint of the old
    payload no longer matches the new one, so the worker does not reuse it.
    """
    if not queued(conn):
        return
    # The target may have its own uncertain job. Merging must not change what that job used.
    require_source_reconciled(conn, new_id, processor_locked=True)
    active = ", ".join(f"'{state}'" for state in sorted(ACTIVE_STATES))
    clash = conn.execute(
        f"""SELECT a.id AS old_job, b.id AS new_job, a.job_type FROM processing_jobs AS a
        JOIN processing_jobs AS b ON b.source_id = ? AND b.job_type = a.job_type
        WHERE a.source_id = ? AND a.state IN ({active}) AND b.state IN ({active}) LIMIT 1""",
        (new_id, old_id),
    ).fetchone()
    if clash is not None:
        raise RequestError(
            f"Both sources have an active {clash['job_type']} job ('{clash['old_job']}' and "
            f"'{clash['new_job']}'). Cancel one with 'akb queue cancel', then resolve the link "
            "again.",
            "duplicate_active_job",
        )
    tables = ["processing_jobs", "inbox_submissions"]
    if checkpointed(conn):
        tables.append("job_checkpoints")
    for table in tables:
        conn.execute(f"UPDATE {table} SET source_id = ? WHERE source_id = ?", (new_id, old_id))


def _reconcile_id_migration(
    conn: sqlite3.Connection,
    old_id: str,
    new_payload: dict[str, Any],
    *,
    workspace: Path | None = None,
) -> tuple[str, str]:
    """Transactionally migrate an unresolved short-URL source into its canonical source ID.

    Conservative refusal: if the unresolved source already has extracted records, resource
    references, visuals, reassessment history, or workspace artifact directories, refuse
    automatic rekeying so no files, notes, or references can ever be orphaned.
    """
    new_id = new_payload["id"]
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        old_row = conn.execute("SELECT payload FROM sources WHERE id = ?", (old_id,)).fetchone()
        if old_row is None:
            raise RequestError("Source no longer exists.", "not_found")
        # A new ID would separate the source from the uncertain job that must hold it.
        require_source_reconciled(conn, old_id, processor_locked=True)
        if _source_has_derived_state(conn, old_id, workspace):
            raise RequestError(
                "Reconciliation conflict: unresolved source already has derived records, "
                "references, or workspace artifacts; manual review required.",
                "reconciliation_conflict",
            )
        _move_queue_history(conn, old_id, new_id)
        old_data = json.loads(old_row["payload"])
        target_row = conn.execute("SELECT payload FROM sources WHERE id = ?", (new_id,)).fetchone()
        if target_row is not None:
            if _has_table(conn, "decisions"):
                old_dec = conn.execute(
                    "SELECT decision FROM decisions WHERE source_id = ? ORDER BY id DESC LIMIT 1",
                    (old_id,),
                ).fetchone()
                new_dec = conn.execute(
                    "SELECT decision FROM decisions WHERE source_id = ? ORDER BY id DESC LIMIT 1",
                    (new_id,),
                ).fetchone()
                if (
                    old_dec
                    and new_dec
                    and old_dec["decision"] != "clear"
                    and new_dec["decision"] != "clear"
                    and old_dec["decision"] != new_dec["decision"]
                ):
                    raise RequestError(
                        "Reconciliation conflict: sources have conflicting manual relevance decisions.",
                        "reconciliation_conflict",
                    )
                if old_dec and (
                    not new_dec or new_dec["decision"] in {"clear", old_dec["decision"]}
                ):
                    conn.execute(
                        "UPDATE decisions SET source_id = ? WHERE source_id = ?",
                        (new_id, old_id),
                    )
            merged = _merge_source_payload(json.loads(target_row["payload"]), old_data)
            merged = _merge_source_payload(merged, new_payload)
            conn.execute("UPDATE sources SET payload = ? WHERE id = ?", (json_text(merged), new_id))
            if upgraded(conn) and _has_table(conn, "collection_members"):
                conn.execute(
                    "UPDATE OR IGNORE collection_members SET item_id = ? "
                    "WHERE kind = 'source' AND item_id = ?",
                    (new_id, old_id),
                )
                conn.execute(
                    "DELETE FROM collection_members WHERE kind = 'source' AND item_id = ?",
                    (old_id,),
                )
            conn.execute("DELETE FROM sources WHERE id = ?", (old_id,))
            return new_id, "merged_into_existing"
        merged = _merge_source_payload(old_data, new_payload)
        merged["id"] = new_id
        conn.execute("INSERT INTO sources(id, payload) VALUES (?, ?)", (new_id, json_text(merged)))
        if upgraded(conn) and _has_table(conn, "collection_members"):
            conn.execute(
                "UPDATE OR IGNORE collection_members SET item_id = ? "
                "WHERE kind = 'source' AND item_id = ?",
                (new_id, old_id),
            )
        if _has_table(conn, "decisions"):
            conn.execute(
                "UPDATE decisions SET source_id = ? WHERE source_id = ?",
                (new_id, old_id),
            )
        conn.execute("DELETE FROM sources WHERE id = ?", (old_id,))
        return new_id, "resolved_and_rekeyed"


def resolve_source(
    conn: sqlite3.Connection,
    source_id: str,
    *,
    dry_run: bool = False,
    workspace: Path | None = None,
) -> dict[str, Any]:
    """Explicitly resolve an unresolved short URL (network-gated; dry-run makes zero requests)."""
    if not SOURCE_ID.fullmatch(source_id):
        raise RequestError("Invalid source ID.", "invalid_request")
    row = conn.execute("SELECT payload FROM sources WHERE id = ?", (source_id,)).fetchone()
    if row is None:
        raise RequestError("No source matches that ID.", "not_found")
    data = json.loads(row["payload"])
    if data.get("identity_resolved", True):
        return {
            "source_id": source_id,
            "action": "already_resolved",
            "canonical_url": data.get("url"),
            "network_accessed": False,
        }
    platform = source_platform(data)
    if platform not in {"tiktok", "instagram"}:
        raise RequestError(
            f"Short URL resolution is not supported for platform '{platform}'.",
            "unsupported_capability",
        )
    require_source_reconciled(conn, source_id, processor_locked=not dry_run)
    if dry_run:
        return {
            "dry_run": True,
            "source_id": source_id,
            "action": "would_resolve",
            "original_url": data.get("url"),
            "network_accessed": False,
        }
    adapter = get_adapter(platform)

    def resolved(url: str) -> bool:
        try:
            return adapter.parse_url(url).identity_resolved
        except RequestError:
            return False

    if platform == "instagram":
        # The post's own page can ask for a login, so its address is enough.
        final_url, hops = safe_resolve_redirect(
            data["url"], allowed_hosts=adapter.spec.hosts, found=resolved
        )
    else:
        final_url, hops = safe_resolve_redirect(data["url"], allowed_hosts=adapter.spec.hosts)
    if not resolved(final_url):
        raise RequestError(
            f"The link did not lead to a {adapter.spec.display_name} post.", "source_unavailable"
        )
    normalized: NormalizedSource = adapter.parse_url(final_url)
    resolved_payload = normalized.to_payload(origin="url_resolution", imported_at=now())
    resolved_payload["provenance"][0].update(redirect_hops=hops, resolved_from=source_id)
    new_id, action = _reconcile_id_migration(conn, source_id, resolved_payload, workspace=workspace)
    return {
        "dry_run": False,
        "previous_source_id": source_id,
        "source_id": new_id,
        "action": action,
        "canonical_url": normalized.canonical_url,
        "hops": len(hops),
        "network_accessed": True,
    }


def acquire_source(
    conn: sqlite3.Connection,
    config: Config,
    source_id: str,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Explicitly acquire public metadata for supported sources (network-gated; dry-run offline)."""
    if not SOURCE_ID.fullmatch(source_id):
        raise RequestError("Invalid source ID.", "invalid_request")
    row = conn.execute("SELECT payload FROM sources WHERE id = ?", (source_id,)).fetchone()
    if row is None:
        raise RequestError("No source matches that ID.", "not_found")
    # New metadata would change what an uncertain job worked with.
    require_source_reconciled(conn, source_id, processor_locked=not dry_run)
    data = json.loads(row["payload"])
    platform = source_platform(data)
    if dry_run:
        return {
            "dry_run": True,
            "source_id": source_id,
            "platform": platform,
            "url": data.get("url"),
            "availability": data.get("availability", "registered"),
            "network_accessed": False,
        }
    if platform == "github":
        owner = data.get("github_owner")
        repo = data.get("github_repo")
        if not owner or not repo:
            raise RequestError("GitHub source lacks owner/repository identity.", "invalid_request")
        api_url = f"https://api.github.com/repos/{owner}/{repo}"
        raw, _ = safe_fetch_public_bytes(
            api_url,
            allowed_hosts=GITHUB_API_HOSTS,
            allowed_content_types=("application/json",),
            extra_headers={"Accept": "application/vnd.github+json"},
        )
        meta = json.loads(raw.decode("utf-8"))
        if not isinstance(meta, dict) or meta.get("private"):
            raise RequestError(
                "Private repositories are not acquired automatically.", "authentication_required"
            )
        updated = dict(data)
        updated["availability"] = "metadata_available"
        updated["evidence_state"] = "metadata_only"
        updated["title"] = meta.get("full_name") or updated.get("title")
        desc = meta.get("description")
        if isinstance(desc, str) and desc.strip():
            updated["captions"] = [desc.strip()]
            updated["captions_original"] = [desc.strip()]
        updated["github_metadata"] = {
            "default_branch": meta.get("default_branch"),
            "license": (meta.get("license") or {}).get("spdx_id")
            if isinstance(meta.get("license"), dict)
            else None,
            "language": meta.get("language"),
            "topics": meta.get("topics") if isinstance(meta.get("topics"), list) else [],
            "acquired_at": now(),
        }
        updated.setdefault("provenance", []).append(
            {"origin": "github_public_api", "url": api_url, "acquired_at": now()}
        )
        with conn:
            conn.execute(
                "UPDATE sources SET payload = ? WHERE id = ?", (json_text(updated), source_id)
            )
        return {
            "dry_run": False,
            "source_id": source_id,
            "platform": "github",
            "availability": "metadata_available",
            "title": updated["title"],
            "network_accessed": True,
        }
    raise RequestError(
        f"Use 'akb process' for bounded media acquisition on '{platform}' sources.",
        "unsupported_capability",
    )


def attach_source_images(
    conn: sqlite3.Connection,
    config: Config,
    source_id: str,
    files: list[Path],
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Attach ordered user-supplied images to an existing registered source (e.g., carousels/slideshows)."""
    if not SOURCE_ID.fullmatch(source_id):
        raise RequestError("Invalid source ID.", "invalid_request")
    if not files or len(files) > MAX_ATTACH_IMAGES:
        raise RequestError(
            f"Supply between 1 and {MAX_ATTACH_IMAGES} image files.", "invalid_request"
        )
    from akb import inbox

    for path in files:
        inbox.reject_held_path(config, path, conn)
    row = conn.execute("SELECT payload FROM sources WHERE id = ?", (source_id,)).fetchone()
    if row is None:
        raise RequestError("No source matches that ID.", "not_found")
    validated = []
    for path in files:
        try:
            supplied = read_file(path)
        except AKBError as err:
            raise RequestError(str(err), "invalid_request") from None
        if supplied.suffix not in IMAGE_SUFFIXES:
            raise RequestError(
                f"Expected an image file (.png, .jpg, .jpeg, .webp), got '{supplied.suffix}'.",
                "invalid_request",
            )
        digest = hashlib.sha256(supplied.data).hexdigest()
        validated.append((supplied, digest))

    data = json.loads(row["payload"])
    existing_images = list(data.get("attached_images") or [])
    if len(existing_images) + len(validated) > MAX_ATTACH_IMAGES:
        raise RequestError(
            f"Attaching these images would exceed the maximum of {MAX_ATTACH_IMAGES} images per source.",
            "invalid_request",
        )
    existing_bytes = sum(int(item.get("bytes", 0)) for item in existing_images)
    incoming_bytes = sum(len(sup.data) for sup, _ in validated)
    if existing_bytes + incoming_bytes > MAX_ATTACH_TOTAL_BYTES:
        raise RequestError(
            "Aggregate attached image size exceeds maximum workspace limit.",
            "invalid_request",
        )
    existing_hashes = {item.get("sha256") for item in existing_images}
    if dry_run:
        return {
            "dry_run": True,
            "source_id": source_id,
            "existing_images": len(existing_images),
            "would_attach": sum(1 for _, dig in validated if dig not in existing_hashes),
            "files": [
                {
                    "ordinal": len(existing_images) + i + 1,
                    "suffix": sup.suffix,
                    "sha256": dig,
                    "duplicate": dig in existing_hashes,
                }
                for i, (sup, dig) in enumerate(validated)
            ],
        }

    sources_root = managed_child(config.workspace, "sources")
    sources_root.mkdir(exist_ok=True)
    src_dir = managed_child(sources_root, source_id)
    src_dir.mkdir(exist_ok=True)
    img_dir = managed_child(src_dir, "images")
    img_dir.mkdir(exist_ok=True)

    attached = []
    skipped_duplicates = 0
    stamp = now()
    next_ordinal = max((int(item.get("ordinal", 0)) for item in existing_images), default=0) + 1
    for supplied, digest in validated:
        if digest in existing_hashes:
            skipped_duplicates += 1
            continue
        fname = f"image_{next_ordinal:04d}{supplied.suffix}"
        dest = managed_child(img_dir, fname)
        try:
            with dest.open("xb") as handle:
                handle.write(supplied.data)
        except FileExistsError:
            raise RequestError(
                f"Target image file '{fname}' already exists; refusing to overwrite.",
                "artifact_conflict",
            ) from None
        entry = {
            "ordinal": next_ordinal,
            "relative_path": f"sources/{source_id}/images/{fname}",
            "sha256": digest,
            "bytes": len(supplied.data),
            "attached_at": stamp,
        }
        existing_images.append(entry)
        existing_hashes.add(digest)
        attached.append(entry)
        next_ordinal += 1

    data["attached_images"] = existing_images
    data["availability"] = "media_available"
    data["evidence_state"] = "user_supplied_images"
    if attached:
        data.setdefault("provenance", []).append(
            {"origin": "user_supplied_images", "count": len(attached), "attached_at": stamp}
        )
    with conn:
        conn.execute("UPDATE sources SET payload = ? WHERE id = ?", (json_text(data), source_id))
    return {
        "dry_run": False,
        "source_id": source_id,
        "attached": len(attached),
        "skipped_duplicates": skipped_duplicates,
        "total_images": len(existing_images),
        "images": attached,
    }
