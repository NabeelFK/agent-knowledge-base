"""Fixed service adapters reached through the authorized gateway."""

import base64
import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote_plus, urlsplit, urlunsplit

from akb import collections, inbox, ingestion, reassessment, retention, retrieval, search, semantic
from akb.access_paths import Boundary, allowed_import, outside, read_bounded
from akb.config import RETENTION, SEARCH_SCOPES, Config
from akb.config_schema import SETTINGS
from akb.config_service import ConfigurationService
from akb.errors import AKBError, RequestError
from akb.intelligence.ollama import loopback_endpoint
from akb.intelligence.pipeline import import_record
from akb.intelligence.visuals import review_visual
from akb.library import (
    IMAGE_SUFFIXES,
    TEXT_SUFFIXES,
    Supplied,
    checked_text,
    import_source,
    label,
    store,
    supplied_file,
    validate_url,
)
from akb.notes import refresh
from akb.paths import SOURCE_ID, managed_file
from akb.permissions import AuthorizationError, Policy
from akb.records import DECISIONS, decide
from akb.related import related
from akb.resources import TYPES, attach, correct, resource
from akb.storage import database, processor_lock

RESOURCE_ID = re.compile(r"res-[a-f0-9]{20}")
VISUAL_ID = re.compile(r"visual-[a-f0-9]{24}")
RUN_ID = re.compile(r"reassess-[a-f0-9]{32}")
EVIDENCE_FILE = re.compile(r"evidence(?:-[a-f0-9]{24})?\.json")
URL_CREDENTIAL = re.compile(
    r"(?:.*(?:token|secret|password|credential|signature).*|key|api.?key|sig|authorization|auth|x-amz-.*)",
    re.I,
)


@dataclass(frozen=True)
class Invocation:
    config: Config
    settings: ConfigurationService
    policy: Policy
    workspace: Boundary
    config_file: Path

    def read(self):
        return database(self.config.database, readonly=True)

    def page(self, args, usual=10):
        limit = self.policy.limit("results")
        return {
            "limit": bounded(args, "limit", limit, min(usual, limit)),
            "offset": bounded(args, "offset", 100_000, 0, minimum=0),
        }


def invalid() -> RequestError:
    return RequestError("An operation argument is missing or invalid.", "invalid_request")


def bounded(args, name, maximum, default=None, *, minimum=1) -> int:
    value = args.get(name, default)
    if type(value) is not int or value < minimum:
        raise invalid()
    if value > maximum:
        raise RequestError(
            "Request exceeds the authorized operation limit.", "operation_limit_exceeded"
        )
    return value


def string(args, name, maximum=160, *, default=None) -> str:
    value = args.get(name, default)
    if not isinstance(value, str) or len(value) > maximum or "\x00" in value:
        raise invalid()
    return value


def identifier(args, name, pattern=SOURCE_ID) -> str:
    value = string(args, name)
    if not pattern.fullmatch(value):
        raise invalid()
    return value


def boolean(args, name, default=False) -> bool:
    value = args.get(name, default)
    if type(value) is not bool:
        raise invalid()
    return value


def choice(args, name, values, *, default=None):
    value = string(args, name, default=default)
    if value not in values:
        raise invalid()
    return value


def public_url(value: str) -> str | None:
    try:
        url = urlsplit(value)
    except ValueError:
        return None
    if url.scheme not in {"http", "https"}:
        return None

    def clean(parts: str) -> str:
        return "&".join(
            item
            for item in parts.split("&")
            if not URL_CREDENTIAL.fullmatch(unquote_plus(item.partition("=")[0]))
        )

    return urlunsplit(
        (url.scheme, url.netloc.rsplit("@", 1)[-1], url.path, clean(url.query), clean(url.fragment))
    )


def safe_output(value):
    """Remove filesystem locators in structured results. User content stays data."""
    if isinstance(value, list):
        return [safe_output(item) for item in value]
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key in {"path", "database", "media_artifact", "local_path"}:
                continue
            if key in {"url", "source_url", "origin_url"} and isinstance(item, str):
                item = public_url(item)
            result[key] = safe_output(item)
        return result
    return value


def scoped_config(key) -> bool:
    spec = SETTINGS[key]
    return spec.sensitive or spec.filesystem or spec.external_access


