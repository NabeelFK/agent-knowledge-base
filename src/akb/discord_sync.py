"""Durable record of one Discord channel. Every stop leaves a position that a later run continues."""

import json
import random
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from akb.config import Config
from akb.discord_api import MAX_RETRY, PAGE, Client, DiscordError, Message
from akb.errors import RequestError
from akb.storage import json_text, remote

SETUP_TEXT = "akb setup"
SETUP_PAGES = 20
MARKERS_SHOWN = 5
DEFAULT_PAGES = 10
MAX_PAGES = 100
FIRST_DELAY = 15
LONGEST_DELAY = 1800


def stamp(moment: float) -> str:
    return datetime.fromtimestamp(moment, timezone.utc).isoformat(timespec="seconds")


def sent_at(identity: int) -> str:
    """Discord stores the time of a message in its ID, in milliseconds since 2015."""
    return stamp(((identity >> 22) + 1_420_070_400_000) / 1000)


def channel_id(config: Config) -> int:
    if not config.discord.channel_id or not config.discord.sender_ids:
        raise RequestError(
            "Set discord.channel_id and discord.sender_ids with 'akb config set' first.",
            "discord_not_configured",
        )
    return int(config.discord.channel_id)


def channel(conn: sqlite3.Connection | None, identity: int) -> sqlite3.Row | None:
    if not remote(conn):
        return None
    return conn.execute(
        "SELECT * FROM remote_channels WHERE channel_id = ?", (identity,)
    ).fetchone()


def check_wait(row: sqlite3.Row | None, now: float) -> None:
    # A longer wait than AKB ever stores means that the clock was wrong at that time.
    if (
        row is not None
        and row["reason"] == "rate_limited"
        and now < row["eligible_at"] <= now + MAX_RETRY
    ):
        raise RequestError(
            f"Discord asked AKB to wait. Try again after {stamp(row['eligible_at'])}.",
            "rate_limited",
        )


def allowed(item: Message, senders: tuple[str, ...]) -> bool:
    return item.sender_type is not None and str(item.sender_id) in senders


def empty(item: Message) -> bool:
    return not item.content.strip() and not item.attachments


def setup_message(item: Message) -> bool:
    return item.content.strip().casefold() == SETUP_TEXT and not item.attachments


def unreadable_history() -> DiscordError:
    return DiscordError(
        "Discord returned no messages. Allow Read Message History on the channel. If you removed "
        "all messages, send 'AKB setup' and run 'akb discord setup' again.",
        "history_unreadable",
    )


def unreadable_content() -> DiscordError:
    return DiscordError(
        "Discord returned messages without their content. Turn on Message Content Intent for the "
        "bot. If it is on, send 'AKB setup' and run 'akb discord setup' again.",
        "message_content_unavailable",
    )


def classify(item: Message, senders: tuple[str, ...]) -> tuple[str, str | None]:
    if not allowed(item, senders):
        return "ignored", "other_sender"
    if not item.ordinary:
        return "ignored", "system_message"
    if setup_message(item):
        return "ignored", "setup_message"
    if empty(item):
        return "unsupported", "no_content"
    return "waiting", None


@dataclass(frozen=True)
class Setup:
    """`reference` proves later that message content is readable. Collection begins after `start`."""

    reference: int
    start: int
    earlier: int = 0
    older_unchecked: bool = False


def find_setup(
    client: Client,
    config: Config,
    row: sqlite3.Row | None,
    *,
    start: int | None = None,
    now: float | None = None,
) -> Setup:
    """Check that the bot reads the channel and its content, and find where collection begins.

    A channel that is already set up keeps its start, so its newest page is enough.
    """
    check_wait(row, time.time() if now is None else now)
    identity, senders = channel_id(config), config.discord.sender_ids
    page = client.page(identity)
    if not page:
        raise unreadable_history()
    top, mine, pages = page[0].id, [], 0
    while page:
        pages += 1
        mine += [item for item in page if allowed(item, senders) and item.ordinary]
        if row is not None or pages == SETUP_PAGES:
            break
        page = client.page(identity, page[-1].id)
    if not page and client.message(identity, top) is None:
        # The permission can disappear during the search, and that looks like the end.
        raise unreadable_history()
    markers = [item.id for item in mine if setup_message(item)]
    if row is not None:
        if markers:
            return Setup(markers[0], row["start_id"])
        known = client.message(identity, row["setup_id"])
        if known is not None and not empty(known):
            return Setup(known.id, row["start_id"])
    if mine and all(map(empty, mine)):
        raise unreadable_content()
    if not markers:
        raise RequestError(
            f"No message 'AKB setup' from an allowed sender is among the newest "
            f"{pages * PAGE} messages. Send it to the channel and check discord.sender_ids.",
            "setup_message_missing",
        )
    if start is None and len(markers) > 1:
        shown = ", ".join(f"{item} ({sent_at(item)})" for item in markers[:MARKERS_SHOWN])
        more = len(markers) - MARKERS_SHOWN
        raise RequestError(
            f"The channel has {len(markers)} messages 'AKB setup': {shown}"
            f"{f' and {more} older' if more > 0 else ''}. AKB collects what comes after one of "
            "them. Choose it with --start-message <ID>.",
            "setup_message_ambiguous",
        )
    if start is not None and start not in markers:
        raise RequestError(
            "--start-message must be the ID of a message 'AKB setup' from an allowed sender.",
            "setup_message_missing",
        )
    chosen = markers[0] if start is None else start
    return Setup(
        markers[0],
        chosen,
        earlier=sum(item.id < chosen and not setup_message(item) for item in mine),
        older_unchecked=bool(page),
    )


