"""Owner-only commands for the gated Telegram capture receiver."""

import getpass
import json
import os
import sys
import time
import warnings
from contextlib import ExitStack, contextmanager
from pathlib import Path

from akb import (
    connectivity,
    credentials,
    telegram_api,
    telegram_privacy,
    telegram_removal,
    telegram_sync,
)
from akb.errors import RequestError
from akb.paths import LockBusy, file_lock, managed_child
from akb.storage import database, processor_lock

# Each pass long-polls Telegram for up to telegram_api.POLL_TIMEOUT seconds, so receipts follow
# a message within seconds. Telegram errors keep their own cooldown in telegram_sync.
POLL_SECONDS = 1
MAX_EXPORT = 16384


def add_telegram_parser(commands):
    root = commands.add_parser("telegram", help="Manage gated Telegram capture")
    actions = root.add_subparsers(dest="telegram_action", required=True)
    for action, help_text in (
        ("setup", "Verify a bot and store its token in the OS credential store"),
        ("identify", "Show the numeric IDs of people who wrote to your bot, storing nothing"),
        ("status", "Inspect the local receiver state"),
        ("notice", "Read the Telegram data and consent notice"),
        ("consent", "Record acceptance of the current Telegram notice"),
        ("key", "Create, check, export or import the Telegram encryption key"),
        ("list", "List held Telegram captures and their local inbox IDs"),
        ("show", "Write one decrypted held part to standard output"),
        ("delete", "Delete one Telegram capture and all of its parts"),
        ("expire", "Apply local retention and retry pending cleanup"),
        ("purge", "Disconnect, delete local Telegram captures and erase the encryption key"),
        ("remove", "Show, then remove after confirmation, everything that came from Telegram"),
        ("sync", "Run one bounded capture pass"),
        ("disconnect", "Withdraw consent and remove the stored Telegram token"),
    ):
        command = actions.add_parser(action, help=help_text)
        command.add_argument("--json", action="store_true")
        if action in {"setup", "identify"}:
            command.add_argument(
                "--token-stdin", action="store_true", help="Read the token from stdin"
            )
        if action == "consent":
            command.add_argument("--accept-policy", required=True)
        if action == "key":
            command.add_argument("key_action", choices=("init", "status", "export", "import"))
            command.add_argument("--file", type=Path, help="Recovery export file")
            command.add_argument(
                "--passphrase-stdin", action="store_true", help="Read the passphrase from stdin"
            )
        if action == "list":
            command.add_argument("--limit", type=int, default=50)
            command.add_argument("--before", type=int, default=0)
        if action == "show":
            command.add_argument("submission_id")
            command.add_argument(
                "--output",
                type=Path,
                help="Write the part to this new file. Windows PowerShell 5.1 redirection "
                "re-encodes output and damages images.",
            )
        if action == "delete":
            command.add_argument("capture_key")
        if action == "delete":
            command.add_argument("--yes", action="store_true", required=True)
        if action == "remove":
            choice = command.add_mutually_exclusive_group()
            choice.add_argument("--dry-run", action="store_true", help="Only show what would go")
            choice.add_argument(
                "--yes", action="store_true", help="Confirm without a prompt, for scripts"
            )
        if action == "purge":
            command.add_argument(
                "--yes",
                action="store_true",
                help="Confirm without a prompt, for noninteractive use. "
                + telegram_privacy.PURGE_WARNING,
            )


# A running receiver holds the lock through its long poll. Owner commands wait for that pass
# to end. The receiver itself never waits and retries on its next pass.
LOCK_WAIT_SECONDS = 15


@contextmanager
def _lock(config, wait=None):
    config.workspace.mkdir(parents=True, exist_ok=True)
    path = managed_child(config.workspace, "telegram.lock")
    deadline = time.monotonic() + (LOCK_WAIT_SECONDS if wait is None else wait)
    with ExitStack() as stack:
        while True:
            try:
                stack.enter_context(file_lock(path, "A Telegram command is active."))
                break
            except LockBusy:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.2)
        yield


def _ready(conn, config):
    """Fail closed before any token read or network request: consent, key, then plaintext."""
    telegram_privacy.require_consent(conn, config.telegram_user_id)
    vault = telegram_privacy.open_vault(conn)
    telegram_privacy.require_encrypted_ready(conn, config)
    return vault