def config_result(ctx, action, args, preview):
    if action == "config.get":
        key = string(args, "key") if "key" in args else None
        result = ctx.settings.inspect(key)
        settings = result["settings"] if key is None else [result["setting"]]
        for setting in settings:
            if scoped_config(setting["key"]):
                setting.update(default=None, configured=None, effective=None, redacted=True)
        # Derived settings contain absolute filesystem locations.
        return {
            name: result[name] for name in ("settings", "setting", "precedence") if name in result
        }
    updates = args.get("updates", {})
    resets = args.get("resets", [])
    if not isinstance(updates, dict) or not isinstance(resets, list) or not (updates or resets):
        raise invalid()
    keys = [*updates, *resets]
    if any(not isinstance(key, str) or key not in SETTINGS for key in keys):
        raise RequestError(
            "Only supported ordinary configuration settings can be changed.", "unknown_setting"
        )
    if any(scoped_config(key) for key in keys):
        if preview:
            return {
                "changes": [
                    {"key": key, "sensitive": scoped_config(key)} for key in sorted(set(keys))
                ],
                "approval_required": True,
                "applicable": False,
                "authorization": "local_administration",
            }
        raise AuthorizationError(
            "Change sensitive settings through local configuration administration.",
            "sensitive_configuration",
        )
    if ctx.settings.effective().workspace != ctx.workspace.path:
        raise outside()
    change = ctx.settings.prepare(updates=updates, resets=resets)
    report = change.report
    # Recheck every change from the shared service, including resets and runtime effects.
    if any(
        item["requires_authorization"]
        or item["external_access"]
        or item["filesystem_access"]
        or item["key"] not in keys
        or scoped_config(item["key"])
        for item in report["changes"]
    ):
        raise AuthorizationError(
            "The proposed change affects protected settings.", "sensitive_configuration"
        )
    if not preview:
        if ctx.settings.effective().workspace != ctx.workspace.path:
            raise outside()
        report = ctx.settings.apply(change)
    return {
        name: report[name]
        for name in ("changes", "warnings", "would_write", "applied")
        if name in report
    }


def evidence_reader(ctx, source):
    def read(path):
        if not EVIDENCE_FILE.fullmatch(path.name) or path.parent.name != source:
            raise outside()
        data = read_bounded(path, ctx.workspace, ctx.policy.limit("evidence_bytes"))
        value = json.loads(data)
        if not isinstance(value, dict) or value.get("source_id") != source:
            raise outside()
        return value

    return read


def visual(ctx, row, image=False):
    relative = row["file"]
    if not relative.startswith("visuals/"):
        raise outside()
    path = managed_file(ctx.config.workspace, relative)
    result = {key: row[key] for key in ("id", "source_id", "seconds", "review", "sha256")}
    media_type = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
    }.get(path.suffix.lower())
    if not media_type:
        raise outside()
    result["media_type"] = media_type
    if image:
        data = read_bounded(path, ctx.workspace, ctx.policy.limit("visual_bytes"), hard_links=True)
        if hashlib.sha256(data).hexdigest() != row["sha256"]:
            raise outside()
        result["base64"] = base64.b64encode(data).decode("ascii")
    return result


