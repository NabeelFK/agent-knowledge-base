"""Read commands: parse the request, call the retrieval layer and print text or JSON."""

import argparse
import json
import sqlite3
import sys
import unicodedata
from datetime import date
from pathlib import Path

from akb import adapters, ingestion, retrieval, search, semantic
from akb.config import SEARCH_SCOPES, Config
from akb.errors import AKBError, RequestError
from akb.intelligence.spans import display_text
from akb.resources import AVAILABILITY, TYPES
from akb.storage import database, processor_lock

JSON_VERSION = 1
# An ordinary command adds at most this many passages. akb sync and akb index embed add all.
EMBED_LIMIT = 256
SEPARATOR = " | "
FIELD_LABELS = {
    "summary": "Summary",
    "recommendations": "Recommendations",
    "concepts": "Concepts",
    "claims": "Claims made by the source",
    "technical_list": "Listed items",
    "prompts": "Prompts shown in the source",
    "code": "Code and commands shown in the source",
    "screen_text": "Screen text, not verified",
}
ORIGIN_LABELS = {
    "metadata": "Details",
    "extracted": "Match",
    "source_quote": "Source text",
    "user_supplied": "Supplied by you",
    "unverified_observation": "Not verified",
}
CONTENT_LABELS = {
    "acquired": "content stored",
    "in_source": "content shown in the source",
    "link_only": "link only",
    "file_missing": "stored file missing or changed",
    "not_available": "content not available",
}


def shown(text: object) -> str:
    """Make untrusted text safe for a terminal. Control and direction codes are dropped."""
    return " ".join(
        "".join(
            char if not unicodedata.category(char).startswith("C") else " " for char in str(text)
        ).split()
    )


def block(text: str) -> str:
    """Print stored text line by line without letting it control the terminal."""
    lines = (
        "".join(
            char if char == "\t" or not unicodedata.category(char).startswith("C") else " "
            for char in line
        )
        for line in text.splitlines()
    )
    return "\n".join(f"  | {line}" for line in lines)


def short(text: object, limit: int = 240) -> str:
    value = shown(text)
    return value if len(value) <= limit else value[: limit - 3].rstrip() + "..."


def emit(value: dict) -> None:
    """Print one JSON object. ASCII escapes survive every Windows console code page."""
    text = json.dumps({"schema_version": JSON_VERSION, **value}, ensure_ascii=False)
    # A source can contain half of a surrogate pair, which strict JSON readers refuse.
    text = text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    print(json.dumps(json.loads(text), indent=2))


def emit_error(code: str, message: str) -> None:
    emit({"error": {"code": code, "message": message}})


def add_json(*parsers: argparse.ArgumentParser) -> None:
    for parser in parsers:
        parser.add_argument("--json", action="store_true", help="Print one JSON object")


def add_paging(parser: argparse.ArgumentParser, default: int | None) -> None:
    usual = "Default: the search.results setting" if default is None else f"Default {default}"
    parser.add_argument(
        "--limit", type=int, default=default, help=f"Results per page, 1 to 100. {usual}"
    )
    parser.add_argument("--offset", type=int, default=0, help="Results to skip. Default 0")