def run_sync(config, *, clock=time.time, stopping=lambda: False):
    try:
        return _run_sync(config, clock=clock, stopping=stopping)
    except LockBusy:
        raise
    except RequestError as error:
        # Consent, pairing and credential problems are local. They say nothing about the network.
        if error.code != "telegram_disabled":
            connectivity.failed(config.workspace, clock(), error.code, kind="local")
        raise


def _run_sync(config, *, clock, stopping):
    telegram_api.require_enabled(config)
    if not config.telegram_user_id:
        raise RequestError("Configure telegram.user_id first.", "telegram_not_configured")
    with _lock(config, wait=0), database(config.database) as conn:
        if not stopping():
            # Retention, pending file cleanup and an interrupted key erasure also complete
            # after consent is withdrawn.
            telegram_privacy.maintain(conn, config, clock(), erase=True)
        vault = _ready(conn, config)
        state, _ = telegram_sync.check_link(conn, config, vault)
        if stopping() or clock() < state["eligible_at"]:
            connectivity.alive(config.workspace, clock())
            return {"received": 0, "states": {}, "reason_code": state["reason"]}
        token = credentials.load_telegram(config.workspace)
        if token is None:
            raise RequestError(
                "No Telegram token is stored. Run 'akb telegram setup'.", "credential_missing"
            )
        client = telegram_api.Client(token, request=telegram_api.live_request, stopping=stopping)
        return telegram_sync.synchronize(
            conn, config, client, vault, clock=clock, stopping=stopping
        )


def identify(config, from_stdin):
    """Read pending private messages to the bot and return only their senders' numeric IDs.

    The user ID that setup needs is not shown in the Telegram app. Nothing is stored, and the
    updates stay unconfirmed, so no message is consumed. Message content is never returned.
    """
    telegram_api.require_enabled(config)
    token = credentials.prompt_token(
        from_stdin, credentials.parse_telegram_token, "Telegram bot token (hidden): "
    )
    return identify_owner(config, token)


def identify_owner(config, token):
    telegram_api.require_enabled(config)
    # The receiver's lock keeps this request from competing with a running monitor's poll.
    with _lock(config):
        updates = telegram_api.Client(token, request=telegram_api.live_request).updates(None)
    found = set()
    for update in updates:
        message = update.get("message")
        if not isinstance(message, dict):
            continue
        chat, sender = message.get("chat"), message.get("from")
        if not isinstance(chat, dict) or chat.get("type") != "private":
            continue
        if isinstance(sender, dict) and telegram_api.positive_id(sender.get("id")):
            found.add(sender["id"])
    return {"user_ids": sorted(found)}


def _setup(config, from_stdin):
    telegram_api.require_enabled(config)
    if not config.telegram_user_id:
        raise RequestError("Configure telegram.user_id first.", "telegram_not_configured")

    def read_token():
        return credentials.prompt_token(
            from_stdin, credentials.parse_telegram_token, "Telegram bot token (hidden): "
        )

    return pair_bot(config, read_token)


def pair_bot(config, read_token):
    telegram_api.require_enabled(config)
    if not config.telegram_user_id:
        raise RequestError("Configure telegram.user_id first.", "telegram_not_configured")
    with _lock(config), database(config.database) as conn:
        vault = _ready(conn, config)
        token = read_token()
        state = telegram_sync.connection(conn)
        if (
            state is not None
            and state["reason"] == "telegram_rate_limited"
            and time.time() < state["eligible_at"]
        ):
            raise RequestError(
                "Telegram requested a cooldown. Check Telegram status.", state["reason"]
            )
        bot = telegram_api.Client(token, request=telegram_api.live_request).bot_id()
        credentials.save_telegram(config.workspace, token)
        telegram_sync.bind(conn, vault, bot, int(config.telegram_user_id))
    return {"paired": True}