def read_operation(ctx, action, args):
    config = ctx.config
    with ctx.read() as conn:
        if action == "index.status":
            return retrieval.index_state(retrieval.ready(conn))
        if action == "retention.plan":
            key = identifier(args, "source_id")
            category = choice(args, "category", RETENTION)
            days = bounded(args, "minimum_days", 9999, 0, minimum=0)
            plan = retention.plan(conn, config, {category: days}, key)
            return {
                "source_id": key,
                "category": category,
                "files": len(plan.items),
                "bytes": sum(item.size for item in plan.items),
                "kept": plan.skipped,
            }
        if action == "knowledge.search":
            filters = {}
            for key in ("kind", "relevance", "category", "tag"):
                if key in args:
                    filters[key] = (string(args, key),)
            group = string(args, "collection") if "collection" in args else None
            query = string(args, "query", 500) if "query" in args else None
            visuals = boolean(args, "visuals")
            mode = choice(args, "mode", semantic.MODES) if "mode" in args else None
            local = "intelligence.local" in ctx.policy.permissions
            if mode in semantic.MODES[1:] and not local:
                raise AuthorizationError(
                    "Searching by meaning requires intelligence.local. Review local permissions.",
                    "permission_denied",
                )
            return retrieval.search(
                conn,
                config,
                query,
                search.Filters(filters, visuals=visuals, collection=group),
                mode=mode,
                scope=choice(args, "scope", SEARCH_SCOPES) if "scope" in args else None,
                model=local,
                timeout=ctx.policy.limit("local_timeout"),
                read_evidence=lambda path: evidence_reader(ctx, path.parent.name)(path),
                **ctx.page(args, config.search.results),
            )
        if action == "knowledge.related":
            key = string(args, "id")
            if not (SOURCE_ID.fullmatch(key) or RESOURCE_ID.fullmatch(key)):
                raise invalid()
            return related(
                conn,
                config,
                key,
                search.Filters(
                    {"kind": (string(args, "kind"),)} if "kind" in args else {},
                    collection=string(args, "collection") if "collection" in args else None,
                ),
                **ctx.page(args, config.search.results),
            )
        if action == "knowledge.get":
            return retrieval.knowledge(conn, config, identifier(args, "source_id"))
        if action == "sources.get":
            return retrieval.source(conn, config, identifier(args, "source_id"))
        if action in {"sources.list", "processing.status"}:

            def selected(key):
                return (string(args, key),) if key in args else ()

            return retrieval.sources(
                conn,
                config,
                status=selected("status"),
                relevant=selected("relevance"),
                platform=selected("platform"),
                eligible=boolean(args, "eligible"),
                **ctx.page(args),
            )
        if action == "statistics.get":
            return retrieval.statistics(conn, config)
        if action == "evidence.get":
            source = identifier(args, "source_id")
            kinds = args.get("kinds", [])
            if not isinstance(kinds, list) or any(
                not isinstance(kind, str) or kind not in retrieval.EVIDENCE_KINDS for kind in kinds
            ):
                raise invalid()
            reference = string(args, "reference", 80) if "reference" in args else None
            found = retrieval.evidence(
                conn,
                config,
                source,
                kinds=tuple(kinds),
                reference=reference,
                read_evidence=evidence_reader(ctx, source),
                **ctx.page(args),
            )
            names = ("source_id", "knowledge_state", "knowledge_notice", "evidence", "items")
            result = {key: found[key] for key in (*names, "counts", "page")}
            if reference is not None:
                # A visual reference selects a frame description, which is not original text.
                result["observations"] = found["observations"]
                result["visual_ids"] = [item["visual_id"] for item in found["visuals"]]
            return result
        if action == "visuals.get":
            conn = retrieval.ready(conn)
            row = conn.execute(
                "SELECT * FROM visuals WHERE id = ?", (identifier(args, "visual_id", VISUAL_ID),)
            ).fetchone()
            if row is None:
                raise RequestError(retrieval.unknown_visual(args["visual_id"]), "not_found")
            return visual(ctx, row, image=boolean(args, "image"))
        if action == "visuals.list":
            conn = retrieval.ready(conn)
            key = identifier(args, "source_id")
            retrieval.source_row(conn, key)
            page = ctx.page(args)
            total = conn.execute(
                "SELECT count(*) FROM visuals WHERE source_id = ?", (key,)
            ).fetchone()[0]
            rows = conn.execute(
                "SELECT * FROM visuals WHERE source_id = ? ORDER BY seconds, id LIMIT ? OFFSET ?",
                (key, page["limit"], page["offset"]),
            )
            items = [visual(ctx, row) for row in rows]
            return {
                "visuals": items,
                "page": retrieval.page(total, page["limit"], page["offset"], len(items)),
            }
        if action == "resources.get":
            key = identifier(args, "resource_id", RESOURCE_ID)
            content = boolean(args, "content")
            offset = args.get("content_offset", 0)
            if type(offset) is not int or offset < 0 or (offset and not content):
                raise invalid()
            found = retrieval.resource(conn, config, key)
            if content:
                found["resource_text"] = retrieval.resource_text(conn, config, key, offset=offset)
            return found
        if action == "resources.list":
            return retrieval.resources(
                conn,
                config,
                missing=boolean(args, "missing"),
                kind=choice(args, "kind", {*TYPES, ""}, default="") or None,
                **ctx.page(args),
            )
        if action == "collections.list":
            return collections.list_collections(conn, **ctx.page(args))
        if action == "collections.get":
            return collections.members(conn, string(args, "collection"), **ctx.page(args))
        if action == "collections.item":
            kind = choice(args, "kind", {"source", "resource"})
            item = identifier(args, "item_id", SOURCE_ID if kind == "source" else RESOURCE_ID)
            return collections.item_collections(conn, kind, item, **ctx.page(args))
        if action == "reassessment.history":
            return reassessment.history(conn, **ctx.page(args))
        if action == "reassessment.status":
            return reassessment.status(conn, identifier(args, "run_id", RUN_ID))
    raise AssertionError("Read operation has no adapter")