def add_parsers(commands) -> None:
    find = commands.add_parser("search", help="Search knowledge and resources")
    find.add_argument("query", nargs="*", help="Words, or a phrase in double quotes")
    # Windows PowerShell 5.1 drops double quotes inside arguments, so quoting is not enough.
    find.add_argument("--phrase", action="store_true", help="Match the words as one exact phrase")
    find.add_argument("--kind", choices=["knowledge", "resource"], help="Only this kind")
    find.add_argument("--collection", help="Knowledge collection name or ID")
    for name, text in (
        ("--category", "Category"),
        ("--tag", "Tag"),
        ("--platform", "Platform, such as instagram or manual"),
        ("--source-type", "Source type, such as reel, post, text, image or url"),
        ("--creator", "Exact creator name or account"),
    ):
        find.add_argument(name, action="append", default=[], help=f"{text}. Repeatable")
    for name, choices, text in (
        ("--type", TYPES, "Resource type"),
        ("--availability", AVAILABILITY, "Availability of a resource in its source"),
        (
            "--acquisition",
            ("not-acquired", "requested", "link-supplied", "acquired"),
            "What you obtained of a resource",
        ),
        ("--verification", ("unverified", "verified"), "Your own check of a resource"),
        ("--status", retrieval.STATUSES[:4], "Processing status of the source"),
        ("--relevance", retrieval.RELEVANCE[:3], "Relevance of the source"),
    ):
        find.add_argument(
            name,
            action="append",
            default=[],
            choices=choices,
            metavar=name[2:].upper(),
            help=f"{text}: {', '.join(choices)}. Repeatable",
        )
    find.add_argument(
        "--since", type=date.fromisoformat, help="Saved on or after this UTC date (YYYY-MM-DD)"
    )
    find.add_argument(
        "--until", type=date.fromisoformat, help="Saved before this UTC date (YYYY-MM-DD)"
    )
    find.add_argument(
        "--visuals",
        action="store_true",
        help="Only sources with retained frames, with the frames that fit the request",
    )
    find.add_argument(
        "--mode",
        choices=semantic.MODES,
        help="Compare words, meaning (semantic) or both (hybrid). Default: hybrid if "
        "search.semantic is on, otherwise keyword",
    )
    find.add_argument("--scope", choices=SEARCH_SCOPES, help="Override search.scope for this query")
    add_paging(find, None)

    near = commands.add_parser("related", help="Find knowledge related to a source or resource")
    near.add_argument("id", help="Source or resource ID")
    near.add_argument("--kind", choices=["knowledge", "resource"], help="Only this kind")
    near.add_argument("--collection", help="Knowledge collection name or ID")
    add_paging(near, None)

    get = commands.add_parser("get", help="Show the knowledge of one source")
    get.add_argument("id", help="Source ID")
    get.add_argument("--content", action="store_true", help="Include the text of an import")

    proof = commands.add_parser("evidence", help="Show the original material of one source")
    proof.add_argument("id", help="Source ID")
    proof.add_argument("--ref", help="One evidence ID or frame ID")
    proof.add_argument(
        "--kind",
        action="append",
        default=[],
        choices=list(retrieval.EVIDENCE_KINDS),
        help="Kind of evidence. Repeatable. Default: caption, speech and ocr-block",
    )
    add_paging(proof, 20)

    group = commands.add_parser("sources", help="Review every import, including skipped ones")
    actions = group.add_subparsers(dest="action", required=True)
    rows = actions.add_parser("list", help="List sources in import order")
    rows.add_argument("--status", action="append", default=[], choices=retrieval.STATUSES)
    rows.add_argument("--relevance", action="append", default=[], choices=retrieval.RELEVANCE)
    rows.add_argument("--platform", action="append", default=[], help="Platform. Repeatable")
    rows.add_argument("--overridden", action="store_true", help="Only sources you decided on")
    rows.add_argument(
        "--eligible", action="store_true", help="Unfinished sources made relevant by reassessment"
    )
    rows.add_argument(
        "--errors", action="store_true", help="Only sources whose last attempt failed"
    )
    add_paging(rows, 20)
    one = actions.add_parser("get", help="Show how AKB handled one source")
    one.add_argument("id", help="Source ID")
    adp = actions.add_parser("adapters", help="List built-in source adapters and capabilities")
    det = actions.add_parser("detect", help="Detect which adapter matches a URL (offline)")
    det.add_argument("url", help="Public HTTP(S) URL")
    reg = actions.add_parser("add", help="Register one source URL offline without downloading")
    reg.add_argument("url", help="Public HTTP(S) URL")
    reg.add_argument("--dry-run", action="store_true", help="Preview without modifying database")
    res = actions.add_parser("resolve", help="Resolve an unresolved short URL (network)")
    res.add_argument("id", help="Source ID")
    res.add_argument("--dry-run", action="store_true", help="Preview without network access")
    acq = actions.add_parser(
        "acquire", help="Acquire public metadata for a registered source (network)"
    )
    acq.add_argument("id", help="Source ID")
    acq.add_argument("--dry-run", action="store_true", help="Preview without network access")
    att = actions.add_parser(
        "attach-images",
        help="Attach ordered user-supplied images to an existing source (e.g. carousels/slideshows)",
    )
    att.add_argument("id", help="Source ID")
    att.add_argument(
        "--file",
        dest="files",
        action="append",
        required=True,
        type=Path,
        help="Image file (.png, .jpg, .jpeg, .webp). Repeatable in order.",
    )
    att.add_argument("--dry-run", action="store_true", help="Validate without storing images")
    add_json(adp, det, reg, res, acq, att)

    stats = commands.add_parser("stats", help="Count sources, knowledge, resources and frames")

    group = commands.add_parser("index", help="Check or rebuild the search index")
    actions = group.add_subparsers(dest="action", required=True)
    state = actions.add_parser("status", help="Compare the index with the stored records")
    again = actions.add_parser("rebuild", help="Build the search index again from stored records")
    vectors = actions.add_parser(
        "embed", help="Add what is missing in the semantic index, with a local embedding model"
    )
    vectors.add_argument("--limit", type=int, help="Add at most this many passages")
    vectors.add_argument("--remove", action="store_true", help="Delete the semantic index instead")
    add_json(find, near, get, proof, rows, one, stats, state, again, vectors)