def save_setup(
    conn: sqlite3.Connection, config: Config, found: Setup, *, now: float | None = None
) -> bool:
    """Create the channel state, or keep its position and clear a recorded problem."""
    identity = channel_id(config)
    with conn:
        created = conn.execute(
            "INSERT OR IGNORE INTO remote_channels "
            "(channel_id, setup_id, start_id, cursor_id, senders, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                identity,
                found.reference,
                found.start,
                found.start,
                json_text(sorted(config.discord.sender_ids)),
                stamp(time.time() if now is None else now),
            ),
        ).rowcount
        conn.execute(
            "UPDATE remote_channels SET setup_id = ?, reason = NULL, failures = 0, "
            "eligible_at = 0 WHERE channel_id = ?",
            (found.reference, identity),
        )
    return bool(created)


def apply_senders(conn: sqlite3.Connection, row: sqlite3.Row, senders: tuple[str, ...]) -> None:
    """Return to the start after a sender was added, because older messages count now."""
    known, current = set(json.loads(row["senders"])), set(senders)
    if known == current:
        return
    with conn:
        conn.execute(
            "UPDATE remote_channels SET senders = ? WHERE channel_id = ?",
            (json_text(sorted(current)), row["channel_id"]),
        )
        if current - known:
            conn.execute(
                "UPDATE remote_channels SET cursor_id = start_id, walk_top = NULL, "
                "walk_before = NULL WHERE channel_id = ?",
                (row["channel_id"],),
            )


def states(conn: sqlite3.Connection, identity: int, page: list[Message]) -> dict[int, str]:
    if not page:
        return {}
    return {
        found["message_id"]: found["state"]
        for found in conn.execute(
            "SELECT message_id, state FROM remote_messages "
            "WHERE channel_id = ? AND message_id BETWEEN ? AND ?",
            (identity, page[-1].id, page[0].id),
        )
    }


def record(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    page: list[Message],
    senders: tuple[str, ...],
    now: float,
) -> tuple[bool, dict[str, int]]:
    """Store one page and the new position in one transaction."""
    identity, counts = row["channel_id"], {"waiting": 0, "unsupported": 0, "ignored": 0}
    top = max(row["walk_top"] or 0, page[0].id)
    finished = page[-1].id <= row["cursor_id"]
    with conn:
        known = states(conn, identity, page)
        for item in page:
            if item.id <= row["start_id"]:
                continue
            state, reason = classify(item, senders)
            if item.id in known and (known[item.id] != "ignored" or state == "ignored"):
                continue
            own = state != "ignored"
            conn.execute(
                "INSERT INTO remote_messages (channel_id, message_id, state, sender_id, "
                "sender_type, payload, reason, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (channel_id, message_id) DO UPDATE SET state = excluded.state, "
                "sender_id = excluded.sender_id, sender_type = excluded.sender_type, "
                "payload = excluded.payload, reason = excluded.reason, "
                "recorded_at = excluded.recorded_at",
                (
                    identity,
                    item.id,
                    state,
                    # Messages of other people leave only an ID.
                    item.sender_id if own else None,
                    item.sender_type if own else None,
                    json_text({"content": item.content, "attachments": item.attachments})
                    if state == "waiting"
                    else None,
                    reason,
                    stamp(now),
                ),
            )
            counts[state] += 1
        if finished:
            finish(conn, identity, top, now)
        else:
            conn.execute(
                "UPDATE remote_channels SET walk_top = ?, walk_before = ?, reason = NULL, "
                "failures = 0, eligible_at = 0 WHERE channel_id = ?",
                (top, page[-1].id, identity),
            )
    return finished, counts


def finish(conn: sqlite3.Connection, identity: int, top: int, now: float) -> None:
    conn.execute(
        "UPDATE remote_channels SET cursor_id = max(cursor_id, ?), walk_top = NULL, "
        "walk_before = NULL, reason = NULL, failures = 0, eligible_at = 0, last_success_at = ? "
        "WHERE channel_id = ?",
        (top, stamp(now), identity),
    )