def approved_file(ctx, value):
    path, boundary = allowed_import(value, ctx.policy.imports)
    inbox.reject_held_path(ctx.config, path)
    if path == ctx.config_file or path.suffix.lower() not in (
        TEXT_SUFFIXES.keys() | IMAGE_SUFFIXES
    ):
        raise outside()
    return supplied_file(path, read_bounded(path, boundary, ctx.policy.limit("import_bytes")))


def manual_input(ctx, action, args):
    if action == "resources.register":
        supplied = Supplied("url", validate_url(string(args, "url", 2048)).encode("utf-8"))
    elif action == "knowledge.import":
        supplied = approved_file(ctx, string(args, "file", 4096))
    else:
        limit = ctx.policy.limit("import_bytes")
        raw = string(args, "text", limit).encode("utf-8")
        if len(raw) > limit:
            raise RequestError(
                "Text exceeds the authorized size limit.", "operation_limit_exceeded"
            )
        supplied = checked_text(raw)
    kind = (
        choice(args, "kind", TYPES)
        if action == "resources.register"
        else choice(
            args,
            "kind",
            {*TYPES, ""},
            default="skill" if supplied.name.casefold() == "skill.md" else "",
        )
    )
    return supplied, {
        "type": kind,
        "title": string(args, "title", 200, default=""),
        "category": string(args, "category", 60, default=""),
        "description": "",
        "creator": "",
        "origin_url": "",
        "tags": [],
    }


def write_operation(ctx, action, args, expected=None):
    config = ctx.config
    if action == "resources.attach":
        key = identifier(args, "resource_id", RESOURCE_ID)
        if ("file" in args) == ("url" in args):
            raise invalid()
        supplied = approved_file(ctx, string(args, "file", 4096)) if "file" in args else None
        description = label(string(args, "description", 1000, default=""), "description", 1000)
        url = None if supplied else validate_url(string(args, "url", 2048))
        with processor_lock(config.workspace), database(config.database) as conn:
            resource(conn, key)
            fields = {"method": "supplied by user", "description": description}
            if supplied:
                stored = store(config.workspace, supplied)
                changed = attach(
                    conn,
                    key,
                    "file",
                    stored,
                    filename=supplied.name,
                    digest=supplied.digest,
                    **fields,
                )
            else:
                changed = attach(conn, key, "url", url, **fields)
            search.update(conn, config)
        return {"resource_id": key, "changed": changed}
    if action == "sources.register":
        url = string(args, "url", 2048)
        dry_run = boolean(args, "dry_run")
        if dry_run:
            with ctx.read() as conn:
                return ingestion.register_url(conn, url, dry_run=True, origin="agent_url")
        with processor_lock(config.workspace), database(config.database) as conn:
            return ingestion.register_url(conn, url, dry_run=False, origin="agent_url")
    if action in {"knowledge.add", "knowledge.import", "resources.register"}:
        supplied, details = manual_input(ctx, action, args)
        with processor_lock(config.workspace), database(config.database) as conn:
            post, created = import_source(conn, config, supplied, details)
            import_record(config, post)
            refresh(conn, config, post["id"])
            search.update(conn, config)
            return {"source_id": post["id"], "created": created}
    if action == "collections.membership":
        entries = []
        for kind, key, pattern in (
            ("source", "sources", SOURCE_ID),
            ("resource", "resources", RESOURCE_ID),
        ):
            values = args.get(key, [])
            if not isinstance(values, list):
                raise invalid()
            bounded({key: len(values) + len(entries)}, key, ctx.policy.limit("members"), minimum=0)
            entries.extend((kind, identifier({"id": value}, "id", pattern)) for value in values)
        add = boolean(args, "add", True)
        if not entries:
            raise invalid()
    with processor_lock(config.workspace), database(config.database) as conn:
        if action == "index.refresh_source":
            key = identifier(args, "source_id")
            maximum = ctx.policy.limit("results")
            search.require(conn)
            retrieval.source_row(conn, key)
            entries = (
                key,
                *(
                    row[0]
                    for row in conn.execute(
                        "SELECT DISTINCT resource_id FROM resource_references WHERE source_id = ? LIMIT ?",
                        (key, maximum),
                    )
                ),
            )
            bounded({"entries": len(entries)}, "entries", maximum)
            search.touch(conn, [key])
            failed = search.update(conn, config, entries=entries)
            return {"source_id": key, "entries": len(entries), "failed": len(failed)}
        if action == "visuals.review":
            key = identifier(args, "visual_id", VISUAL_ID)
            state = choice(args, "review", {"automatic", "verified", "rejected"})
            return {"visual_id": key, "source_id": review_visual(conn, key, state), "review": state}
        if action == "collections.create":
            return collections.create(
                conn, string(args, "name", 120), string(args, "description", 1000, default="")
            )
        if action == "collections.update":
            return collections.update(
                conn,
                string(args, "collection"),
                name=string(args, "name", 120) if "name" in args else None,
                description=string(args, "description", 1000) if "description" in args else None,
            )
        if action == "collections.membership":
            return collections.change_members(conn, string(args, "collection"), entries, add=add)
        if action == "collections.delete":
            assert expected is not None
            return collections.delete(
                conn,
                string(args, "collection"),
                expected=expected,
                maximum=ctx.policy.limit("members"),
            )
        if action == "resources.update":
            key = identifier(args, "resource_id", RESOURCE_ID)
            changes = {}
            if "name" in args:
                changes["name"] = string(args, "name", 200)
            if "kind" in args:
                changes["type"] = choice(args, "kind", {*TYPES, "detected"})
            if "verification" in args:
                changes["verification"] = choice(args, "verification", {"verified", "unverified"})
            changed = correct(conn, key, changes)
            search.update(conn, config)
            return {"resource_id": key, "changed": changed}
        if action == "relevance.set":
            key = identifier(args, "source_id")
            changed = decide(
                conn,
                key,
                choice(args, "decision", DECISIONS),
                string(args, "reason", 500, default=""),
            )
            search.update(conn, config)
            return {"source_id": key, "changed": changed}
    raise AssertionError("Write operation has no adapter")