def more(page: dict) -> None:
    if page["next_offset"] is not None:
        print(f"Next page: --offset {page['next_offset']}")


def count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


def origin(item: dict) -> str:
    """Summarize where a source came from on one line."""
    parts = [item["platform"], item["creator"], item["saved_on"] and f"saved {item['saved_on']}"]
    return SEPARATOR.join(shown(part) for part in parts if part)


def resource_line(item: dict) -> str:
    parts = [
        *([item["type"]] if item["type"] != item["name"] else []),
        item["availability"],
        item["acquisition"],
        "verified by you" if item["verification"] == "verified" else "not verified",
        CONTENT_LABELS[item["content"]],
        *(f"keyword {shown(word)}" for word in item["keywords"]),
    ]
    return SEPARATOR.join(parts)


def search_command(config: Config, args: argparse.Namespace) -> int:
    text = " ".join(args.query) if args.query else None
    if args.phrase:
        text = '"{}"'.format((text or "").replace('"', " "))
    filters = search.Filters(
        {
            "kind": (args.kind,) if args.kind else (),
            "category": tuple(args.category),
            "tag": tuple(value.lstrip("#") for value in args.tag),
            "platform": tuple(args.platform),
            "source_type": tuple(args.source_type),
            "creator": tuple(args.creator),
            "type": tuple(args.type),
            "availability": tuple(args.availability),
            "acquisition": tuple(args.acquisition),
            "verification": tuple(args.verification),
            "status": tuple(args.status),
            "relevance": tuple(args.relevance),
        },
        since=args.since.isoformat() if args.since else None,
        until=args.until.isoformat() if args.until else None,
        visuals=args.visuals,
        collection=args.collection,
    )
    with database(config.database, readonly=True) as conn:
        found = retrieval.search(
            conn,
            config,
            text,
            filters,
            limit=args.limit,
            offset=args.offset,
            mode=args.mode,
            scope=args.scope,
        )
    if args.json:
        emit(found)
        return 0
    if found["match"] == "any" and found["results"]:
        print(
            "Nothing contains every word. These results contain at least one of them"
            + (" or have a similar meaning.\n" if found["mode"] == "hybrid" else ".\n")
        )
    elif found["match"] == "meaning" and found["mode"] == "hybrid" and found["results"]:
        print("Nothing contains these words. These results have a similar meaning.\n")
    show_results(found, args.offset)
    return 0


REASON_LABELS = {
    "resource": "Same resource",
    "source": "From the same source",
    "meaning": "Similar meaning",
    "tags": "Same tags",
    "words": "Same words",
}


def related_command(config: Config, args: argparse.Namespace) -> int:
    from akb.related import related

    filters = search.Filters(
        {"kind": (args.kind,) if args.kind else ()}, collection=args.collection
    )
    with database(config.database, readonly=True) as conn:
        found = related(conn, config, args.id, filters, limit=args.limit, offset=args.offset)
    if args.json:
        emit(found)
        return 0
    show_results(found, args.offset)
    return 0


def show_results(found: dict, offset: int) -> None:
    for number, item in enumerate(found["results"], offset + 1):
        title = shown(item["title"])
        if item["resource"] and title == item["resource"]["type"] and item["sources"]:
            # Sources often offer a prompt or skill without naming it.
            title = f"{title.capitalize()} from {shown(item['sources'][0]['title'] or 'a source')}"
        print(f"{number}. {title}")
        if item["resource"]:
            print(f"   {resource_line(item['resource'])}")
            if item["resource"]["url"]:
                print(f"   {shown(item['resource']['url'])}")
            others = [other for other in item["sources"] if other["source_id"] != item["source_id"]]
            for other in others[:3]:
                print(
                    f"   Mentioned in: {short(other['title'] or 'untitled', 80)} "
                    f"({other['source_id']})"
                )
            if (hidden := len(item["resource"]["source_ids"]) - len(item["sources"])) or others[3:]:
                print(f"   And {count(hidden + len(others[3:]), 'more source')}")
        if item["source_id"]:
            details = [shown(item["category"] or ""), origin(item)]
            if item["visuals"]:
                details.append(count(item["visuals"], "frame"))
            if item["status"] != "complete":
                details.append(f"status {item['status']}")
            print(f"   {SEPARATOR.join(part for part in details if part)}")
            if item["knowledge_notice"]:
                print(f"   {item['knowledge_notice']}")
        if item["tags"]:
            print(f"   Tags: {short(', '.join(item['tags']), 120)}")
        if item["match"]["excerpt"] not in ("", item["title"]):
            meaning = ", similar meaning" if item["match"]["found_by"] == ["meaning"] else ""
            print(
                f"   {ORIGIN_LABELS[item['match']['origin']]}{meaning}: "
                f"{short(item['match']['excerpt'])}"
            )
        if item["match"]["evidence"]:
            print(
                "   Evidence: "
                + ", ".join(
                    shown(ref["evidence_id"])
                    + (f" ({ref['source_id']})" if ref["source_id"] != item["source_id"] else "")
                    for ref in item["match"]["evidence"]
                )
            )
        for frame in item.get("frames", []):
            text = f": {short(frame['description'], 160)}" if frame["description"] else ""
            words = f" | shows {shown(', '.join(frame['words']))}" if frame["words"] else ""
            print(f"   Frame {frame['seconds']:g}s {frame['visual_id']}{words}{text}")
        for reason in item.get("reasons", []):
            values = f": {short(', '.join(reason['values']), 160)}" if reason["values"] else ""
            print(f"   {REASON_LABELS[reason['kind']]}{values}")
        if not item["current"]:
            print("   Changed since it was indexed. Run akb sync.")
        print(f"   {item['id']}\n")
    print(f"{count(found['page']['total'], 'result')}.")
    more(found["page"])
    for note in found["notes"]:
        print(shown(note))


