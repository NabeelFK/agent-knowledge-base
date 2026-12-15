import argparse
import json
import sqlite3
import sys
import time
from dataclasses import replace
from datetime import date
from pathlib import Path

from akb.config import Config, load_config
from akb.errors import AKBError
from akb.importers.instagram import parse_export
from akb.media import check_tool
from akb.models import SMALL_EN, configured_model, download_model
from akb.processing import cleanup, extraction_mode, next_request, run_batch
from akb.storage import candidates, database, processor_lock, save_import
from akb.vault import initialize


def positive(value: str) -> int:
    try:
        parsed = int(value)
        if 1 <= parsed <= 1000:
            return parsed
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("Enter an integer between 1 and 1000.")


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(prog="akb", description="Local saved-post import and extraction.")
    cli.add_argument("--config", type=Path, help="UTF-8 TOML configuration")
    cli.add_argument("--workspace", type=Path, help="Override the local processing workspace")
    commands = cli.add_subparsers(dest="command", required=True)

    init = commands.add_parser("init", help="Initialize an Obsidian vault scaffold")
    init.add_argument("--vault", type=Path, help="New or existing vault directory")
    doctor = commands.add_parser("doctor", help="Check local capabilities without network requests")
    doctor.add_argument(
        "--require-media", action="store_true", help="Fail if basic media tools are missing"
    )
    doctor.add_argument(
        "--require-whisper", action="store_true", help="Fail if Whisper or model is missing"
    )

    importer = commands.add_parser("import", help="Import a local export")
    instagram = importer.add_subparsers(dest="platform", required=True).add_parser("instagram")
    instagram.add_argument("--posts", type=Path, help="Saved-post JSON")
    instagram.add_argument("--collections", type=Path, help="Saved-collection JSON")
    instagram.add_argument(
        "--since", type=date.fromisoformat, help="Inclusive UTC date (YYYY-MM-DD)"
    )
    instagram.add_argument(
        "--until", type=date.fromisoformat, help="Exclusive UTC date (YYYY-MM-DD)"
    )
    instagram.add_argument(
        "--dry-run", action="store_true", help="Parse and count without storing data"
    )

    status = commands.add_parser("status", help="Show queue counts and failure details")
    status.add_argument(
        "--details", type=positive, default=10, help="Maximum number of failure rows"
    )
    process = commands.add_parser("process", help="Extract a bounded batch of saved-post artifacts")
    process.add_argument("--dry-run", action="store_true", help="Preview without network or writes")
    process.add_argument(
        "--limit", type=positive, help="Maximum items to attempt (required for writes)"
    )
    modes = process.add_mutually_exclusive_group()
    modes.add_argument(
        "--captions-only", action="store_true", help="Store source records without media"
    )
    modes.add_argument(
        "--no-transcript", action="store_true", help="Extract audio and frames without Whisper"
    )
    retry = commands.add_parser("retry", help="Requeue one terminal failure after manual review")
    retry.add_argument("id", help="Source ID from akb status")
    commands.add_parser("clean", help="Remove staging directories left by interrupted processing")

    model = commands.add_parser("model", help="Download or verify a local Whisper model")
    model_commands = model.add_subparsers(dest="model_command", required=True)
    model_commands.add_parser("verify", help="Verify the configured model")
    fetch = model_commands.add_parser("download", help="Download the pinned small.en model")
    fetch.add_argument("--destination", type=Path, help="Destination file")
    fetch.add_argument(
        "--yes", required=True, action="store_true", help="Authorize the 466 MiB download"
    )
    return cli


def doctor(config: Config, args: argparse.Namespace) -> int:
    print(f"Python {sys.version.split()[0]} | SQLite {sqlite3.sqlite_version} | core ready")
    checks = [
        ("yt-dlp", config.yt_dlp, ["--ignore-config", "--no-plugin-dirs", "--version"], None),
        ("FFmpeg", config.ffmpeg, ["-version"], None),
        ("FFprobe", config.ffprobe, ["-version"], None),
        (
            "FFmpeg Whisper",
            config.ffmpeg,
            ["-hide_banner", "-h", "filter=whisper"],
            "Filter whisper",
        ),
    ]
    missing = set()
    for label, command, flags, expected in checks:
        try:
            check_tool(command, flags, expected)
            print(f"{label}: ready")
        except AKBError as error:
            missing.add(label)
            print(f"{label}: {error}")
    try:
        configured_model(config)
        print("Whisper model: SHA-256 verified")
    except (AKBError, OSError) as error:
        missing.add("model")
        detail = str(error) if isinstance(error, AKBError) else "File could not be read."
        print(f"Whisper model: {detail}")
    return int(
        (args.require_media and bool(missing & {"yt-dlp", "FFmpeg", "FFprobe"}))
        or (args.require_whisper and bool(missing & {"FFmpeg Whisper", "model"}))
    )


