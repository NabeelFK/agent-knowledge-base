"""Owner-only commands for the gated Telegram capture receiver."""

import json
import time

from akb import credentials, telegram_api, telegram_privacy, telegram_sync
from akb.errors import RequestError
from akb.paths import file_lock, managed_child
from akb.storage import database

POLL_SECONDS = 30


def add_telegram_parser(commands):
    root = commands.add_parser("telegram", help="Manage gated Telegram capture")
    actions = root.add_subparsers(dest="telegram_action", required=True)
    for action, help_text in (
        ("setup", "Verify a bot and store its token in the OS credential store"),
        ("status", "Inspect the local receiver state"),
        ("notice", "Read the Telegram data and consent notice"),
        ("consent", "Record acceptance of the current Telegram notice"),
        ("list", "List held Telegram captures and their local inbox IDs"),
        ("delete", "Delete one Telegram capture and all of its parts"),
        ("expire", "Apply local retention and retry pending file cleanup"),
        ("purge", "Disconnect and delete local Telegram capture data"),
        ("sync", "Run one bounded capture pass"),
        ("disconnect", "Withdraw consent and remove the stored Telegram token"),
    ):
        command = actions.add_parser(action, help=help_text)
        command.add_argument("--json", action="store_true")
        if action == "setup":
            command.add_argument(
                "--token-stdin", action="store_true", help="Read the token from stdin"
            )
        if action == "consent":
            command.add_argument("--accept-policy", required=True)
        if action == "list":
            command.add_argument("--limit", type=int, default=50)
            command.add_argument("--before", type=int, default=0)
        if action == "delete":
            command.add_argument("capture_key")
        if action in {"delete", "purge"}:
            command.add_argument("--yes", action="store_true", required=True)


def _lock(config):
    config.workspace.mkdir(parents=True, exist_ok=True)
    return file_lock(
        managed_child(config.workspace, "telegram.lock"), "A Telegram command is active."
    )


def run_sync(config, *, clock=time.time, stopping=lambda: False):
    telegram_api.require_released()
    if not config.telegram_user_id:
        raise RequestError("Configure telegram.user_id first.", "telegram_not_configured")
    with _lock(config), database(config.database) as conn:
        if not stopping():
            # Retention and pending file cleanup also apply after consent is withdrawn.
            telegram_privacy.maintain(conn, config, clock())
        telegram_privacy.require_consent(conn, config.telegram_user_id)
        state = telegram_sync.connection(conn)
        if state is None or str(state["user_id"]) != config.telegram_user_id:
            raise RequestError(
                "Run 'akb telegram setup' for the configured user.", "telegram_not_set_up"
            )
        if stopping() or clock() < state["eligible_at"]:
            return {"received": 0, "states": {}, "reason_code": state["reason"]}
        token = credentials.load_telegram(config.workspace)
        if token is None:
            raise RequestError(
                "No Telegram token is stored. Run 'akb telegram setup'.", "credential_missing"
            )
        client = telegram_api.Client(token, request=telegram_api.live_request, stopping=stopping)
        return telegram_sync.synchronize(conn, config, client, clock=clock, stopping=stopping)


def _setup(config, from_stdin):
    telegram_api.require_released()
    if not config.telegram_user_id:
        raise RequestError("Configure telegram.user_id first.", "telegram_not_configured")
    with _lock(config), database(config.database) as conn:
        telegram_privacy.require_consent(conn, config.telegram_user_id)
        token = credentials.prompt_token(
            from_stdin, credentials.parse_telegram_token, "Telegram bot token (hidden): "
        )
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
        telegram_sync.bind(conn, bot, int(config.telegram_user_id))
    return {"paired": True}


def status(config):
    result = {
        "available": telegram_api.RELEASED,
        "configured": bool(config.telegram_user_id),
        "paired": False,
        "consented": False,
    }
    with database(config.database, readonly=True) as conn:
        if conn is None or conn.execute("PRAGMA user_version").fetchone()[0] < 9:
            return result
        result["consented"] = telegram_privacy.consented(conn, config.telegram_user_id)
        state = telegram_sync.connection(conn)
        if state is None or str(state["user_id"]) != config.telegram_user_id:
            return result
        due = state["eligible_at"]
        result.update(
            paired=True,
            reason_code=state["reason"],
            retry_at=due if 0 < due < float("inf") else None,
            states=telegram_sync.counts(conn, state["bot_id"], state["user_id"]),
        )
        result["problems"] = [
            dict(row)
            for row in conn.execute(
                """SELECT state, reason, eligible_at FROM telegram_messages
               WHERE bot_id=? AND user_id=? AND reason!='' ORDER BY message_id DESC LIMIT 20""",
                (state["bot_id"], state["user_id"]),
            )
        ]
    return result


def _disconnect(config):
    with _lock(config):
        if config.database.exists():
            with database(config.database) as conn:
                telegram_privacy.revoke(conn)
        credentials.remove_telegram(config.workspace)
    return {"consented": False, "token_removed": True}


def _maintain(config, action, args):
    key = args.capture_key if action == "delete" else None
    if key is not None and (len(key) != 64 or any(char not in "0123456789abcdef" for char in key)):
        raise RequestError("Use a capture key from 'akb telegram list'.", "invalid_capture_key")
    with _lock(config):
        if config.database.exists():
            with database(config.database) as conn:
                result = telegram_privacy.maintain(
                    conn, config, time.time(), key=key, purge=action == "purge"
                )
        elif key is not None:
            raise RequestError("No Telegram capture matches that key.", "not_found")
        else:
            result = {
                "deleted_captures": 0,
                "pending_file_cleanup": 0,
                "pending_directory_scan": False,
            }
        if key is not None and not result["deleted_captures"]:
            raise RequestError("No Telegram capture matches that key.", "not_found")
        if action == "purge":
            credentials.remove_telegram(config.workspace)
            result["token_removed"] = True
    return result


def telegram_command(config, args):
    match args.telegram_action:
        case "status":
            result = status(config)
        case "notice":
            result = telegram_privacy.disclosure()
        case "consent":
            with _lock(config), database(config.database) as conn:
                telegram_privacy.accept(
                    conn, config.telegram_user_id, args.accept_policy, time.time()
                )
            result = {"consented": True, "notice": telegram_privacy.NOTICE}
        case "list":
            with database(config.database, readonly=True) as conn:
                result = telegram_privacy.list_captures(conn, limit=args.limit, before=args.before)
        case "delete" | "expire" | "purge":
            result = _maintain(config, args.telegram_action, args)
        case "setup":
            result = _setup(config, args.token_stdin)
        case "sync":
            result = run_sync(config)
        case "disconnect":
            result = _disconnect(config)
    print(json.dumps(result, indent=None if args.json else 2, sort_keys=True))
    return int(bool(result.get("pending_file_cleanup") or result.get("pending_directory_scan")))