def get_command(config: Config, args: argparse.Namespace) -> int:
    with database(config.database, readonly=True) as conn:
        found = retrieval.knowledge(conn, config, args.id, content=args.content)
    if args.json:
        emit(found)
        return 0
    print(shown(found["title"] or "No stored knowledge yet"))
    print(f"ID: {found['source_id']}")
    print(f"Source: {origin(found)}" + (f" | {shown(found['url'])}" if found["url"] else ""))
    if found["category"]:
        print(f"Category: {shown(found['category'])}")
    if found["tags"]:
        print(f"Tags: {shown(', '.join(found['tags']))}")
    print(f"Status: {found['status']} | {relevance_line(found['relevance_details'])}")
    if imported := found["imported"]:
        detail = imported["filename"] or imported["kind"]
        state = f", stored file {imported['file']['state']}" if imported["file"] else ""
        print(f"Imported by you: {shown(detail)}{state}")
        if imported["description"]:
            print(f"Description: {shown(imported['description'])}")
        if imported["text"] is not None:
            print(block(imported["text"]))
        elif imported["file"] and imported["kind"] == "text":
            print("Add --content to print the stored text.")
    written = (found["knowledge"] or {}).get("synthesis") or {}

    def keys(entry: dict) -> str:
        names = ", ".join(entry.get("evidence", []))
        unverified = " (frame description, not verified)" if entry.get("frames") else ""
        return f" [{names}]{unverified}" if names else ""

    if overview := written.get("overview"):
        print(f"\nSummary by AKB\n{shown(overview['text'])}{keys(overview)}")
    for name, label in (("takeaways", "Key takeaways"), ("applications", "How to apply it")):
        if written.get(name):
            print(f"\n{label}")
            for entry in written[name]:
                print(f"- {shown(entry['text'])}{keys(entry)}")
    if written.get("suggestions"):
        print("\nSuggestions from AKB, not from the source")
        for entry in written["suggestions"]:
            print(f"- {shown(entry['text'])}")
    for name, label in FIELD_LABELS.items():
        rows = (found["knowledge"] or {}).get(name, [])
        if not rows:
            continue
        print(f"\n{label}")
        for item in rows[:8] if name == "screen_text" else rows:
            text = item["quote"] if name in {"prompts", "code"} else item["text"]
            context = f"{shown(item['context'])} " if item["context"] else ""
            print(f"- {context}{shown(display_text(text))} [{item['evidence_id']}]")
    if found["observations"]:
        print(f"\n{observation_heading(found['observations'])}")
        for item in found["observations"]:
            print(f"- {item['seconds']:g}s {shown(item['text'])} [{item['evidence_id']}]")
    if missing := (found["knowledge"] or {}).get("missing"):
        print(f"\nNot provided by the source: {', '.join(missing).replace('_', ' ')}")
    if found["resources"]:
        print("\nResources")
        for item in found["resources"]:
            print(f"- {shown(item['name'])} | {resource_line(item)}")
            print(f"  {item['resource_id']}")
    if frames := [item for item in found["visuals"] if item["selected"]]:
        print("\nRetained frames")
        for item in frames:
            print(visual_line(item))
    if found["limitations"]:
        print("\nKeep in mind")
        for item in found["limitations"]:
            print(f"- {shown(item['message'])}")
    print(f"\nOriginal material: akb evidence {found['source_id']}")
    return 0


def observation_heading(found: list[dict]) -> str:
    models = sorted({shown(item["model"]) for item in found if item["model"]})
    return f"Automatic frame descriptions, not verified ({', '.join(models) or 'model unknown'})"


