"""Commands that manage knowledge after import. None of them needs a model or the network."""

import argparse
import contextlib
import sqlite3
import unicodedata
from pathlib import Path

from akb.config import RETENTION, Config
from akb.errors import AKBError
from akb.intelligence.pipeline import import_record
from akb.intelligence.spans import display_text
from akb.library import Supplied, checked_text, import_source, label, read_file, store, validate_url
from akb.notes import note_paths, refresh, refresh_indexes
from akb.processing import cleanup
from akb.records import (
    automated,
    current_record,
    decide,
    decision_for,
    effective_status,
    job_path,
    source_payload,
)
from akb.resources import AVAILABILITY, TYPES, attach, correct, detach, listing, resource
from akb.retention import apply, plan
from akb.storage import database, now, processor_lock, upgraded

OUTCOMES = {
    "created": "note created",
    "updated": "note updated",
    "unchanged": "note unchanged",
    "kept": "note kept as it is, because you edited it or an earlier version created it",
}


def shown(text: object) -> str:
    """Make untrusted text safe for a terminal. Control and direction codes are dropped."""
    return " ".join(
        "".join(
            char if not unicodedata.category(char).startswith("C") else " " for char in str(text)
        ).split()
    )


def add_parsers(commands) -> None:
    add = commands.add_parser("add", help="Import a file, a link or text without any model")
    material = add.add_mutually_exclusive_group(required=True)
    material.add_argument("--file", type=Path, help="UTF-8 text, Markdown or image file")
    material.add_argument("--url", help="Web URL to keep. AKB does not open it")
    material.add_argument("--text", help="Text to keep")
    add.add_argument("--type", choices=TYPES, help="Also register it as this kind of resource")
    add.add_argument("--title", help="Title. The default comes from the material")
    add.add_argument("--category", help="Category, such as design, development, ai or your own")
    add.add_argument("--tag", action="append", default=[], help="Tag. Repeat for several")
    add.add_argument("--creator", help="Author or account")
    add.add_argument("--source-url", help="Where a file or text came from")
    add.add_argument("--description", help="Your own one-line description")
    add.add_argument("--write-note", action="store_true", help="Update the configured vault")

    group = commands.add_parser("resources", help="Review and complete registered resources")
    actions = group.add_subparsers(dest="action", required=True)
    rows = actions.add_parser("list", help="List registered resources")
    rows.add_argument("--missing", action="store_true", help="Only gated or missing resources")
    rows.add_argument("--type", choices=TYPES, help="Only this type")
    rows.add_argument("--source-id", help="Only resources of one source")
    show = actions.add_parser("show", help="Show one resource with its evidence")
    show.add_argument("id")
    link = actions.add_parser("attach", help="Attach material you obtained yourself")
    link.add_argument("id")
    supplied = link.add_mutually_exclusive_group(required=True)
    supplied.add_argument("--file", type=Path, help="UTF-8 text, Markdown or image file")
    supplied.add_argument("--url", help="Web URL to keep. AKB does not open it")
    link.add_argument("--method", default="supplied by user", help="How you obtained it")
    link.add_argument("--description", help="Your own one-line description")
    link.add_argument("--write-note", action="store_true", help="Update the configured vault")
    unlink = actions.add_parser("detach", help="Unlink an attachment. Its stored file is kept")
    unlink.add_argument("id", help="Attachment ID from akb resources show")
    unlink.add_argument("--write-note", action="store_true", help="Update the configured vault")
    update = actions.add_parser("update", help="Correct a resource or record your own check")
    update.add_argument("id")
    update.add_argument("--name")
    update.add_argument("--type", choices=[*TYPES, "detected"])
    update.add_argument("--availability", choices=[*AVAILABILITY, "detected"])
    update.add_argument("--verification", choices=["verified", "unverified"])
    update.add_argument("--acquisition", choices=["requested", "not-acquired"])
    update.add_argument("--write-note", action="store_true", help="Update the configured vault")

    relevance = commands.add_parser("relevance", help="Correct a relevance decision")
    relevance.add_argument("action", choices=["show", "relevant", "irrelevant", "review", "clear"])
    relevance.add_argument("id", help="Source ID")
    relevance.add_argument("--reason", help="Why you decided this")
    relevance.add_argument("--write-note", action="store_true", help="Update the configured vault")

    visuals = commands.add_parser("visuals", help="Review retained source frames")
    visuals.add_argument("action", choices=["list", "verify", "reject", "reset"])
    visuals.add_argument("id", help="Source ID for list, otherwise a visual reference ID")
    visuals.add_argument("--write-note", action="store_true", help="Update the configured vault")

    sync = commands.add_parser("sync", help="Rebuild the index and registry from stored records")
    sync.add_argument("--write-note", action="store_true", help="Update the configured vault")

    clean = commands.add_parser("clean", help="Remove interrupted staging or finished material")
    chosen = clean.add_mutually_exclusive_group()
    chosen.add_argument(
        "--remove", action="append", choices=RETENTION, help="Category to remove. Repeatable"
    )
    chosen.add_argument(
        "--policy", action="store_true", help="Apply the periods configured in [retention]"
    )
    clean.add_argument("--source-id", help="Limit the removal to one source")
    clean.add_argument("--dry-run", action="store_true", help="List files without removing them")
    clean.add_argument("--yes", action="store_true", help="Confirm removal of the listed material")


