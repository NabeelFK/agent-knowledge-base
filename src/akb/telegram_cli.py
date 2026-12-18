"""Owner-only commands for the gated Telegram capture receiver."""

import json
import time

from akb import credentials, telegram_api, telegram_sync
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
        ("sync", "Run one bounded capture pass"),
        ("disconnect", "Remove the stored Telegram token and leave inbox entries intact"),
    ):
        command = actions.add_parser(action, help=help_text)
        command.add_argument("--json", action="store_true")
        if action == "setup":
            command.add_argument(
                "--token-stdin", action="store_true", help="Read the token from stdin"
            )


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
    token = credentials.prompt_token(
        from_stdin, credentials.parse_telegram_token, "Telegram bot token (hidden): "
    )
    with _lock(config), database(config.database) as conn:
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
    }
    with database(config.database, readonly=True) as conn:
        if conn is None or conn.execute("PRAGMA user_version").fetchone()[0] < 9:
            return result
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
                """SELECT message_id, state, reason, eligible_at FROM telegram_messages
               WHERE bot_id=? AND user_id=? AND reason!='' ORDER BY message_id DESC LIMIT 20""",
                (state["bot_id"], state["user_id"]),
            )
        ]
    return result


def _disconnect(config):
    telegram_api.require_released()
    with _lock(config):
        credentials.remove_telegram(config.workspace)
    # The identity and offset stay pinned when the same bot is paired again.
    return {"token_removed": True}


def telegram_command(config, args):
    match args.telegram_action:
        case "status":
            result = status(config)
        case "setup":
            result = _setup(config, args.token_stdin)
        case "sync":
            result = run_sync(config)
        case "disconnect":
            result = _disconnect(config)
    print(json.dumps(result, indent=None if args.json else 2, sort_keys=True))
    return 0