def relevance_line(found: dict) -> str:
    """State the automated outcome and the reader's decision separately."""
    parts = [f"automated relevance {found['automated']}"] if found["automated"] else []
    if found["yours"]:
        parts.append(f"you decided {found['yours']}")
    if not parts:
        parts.append("added by you" if found["effective"] == "relevant" else "not assessed yet")
    return ", ".join(parts)


def visual_line(item: dict) -> str:
    state = "" if item["file"]["state"] == "available" else f" | file {item['file']['state']}"
    review = "selected automatically" if item["review"] == "automatic" else item["review"]
    replaced = "" if item["selected"] else " | replaced"
    return f"- {item['seconds']:g}s {item['visual_id']} | {review}{replaced}{state}"


def evidence_command(config: Config, args: argparse.Namespace) -> int:
    with database(config.database, readonly=True) as conn:
        found = retrieval.evidence(
            conn,
            config,
            args.id,
            reference=args.ref,
            kinds=tuple(args.kind),
            limit=args.limit,
            offset=args.offset,
        )
    if args.json:
        emit(found)
        return 0
    print(f"{shown(found['title'] or 'No stored knowledge yet')} ({found['source_id']})")
    if found["url"]:
        print(shown(found["url"]))
    print(f"Evidence: {found['evidence']['state']}")
    media = [f"{name} {state}" for name, state in found["media"].items() if state != "none"]
    if media:
        print(f"Media: {', '.join(media)}")
    if found["imported_file"]:
        print(f"Imported file: {found['imported_file']['state']}")
    labels = {
        "source_text": "original text",
        "user_supplied": "supplied by you",
        "automated_recognition": "recognized in a frame",
        "automated_transcription": "transcribed, without a time",
    }
    for item in found["items"]:
        moment = f", {item['seconds']:g}s" if item["seconds"] is not None else ""
        print(f"\n{item['evidence_id']} ({labels[item['origin']]}{moment})")
        # Instagram exports store some characters wrongly. JSON output has both forms.
        print(block(item["normalized"]))
    if found["quotes"]:
        print("\nExact quotes behind the knowledge")
        for item in found["quotes"]:
            problem = {True: "", False: " (differs from the evidence)"}.get(
                item["matches_evidence"], " (evidence not available)"
            )
            label = item["field"].replace("_", " ")
            print(
                f'- {label}: "{short(display_text(item["quote"]), 400)}" [{item["evidence_id"]}]{problem}'
            )
    if found["observations"]:
        print(f"\n{observation_heading(found['observations'])}")
        for item in found["observations"]:
            print(
                f"- {item['seconds']:g}s {item['evidence_id']} ({item['frame_id']}): "
                f"{shown(item['text'])}"
            )
    if found["visuals"]:
        print("\nRetained frames")
        for item in found["visuals"]:
            print(visual_line(item))
    if args.ref is None:
        totals = [f"{name} {number}" for name, number in found["counts"].items() if number]
        print(f"\nStored items: {', '.join(totals) or 'none'}. Select others with --kind.")
    more(found["page"])
    return 0