def finish(conn: sqlite3.Connection, config: Config, keys: list[str], vault: bool) -> None:
    """Refresh derived state for the changed sources and, on request, the vault."""
    paths = note_paths(config.vault) if vault and config.vault else None
    for key in dict.fromkeys(keys):
        if outcome := refresh(conn, config, key, vault=vault, paths=paths):
            print(f"{key} {OUTCOMES[outcome]}")
    if vault:
        for name, outcome in refresh_indexes(conn, config).items():
            if outcome == "kept":
                print(f"The {name} page was edited, so AKB left it unchanged.")


def needs_vault(config: Config, args: argparse.Namespace) -> None:
    if args.write_note and config.vault is None:
        raise AKBError("Configure paths.vault or AKB_VAULT before requesting notes.")


def supplied_text(value: str) -> Supplied:
    try:
        return checked_text(value.encode("utf-8"))
    except UnicodeEncodeError:
        raise AKBError("Text imports must use UTF-8.") from None


def add_command(config: Config, args: argparse.Namespace) -> int:
    if args.file is not None:
        supplied = read_file(args.file)
    elif args.url is not None:
        if args.source_url:
            raise AKBError("Use --source-url only with --file or --text.")
        supplied = Supplied("url", validate_url(args.url).encode("utf-8"))
    else:
        supplied = supplied_text(args.text)
    kind = args.type or ("skill" if supplied.name.casefold() == "skill.md" else "")
    details = {
        "type": kind,
        "title": label(args.title, "--title"),
        "category": label(args.category, "--category", 60),
        "description": label(args.description, "--description", 1000),
        "creator": label(args.creator, "--creator"),
        "origin_url": validate_url(args.source_url) if args.source_url else "",
        "tags": [tag for item in args.tag if (tag := label(item, "--tag", 60).lstrip("#"))],
    }
    with processor_lock(config.workspace), database(config.database) as conn:
        post, created = import_source(conn, config, supplied, details)
        record = import_record(config, post)
        print(f"{post['id']} {'imported' if created else 'already imported'}")
        print(f"Title: {shown(record['title'])}")
        if "instruction_like_source_text" in record["review_flags"]:
            print("The material contains instruction-like text. AKB stored it as plain data.")
        finish(conn, config, [post["id"]], args.write_note)
        for item in listing(conn, source=post["id"]):
            print(f"{item['id']} {item['type']} {item['availability']} {shown(item['name'])}")
    return 0


