"""Owner-controlled CLI for capture files."""

import argparse
from pathlib import Path

from akb import capture
from akb.config import Config
from akb.errors import RequestError
from akb.queries import add_json, emit
from akb.queue_watch import monitor_status
from akb.storage import database

# The browser button writes here, inside the browser's own download folder.
BROWSER_FOLDER = "AKB Capture"


def positive(value: str) -> int:
    number = int(value) if value.isascii() and value.isdigit() else 0
    if not 1 <= number <= 10_000:
        raise argparse.ArgumentTypeError("Enter a whole number between 1 and 10000.")
    return number


def add_capture_parser(commands) -> None:
    root = commands.add_parser("capture", help="Collect capture files from a local folder")
    actions = root.add_subparsers(dest="capture_action", required=True)
    status = actions.add_parser("status", help="Show the folder, waiting files and refused files")
    scan = actions.add_parser("scan", help="Move arrived captures into the inbox")
    scan.add_argument("--limit", type=positive, help="Handle at most this many files")
    scan.add_argument("--dry-run", action="store_true", help="Preview without changing anything")
    validate = actions.add_parser("validate", help="Check one capture file without storing it")
    validate.add_argument("file", type=Path)
    take = actions.add_parser("import", help="Submit one capture file and leave it in place")
    take.add_argument("file", type=Path)
    create = actions.add_parser("create", help="Write a capture file for later delivery")
    content = create.add_mutually_exclusive_group(required=True)
    content.add_argument("--url", help="Public URL")
    content.add_argument("--text", help="UTF-8 text")
    content.add_argument("--file", type=Path, help="Text, Markdown or image file")
    create.add_argument("--title", default="")
    create.add_argument("--note", default="")
    create.add_argument("--collection", default="")
    create.add_argument("--priority", type=int)
    create.add_argument("--directory", type=Path, help="Folder to write to (default: configured)")
    browser = actions.add_parser("browser", help="Show how to add the Send to AKB browser button")
    add_json(status, scan, validate, take, create, browser)


def shown(value: str) -> str:
    """File names come from other programs, so control characters never reach the terminal."""
    return "".join(char if char.isprintable() else "?" for char in value)


def describe(result: dict) -> str:
    parts = [result["state"], shown(result.get("file", ""))]
    if reason := result.get("reason_code"):
        parts.append(f"({reason}) {shown(result['message'])}")
    elif result.get("job_action"):
        parts.append(f"({result['job_action']})")
    if result.get("stalled"):
        parts.append("Waiting for more than a day.")
    if result.get("cleanup_pending"):
        parts.append("The file could not be moved yet.")
    return "  " + " ".join(filter(None, parts))


def show_status(config: Config) -> dict:
    directory = config.capture.directory
    result = {
        "configured": directory is not None,
        "directory": str(directory) if directory else None,
        "available": False,
        "monitor_active": monitor_status(config.workspace)["active"],
    }
    if directory is None:
        return result
    try:
        found = capture.scan(config, dry_run=True, limit=1000)
        total, refused = capture.rejected(config)
    except RequestError as error:
        return {**result, "reason_code": error.code}
    return {
        **result,
        "available": True,
        "ready": found["accepted"] + found["duplicate"],
        "invalid": found["rejected"],
        "waiting": found["waiting"],
        "not_inspected": found["remaining"],
        "other_files": found["other_files"],
        "files": [item for item in found["results"] if item["state"] in {"waiting", "rejected"}],
        "rejected": total,
        "rejected_files": refused,
    }


def run_scan(config: Config, *, limit: int | None, dry_run: bool) -> dict:
    """Repeat bounded scans until every file was handled once."""
    memory, results, left = capture.Memory(), {}, limit
    while True:
        size = capture.BATCH if left is None else min(capture.BATCH, left)
        found = capture.scan(
            config, dry_run=dry_run, limit=None if dry_run and left is None else size, memory=memory
        )
        known = len(results)
        results |= {item["file"]: item for item in found["results"]}
        left = None if left is None else left - min(size, len(results) - known)
        if dry_run or not found["remaining"] or left == 0 or len(results) == known:
            break
    items = list(results.values())
    return {
        "dry_run": dry_run,
        **{
            state: sum(item["state"] == state for item in items)
            for state in ("accepted", "duplicate", "rejected", "waiting")
        },
        "remaining": found["remaining"],
        "other_files": found["other_files"],
        "results": items,
    }


