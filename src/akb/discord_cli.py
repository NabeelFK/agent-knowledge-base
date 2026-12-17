"""Owner-only commands for the private Discord channel."""

import argparse
import getpass
import re
import sys
import time
import warnings
from collections.abc import Callable

from akb import credentials, discord_api, discord_attachment, discord_delivery, discord_sync
from akb.config import Config
from akb.config_schema import discord_id
from akb.errors import RequestError
from akb.paths import file_lock, managed_child
from akb.queries import add_json, emit
from akb.storage import database


def page_count(value: str) -> int:
    number = int(value) if value.isascii() and value.isdigit() and len(value) < 5 else 0
    if not 1 <= number <= discord_sync.MAX_PAGES:
        raise argparse.ArgumentTypeError(
            f"Enter a whole number between 1 and {discord_sync.MAX_PAGES}."
        )
    return number


def message_id(value: str) -> int:
    if not discord_id(value):
        raise argparse.ArgumentTypeError("Enter a Discord message ID.")
    return int(value)


def add_discord_parser(commands) -> None:
    root = commands.add_parser(
        "discord", help="Prepare remote capture through a private Discord channel (not available)"
    )
    actions = root.add_subparsers(dest="discord_action", required=True)
    setup = actions.add_parser("setup", help="Check the channel and keep the bot token")
    setup.add_argument("--new-token", action="store_true", help="Replace the stored bot token")
    setup.add_argument(
        "--token-stdin", action="store_true", help="Read the bot token from standard input"
    )
    setup.add_argument(
        "--start-message",
        metavar="ID",
        type=message_id,
        help="Collect what comes after this 'AKB setup' message, if there are several",
    )
    status = actions.add_parser("status", help="Show the recorded state without a connection")
    status.add_argument(
        "--before-message",
        metavar="ID",
        type=message_id,
        help="Show older delivery problems",
    )
    sync = actions.add_parser("sync", help="Record new messages and deliver a bounded inbox batch")
    sync.add_argument(
        "--pages",
        type=page_count,
        default=discord_sync.DEFAULT_PAGES,
        help=f"Read at most this many pages of 100 messages. Default {discord_sync.DEFAULT_PAGES}",
    )
    sync.add_argument(
        "--retry-message",
        metavar="ID",
        type=message_id,
        help="Retry the unfinished parts of a recorded message",
    )
    disconnect = actions.add_parser("disconnect", help="Remove the stored bot token")
    add_json(setup, status, sync, disconnect)


def connect(token: credentials.Secret) -> discord_api.Client:
    return discord_api.Client(token, discord_api.live_transport)


def lock(config: Config):
    config.workspace.mkdir(parents=True, exist_ok=True)
    return file_lock(
        managed_child(config.workspace, "discord.lock"), "Another Discord command is active."
    )


def ask_token(from_stdin: bool) -> credentials.Secret:
    if from_stdin:
        text = sys.stdin.read(credentials.MAX_INPUT)
        # PowerShell 5.1 can send a byte order mark first. Its spelling depends on the code page.
        return credentials.parse_token(re.sub(r"^[^\x00-\x7f]{1,3}", "", text))
    if not sys.stdin.isatty():
        raise RequestError(
            "No terminal is available for the bot token. Use --token-stdin.", "invalid_credential"
        )
    with warnings.catch_warnings():
        # Python would otherwise continue and show the token while it is typed.
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return credentials.parse_token(getpass.getpass("Discord bot token (hidden): "))
        except (getpass.GetPassWarning, EOFError):
            raise RequestError(
                "This terminal cannot hide the bot token. Use --token-stdin.", "invalid_credential"
            ) from None


def missing(source: str) -> RequestError:
    where = {
        "systemd": f"Pass the systemd credential {credentials.SYSTEMD_NAME} to AKB.",
        "environment": f"Set {credentials.ENVIRONMENT} for AKB.",
    }.get(source, "Run 'akb discord setup'.")
    return RequestError(f"No Discord bot token was found. {where}", "credential_missing")