def status(config):
    """Read only the workspace database. The credential store is never touched here."""
    from akb import storage, telegram_crypto

    result = {
        "enabled": config.telegram_enabled,
        "configured": bool(config.telegram_user_id),
        "paired": False,
        "consented": False,
        "encryption": {"library": telegram_crypto.available(), "initialized": False},
    }
    with database(config.database, readonly=True) as conn:
        if conn is None or conn.execute("PRAGMA user_version").fetchone()[0] < 9:
            return result
        result["consented"] = telegram_privacy.consented(conn, config.telegram_user_id)
        result["plaintext_legacy"] = telegram_privacy.legacy_plaintext(conn, config)
        if not storage.telegram_encrypted(conn):
            return result
        vault = conn.execute("SELECT * FROM telegram_vault WHERE slot=1").fetchone()
        result["encryption"].update(
            initialized=bool(vault is not None and vault["key_check"]),
            erase_pending=bool(vault is not None and vault["erase_pending"]),
        )
        state = telegram_sync.connection(conn)
        if state is None:
            return result
        due = state["eligible_at"]
        result.update(
            paired=True,
            reason_code=state["reason"],
            retry_at=due if 0 < due < float("inf") else None,
            states=telegram_sync.counts(conn),
        )
        result["problems"] = [
            dict(row) | {"receipt": receipt_outcome(row["state"], row["reason"])}
            for row in conn.execute(
                """SELECT state, reason, eligible_at FROM telegram_captures
                   WHERE reason!='' ORDER BY seq DESC LIMIT 20"""
            )
        ]
    return result


def receipt_outcome(state, reason):
    """Tell a reply that may have arrived from one that was never delivered."""
    if state == "receipt_failed":
        return "uncertain" if reason == "telegram_receipt_uncertain" else "not_sent"
    return "sent" if state == "failed" else "waiting"


def _disconnect(config):
    # The encryption key stays, so retained captures remain readable and deletable.
    with _lock(config):
        if config.database.exists():
            with database(config.database) as conn:
                telegram_privacy.revoke(conn)
        credentials.remove_telegram(config.workspace)
    return {"consented": False, "token_removed": True, "encryption_key_kept": True}


def _confirm_purge(args):
    """Show the irreversible-purge warning, then ask unless --yes already confirmed it."""
    if args.yes:
        return
    sys.stderr.write(telegram_privacy.PURGE_WARNING + "\n")
    if not sys.stdin.isatty():
        raise RequestError(
            "Purge needs confirmation. Read the warning, then rerun with --yes.",
            "telegram_purge_unconfirmed",
        )
    sys.stderr.write("Type 'purge' to erase the held captures and the key: ")
    sys.stderr.flush()
    if sys.stdin.readline(64).strip().lower() != "purge":
        raise RequestError(
            "Purge was not confirmed. Nothing changed.", "telegram_purge_unconfirmed"
        )


def _maintain(config, action, args):
    if action == "purge":
        _confirm_purge(args)
    key = args.capture_key if action == "delete" else None
    if key is not None and not telegram_privacy.CAPTURE_KEY.fullmatch(key):
        raise RequestError("Use a capture key from 'akb telegram list'.", "invalid_capture_key")
    with _lock(config):
        if config.database.exists():
            with database(config.database) as conn:
                result = telegram_privacy.maintain(
                    conn, config, time.time(), key=key, purge=action == "purge", erase=True
                )
        elif key is not None:
            raise RequestError("No Telegram capture matches that key.", "not_found")
        else:
            result = {
                "deleted_captures": 0,
                "pending_file_cleanup": 0,
                "pending_directory_scan": False,
                "pending_key_erasure": False,
            }
        if key is not None and not result["deleted_captures"]:
            raise RequestError("No Telegram capture matches that key.", "not_found")
        if action == "purge":
            credentials.remove_telegram(config.workspace)
            result["token_removed"] = True
            result["warning"] = telegram_privacy.PURGE_WARNING
    return result


def _remove(config, args):
    with database(config.database, readonly=True) as conn:
        selected = telegram_removal.plan(conn, config)
    if args.dry_run or not (selected["held_captures"] or selected["remove"]):
        return selected
    if not args.yes:
        sys.stderr.write(telegram_removal.describe(selected) + "\n")
        if not sys.stdin.isatty():
            raise RequestError(
                "Removal needs confirmation. Read the list, then rerun with --yes.",
                "telegram_remove_unconfirmed",
            )
        sys.stderr.write("This cannot be undone. Type 'remove' to continue: ")
        sys.stderr.flush()
        if sys.stdin.readline(64).strip().lower() != "remove":
            raise RequestError(
                "Removal was not confirmed. Nothing changed.", "telegram_remove_unconfirmed"
            )
    with (
        _lock(config),
        processor_lock(config.workspace),
        database(config.database) as conn,
    ):
        return telegram_removal.apply(conn, config, selected, time.time())


