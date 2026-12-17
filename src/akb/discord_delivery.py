"""Translate durable Discord messages into ordinary capture submissions."""

import json
import random
import re
import sqlite3
import time
from collections.abc import Callable, Iterator
from pathlib import PurePosixPath

from akb import capture, discord_attachment, discord_sync, inbox
from akb.config import Config
from akb.discord_api import MAX_PAUSE, MAX_RETRY, Client, DiscordError, Message
from akb.errors import RequestError
from akb.intelligence.candidates import URL
from akb.storage import json_text

BATCH = 10
MANUAL_BATCH = 100
MAX_ATTEMPTS = 4
DEFAULT_DEFER = 30
UNSUPPORTED = {"attachment_too_large", "unsupported_source_type", "no_content"}
API_PAUSE = {
    "rate_limited",
    "token_rejected",
    "access_denied",
    "service_unavailable",
    "network_unavailable",
    "invalid_response",
}


class Deferred(Exception):
    """A transport cooldown prevented an attempt."""

    def __init__(self, due: float) -> None:
        self.due = due


def parts(payload: dict) -> Iterator[tuple[str, dict, dict | None]]:
    """Yield stable item keys, capture fields, and optional attachment descriptors."""
    content = payload["content"]
    links = [match.group().rstrip(".,;:!?)\u005d") for match in URL.finditer(content)]
    files = payload["attachments"]
    note = content
    if len(note) > capture.LIMITS["note"]:
        note = "Full message text is retained in the capture's source provenance."
    if links:
        for index, url in enumerate(links, 1):
            key = f"link-{index}" if len(links) + len(files) > 1 else ""
            yield (
                key,
                {"url": url, "note": "" if content.strip().strip("<>") == url else note},
                None,
            )
    elif content.strip() and not files:
        yield "", {"text": content}, None
    for file in files:
        key = f"attachment-{file['id']}" if len(links) + len(files) > 1 else ""
        yield key, {"note": note}, file


def save_progress(conn: sqlite3.Connection, row: sqlite3.Row, payload: dict) -> None:
    with conn:
        conn.execute(
            "UPDATE remote_messages SET payload = ? WHERE channel_id = ? AND message_id = ?",
            (json_text(payload), row["channel_id"], row["message_id"]),
        )


def finish(conn: sqlite3.Connection, row: sqlite3.Row, payload: dict) -> str:
    items = payload["delivery"]
    waiting = [item for item in items.values() if item.get("state") == "waiting"]
    failed = [item for item in items.values() if item.get("state") == "failed"]
    unsupported = [item for item in items.values() if item.get("state") == "unsupported"]
    problem = waiting or failed or unsupported
    state, reason = "submitted", None
    if problem:
        state, reason = problem[0]["state"], problem[0]["reason"]
    elif not items:
        state, reason = "unsupported", "no_content"
    with conn:
        conn.execute(
            "UPDATE remote_messages SET state = ?, reason = ?, attempts = ?, eligible_at = ?, "
            "payload = ? WHERE channel_id = ? AND message_id = ?",
            (
                state,
                reason,
                max((item.get("attempts", 0) for item in items.values()), default=0),
                min((item["eligible_at"] for item in waiting), default=0),
                None if state == "submitted" else json_text(payload),
                row["channel_id"],
                row["message_id"],
            ),
        )
    return state


def failed_attempt(item: dict, error: RequestError, now: float) -> dict:
    attempts = item.get("attempts", 0) + 1
    temporary = (
        isinstance(error, capture.Waiting)
        or getattr(error, "temporary", False)
        or error.code in capture.TEMPORARY
    )
    state, due = "failed", 0.0
    if error.code in UNSUPPORTED:
        state = "unsupported"
    elif temporary and attempts < MAX_ATTEMPTS:
        delay = getattr(error, "retry_after", 0) or (
            discord_sync.FIRST_DELAY * 2 ** (attempts - 1) * random.uniform(0.5, 1)
        )
        state, due = "waiting", now + delay
    updated = {
        **item,
        "state": state,
        "attempts": attempts,
        "reason": error.code,
        "eligible_at": due,
    }
    if error.code == "attachment_rate_limited":
        updated["cdn_eligible_at"] = now + error.retry_after
    return updated