def sources_command(config: Config, args: argparse.Namespace) -> int:
    if args.action == "adapters":
        found = {"adapters": adapters.list_adapters()}
        if args.json:
            emit(found)
        else:
            for item in found["adapters"]:
                print(
                    f"{item['adapter']}  platform={item['platform']}  "
                    f"exports={','.join(item['export_formats']) or 'none'}"
                )
        return 0
    if args.action == "detect":
        adapter, normalized = adapters.detect_url(args.url)
        found = {
            "adapter": adapter.spec.id,
            "platform": normalized.platform,
            "source_id": normalized.source_id,
            "kind": normalized.kind,
            "original_url": normalized.original_url,
            "canonical_url": normalized.canonical_url,
            "identity_resolved": normalized.identity_resolved,
            "network_accessed": False,
        }
        if args.json:
            emit(found)
        else:
            print(f"{found['adapter']}  {found['source_id']}  {found['canonical_url']}")
        return 0
    if args.action == "add":
        if args.dry_run:
            with database(config.database, readonly=True) as conn:
                found = ingestion.register_url(conn, args.url, dry_run=True)
        else:
            with processor_lock(config.workspace), database(config.database) as conn:
                found = ingestion.register_url(conn, args.url, dry_run=False)
        if args.json:
            emit(found)
        else:
            print(f"{found['source_id']} {found['action']} ({found['platform']})")
        return 0
    if args.action == "resolve":
        if args.dry_run:
            with database(config.database, readonly=True) as conn:
                found = ingestion.resolve_source(conn, args.id, dry_run=True)
        else:
            with processor_lock(config.workspace), database(config.database) as conn:
                found = ingestion.resolve_source(
                    conn, args.id, dry_run=False, workspace=config.workspace
                )
        if args.json:
            emit(found)
        else:
            print(f"{found['source_id']} {found['action']}")
        return 0
    if args.action == "acquire":
        if args.dry_run:
            with database(config.database, readonly=True) as conn:
                found = ingestion.acquire_source(conn, config, args.id, dry_run=True)
        else:
            with processor_lock(config.workspace), database(config.database) as conn:
                found = ingestion.acquire_source(conn, config, args.id, dry_run=False)
        if args.json:
            emit(found)
        else:
            print(f"{found['source_id']} {found['availability']}")
        return 0
    if args.action == "attach-images":
        if args.dry_run:
            with database(config.database, readonly=True) as conn:
                found = ingestion.attach_source_images(
                    conn, config, args.id, args.files, dry_run=True
                )
        else:
            with processor_lock(config.workspace), database(config.database) as conn:
                found = ingestion.attach_source_images(
                    conn, config, args.id, args.files, dry_run=False
                )
        if args.json:
            emit(found)
        else:
            print(
                f"{found['source_id']} images={found.get('total_images', found.get('would_attach'))}"
            )
        return 0
    with database(config.database, readonly=True) as conn:
        if args.action == "get":
            found = retrieval.source(conn, config, args.id)
        else:
            found = retrieval.sources(
                conn,
                config,
                status=tuple(args.status),
                relevant=tuple(args.relevance),
                platform=tuple(args.platform),
                overridden=args.overridden,
                errors=args.errors,
                eligible=args.eligible,
                limit=args.limit,
                offset=args.offset,
            )
    if args.json:
        emit(found)
        return 0
    if args.action == "get":
        show_source(found, full=True)
        return 0
    for item in found["sources"]:
        show_source(item)
        print()
    print(f"{count(found['page']['total'], 'source')}.")
    more(found["page"])
    return 0


def show_source(item: dict, *, full: bool = False) -> None:
    print(f"{item['source_id']} | {item['status']}")
    if item["title"]:
        print(f"  {shown(item['title'])}")
    print(f"  {origin(item)}" + (f" | {shown(item['url'])}" if item["url"] else ""))
    relevance = item["relevance_details"]
    print(f"  Relevance: {relevance_line(relevance)}")
    reasons = [relevance[name] for name in ("subject", "topic") if relevance[name]]
    if reasons:
        print(f"  Automated reading: {shown(' / '.join(reasons))}")
    if relevance["reason"]:
        print(f"  Your reason: {shown(relevance['reason'])}")
    if item["failure"]:
        print(f"  Last attempt failed {item['failure']['at']}: {shown(item['failure']['message'])}")
    queue = item["queue"]
    if queue["error"]:
        print(f"  Media: {queue['state']}, {queue['error']}, {count(queue['attempts'], 'attempt')}")
    if not full:
        if item["caption"]:
            print(f"  Caption: {short(item['caption'], 160)}")
        return
    print(f"  Evidence: {item['evidence_state']} | record {item['record_state']}")
    for found in item["decisions"]:
        reason = f": {shown(found['reason'])}" if found["reason"] else ""
        print(f"  Decision {found['created_at']} {found['decision']}{reason}")
    for text in item["captions"]:
        print("  Caption:")
        print(block(text[:2000]))


def stats_command(config: Config, args: argparse.Namespace) -> int:
    with database(config.database, readonly=True) as conn:
        found = retrieval.statistics(conn, config)
    if args.json:
        emit(found)
        return 0

    def listed(values: dict) -> str:
        return ", ".join(f"{shown(name)} {number}" for name, number in values.items() if number)

    sources, resources = found["sources"], found["resources"]
    print(f"Sources: {sources['total']}")
    for label, values in (("status", sources["by_status"]), ("platform", sources["by_platform"])):
        if sources["total"]:
            print(f"  By {label}: {listed(values)}")
    print(f"  With your own relevance decision: {sources['overridden']}")
    print(f"  Last attempt failed: {sources['with_errors']}")
    print(f"Searchable knowledge: {found['knowledge']['total']}")
    if found["knowledge"]["total"]:
        print(f"  By category: {listed(found['knowledge']['by_category'])}")
    print(f"Resources: {resources['total']}")
    if resources["total"]:
        print(f"  By type: {listed(resources['by_type'])}")
        print(f"  By availability: {listed(resources['by_availability'])}")
        print(
            f"  Gated or missing: {resources['unresolved']}, acquired: {resources['acquired']}, "
            f"verified by you: {resources['verified']}"
        )
    visuals = found["visuals"]
    print(
        f"Retained frames: {visuals['total']} from {count(visuals['sources'], 'source')}, "
        f"{visuals['verified']} verified by you"
    )
    print(index_line(found["index"]))
    return 0