def _passphrase(from_stdin, confirm):
    if from_stdin:
        return sys.stdin.readline(1024).rstrip("\r\n")
    if sys.stdin.isatty():
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                first = getpass.getpass("Recovery passphrase (hidden): ")
                if confirm and getpass.getpass("Repeat the passphrase: ") != first:
                    raise RequestError("The passphrases differ.", "telegram_passphrase_mismatch")
                return first
            except (getpass.GetPassWarning, EOFError):
                pass
    raise RequestError(
        "No terminal can hide the passphrase. Use --passphrase-stdin.", "invalid_credential"
    )


def _key(config, args):
    if args.key_action in {"export", "import"} and args.file is None:
        raise RequestError("Name the recovery export with --file.", "invalid_request")
    with _lock(config), database(config.database) as conn:
        match args.key_action:
            case "init":
                return telegram_privacy.init_key(conn, time.time())
            case "status":
                return telegram_privacy.key_status(conn)
            case "export":
                telegram_privacy.open_vault(conn)
                passphrase = _passphrase(args.passphrase_stdin, confirm=True)
                return telegram_privacy.export_key(conn, config, args.file, passphrase)
            case "import":
                try:
                    with open(args.file, "rb") as handle:
                        data = handle.read(MAX_EXPORT + 1)
                except OSError:
                    raise RequestError(
                        "The recovery export cannot be read.", "telegram_export_invalid"
                    ) from None
                if len(data) > MAX_EXPORT:
                    raise RequestError(
                        "The recovery export is too large.", "telegram_export_invalid"
                    )
                passphrase = _passphrase(args.passphrase_stdin, confirm=False)
                return telegram_privacy.import_key(conn, data, passphrase)


def _show(config, submission_id, out=None):
    out = sys.stdout.buffer if out is None else out
    with database(config.database, readonly=True) as conn:
        if conn is None:
            raise RequestError("No encrypted held part has that ID.", "not_found")
        vault = telegram_privacy.open_vault(conn)
        return telegram_privacy.show(conn, config, vault, submission_id, out)


def telegram_command(config, args):
    match args.telegram_action:
        case "status":
            from akb.queue_watch import monitor_status

            active = monitor_status(config.workspace)["active"]
            result = status(config) | {
                "connection": connectivity.describe(config.workspace, active=active)
            }
        case "notice":
            result = telegram_privacy.disclosure()
        case "consent":
            with _lock(config), database(config.database) as conn:
                telegram_privacy.accept(
                    conn, config.telegram_user_id, args.accept_policy, time.time()
                )
            result = {"consented": True, "notice": telegram_privacy.NOTICE}
        case "key":
            result = _key(config, args)
        case "list":
            with database(config.database, readonly=True) as conn:
                result = telegram_privacy.list_captures(conn, limit=args.limit, before=args.before)
        case "show":
            if args.output is None:
                _show(config, args.submission_id)
                return 0
            # A new file only, readable by the owner: an existing one is never overwritten.
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            try:
                descriptor = os.open(args.output, flags, 0o600)
            except FileExistsError:
                raise RequestError(
                    "Choose a file that does not exist yet.", "invalid_request"
                ) from None
            try:
                with os.fdopen(descriptor, "wb") as handle:
                    _show(config, args.submission_id, handle)
            except BaseException:
                # Only the file created above is removed, so no partial decryption remains.
                args.output.unlink(missing_ok=True)
                raise
            result = {"written": True}
        case "delete" | "expire" | "purge":
            result = _maintain(config, args.telegram_action, args)
        case "remove":
            result = _remove(config, args)
        case "setup":
            result = _setup(config, args.token_stdin)
        case "identify":
            result = identify(config, args.token_stdin)
        case "sync":
            result = run_sync(config)
        case "disconnect":
            result = _disconnect(config)
    print(json.dumps(result, indent=None if args.json else 2, sort_keys=True))
    return int(
        bool(
            result.get("pending_file_cleanup")
            or result.get("pending_directory_scan")
            or result.get("pending_key_erasure")
            or result.get("failed_sources")
        )
    )