def import_instagram(config: Config, args: argparse.Namespace) -> int:
    posts, collections = args.posts, args.collections
    if posts is None:
        if config.vault is None:
            raise AKBError("Specify --posts or configure a vault path.")
        directory = config.vault / "99 - System" / "Imports" / "Instagram"
        posts = directory / "saved_posts.json"
        if collections is None:
            sibling = directory / "saved_collections.json"
            collections = sibling if sibling.is_file() else None
    result = parse_export(posts, collections, args.since, args.until)
    reels = sum(post["kind"] == "reel" for post in result.posts)
    captions = sum(any(caption.strip() for caption in post["captions"]) for post in result.posts)
    print(
        f"Posts {len(result.posts)} | Reels {reels} | With captions {captions} | Collections {len(result.collections)}"
    )
    for label, count in sorted(result.counts.items()):
        print(f"{label}: {count}")
    if not args.dry_run:
        with database(config.database) as connection:
            inserted, merged = save_import(connection, result)
        print(f"Inserted {inserted} | Merged existing {merged}")
    return 0


def status(config: Config, limit: int) -> int:
    with database(config.database, readonly=True) as connection:
        if connection is None:
            print("No imports yet.")
            return 0
        for row in connection.execute(
            "SELECT state, count(*) AS total FROM sources GROUP BY state"
        ):
            print(f"{row['state']}: {row['total']}")
        cooldown = next_request(connection) - time.time()
        if cooldown > 0:
            print(f"Next media request in {int(cooldown) + 1}s")
        for row in connection.execute(
            "SELECT id, state, error, attempts, eligible_at FROM sources "
            "WHERE error IS NOT NULL ORDER BY rowid DESC LIMIT ?",
            (limit,),
        ):
            suffix = ""
            if row["state"] == "retry":
                suffix = f" | retry in {max(0, int(row['eligible_at'] - time.time()) + 1)}s"
            print(f"{row['id']} {row['state']} {row['error']} | attempts {row['attempts']}{suffix}")
    return 0


def process(config: Config, args: argparse.Namespace) -> int:
    if args.dry_run:
        with database(config.database, readonly=True) as connection:
            rows = (
                candidates(connection, args.limit or 10, time.time())
                if connection is not None
                else []
            )
            cooldown = next_request(connection) - time.time() if connection is not None else 0
        if rows and not args.captions_only and cooldown > config.pace_seconds + 1:
            print(f"Media requests paused for {int(cooldown) + 1}s.")
        for row in rows:
            post = json.loads(row["payload"])
            print(f"{row['id']} {extraction_mode(post, args.captions_only, args.no_transcript)}")
        print(f"{len(rows)} eligible item(s) in preview.")
        return 0
    if args.limit is None:
        raise AKBError("Supply --limit for processing, or use --dry-run.")
    with processor_lock(config.workspace), database(config.database) as connection:
        outcomes = run_batch(
            connection,
            config,
            args.limit,
            captions_only=args.captions_only,
            no_transcript=args.no_transcript,
        )
    for key, outcome in outcomes:
        print(f"{key} {outcome}")
    print(f"{len(outcomes)} item(s) reported.")
    return int(any(outcome != "done" for _, outcome in outcomes))


def dispatch(args: argparse.Namespace, config: Config) -> int:
    if args.command == "init":
        vault = args.vault or config.vault
        if vault is None:
            raise AKBError("Specify --vault or set paths.vault.")
        print(
            f"Vault scaffold ready. Created {initialize(vault.expanduser().resolve())} template(s)."
        )
    elif args.command == "doctor":
        return doctor(config, args)
    elif args.command == "import":
        return import_instagram(config, args)
    elif args.command == "status":
        return status(config, args.details)
    elif args.command == "process":
        return process(config, args)
    elif args.command == "retry":
        with processor_lock(config.workspace), database(config.database) as connection, connection:
            cursor = connection.execute(
                "UPDATE sources SET state = 'pending', attempts = 0, eligible_at = 0, error = NULL "
                "WHERE id = ? AND state = 'failed'",
                (args.id,),
            )
            if cursor.rowcount != 1:
                raise AKBError("No terminal failure matched that source ID.")
        print("Source requeued. Start a bounded process run when ready.")
    elif args.command == "clean":
        print(f"Interrupted staging directories removed: {cleanup(config.workspace)}")
    elif args.command == "model":
        if args.model_command == "verify":
            _, digest = configured_model(config)
            print(f"Verified SHA-256 {digest}")
        else:
            destination = args.destination or config.workspace / "models" / SMALL_EN.filename
            download_model(destination.expanduser().absolute())
            print(f"Pinned model ready. SHA-256 {SMALL_EN.sha256}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        config = load_config(args.config)
        if args.workspace is not None:
            config = replace(config, workspace=args.workspace.expanduser().resolve())
        return dispatch(args, config)
    except AKBError as error:
        print(f"akb: {error}", file=sys.stderr)
    except (OSError, sqlite3.Error, UnicodeError):
        print(
            "akb: Local file or database operation failed. Check paths and permissions.",
            file=sys.stderr,
        )
    except KeyboardInterrupt:
        print("akb: Interrupted. Processing can resume on the next run.", file=sys.stderr)
        return 130
    return 1
