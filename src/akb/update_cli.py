"""Owner commands for update checks, verified downloads and the installer handoff."""

import sys

from akb import updates
from akb.config import Config, config_path
from akb.errors import RequestError
from akb.queries import add_json, block, emit, shown

ERRORS = {
    "update_offline": "GitHub could not be reached.",
    "update_rate_limited": "GitHub asks AKB to wait before the next check.",
    "update_unavailable": "GitHub did not answer the update check.",
    "update_invalid_metadata": "GitHub returned data that AKB could not use.",
}


def add_update_parser(commands) -> None:
    root = commands.add_parser("update", help="Check for, download and install AKB releases")
    actions = root.add_subparsers(dest="update_action", required=True)
    check = actions.add_parser("check", help="Ask GitHub for the newest stable release")
    check.add_argument(
        "--automatic", action="store_true", help="Follow the updates.* settings and the cache"
    )
    state = actions.add_parser("status", help="Show the last known release without a request")
    fetch = actions.add_parser("download", help="Download and verify the Windows installer")
    install = actions.add_parser("install", help="Close AKB and open the verified installer")
    install.add_argument("--yes", action="store_true", help="Approve without a prompt")
    install.add_argument(
        "--wait",
        type=int,
        default=0,
        metavar="SECONDS",
        help="Wait this long for a running job to finish",
    )
    again = actions.add_parser("resume", help="Restart the monitor that an update stopped")
    add_json(check, state, fetch, install, again)


def show(state: dict) -> None:
    print(f"Installed: {state['installed']} ({state['install_kind'].replace('-', ' ')})")
    print(f"Latest stable release: {state['latest'] or 'not known'}")
    if state["checked_at"]:
        print(f"Last checked: {state['checked_at']}")
    if state["error"]:
        print(f"The last check failed. {ERRORS.get(state['error'], state['error'])}")
    if not state["update_available"]:
        if state["latest"] and not state["error"]:
            print("AKB is up to date.")
        return
    print(f"\nAKB {state['latest']} is available: {state['release_url']}\n")
    if state["notes"]:
        print(block(state["notes"]))
    print(f"\n{state['instructions']}")


def update_command(config: Config, args) -> int:
    action, file = args.update_action, config_path(args.config)
    if action in {"check", "status"}:
        result = (
            updates.check(config, automatic=args.automatic)
            if action == "check"
            else updates.status(config)
        )
        emit(result) if args.json else show(result)
        return int(action == "check" and not args.automatic and bool(result["error"]))
    if action == "download":
        result = updates.download(config)
        if args.json:
            emit(result)
        else:
            print(f"Downloaded and verified: {shown(result['path'])}")
            print(f"SHA-256 {result['sha256']} matches {' and '.join(result['verified_by'])}.")
            print(result["signature"])
            print("Next: akb update install")
        return 0
    if action == "resume":
        result = updates.resume(config, file)
        if args.json:
            emit(result)
        elif not result["resumed"]:
            print("No update is waiting to be completed.")
        else:
            print(
                "The update is complete." if result["updated"] else "The update was not completed."
            )
            if result["monitor_started"]:
                print("The monitor was started again.")
        return 0
    if args.wait < 0:
        raise RequestError("Use zero or more seconds.", "invalid_request")
    path, record = updates.verified_installer(config)
    if not args.yes:
        print(
            f"Install AKB {record['version']} over {updates.installed_version()}?", file=sys.stderr
        )
        print(f"Installer: {shown(path)}\nSHA-256: {record['sha256']}", file=sys.stderr)
        print(updates.SIGNATURE, file=sys.stderr)
        print(
            "AKB finishes the running job, closes the monitor and tray, saves a database backup and "
            "opens the installer. Your knowledge, settings and credentials stay in place.",
            file=sys.stderr,
        )
        if not sys.stdin.isatty():
            raise RequestError("Rerun with --yes to approve.", "update_not_approved")
        print("Type 'install' to continue: ", end="", file=sys.stderr, flush=True)
        if sys.stdin.readline(64).strip().lower() != "install":
            raise RequestError("Nothing was changed.", "update_not_approved")
    result = updates.install(config, file, approved=True, wait_seconds=args.wait)
    if args.json:
        emit(result)
    else:
        print("The installer is open. Disconnect AKB from running coding agents if it asks.")
    return 0
