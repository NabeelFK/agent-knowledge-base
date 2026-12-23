import argparse
import json
import sqlite3
import sys
import time
from datetime import date
from pathlib import Path

from akb import ingestion
from akb.agents_cli import add_agents_parser, agents_command
from akb.capture_cli import add_capture_parser, capture_command
from akb.commands import HANDLERS, OUTCOMES, add_parsers, run_command
from akb.config import Config, load_config
from akb.config_cli import add_config_parser, config_command
from akb.credentials import claim_environment
from akb.discord_cli import add_discord_parser, discord_command
from akb.errors import AKBError, ProcessingError
from akb.external_usage import DirectRequests, ExternalAllowanceReached
from akb.importers.instagram import parse_export
from akb.inbox_cli import add_inbox_parsers, inbox_command, queue_command
from akb.intelligence.ocr import invoke
from akb.intelligence.ollama import Ollama
from akb.intelligence.pipeline import run_source, selected
from akb.intelligence.providers import (
    ProviderRouter,
    build_disclosure,
    intelligence_mode,
    provider_readiness,
)
from akb.media import check_tool
from akb.models import SMALL_EN, configured_model, download_model
from akb.notes import note_paths, refresh, refresh_indexes
from akb.organization_cli import add_organization_parsers, collection_command, reassessment_command
from akb.paths import managed_child
from akb.permissions_cli import add_permissions_parser, permissions_command
from akb.processing import extraction_mode, next_request, run_batch
from akb.providers_cli import add_providers_parser, providers_command
from akb.queries import add_json, report_error, update_index
from akb.queue_service import held_sources, redact
from akb.records import job_path, save_record
from akb.service_cli import add_service_parser, service_command
from akb.setup_cli import add_setup_parser, setup_command
from akb.storage import candidates, database, processor_lock, save_import
from akb.telegram_cli import add_telegram_parser, telegram_command
from akb.update_cli import add_update_parser
from akb.vault import initialize


def positive(value: str) -> int:
    try:
        parsed = int(value)
        if 1 <= parsed <= 1000:
            return parsed
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("Enter an integer between 1 and 1000.")


class Parser(argparse.ArgumentParser):
    """Subcommands use this class too."""

    def error(self, message: str):
        # argparse repeats unknown arguments, and one of them can be a token typed by mistake.
        super().error(redact(message))


