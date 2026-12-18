"""Legacy maintenance for the retired Discord capture.

Discord capture was never released and has been removed. These commands make no network request,
cannot set up or reconnect Discord, and never delete recorded messages or captured content. They
only report what an earlier development build may have left behind and remove this workspace's old
Discord bot token entry on request. Telegram credentials and keys are separate entries and are
never read or changed here.
"""

import argparse

from akb import credentials
from akb.config import Config
from akb.errors import RequestError
from akb.queries import add_json, emit
from akb.storage import database, remote

STATES = ("waiting", "submitted", "unsupported", "failed", "ignored")


def add_discord_parser(commands) -> None:
    root = commands.add_parser(
        "discord", help="Legacy maintenance for the retired Discord capture (no connection)"
    )
    actions = root.add_subparsers(dest="discord_action", required=True)
    status = actions.add_parser(
        "status", help="Report leftover Discord records and token entry without a connection"
    )
    disconnect = actions.add_parser(
        "disconnect", help="Remove this workspace's legacy Discord bot token entry"
    )
    add_json(status, disconnect)


def _records(config: Config) -> dict:
    found = {
        "channels": 0,
        "messages": dict.fromkeys(STATES, 0),
        "undelivered_payloads": 0,
        "sources_from_discord": 0,
    }
    # Reading never creates or upgrades the database.
    if not config.database.exists():
        return found
    with database(config.database, readonly=True) as conn:
        if not remote(conn):
            return found
        found["channels"] = conn.execute("SELECT count(*) FROM remote_channels").fetchone()[0]
        for state, count in conn.execute(
            "SELECT state, count(*) FROM remote_messages GROUP BY state"
        ):
            found["messages"][state] = count
        found["undelivered_payloads"] = conn.execute(
            "SELECT count(*) FROM remote_messages WHERE payload IS NOT NULL"
        ).fetchone()[0]
        found["sources_from_discord"] = conn.execute(
            "SELECT count(DISTINCT sources.id) FROM sources, "
            "json_each(sources.payload, '$.provenance') AS entry "
            "WHERE json_extract(entry.value, '$.discord_message_id') IS NOT NULL"
        ).fetchone()[0]
    return found


def show_status(config: Config) -> dict:
    token: dict = {}
    try:
        token["state"] = (
            "present" if credentials.discord_token_present(config.workspace) else "missing"
        )
    except RequestError as error:
        token |= {"state": "unavailable", "reason_code": error.code, "message": str(error)}
    return {"retired": True, "available": False, "credential": token, **_records(config)}


def run_disconnect(config: Config) -> dict:
    found = credentials.discord_token_present(config.workspace)
    if found:
        credentials.remove_discord(config.workspace)
    return {"token_found": found, "token_removed": found, "records_kept": True}


def discord_command(config: Config, args: argparse.Namespace) -> int:
    if args.discord_action == "status":
        result = show_status(config)
        token = result["credential"]
        counts = result["messages"]
        lines = [
            "Discord capture is retired. This report uses no connection.",
            f"Legacy bot token: {token['state']}",
            f"Recorded channels {result['channels']} | "
            + " | ".join(f"{name} {counts[name]}" for name in STATES),
            f"Sources captured from Discord: {result['sources_from_discord']}",
        ]
        if "message" in token:
            lines.append(token["message"])
        if result["undelivered_payloads"]:
            lines.append(
                f"{result['undelivered_payloads']} recorded message(s) still hold content that "
                "was never delivered. AKB keeps them and no longer processes them."
            )
        if token["state"] == "present":
            lines.append("Remove the token with 'akb discord disconnect'.")
    else:
        result = run_disconnect(config)
        lines = [
            "The legacy Discord bot token was removed."
            if result["token_removed"]
            else "No legacy Discord bot token is stored for this workspace.",
            "Reset the token in the Discord Developer Portal if it was ever used. Recorded "
            "messages and captured items stay. Tokens supplied through systemd or "
            f"{credentials.ENVIRONMENT} were never stored by AKB; remove them where they are set.",
        ]
    if args.json:
        emit(result)
    else:
        print("\n".join(lines))
    return 0