def index_line(found: dict) -> str:
    state = {
        "ready": "up to date",
        "waiting": "changes are waiting, run akb sync",
        "stale": "some records changed, run akb sync",
        "damaged": "damaged, run akb index rebuild",
        "not_created": "not created yet, run akb sync",
        "unavailable": "unavailable, because this SQLite has no FTS5",
    }[found["state"]]
    return f"Search index: {found['entries']} of {found['expected']} entries, {state}"


def semantic_line(found: dict) -> str:
    state = {
        "off": "off",
        "no_model": "no model chosen, set search.embedding_model",
        "not_created": "not created yet, run akb index embed",
        "outdated": "made with other settings, run akb index embed",
        "waiting": f"{found['waiting']} waiting, run akb index embed",
        "ready": "up to date",
    }[found["state"]]
    if found["state"] in {"off", "no_model"}:
        return f"Semantic index: {state}"
    return f"Semantic index: {count(found['passages'], 'passage')}, {state}"


def embed_command(config: Config, args: argparse.Namespace) -> int:
    if args.limit is not None and args.limit < 1:
        raise RequestError("Use a limit of at least 1.")
    with database(config.database, readonly=True) as conn:
        retrieval.ready(conn)
    failed: list[str] = []
    done = 0
    if args.remove:
        with processor_lock(config.workspace), database(config.database) as conn:
            semantic.remove(conn)
    else:
        # Nothing is written before the model is known to be usable.
        semantic.local_model(config)
        with processor_lock(config.workspace), database(config.database) as conn:
            failed = semantic.prepare(conn, config)

        def progress(done: int, left: int) -> None:
            if not args.json:
                print(f"{done} passages added, {left} waiting", file=sys.stderr)

        # Other commands can work during a long run, because every batch is stored on its own.
        with database(config.database) as conn:
            done = semantic.embed(conn, config, limit=args.limit, renew=True, progress=progress)
    with database(config.database, readonly=True) as conn:
        state = semantic.state(conn, config)
    if args.json:
        emit({"added": done, "failed": failed, "semantic": state})
        return int(bool(failed))
    print("Semantic index removed." if args.remove else semantic_line(state))
    for key in failed:
        print(f"{key} could not be indexed, because a stored file is not readable.")
    return int(bool(failed))


def index_command(config: Config, args: argparse.Namespace) -> int:
    if args.action == "embed":
        return embed_command(config, args)
    failed: list[str] = []
    if args.action == "rebuild":
        with database(config.database, readonly=True) as conn:
            retrieval.ready(conn)
        with processor_lock(config.workspace), database(config.database) as conn:
            failed = search.rebuild(conn, config)
            found = {**retrieval.index_status(conn, config), "failed": failed}
    else:
        with database(config.database, readonly=True) as conn:
            found = retrieval.index_status(conn, config)
    if args.json:
        emit(found)
        return int(bool(failed))
    print(index_line(found))
    if found["semantic"]["state"] != "off":
        print(semantic_line(found["semantic"]))
    for name, message in (
        ("changed", "changed since it was indexed. Run akb sync"),
        ("missing", "record file is missing. Process the source again"),
        ("damaged", "record file is damaged. Process the source again"),
        ("unregistered", "has a stored record that is not registered yet. Run akb sync"),
    ):
        for key in found[name]:
            print(f"{key} {message}")
    for key in failed:
        print(f"{key} could not be indexed, because a stored file is not readable.")
    return int(bool(failed))


def visuals_query(config: Config, args: argparse.Namespace) -> int:
    with database(config.database, readonly=True) as conn:
        if args.action == "get":
            found = retrieval.visual(conn, config, args.id)
        else:
            rows = retrieval.visuals(conn, config, args.id)
            found = {"source_id": args.id, "visuals": rows}
    if args.json:
        emit(found)
        return 0
    if args.action == "list":
        for row in rows:
            state = row["review"] if row["selected"] else f"{row['review']}, replaced"
            problem = "" if row["file"]["state"] == "available" else f", {row['file']['state']}"
            path = row["file"]["path"] or "no file"
            print(f"{row['visual_id']} {row['seconds']:g}s {state}{problem} {path}")
        print(f"{len(rows)} visual reference(s).")
        return 0
    print(visual_line(found).removeprefix("- "))
    source = found["source"]
    print(f"Source: {shown(source['title'] or '')} ({found['source_id']})")
    if source["url"]:
        print(shown(source["url"]))
    print(f"File: {found['file']['path'] or found['file']['state']}")
    print(f"Frame: {found['frame_id']} | {shown(', '.join(found['reasons']))}")
    if found["sequence"] is not None:
        print(f"Step {found['sequence']} of an interaction. It does not show timing or motion.")
    if found["items"]:
        print("Text recognized in the frame, not verified")
        for item in found["items"]:
            print(f"- {shown(item['raw'])} [{item['evidence_id']}]")
    for item in found["observations"]:
        print(f"Description by a local model, not verified: {shown(item['text'])}")
    return 0