def resources_command(config: Config, args: argparse.Namespace) -> int:
    if args.action in {"list", "show"}:
        with database(config.database, readonly=True) as conn:
            if args.action == "show":
                show_resource(resource(conn, args.id), conn)
                return 0
            items = listing(conn, missing=args.missing, kind=args.type, source=args.source_id)
        for item in items:
            keywords = {ref["keyword"] for ref in item["references"] if ref["keyword"]}
            print(
                f"{item['id']} {item['type']} | {shown(item['name'])} | {item['availability']} | "
                f"{item['acquisition']} | {item['verification']} | "
                f"{len(item['references'])} source(s)"
                + "".join(f" | keyword {shown(word)}" for word in sorted(keywords))
            )
        print(f"{len(items)} resource(s).")
        return 0
    with processor_lock(config.workspace), database(config.database) as conn:
        if args.action == "attach":
            resource(conn, args.id)
            fields = {
                "method": label(args.method, "--method", 100) or "supplied by user",
                "description": label(args.description, "--description", 1000),
            }
            if args.file is not None:
                supplied = read_file(args.file)
                stored = store(config.workspace, supplied)
                fields.update(filename=supplied.name, digest=supplied.digest)
                created = attach(conn, args.id, "file", stored, **fields)
            else:
                created = attach(conn, args.id, "url", validate_url(args.url), **fields)
            key = args.id
            print(f"{key} {'attached' if created else 'already has this attachment'}")
        elif args.action == "detach":
            key = detach(conn, args.id)
            print(f"{args.id} detached from {key}. Its stored file was kept.")
        else:
            key = args.id
            changes = {
                "name": label(args.name, "--name") or None,
                "type": args.type,
                "availability": args.availability,
                "verification": args.verification,
                "acquisition": args.acquisition,
            }
            print(f"{key} {'updated' if correct(conn, key, changes) else 'unchanged'}")
        item = resource(conn, key)
        print(f"Acquisition: {item['acquisition']} | Verification: {item['verification']}")
        finish(conn, config, [ref["source_id"] for ref in item["references"]], args.write_note)
    return 0


def show_resource(item: dict, conn: sqlite3.Connection) -> None:
    print(f"{item['id']} {shown(item['name'])}")
    print(f"Type: {item['type']}")
    print(f"Availability in the source: {item['availability']}")
    print(f"Acquisition: {item['acquisition']}")
    print(f"Verification: {item['verification']}")
    if item["url"]:
        print(f"URL: {shown(item['url'])}")
    for name, value in item["detected"].items():
        print(f"You changed {name}. Detected value: {shown(value)}")
    print(f"Created: {item['created_at']} | Updated: {item['updated_at']}")
    for ref in item["references"]:
        post = source_payload(conn, ref["source_id"])
        creator = post.get("creator") or {}
        names = creator.get("username") or creator.get("name") or []
        state = "" if ref["current"] else " | no longer detected in this source"
        print(f"Source: {ref['source_id']} {shown(post['url'])}{state}")
        if names:
            print(f"  Creator: {shown(', '.join(names))}")
        print(
            f"  Access: {ref['access']}" + (f" | keyword {ref['keyword']}" * bool(ref["keyword"]))
        )
        for found in ref["evidence"]:
            quote = f": {shown(display_text(found['quote']))[:300]}" if found.get("quote") else ""
            print(f"  Evidence {found['evidence_id']}{quote}")
    for found in item["attachments"]:
        print(
            f"Attachment: {found['id']} {found['kind']} {shown(found['filename'] or found['value'])}"
        )
        print(f"  Stored: {shown(found['value'])}")
        print(f"  Added: {found['added_at']} | {shown(found['method'])}")


def relevance_command(config: Config, args: argparse.Namespace) -> int:
    if args.action == "show":
        with database(config.database, readonly=True) as conn:
            if conn is None:
                raise AKBError("No imported source matches that ID.")
            source_payload(conn, args.id)
            show_relevance(conn, config, args.id)
        return 0
    with processor_lock(config.workspace), database(config.database) as conn:
        changed = decide(conn, args.id, args.action, label(args.reason, "--reason", 500))
        print(f"{args.id} {'decision recorded' if changed else 'decision unchanged'}")
        show_relevance(conn, config, args.id)
        finish(conn, config, [args.id], args.write_note)
        decision = decision_for(conn, args.id)
        if effective_status(current_record(job_path(config, args.id)), decision) == "pending":
            print(f"Next: akb extract --source-id {args.id} --no-download")
    return 0


def show_relevance(conn: sqlite3.Connection, config: Config, key: str) -> None:
    decision = decision_for(conn, key)
    record = current_record(job_path(config, key))
    outcome = automated(record) if record else {}
    print(f"Automated: {outcome.get('decision', 'none')}")
    for name in ("subject", "topic"):
        if outcome.get(name):
            print(f"  {name.capitalize()}: {shown(outcome[name])}")
    print(
        f"Yours: {decision['decision']} since {decision['created_at']}"
        if decision
        else "Yours: none"
    )
    if decision and decision["reason"]:
        print(f"  Reason: {shown(decision['reason'])}")
    print(f"Status: {effective_status(record, decision)}")