def record_failure(
    conn: sqlite3.Connection, row: sqlite3.Row, error: DiscordError, now: float
) -> None:
    delay = 0.0
    if error.code == "rate_limited":
        delay = error.retry_after
    elif error.temporary:
        delay = min(LONGEST_DELAY, FIRST_DELAY * 2 ** min(row["failures"], 10))
        delay *= random.uniform(0.5, 1)
    with conn:
        conn.execute(
            "UPDATE remote_channels SET reason = ?, failures = failures + 1, eligible_at = ? "
            "WHERE channel_id = ?",
            (error.code, now + delay if delay else 0, row["channel_id"]),
        )


def synchronize(
    conn: sqlite3.Connection,
    config: Config,
    client: Client,
    *,
    pages: int = DEFAULT_PAGES,
    clock: Callable[[], float] = time.time,
    stopping: Callable[[], bool] = lambda: False,
) -> dict:
    """Record new messages, newest page first. No transaction is open during a request."""
    identity, senders = channel_id(config), config.discord.sender_ids
    row = channel(conn, identity)
    if row is None:
        raise RequestError("Run 'akb discord setup' for this channel first.", "discord_not_set_up")
    check_wait(row, clock())
    if row["reason"] == "token_rejected":
        raise RequestError(
            "Discord refused the bot token. Run 'akb discord setup --new-token'.", "token_rejected"
        )
    apply_senders(conn, row, senders)
    result = {"pages": 0, "complete": False, "waiting": 0, "unsupported": 0, "ignored": 0}
    try:
        while not result["complete"] and result["pages"] < pages and not stopping():
            row = channel(conn, identity)
            page = client.page(identity, row["walk_before"])
            result["pages"] += 1
            if page:
                known = states(conn, identity, page)
                suspicious = any(
                    item.id > row["start_id"]
                    and item.id not in known
                    and classify(item, senders)[0] == "unsupported"
                    for item in page
                )
                if suspicious:
                    if stopping():
                        break
                    reference = client.message(identity, row["setup_id"])
                    if reference is None or empty(reference):
                        raise unreadable_content()
                result["complete"], counts = record(conn, row, page, senders, clock())
                for state, count in counts.items():
                    result[state] += count
            elif row["walk_top"] is None:
                raise unreadable_history()
            elif stopping():
                break
            elif client.message(identity, row["walk_top"]) is not None:
                # The end of the channel. The same answer without permission would have failed here.
                with conn:
                    finish(conn, identity, row["walk_top"], clock())
                result["complete"] = True
            else:
                # The reference message is gone, so the empty page proves nothing. Walk again.
                with conn:
                    conn.execute(
                        "UPDATE remote_channels SET walk_top = NULL, walk_before = NULL "
                        "WHERE channel_id = ?",
                        (identity,),
                    )
    except DiscordError as error:
        wait = client.pending_wait()
        recorded = client._limited(wait) if error.temporary and wait > error.retry_after else error
        record_failure(conn, channel(conn, identity), recorded, clock())
        raise
    return result


def status(
    conn: sqlite3.Connection | None, config: Config, *, before_message: int | None = None
) -> dict:
    """Describe the recorded state without message content and without a request."""
    configured = config.discord.channel_id
    row = channel(conn, int(configured)) if configured else None
    result = {"channel_id": configured or None, "set_up": row is not None}
    if row is None:
        return result
    counts = dict.fromkeys(("waiting", "submitted", "unsupported", "failed", "ignored"), 0)
    counts |= dict(
        conn.execute(
            "SELECT state, count(*) FROM remote_messages WHERE channel_id = ? GROUP BY state",
            (row["channel_id"],),
        ).fetchall()
    )
    problems = []
    for item in conn.execute(
        "SELECT message_id, state, reason, payload, eligible_at FROM remote_messages "
        "WHERE channel_id = ? AND state IN ('waiting', 'failed', 'unsupported') "
        "AND reason IS NOT NULL AND (? IS NULL OR message_id < ?) "
        "ORDER BY message_id DESC LIMIT 21",
        (row["channel_id"], before_message, before_message),
    ):
        delivery = json.loads(item["payload"]).get("delivery", {}) if item["payload"] else {}
        reasons = {part["reason"] for part in delivery.values() if part.get("reason")}
        problems.append(
            {
                "message_id": str(item["message_id"]),
                "state": item["state"],
                "reason_codes": sorted(reasons or {item["reason"]}),
                "accepted_parts": sum(
                    part.get("state") == "submitted" for part in delivery.values()
                ),
                "next_attempt_at": stamp(item["eligible_at"]) if item["eligible_at"] else None,
            }
        )
    return {
        **result,
        "start_message_id": str(row["start_id"]),
        "older_messages_remain": row["walk_top"] is not None,
        "last_success_at": row["last_success_at"],
        "reason_code": row["reason"],
        "failures": row["failures"],
        "next_attempt_at": stamp(row["eligible_at"]) if row["eligible_at"] else None,
        "messages": counts,
        "delivery_problems": problems[:20],
        "next_problem_before_message": problems[19]["message_id"] if len(problems) > 20 else None,
    }