def resources_query(config: Config, args: argparse.Namespace) -> int:
    with database(config.database, readonly=True) as conn:
        if args.action == "show":
            found = retrieval.resource(conn, config, args.id, content=args.content)
        else:
            found = retrieval.resources(
                conn,
                config,
                missing=args.missing,
                kind=args.type,
                source=args.source_id,
                limit=args.limit,
                offset=args.offset,
            )
    if args.json:
        emit(found)
        return 0
    if args.action == "show":
        show_resource(found)
        return 0
    for item in found["resources"]:
        print(
            f"{item['resource_id']} {item['type']} | {shown(item['name'])} | "
            f"{item['availability']} | {item['acquisition']} | {item['verification']} | "
            f"{len(item['source_ids'])} source(s)"
            + "".join(f" | keyword {shown(word)}" for word in item["keywords"])
        )
    print(f"{found['page']['total']} resource(s).")
    more(found["page"])
    return 0


def show_resource(item: dict) -> None:
    print(f"{item['resource_id']} {shown(item['name'])}")
    print(f"Type: {item['type']}")
    print(f"Availability in the source: {item['availability']}")
    print(f"Acquisition: {item['acquisition']}")
    print(f"Verification: {item['verification']}")
    print(f"Content: {CONTENT_LABELS[item['content']]}")
    if item["url"]:
        print(f"URL: {shown(item['url'])}")
    for name, value in item["detected"].items():
        print(f"You changed {name}. Detected value: {shown(value)}")
    print(f"Created: {item['created_at']} | Updated: {item['updated_at']}")
    for ref in item["sources"]:
        state = "" if ref["current"] else " | no longer detected in this source"
        if ref["status"] != "complete":
            state += f" | status {ref['status']}"
        print(f"Source: {ref['source_id']} {shown(ref['url'] or '')}{state}")
        if ref["creator"]:
            print(f"  Creator: {shown(ref['creator'])}")
        print(
            f"  Access: {ref['access']}"
            + (f" | keyword {shown(ref['keyword'])}" if ref["keyword"] else "")
        )
        for found in ref["evidence"]:
            quote = f": {short(display_text(found['quote']), 300)}" if found.get("quote") else ""
            print(f"  Evidence {found['evidence_id']}{quote}")
    for found in item["attachments"]:
        print(
            f"Attachment: {found['attachment_id']} {found['kind']} "
            f"{shown(found['filename'] or found['url'])}"
        )
        if found["file"]:
            print(f"  Stored: {found['file']['path'] or found['file']['state']}")
            if found["file"]["state"] == "damaged":
                print("  The stored file no longer matches its recorded content.")
        print(f"  Added: {found['added_at']} | {shown(found['method'])}")
        if found["text"] is not None:
            print(block(found["text"]))


def report_error(args: argparse.Namespace, error: Exception, message: str) -> int:
    """Explain a failure on stderr, and on stdout as well when JSON was requested."""
    request = isinstance(error, RequestError)
    if getattr(args, "json", False):
        emit_error(error.code if request else "operation_failed", message)
    print(f"akb: {message}", file=sys.stderr)
    return 2 if request else 1


def update_index(
    conn: sqlite3.Connection, config: Config, *, embed_limit: int | None = EMBED_LIMIT
) -> list[str]:
    """Index pending changes. A problem here never undoes the work that caused them."""
    try:
        failed = search.update(conn, config)
    except (AKBError, sqlite3.DatabaseError):
        print(
            "The search index could not be updated. Your change is stored. Run akb sync, and "
            "akb index rebuild if this message returns.",
            file=sys.stderr,
        )
        return []
    for key in failed:
        print(
            f"{key} could not be indexed, because a stored file is not readable.", file=sys.stderr
        )
    if config.search.semantic and semantic.created(conn) and semantic.waiting(conn):
        try:
            semantic.embed(conn, config, limit=embed_limit)
        except (AKBError, sqlite3.DatabaseError) as error:
            reason = str(error) if isinstance(error, AKBError) else "The database is busy."
            print(
                f"Semantic search misses the latest changes. {reason}",
                file=sys.stderr,
            )
    return failed


HANDLERS = {
    "search": search_command,
    "related": related_command,
    "get": get_command,
    "evidence": evidence_command,
    "sources": sources_command,
    "stats": stats_command,
    "index": index_command,
}