def visuals_command(config: Config, args: argparse.Namespace) -> int:
    if args.action == "list":
        with database(config.database, readonly=True) as conn:
            if conn is None:
                raise AKBError("No imported source matches that ID.")
            source_payload(conn, args.id)
            rows = (
                conn.execute(
                    "SELECT * FROM visuals WHERE source_id = ? ORDER BY seconds, id", (args.id,)
                ).fetchall()
                if upgraded(conn)
                else []
            )
        for row in rows:
            state = row["review"] if row["selected"] else f"{row['review']}, replaced"
            print(f"{row['id']} {row['seconds']:g}s {state} {row['file']}")
        print(f"{len(rows)} visual reference(s).")
        return 0
    review = {"verify": "verified", "reject": "rejected", "reset": "automatic"}[args.action]
    with processor_lock(config.workspace), database(config.database) as conn:
        row = conn.execute("SELECT * FROM visuals WHERE id = ?", (args.id,)).fetchone()
        if row is None:
            raise AKBError("No visual reference matches that ID.")
        if row["review"] != review:
            with conn:
                conn.execute(
                    "UPDATE visuals SET review = ?, updated_at = ? WHERE id = ?",
                    (review, now(), args.id),
                )
        print(f"{args.id} {review}")
        finish(conn, config, [row["source_id"]], args.write_note)
    return 0


def sync_command(config: Config, args: argparse.Namespace) -> int:
    failed = 0
    with processor_lock(config.workspace), database(config.database) as conn:
        paths = note_paths(config.vault) if args.write_note and config.vault else None
        outcomes: dict[str, int] = {}
        for row in conn.execute("SELECT id FROM sources ORDER BY rowid").fetchall():
            try:
                if row["id"].startswith("manual-"):
                    # An interrupted import can leave a source without its record.
                    import_record(config, source_payload(conn, row["id"]))
                outcome = refresh(conn, config, row["id"], vault=args.write_note, paths=paths)
            except (AKBError, KeyError, TypeError, OSError):
                print(f"{row['id']} skipped, because a stored file or its note is not accessible.")
                failed += 1
                continue
            if outcome:
                outcomes[outcome] = outcomes.get(outcome, 0) + 1
        if args.write_note:
            refresh_indexes(conn, config)
        totals = [
            conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("records", "resources", "visuals")
        ]
    print("Indexed {} record(s), {} resource(s), {} visual reference(s).".format(*totals))
    for outcome, count in sorted(outcomes.items()):
        print(f"{count} x {OUTCOMES[outcome]}")
    return int(failed > 0)


def clean_command(config: Config, args: argparse.Namespace) -> int:
    if not args.remove and not args.policy:
        if args.source_id:
            raise AKBError("Combine --source-id with --remove or --policy.")
        count = cleanup(config.workspace, dry_run=args.dry_run)
        action = "found" if args.dry_run else "removed"
        print(f"Interrupted staging directories {action}: {count}")
        return 0
    if args.dry_run == args.yes:
        raise AKBError("Use --dry-run to preview this removal, or --yes to carry it out.")
    if args.policy:
        periods = {name: getattr(config.retention, name) for name in RETENTION}
        categories = {name: days for name, days in periods.items() if days is not None}
        if not categories:
            print("The configured policy keeps everything.")
            return 0
    else:
        categories = dict.fromkeys(args.remove, 0)
    # A preview neither upgrades the database nor waits for other work.
    lock = contextlib.nullcontext() if args.dry_run else processor_lock(config.workspace)
    with lock, database(config.database, readonly=args.dry_run) as conn:
        selected = plan(conn, config, categories, args.source_id)
        totals: dict[tuple[str, str], list[int]] = {}
        for item in selected.items:
            entry = totals.setdefault((item.source, item.category), [0, 0])
            entry[0] += 1
            entry[1] += item.size
        for (source, category), (count, size) in totals.items():
            print(f"{source} {category}: {count} file(s), {size / 1048576:.1f} MiB")
        for name, reason in selected.skipped.items():
            print(f"{name}: kept, {reason}")
        if args.dry_run:
            print(f"{len(selected.items)} file(s) would be removed. Nothing was changed.")
        else:
            print(f"{apply(config, selected)} file(s) removed.")
    return 0


HANDLERS = {
    "add": add_command,
    "resources": resources_command,
    "relevance": relevance_command,
    "visuals": visuals_command,
    "sync": sync_command,
    "clean": clean_command,
}


def run_command(config: Config, args: argparse.Namespace) -> int:
    if hasattr(args, "write_note"):
        needs_vault(config, args)
    return HANDLERS[args.command](config, args)