def browser_setup(config: Config) -> dict:
    """Locate the browser button. The browser loads it only when the user adds it."""
    return {
        "extension": str(Path(__file__).resolve().parent / "browser"),
        "folder": str(Path.home() / "Downloads" / BROWSER_FOLDER),
        "capture_directory": str(config.capture.directory) if config.capture.directory else None,
    }


def capture_command(config: Config, args: argparse.Namespace) -> int:
    action = args.capture_action
    if action == "browser":
        result = browser_setup(config)
        if args.json:
            emit(result)
            return 0
        print(
            "Send to AKB is a button for Chrome, Edge and Brave. It saves capture files on this\n"
            "computer.\n"
            "1. Open chrome://extensions (edge:// or brave://) and turn on Developer mode.\n"
            f"2. Choose Load unpacked and select:\n   {result['extension']}\n"
            "3. Right-click the button, choose Options, and choose Save. The page shows the full\n"
            "   path of the folder and the command that connects AKB to it. With the usual\n"
            "   download folder, that is:\n"
            f'   akb config set capture.directory "{result["folder"]}"'
        )
        if result["capture_directory"]:
            print(f"Capture folder now: {result['capture_directory']}")
        return 0
    if action == "status":
        result = show_status(config)
        if args.json:
            emit(result)
        elif not result["configured"]:
            print("Capture is off. Set a folder with 'akb config set capture.directory <folder>'.")
        elif not result["available"]:
            print(f"The capture folder is not available: {result['directory']}")
        else:
            print(f"Capture folder: {result['directory']}")
            print(
                f"Ready {result['ready']} | Waiting {result['waiting']} | "
                f"Invalid {result['invalid']} | Set aside {result['rejected']}"
            )
            for item in result["files"]:
                print(describe(item))
            if result["rejected_files"]:
                print(f"In '{capture.REJECTED}':")
            for item in result["rejected_files"]:
                print(describe(item))
            print(
                "The queue monitor is running and collects new files."
                if result["monitor_active"]
                else "The queue monitor is not running. Use 'akb capture scan' or 'akb queue watch'."
            )
        return 0
    if action == "scan":
        result = run_scan(config, limit=args.limit, dry_run=args.dry_run)
        if args.json:
            emit(result)
        else:
            prefix = "Preview: " if args.dry_run else ""
            print(
                f"{prefix}accepted {result['accepted']} | duplicate {result['duplicate']} | "
                f"rejected {result['rejected']} | waiting {result['waiting']}"
            )
            for item in result["results"]:
                if item["state"] != "duplicate":
                    print(describe(item))
            if result["remaining"]:
                print(f"{result['remaining']} more file(s) were not checked.")
        return 0
    if action in {"validate", "import"}:
        path = args.file.expanduser().absolute()
        preview = action == "validate"
        if preview:
            with database(config.database, readonly=True) as conn:
                result = capture.deliver(conn, config, path, dry_run=True)
        else:
            # Check first, so a wrong file does not create or upgrade a workspace.
            with database(config.database, readonly=True) as conn:
                capture.deliver(conn, config, path, dry_run=True)
            with database(config.database) as conn:
                result = capture.deliver(conn, config, path)
        result = {"dry_run": preview, "file": path.name, **result}
        if args.json:
            emit(result)
        else:
            print(("Valid:" if preview else "Submitted:") + describe(result))
        return 0
    directory = args.directory.expanduser().absolute() if args.directory else capture.folder(config)
    result = capture.create(
        config,
        directory,
        file=args.file.expanduser() if args.file else None,
        url=args.url,
        text=args.text,
        title=args.title,
        note=args.note,
        collection=args.collection,
        priority=args.priority,
        client="akb-cli",
    )
    if args.json:
        emit(result)
    else:
        print(f"Created {result['file']}. It has not been submitted or processed yet.")
    return 0