def run_setup(
    config: Config, *, new_token: bool, from_stdin: bool, start: int | None = None
) -> dict:
    identity = discord_sync.channel_id(config)
    source = config.discord.credential_source
    if source != "system" and (new_token or from_stdin):
        raise RequestError(
            f"discord.credential_source is '{source}', so AKB does not store the token. "
            "Change it there.",
            "invalid_request",
        )
    with lock(config):
        # Loading first also proves that the store works before the token is typed.
        token, entered = credentials.load(source, config.workspace), False
        if source == "system" and (token is None or new_token or from_stdin):
            token, entered = ask_token(from_stdin), True
        if token is None:
            raise missing(source)
        with database(config.database) as conn:
            row = discord_sync.channel(conn, identity)
            if row is not None and start is not None:
                raise RequestError(
                    "This channel already has a position, and setup does not change it.",
                    "invalid_request",
                )
            client = connect(token)
            try:
                found = discord_sync.find_setup(client, config, row, start=start)
            except discord_api.DiscordError as error:
                if row is not None and error.code == "rate_limited":
                    discord_sync.record_failure(conn, row, error, time.time())
                raise
            except RequestError as error:
                # The bot did read the channel, so the token works and need not be typed again.
                if entered and error.code.startswith("setup_message_"):
                    credentials.save(config.workspace, token)
                raise
            # A token that cannot read the channel never replaces a working one.
            if entered:
                credentials.save(config.workspace, token)
            created = discord_sync.save_setup(conn, config, found)
            remember_wait(conn, identity, client, time.time())
    return {
        "channel_id": str(identity),
        "created": created,
        "token_stored": entered,
        "start_message_id": str(found.start),
        "earlier_messages": found.earlier if created else None,
        "older_history_unchecked": found.older_unchecked,
    }


def remember_wait(conn, identity: int, client: discord_api.Client, now: float) -> None:
    row = discord_sync.channel(conn, identity)
    if (wait := client.pending_wait()) and row["reason"] is None:
        discord_sync.record_failure(conn, row, client._limited(wait), now)


def run_sync(
    config: Config,
    pages: int,
    *,
    retry_message: int | None = None,
    automatic: bool = False,
    clock: Callable[[], float] = time.time,
    stopping: Callable[[], bool] = lambda: False,
) -> dict:
    discord_api.require_released()
    identity = discord_sync.channel_id(config)
    with lock(config):
        if automatic and (stopping() or not config.database.exists()):
            return {}
        with database(config.database) as conn:
            row = discord_sync.channel(conn, identity)
            if automatic and row is None:
                return {}
            if row is None:
                raise RequestError(
                    "Run 'akb discord setup' for this channel first.", "discord_not_set_up"
                )
            if retry_message is not None:
                discord_delivery.retry(conn, identity, retry_message)
            token = credentials.load(config.discord.credential_source, config.workspace)
            if token is None:
                raise missing(config.discord.credential_source)
            client = connect(token)
            sync_error = None
            result = {"pages": 0, "complete": False, "waiting": 0, "unsupported": 0, "ignored": 0}
            now = clock()
            due = row["eligible_at"]
            if not now < due <= now + discord_api.MAX_RETRY:
                due = 0.0
            blocked = row["reason"] in {
                "token_rejected",
                "access_denied",
                "not_found",
                "history_unreadable",
                "message_content_unavailable",
            }
            if automatic and (due or blocked):
                result["reason_code"] = row["reason"]
                if blocked:
                    due = now + discord_delivery.DEFAULT_DEFER
            else:
                try:
                    result = discord_sync.synchronize(
                        conn, config, client, pages=pages, clock=clock, stopping=stopping
                    )
                except RequestError as error:
                    sync_error = error
                    result["reason_code"] = error.code
                    due = discord_sync.channel(conn, identity)["eligible_at"]
                    due = max(due, clock() + discord_delivery.DEFAULT_DEFER)
            result["delivery"] = discord_delivery.deliver(
                conn,
                config,
                client,
                discord_attachment.disabled,
                clock=clock,
                stopping=stopping,
                limit=discord_delivery.BATCH if automatic else discord_delivery.MANUAL_BATCH,
                attachment_limit=1 if automatic else discord_delivery.BATCH,
                priority_message=retry_message,
                api_due=due,
            )
            result["delivery_pending"] = bool(
                conn.execute(
                    "SELECT 1 FROM remote_messages WHERE channel_id = ? AND state = 'waiting' LIMIT 1",
                    (identity,),
                ).fetchone()
            )
            remember_wait(conn, identity, client, clock())
            if sync_error is not None and not automatic:
                raise sync_error
            return result