def reassess(ctx, action, args):
    if action != "reassessment.plan":
        selected_provider = ctx.config.providers.reassessment or ctx.config.providers.default
        if selected_provider != "ollama" or ctx.config.providers.fallback == "explicit_external":
            raise AuthorizationError(
                "Agent-mediated reassessment is restricted to the local loopback provider.",
                "external_access_denied",
            )
        # Reuse the same loopback-only rules as the real provider, before any run or contact.
        try:
            loopback_endpoint(ctx.config.ollama.endpoint)
        except AKBError:
            raise AuthorizationError(
                "The configured endpoint is outside the permitted local provider.",
                "external_access_denied",
            ) from None
        if ctx.config.ollama.timeout > ctx.policy.limit("local_timeout"):
            raise RequestError(
                "The configured model timeout exceeds the authorized limit.",
                "operation_limit_exceeded",
            )
    maximum = ctx.policy.limit("reassessment")
    if action == "reassessment.resume":
        key = identifier(args, "run_id", RUN_ID)
        with ctx.read() as conn:
            work = reassessment.status(conn, key)
        if work["criteria"]["include_overridden"]:
            raise AuthorizationError(
                "This worklist requires direct local administration.", "permission_denied"
            )
        bounded({"limit": work["remaining_pending"]}, "limit", maximum, minimum=0)
        return reassessment.resume(ctx.config, key)
    limit = bounded(
        args, "limit", maximum, min(10, maximum) if action == "reassessment.plan" else None
    )
    selected = reassessment.Selection(
        source_id=identifier(args, "source_id") if "source_id" in args else None,
        relevance=string(args, "relevance") if "relevance" in args else None,
        status=string(args, "status") if "status" in args else None,
        platform=string(args, "platform") if "platform" in args else None,
        collection=string(args, "collection") if "collection" in args else None,
        stale_scope=boolean(args, "stale_scope"),
    )
    if action == "reassessment.plan":
        with ctx.read() as conn:
            return reassessment.plan(conn, ctx.config, selected, limit)
    return reassessment.execute(ctx.config, selected, limit)