def attachment_url(message: Message | None, file: dict) -> str:
    url = message.attachment_urls.get(file["id"]) if message else None
    if not url:
        raise DiscordError(
            "The attachment is unavailable.", "attachment_unavailable", temporary=True
        )
    if not any(
        item["id"] == file["id"] and item.get("size") == file["size"]
        for item in message.attachments
    ):
        raise RequestError("Discord attachment size changed.", "attachment_changed")
    return url


def submit_part(
    conn: sqlite3.Connection,
    config: Config,
    row: sqlite3.Row,
    payload: dict,
    key: str,
    fields: dict,
    file: dict | None,
    refresh: Callable[[], Message | None],
    transport: discord_attachment.Transport,
    stopping: Callable[[], bool],
    contains_secret: Callable[[bytes], bool],
) -> bool:
    progress = payload["delivery"][key]
    identity = f"discord-{row['message_id']:08d}" + (f"-{key}" if key else "")
    fields.update(
        akb_capture=capture.FORMAT,
        id=identity,
        created_at=discord_sync.sent_at(row["message_id"]),
        client="discord",
    )
    provenance = {
        "discord_channel_id": str(row["channel_id"]),
        "discord_message_id": str(row["message_id"]),
        "discord_sender_type": row["sender_type"],
        "discord_content": payload["content"],
    }
    data = None
    if file is not None:
        if file.get("error"):
            raise RequestError("Malformed Discord attachment metadata.", file["error"])
        name = file["filename"]
        if re.search(r"[/\\:\x00-\x1f\x7f]", name):
            raise RequestError("Malformed Discord attachment filename.", "invalid_attachment")
        suffix = PurePosixPath(name).suffix.lower()
        if suffix not in inbox.SUPPORTED_FILE_SUFFIXES:
            raise RequestError("Unsupported Discord attachment type.", "unsupported_source_type")
        provenance["discord_attachment_id"] = file["id"]
        provenance["discord_attachment_name"] = name
        fields["attachment"] = {
            "file": identity + suffix,
            "sha256": progress.get("sha256", "0" * 64),
        }
    item = capture.parse(json_text(fields).encode("utf-8"))
    if file is not None:
        delivery = item.delivery(provenance)
        if "sha256" in progress and inbox.find_delivery(conn, delivery):
            return True
        data = inbox.resume_delivery_file(
            config, delivery, suffix, conn=conn if "sha256" in progress else None
        )
    if file is not None and data is None:
        if file["size"] > config.inbox.max_submission_bytes:
            raise RequestError("The attachment is too large.", "attachment_too_large")
        if not file["size"]:
            raise RequestError("The attachment is empty.", "invalid_submission")
        url = attachment_url(refresh(), file)
        result = discord_attachment.acquire(
            transport,
            url,
            channel=row["channel_id"],
            attachment=file["id"],
            expected=file["size"],
            limit=config.inbox.max_submission_bytes,
            workspace=config.workspace,
            stopping=stopping,
            contains_secret=contains_secret,
        )
        if result is None:
            return False
        data, digest = result
        if "sha256" in progress and progress["sha256"] != digest:
            raise RequestError("Discord attachment bytes changed.", "attachment_changed")
        if suffix in inbox.TEXT_SUFFIXES and contains_secret(data):
            raise RequestError("The attachment contains a credential.", "attachment_credential")
        progress["sha256"] = digest
        save_progress(conn, row, payload)
        fields["attachment"]["sha256"] = digest
        item = capture.parse(json_text(fields).encode("utf-8"))
    if stopping():
        return False
    capture.submit(conn, config, item, content=data, provenance=provenance)
    return True