class VersionAction(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        from importlib.metadata import PackageNotFoundError, version

        try:
            installed = version("agent-knowledge-base")
        except PackageNotFoundError:
            parser.exit(1, "AKB package metadata is missing. Install AKB to report its version.\n")
        print(f"akb {installed}")
        parser.exit()


def parser() -> argparse.ArgumentParser:
    cli = Parser(prog="akb", description="Local saved-post import and extraction.")
    cli.add_argument(
        "--version", "-V", nargs=0, action=VersionAction, help="Show the installed version"
    )
    cli.add_argument("--config", type=Path, help="UTF-8 TOML configuration")
    cli.add_argument("--workspace", type=Path, help="Override the local processing workspace")
    commands = cli.add_subparsers(dest="command", required=True)

    init = commands.add_parser("init", help="Initialize an Obsidian vault scaffold")
    init.add_argument("--vault", type=Path, help="New or existing vault directory")
    doctor = commands.add_parser("doctor", help="Check local capabilities")
    doctor.add_argument(
        "--require-media", action="store_true", help="Fail if basic media tools are missing"
    )
    doctor.add_argument(
        "--require-whisper", action="store_true", help="Fail if Whisper or model is missing"
    )
    doctor.add_argument(
        "--intelligence", action="store_true", help="Check local Ollama and configured OCR"
    )
    doctor.add_argument(
        "--require-intelligence",
        action="store_true",
        help="Require configured local intelligence backends",
    )

    importer = commands.add_parser("import", help="Import a local export")
    import_platforms = importer.add_subparsers(dest="platform", required=True)
    instagram = import_platforms.add_parser("instagram")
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
    tiktok = import_platforms.add_parser("tiktok", help="Import an official TikTok data export")
    tiktok.add_argument("--file", type=Path, required=True, help="TikTok JSON, TXT, or ZIP export")
    tiktok.add_argument(
        "--include-liked",
        action="store_true",
        help="Also import Like List entries (kept tagged separately from Favorite Videos)",
    )
    tiktok.add_argument(
        "--dry-run", action="store_true", help="Parse and count without storing data"
    )
    tiktok.add_argument("--json", action="store_true", help="Print one JSON object")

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

    extract = commands.add_parser("extract", help="Extract grounded knowledge with local models")
    extract.add_argument(
        "--dry-run", action="store_true", help="Preview sources without inference or writes"
    )
    extract.add_argument(
        "--limit", type=positive, help="Maximum sources to attempt (required for writes)"
    )
    extract.add_argument("--source-id", help="Select a specific imported source")
    extract.add_argument(
        "--reprocess",
        action="store_true",
        help="Run a finished source again. Requires --source-id and reuses valid checkpoints",
    )
    extract.add_argument(
        "--fresh",
        action="store_true",
        help="With --reprocess, repeat model requests instead of reusing their checkpoints",
    )
    extract.add_argument(
        "--retry-errors", action="store_true", help="Include sources with recorded failures"
    )
    extract.add_argument(
        "--no-download", action="store_true", help="Use only captions and cached media"
    )
    extract.add_argument("--ocr-device", help="Override ocr.device with cpu or gpu:<index>")
    extract.add_argument(
        "--write-note", action="store_true", help="Create or update notes in the configured vault"
    )

    add_parsers(commands)
    add_config_parser(commands)
    add_organization_parsers(commands)
    add_permissions_parser(commands)
    add_agents_parser(commands)
    add_providers_parser(commands)
    add_inbox_parsers(commands)
    add_capture_parser(commands)
    add_discord_parser(commands)
    add_telegram_parser(commands)
    add_setup_parser(commands)
    add_service_parser(commands)
    tray = commands.add_parser(
        "tray",
        help="Run or inspect the optional lightweight system tray / menu bar status utility",
    )
    tray.add_argument(
        "--backend",
        choices=("auto", "windows", "pystray"),
        default="auto",
        help="Tray icon backend (auto uses built-in Win32 ctypes on Windows, pystray on macOS/Linux)",
    )
    add_json(tray)
    tray_sub = tray.add_subparsers(dest="tray_action")
    tray_status = tray_sub.add_parser(
        "status", help="Inspect the same live status snapshot headless (no GUI)"
    )
    add_json(tray_status)
    add_update_parser(commands)
    commands.add_parser("mcp", help="Run the local permission-controlled MCP server over stdio")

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
    if args.intelligence or args.require_intelligence:
        mode_info = intelligence_mode(config)
        print(f"Intelligence mode: {mode_info['mode']}")
        if mode_info["requires_ollama"]:
            try:
                client = ProviderRouter(config, ollama_client=Ollama(config.ollama))
                if (
                    any(
                        op in mode_info["local_operations"]
                        for op in ("relevance", "synthesis", "reassessment")
                    )
                    or config.providers.fallback == "local_only"
                ):
                    client.check(config.ollama.model)
                if config.intelligence.vision and mode_info["operations"].get("vision") == "ollama":
                    client.check(config.ollama.vision_model or config.ollama.model, vision=True)
                print("Ollama: local model ready")
            except AKBError as error:
                missing.add("ollama")
                print(f"Ollama: {error}")
        else:
            print("Ollama: optional (unused in fully_external mode)")
        for op in mode_info["external_operations"]:
            pid = mode_info["operations"][op]
            assert pid is not None
            rd = provider_readiness(
                config,
                pid,
                operation=op,
                includes_images=(op == "vision"),
            )
            if rd["available"] or rd["status"] == "supervision_required":
                print(f"External provider ({op} -> {pid}): {rd['status']}")
            else:
                missing.add("intelligence")
                print(f"External provider ({op} -> {pid}): {rd['status']}")
        if config.ocr.enabled:
            try:
                invoke(config.ocr, config.ocr.device, [], check=True)
                print(f"PaddleOCR: configured dependencies ready ({config.ocr.device})")
            except AKBError as error:
                missing.add("ocr")
                print(f"PaddleOCR: {error}")
        else:
            print("PaddleOCR: optional backend disabled")
    return int(
        (args.require_media and bool(missing & {"yt-dlp", "FFmpeg", "FFprobe"}))
        or (args.require_whisper and bool(missing & {"FFmpeg Whisper", "model"}))
        or (args.require_intelligence and bool(missing & {"ollama", "ocr", "intelligence"}))
    )


def report_held(conn: sqlite3.Connection, *, processor_locked: bool) -> None:
    """Say which work a direct run leaves out, because repeating it could duplicate a request."""
    if held := len(held_sources(conn, processor_locked=processor_locked)):
        print(
            f"{held} source(s) left out, because an earlier queue outcome is uncertain. "
            "Review 'akb queue status' and 'akb queue reconcile'.",
            file=sys.stderr,
        )


def extract_knowledge(config: Config, args: argparse.Namespace, *, stats=None) -> int:
    if args.write_note and config.vault is None:
        raise AKBError("Configure paths.vault or AKB_VAULT before requesting notes.")
    if args.reprocess and args.source_id is None:
        raise AKBError("Name one source with --source-id to reprocess it.")
    if args.fresh and not args.reprocess:
        raise AKBError("Use --fresh together with --reprocess.")
    if args.source_id is not None and args.limit is None:
        args.limit = 1
    if args.dry_run:
        with database(config.database, readonly=True) as connection:
            rows = (
                selected(
                    connection,
                    config,
                    args.limit or 10,
                    args.source_id,
                    args.retry_errors,
                )
                if connection is not None
                else []
            )
        for row in rows:
            print(f"{row['id']} caption review or resume")
        router = ProviderRouter(config)
        for op in ("relevance", "vision", "synthesis"):
            pid = router.selected_for(op)
            if pid != "ollama":
                disc = build_disclosure(
                    config,
                    pid,
                    operation=op,
                    sources_count=len(rows),
                    evidence_categories=["caption", "transcript", "ocr"]
                    if op == "synthesis"
                    else (["visual_frames"] if op == "vision" else ["caption"]),
                    includes_images=op == "vision",
                    approx_payload_bytes=len(rows) * 4500,
                )
                print(
                    f"External disclosure ({op}): provider={disc['provider']} "
                    f"model={disc['model']} authorized={disc['authorized']} "
                    f"images={disc['includes_images']} ({disc['billing_notice']})"
                )
        print(f"{len(rows)} source(s) in preview.")
        return 0
    if args.limit is None:
        raise AKBError("Supply --limit for extraction, or use --dry-run.")
    failed = False
    count = 0
    with processor_lock(config.workspace), database(config.database) as connection:
        rows = selected(
            connection,
            config,
            args.limit,
            args.source_id,
            args.retry_errors,
            processor_locked=True,
        )
        if args.source_id is None:
            report_held(connection, processor_locked=True)
        if not rows:
            print("0 source(s) attempted.")
            return 0
        ollama_client = (
            Ollama(config.ollama) if intelligence_mode(config)["requires_ollama"] else None
        )
        client = ProviderRouter(
            config,
            ollama_client=ollama_client,
            accounting=DirectRequests(connection, config, "extract"),
        )
        paths = note_paths(config.vault) if args.write_note and config.vault else None
        for row in rows:
            key = row["id"]
            count += 1
            if stats is not None:
                stats["attempted"] = count
            try:
                post = json.loads(row["payload"])
                if not isinstance(post, dict) or post.get("id") != key:
                    raise AKBError("An imported source has an inconsistent ID.")
                record = run_source(
                    connection,
                    config,
                    post,
                    client,
                    offline=args.no_download,
                    progress=lambda stage: print(f"{key} {stage}", flush=True),
                    reprocess=args.reprocess,
                    fresh=args.fresh,
                )
                outcome = refresh(connection, config, key, vault=args.write_note, paths=paths)
                update_index(connection, config)
                if outcome:
                    print(f"{key} {OUTCOMES[outcome]}")
                managed_child(job_path(config, key), "failure.json").unlink(missing_ok=True)
                print(f"{key} {record.get('status', 'legacy_complete')}")
                failed |= record.get("status") == "incomplete"
            except ExternalAllowanceReached as error:
                # The source keeps its finished steps and stays eligible for a later run.
                print(f"{key} not finished. {error}", file=sys.stderr)
                if stats is not None:
                    stats["stopped"] = str(error)
                failed = True
                break
            except (AKBError, OSError, ValueError) as error:
                if isinstance(error, AKBError):
                    detail = str(error)
                else:
                    detail = "Local evidence or output could not be read or written."
                directory = job_path(config, key)
                if directory.is_dir():
                    save_record(managed_child(directory, "failure.json"), {"message": detail})
                update_index(connection, config)
                print(f"{key} failed: {detail}", file=sys.stderr)
                failed = True
                if not isinstance(error, ProcessingError) or error.code in {
                    "rate_limited",
                    "request_cooldown",
                }:
                    break
        if args.write_note:
            refresh_indexes(connection, config)
    print(f"{count} source(s) attempted.")
    return int(failed)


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
            update_index(connection, config)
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
                candidates(connection, args.limit or 10, time.time(), held=held_sources(connection))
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
        report_held(connection, processor_locked=True)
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
        vault = config.vault
        if vault is None:
            raise AKBError("Specify --vault or set paths.vault.")
        print(
            f"Vault scaffold ready. Created {initialize(vault.expanduser().resolve())} template(s)."
        )
    elif args.command == "doctor":
        return doctor(config, args)
    elif args.command == "import":
        if args.platform == "tiktok":
            if args.dry_run:
                result = ingestion.import_tiktok(
                    None, args.file, dry_run=True, include_liked=args.include_liked
                )
            else:
                with processor_lock(config.workspace), database(config.database) as connection:
                    result = ingestion.import_tiktok(
                        connection, args.file, dry_run=False, include_liked=args.include_liked
                    )
            if args.json:
                from akb.queries import emit

                emit(result)
            else:
                print(
                    f"TikTok export: parsed={result['parsed']} created={result['created']} "
                    f"reconciled={result['reconciled']}"
                )
            return 0
        return import_instagram(config, args)
    elif args.command == "status":
        return status(config, args.details)
    elif args.command == "process":
        return process(config, args)
    elif args.command == "extract":
        return extract_knowledge(config, args)
    elif args.command == "collections":
        return collection_command(config, args)
    elif args.command == "reassess":
        return reassessment_command(config, args)
    elif args.command == "permissions":
        return permissions_command(config, args)
    elif args.command == "providers":
        return providers_command(config, args)
    elif args.command == "inbox":
        return inbox_command(config, args)
    elif args.command == "capture":
        return capture_command(config, args)
    elif args.command == "discord":
        return discord_command(config, args)
    elif args.command == "telegram":
        return telegram_command(config, args)
    elif args.command == "queue":
        return queue_command(config, args)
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
    elif args.command in HANDLERS:
        return run_command(config, args)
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
    claim_environment()
    args = parser().parse_args(argv)
    if args.command != "mcp":
        for stream in (sys.stdout, sys.stderr):
            # Redirected Windows output can use a code page that lacks characters found in sources.
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(errors="backslashreplace")
    try:
        overrides = {}
        for key, attribute in (
            ("paths.workspace", "workspace"),
            ("paths.vault", "vault"),
            ("ocr.device", "ocr_device"),
        ):
            value = getattr(args, attribute, None)
            if value is not None:
                overrides[key] = value
        if args.command == "mcp":
            from akb.mcp_server import run_stdio

            return run_stdio(args.config, overrides=overrides)
        if args.command == "agents":
            return agents_command(args)
        if args.command == "config":
            return config_command(args, overrides)
        if args.command == "setup":
            return setup_command(args, overrides)
        config = load_config(args.config, overrides=overrides)
        if args.command == "service":
            return service_command(config, args, overrides)
        if args.command == "update":
            from akb.update_cli import update_command

            return update_command(config, args)
        if args.command == "tray":
            from akb.tray import tray_command

            return tray_command(config, args, overrides)
        return dispatch(args, config)
    except AKBError as error:
        return report_error(args, error, str(error))
    except (OSError, sqlite3.Error, UnicodeError) as error:
        return report_error(
            args, error, "Local file or database operation failed. Check paths and permissions."
        )
    except KeyboardInterrupt:
        print("akb: Interrupted. Processing can resume on the next run.", file=sys.stderr)
        return 130
    return 1