def show_status(config: Config, *, before_message: int | None = None) -> dict:
    source = config.discord.credential_source
    token = {"source": source, "state": "not_checked"}
    if config.discord.channel_id:
        try:
            found = credentials.load(source, config.workspace)
            token["state"] = "missing" if found is None else "present"
        except RequestError as error:
            token |= {"state": "unavailable", "reason_code": error.code, "message": str(error)}
    with database(config.database, readonly=True) as conn:
        state = discord_sync.status(conn, config, before_message=before_message)
    return {"available": discord_api.RELEASED, "credential": token, **state}


def discord_command(config: Config, args: argparse.Namespace) -> int:
    action = args.discord_action
    if action == "status":
        result = show_status(config, before_message=args.before_message)
        lines = []
        if not result["available"]:
            lines.append("Capture through Discord is not available yet.")
        if result["channel_id"] is None:
            lines.append("No channel is set.")
        else:
            token = result["credential"]
            lines.append(f"Channel {result['channel_id']} | Bot token {token['state']}")
            if "message" in token:
                lines.append(token["message"])
            if not result["set_up"]:
                lines.append("The channel is not set up.")
        if result["set_up"]:
            counts = result["messages"]
            lines.append(" | ".join(f"{name} {counts[name]}" for name in counts))
            lines.append(f"Last complete check: {result['last_success_at'] or 'never'}")
            if result["older_messages_remain"]:
                lines.append("Older messages remain. The next run continues with them.")
            if result["reason_code"]:
                lines.append(f"Last problem: {result['reason_code']}")
            if result["next_attempt_at"]:
                lines.append(f"Next attempt: {result['next_attempt_at']}")
            for problem in result["delivery_problems"]:
                lines.append(
                    f"Message {problem['message_id']} | {problem['state']} | "
                    + ", ".join(problem["reason_codes"])
                    + (
                        f" | Next attempt: {problem['next_attempt_at']}"
                        if problem["next_attempt_at"]
                        else ""
                    )
                )
            if before := result["next_problem_before_message"]:
                lines.append(
                    f"More delivery problems: akb discord status --before-message {before}"
                )
    elif action == "disconnect":
        source = config.discord.credential_source
        if source == "system":
            with lock(config):
                credentials.remove(config.workspace)
        result = {"credential_source": source, "token_removed": source == "system"}
        lines = [
            "The stored bot token was removed."
            if source == "system"
            else f"AKB stores no token. Remove it from its source: {source}.",
            "Reset the token in the Discord Developer Portal as well. Recorded messages stay.",
        ]
    else:
        discord_api.require_released()
        if action == "setup":
            result = run_setup(
                config,
                new_token=args.new_token,
                from_stdin=args.token_stdin,
                start=args.start_message,
            )
            lines = [
                "The channel is ready. Messages after 'AKB setup' are collected."
                if result["created"]
                else "The channel works. Its position did not change."
            ]
            if result["earlier_messages"]:
                lines.append(f"{result['earlier_messages']} earlier message(s) are not collected.")
            if result["older_history_unchecked"]:
                lines.append(
                    f"Only the newest {discord_sync.SETUP_PAGES * discord_api.PAGE} messages were "
                    "searched for 'AKB setup'."
                )
        else:
            result = run_sync(config, args.pages, retry_message=args.retry_message)
            lines = [
                f"New {result['waiting']} | Unsupported {result['unsupported']} | "
                f"Ignored {result['ignored']}"
            ]
            if not result["complete"]:
                lines.append("Older messages remain. Run the command again.")
            lines.append(
                "Inbox | " + " | ".join(f"{name} {n}" for name, n in result["delivery"].items())
            )
            if result["delivery_pending"]:
                lines.append("Inbox delivery remains. Check 'akb discord status' for retry times.")
    if args.json:
        emit(result)
    else:
        print("\n".join(lines))
    return 0