def deliver(
    conn: sqlite3.Connection,
    config: Config,
    client: Client,
    transport: discord_attachment.Transport,
    *,
    limit: int = BATCH,
    attachment_limit: int = BATCH,
    priority_message: int | None = None,
    clock: Callable[[], float] = time.time,
    stopping: Callable[[], bool] = lambda: False,
    api_due: float = 0.0,
) -> dict[str, int]:
    """Drain one bounded batch under the same workspace lock as synchronization."""
    identity = discord_sync.channel_id(config)
    counts = dict.fromkeys(("submitted", "waiting", "unsupported", "failed"), 0)
    if discord_sync.channel(conn, identity) is None or stopping():
        return counts
    now = clock()
    rows = conn.execute(
        "SELECT * FROM remote_messages WHERE channel_id = ? AND state = 'waiting' "
        "AND (eligible_at <= ? OR eligible_at > ?) "
        "ORDER BY (message_id IS ?) DESC, message_id LIMIT ?",
        (identity, now, now + MAX_RETRY, priority_message, limit),
    ).fetchall()
    cdn_due = (
        conn.execute(
            "SELECT max(json_extract(item.value, '$.cdn_eligible_at')) "
            "FROM remote_messages AS m, json_each(m.payload, '$.delivery') AS item "
            "WHERE m.channel_id = ? AND m.state IN ('waiting', 'failed') "
            "AND json_extract(item.value, '$.cdn_eligible_at') BETWEEN ? AND ?",
            (identity, now, now + MAX_RETRY),
        ).fetchone()[0]
        or 0.0
    )
    attachments_attempted = 0
    for row in rows:
        payload = json.loads(row["payload"])
        progress = payload.setdefault("delivery", {})
        refreshed, loaded = None, False

        def refresh() -> Message | None:
            nonlocal refreshed, loaded, attachments_attempted
            if clock() < max(api_due, cdn_due):
                raise Deferred(max(api_due, cdn_due))
            if not loaded and (wait := client.pending_wait()) > MAX_PAUSE:
                raise Deferred(clock() + wait)
            if attachments_attempted >= attachment_limit:
                raise Deferred(0)
            attachments_attempted += 1
            if not loaded:
                refreshed = client.message(identity, row["message_id"])
                loaded = True
            return refreshed

        for key, fields, file in parts(payload):
            if stopping():
                return counts
            item = progress.setdefault(key, {})
            if item.get("state") in {"submitted", "failed", "unsupported"}:
                continue
            now = clock()
            if now < item.get("eligible_at", 0) <= now + MAX_RETRY:
                continue
            try:
                accepted = submit_part(
                    conn,
                    config,
                    row,
                    payload,
                    key,
                    fields,
                    file,
                    refresh,
                    transport,
                    stopping,
                    client.contains_secret,
                )
                if not accepted:
                    return counts
                progress[key] = {"state": "submitted"}
            except Deferred as defer:
                progress[key] = {
                    **item,
                    "state": "waiting",
                    "reason": "discord_transport_deferred",
                    "eligible_at": defer.due,
                }
            except RequestError as error:
                progress[key] = failed_attempt(item, error, clock())
                if isinstance(error, DiscordError) and error.code in API_PAUSE:
                    wait = client.pending_wait()
                    recorded = client._limited(wait) if error.temporary and wait else error
                    discord_sync.record_failure(
                        conn, discord_sync.channel(conn, identity), recorded, clock()
                    )
                    api_due = max(
                        discord_sync.channel(conn, identity)["eligible_at"],
                        clock() + DEFAULT_DEFER,
                    )
                if error.code == "attachment_rate_limited":
                    cdn_due = progress[key]["cdn_eligible_at"]
            except OSError:
                error = capture.Waiting("Cannot write attachment.", "workspace_write_failed")
                progress[key] = failed_attempt(item, error, clock())
            save_progress(conn, row, payload)
        counts[finish(conn, row, payload)] += 1
    return counts


def retry(conn: sqlite3.Connection, identity: int, message: int) -> None:
    """Reset only unfinished items. Accepted submissions and attachment digests are retained."""
    row = conn.execute(
        "SELECT * FROM remote_messages WHERE channel_id = ? AND message_id = ?",
        (identity, message),
    ).fetchone()
    if row is None or row["state"] not in {"waiting", "failed"}:
        raise RequestError("No retryable Discord message has that ID.", "discord_not_retryable")
    payload = json.loads(row["payload"])
    for item in payload.get("delivery", {}).values():
        if item.get("state") in {"waiting", "failed"}:
            for name in ("state", "attempts", "reason", "eligible_at"):
                item.pop(name, None)
    with conn:
        conn.execute(
            "UPDATE remote_messages SET state = 'waiting', reason = NULL, attempts = 0, "
            "eligible_at = 0, payload = ? WHERE channel_id = ? AND message_id = ?",
            (json_text(payload), identity, message),
        )
