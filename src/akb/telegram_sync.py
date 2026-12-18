"""Durable Telegram update, inbox delivery and receipt state."""

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath

from akb import capture, inbox, ingestion, telegram_privacy
from akb.credentials import TELEGRAM_TOKEN
from akb.errors import RequestError
from akb.queue_service import redact
from akb.storage import json_text
from akb.telegram_api import TelegramError, positive_id

BATCH = 10
MAX_PENDING = 500
MAX_ATTEMPTS = 4
OFFSET_LIFETIME = telegram_privacy.UPDATE_SECONDS
FILE_ID = re.compile(r"[A-Za-z0-9_-]{1,512}")
FILE_TOKEN = re.compile(TELEGRAM_TOKEN.pattern.encode("ascii"))
PAUSE_CODES = {"telegram_authentication_failed", "telegram_poll_conflict"}


def connection(conn):
    return conn.execute("SELECT * FROM telegram_connection WHERE slot = 1").fetchone()


def bind(conn, bot_id, user_id):
    with conn:
        conn.execute(
            """INSERT INTO telegram_connection(slot, bot_id, user_id) VALUES (1, ?, ?)
               ON CONFLICT(slot) DO UPDATE SET
                 next_offset = CASE WHEN bot_id = excluded.bot_id THEN next_offset END,
                 offset_at = CASE WHEN bot_id = excluded.bot_id THEN offset_at ELSE 0 END,
                 reason = CASE WHEN reason = 'telegram_rate_limited' AND bot_id = excluded.bot_id
                               THEN reason ELSE '' END,
                 eligible_at = CASE WHEN reason = 'telegram_rate_limited' AND bot_id = excluded.bot_id
                                    THEN eligible_at ELSE 0 END,
                 bot_id = excluded.bot_id, user_id = excluded.user_id, failures = 0""",
            (bot_id, user_id),
        )


def _secret(text, token):
    return token in text or redact(text) != text


def _links(text, entities):
    if re.fullmatch(r"https?://\S+", text.strip(), re.I):
        return [text.strip()]
    # Telegram entity offsets are measured in UTF-16 units, including astral characters.
    encoded = text.encode("utf-16-le", "surrogatepass")
    links = []
    if isinstance(entities, list):
        for entry in entities[:50]:
            if not isinstance(entry, dict) or entry.get("type") != "url":
                continue
            start, length = entry.get("offset"), entry.get("length")
            if type(start) is int and positive_id(length) and 0 <= start < len(encoded) // 2:
                try:
                    url = encoded[2 * start : 2 * (start + length)].decode("utf-16-le")
                except UnicodeError:
                    continue
                if re.fullmatch(r"https?://\S+", url, re.I) and url not in links:
                    links.append(url)
                if len(links) == 10:
                    break
    return links


def _file_part(message):
    if "document" in message:
        item = message["document"]
        if not isinstance(item, dict):
            return {"error": "invalid_attachment"}
        name = item.get("file_name", "")
        if not isinstance(name, str) or len(name) > 255 or re.search(r"[/\\:\x00-\x1f\x7f]", name):
            return {"error": "invalid_attachment"}
        ext = PurePosixPath(name).suffix.lower()
    elif "photo" in message:
        photos = message["photo"]
        if not isinstance(photos, list) or not photos or not isinstance(photos[-1], dict):
            return {"error": "invalid_attachment"}
        item, ext = photos[-1], ".jpg"
    elif any(
        key in message for key in ("video", "audio", "voice", "animation", "video_note", "sticker")
    ):
        return {"error": "unsupported_source_type"}
    else:
        return None
    file_id, size = item.get("file_id"), item.get("file_size")
    if not isinstance(file_id, str) or not FILE_ID.fullmatch(file_id):
        return {"error": "invalid_attachment"}
    if size is not None and not positive_id(size):
        return {"error": "invalid_attachment"}
    if ext not in inbox.SUPPORTED_FILE_SUFFIXES:
        return {"error": "unsupported_source_type"}
    return {"kind": "file", "ext": ext, "file_id": file_id, "size": size}


def parts_for(update, user_id, token):
    message = update.get("message")
    if not isinstance(message, dict):
        return None
    sender, chat = message.get("from"), message.get("chat")
    if (
        not isinstance(sender, dict)
        or not isinstance(chat, dict)
        or not positive_id(sender.get("id"))
        or not positive_id(chat.get("id"))
        or sender["id"] != user_id
        or sender.get("is_bot") is not False
        or chat["id"] != user_id
        or chat.get("type") != "private"
        or "sender_chat" in message
        or "business_connection_id" in message
        or "guest_query_id" in message
    ):
        return None
    message_id, date = message.get("message_id"), message.get("date")
    if not positive_id(message_id) or not positive_id(date) or date > 253402300799:
        return None
    content = message.get("text", message.get("caption", ""))
    parts = []
    if isinstance(content, str) and content.strip():
        if _secret(content, token):
            parts.append({"error": "telegram_capture_credential"})
        elif len(content) > 16384:
            parts.append({"error": "invalid_content"})
        elif content.strip().partition(" ")[0] not in {"/start", "/help"}:
            urls = _links(content, message.get("entities", message.get("caption_entities")))
            parts.extend({"kind": "url", "text": url} for url in urls)
            if content.strip() not in urls:
                parts.append({"kind": "text", "text": content})
    if (file := _file_part(message)) is not None:
        parts.append(
            {"error": "telegram_capture_credential"} if token in file.get("file_id", "") else file
        )
    return message_id, date, parts


def record_updates(conn, state, updates, token, now):
    """Record recoverable work before a subsequent request may confirm the batch."""
    if not updates:
        return 0
    bot, user = state["bot_id"], state["user_id"]
    inserted = 0
    with conn:
        cutoff = telegram_privacy.replay_cutoff(conn)
        for update in updates:
            record = parts_for(update, user, token)
            if not record:
                continue
            message, date, parts = record
            if (
                not parts
                or date <= cutoff
                or date <= now - telegram_privacy.RETENTION_SECONDS
                or telegram_privacy.is_deleted(conn, bot, user, message)
            ):
                continue
            inserted += conn.execute(
                """INSERT OR IGNORE INTO telegram_messages(bot_id,user_id,message_id,sent_at,parts,state)
                   VALUES (?,?,?,?,?,'pending')""",
                (bot, user, message, date, json_text(parts)),
            ).rowcount
        conn.execute(
            "UPDATE telegram_connection SET next_offset = ?, offset_at = ? WHERE slot = 1",
            (updates[-1]["update_id"] + 1, now),
        )
    return inserted


def _save_message(conn, row, parts, state, *, attempts=0, due=0, reason=""):
    with conn:
        conn.execute(
            """UPDATE telegram_messages SET parts=?, state=?, attempts=?, eligible_at=?, reason=?
               WHERE bot_id=? AND user_id=? AND message_id=?""",
            (
                json_text(parts),
                state,
                attempts,
                due,
                reason,
                row["bot_id"],
                row["user_id"],
                row["message_id"],
            ),
        )


def _hold_part(conn, config, client, row, parts, index, stopping):
    part = parts[index]
    kind, ext = part["kind"], part.get("ext", ".txt")
    identity = telegram_privacy.part_identity(
        row["bot_id"], row["user_id"], row["message_id"], index
    )
    sub_id = capture.delivery_id(identity, "akb-capture:telegram")
    manifest = {
        "akb_capture": capture.FORMAT,
        "id": identity,
        "created_at": (
            datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=row["sent_at"])
        ).isoformat(),
        "client": "telegram",
    }
    if kind in {"text", "url"}:
        item = capture.parse(json_text(manifest | {kind: part["text"]}).encode())
        if kind == "url":
            ingestion.register_url(None, item.url, dry_run=True, origin="telegram")
        data = (item.url if kind == "url" else item.text).encode("utf-8")
    else:
        data = None
        if digest := part.get("sha256"):
            accepted = conn.execute(
                "SELECT 1 FROM inbox_submissions WHERE id=? AND runtime_channel=? AND content_sha256=?",
                (sub_id, inbox.TELEGRAM_CHANNEL, digest),
            ).fetchone()
            if accepted is not None:
                return sub_id
            data = inbox.resume_delivery_file(
                config,
                inbox.Delivery(sub_id, digest, digest, {}),
                ext,
                folder=inbox.telegram_staging_folder(config, sub_id, ext),
            )
        if data is None:
            data = client.download(
                part["file_id"], limit=config.inbox.max_submission_bytes, expected=part["size"]
            )
        if FILE_TOKEN.search(data) or (
            ext in inbox.TEXT_SUFFIXES
            and _secret(data.decode("utf-8", "replace"), client.token.reveal())
        ):
            raise RequestError(
                "The attachment contains a credential.", "telegram_capture_credential"
            )
    _, _, digest = inbox._validated_file_bytes(data, ext, config.inbox.max_submission_bytes)
    if kind == "file":
        if part.get("sha256", digest) != digest:
            raise RequestError("The attachment checksum changed.", "attachment_changed")
        capture.parse(
            json_text(
                manifest | {"attachment": {"file": identity + ext, "sha256": digest}}
            ).encode()
        )
        if "sha256" not in part:
            part["sha256"] = digest
            _save_message(conn, row, parts, "pending")
    if stopping():
        raise TelegramError("telegram_stopping", temporary=True)
    return inbox.hold_telegram(
        conn, config, inbox.Delivery(sub_id, digest, digest, {}), kind, ext, data
    )


def _deliver(conn, config, client, row, now, stopping):
    parts = json.loads(row["parts"])
    due = []
    for index, part in enumerate(parts):
        if stopping():
            return
        if "submission" in part or "error" in part:
            continue
        if part.get("due", 0) > now:
            due.append(part["due"])
            continue
        try:
            sub = _hold_part(conn, config, client, row, parts, index, stopping)
        except RequestError as error:
            if isinstance(error, TelegramError) and (
                error.retry_after is not None or error.code in PAUSE_CODES | {"telegram_stopping"}
            ):
                raise
            attempts = part.get("attempts", 0) + 1
            transient = isinstance(error, TelegramError) and error.temporary
            if transient and attempts < MAX_ATTEMPTS:
                part.update(
                    attempts=attempts, due=now + 30 * 2 ** (attempts - 1), reason=error.code
                )
                due.append(part["due"])
            else:
                parts[index] = {"error": error.code}
        else:
            parts[index] = {"submission": sub}
        _save_message(conn, row, parts, "pending")
    if due:
        reason = next(part["reason"] for part in parts if part.get("due") == min(due))
        _save_message(conn, row, parts, "pending", due=min(due), reason=reason)
    elif error := next((part["error"] for part in parts if "error" in part), ""):
        _save_message(conn, row, parts, "failed", reason=error)
    else:
        _save_message(conn, row, parts, "receipt")


def _receipt(conn, client, row, now):
    parts = json.loads(row["parts"])
    try:
        client.receipt(row["user_id"], row["message_id"])
    except TelegramError as error:
        if error.retry_after is not None or error.code in PAUSE_CODES | {"telegram_stopping"}:
            raise
        attempts = row["attempts"] + 1
        retry = error.temporary and attempts < MAX_ATTEMPTS
        _save_message(
            conn,
            row,
            parts,
            "receipt" if retry else "receipt_failed",
            attempts=attempts,
            due=now + 30 * 2 ** (attempts - 1) if retry else 0,
            reason=error.code,
        )
    else:
        _save_message(conn, row, parts, "sent")


def _cooldown(conn, state, error, now):
    failures = min(state["failures"] + 1, 8)
    delay = (
        error.retry_after if error.retry_after is not None else min(30 * 2 ** (failures - 1), 3600)
    )
    if error.code in PAUSE_CODES:
        delay = float("inf")
    with conn:
        conn.execute(
            "UPDATE telegram_connection SET eligible_at=?, failures=?, reason=? WHERE slot=1",
            (now + delay, failures, error.code),
        )


def counts(conn, bot, user):
    return {
        row["state"]: row["count"]
        for row in conn.execute(
            "SELECT state, COUNT(*) AS count FROM telegram_messages WHERE bot_id=? AND user_id=? GROUP BY state",
            (bot, user),
        )
    }


def synchronize(conn, config, client, *, clock, stopping):
    state = connection(conn)
    if state is None or str(state["user_id"]) != config.telegram_user_id:
        raise RequestError(
            "Run 'akb telegram setup' for the configured user.", "telegram_not_set_up"
        )
    bot, user = state["bot_id"], state["user_id"]
    telegram_privacy.require_consent(conn, user)
    if str(bot) != client.token.reveal().split(":", 1)[0]:
        raise RequestError(
            "The stored bot differs from the paired bot.", "telegram_identity_changed"
        )
    now = clock()
    telegram_privacy.maintain(conn, config, now)
    received, reason = 0, ""
    if now < state["eligible_at"]:
        return {"received": 0, "states": counts(conn, bot, user), "reason_code": state["reason"]}
    try:
        backlog = counts(conn, bot, user)
        if not stopping() and backlog.get("pending", 0) + backlog.get("receipt", 0) < MAX_PENDING:
            offset = (
                state["next_offset"] if 0 <= now - state["offset_at"] < OFFSET_LIFETIME else None
            )
            received = record_updates(
                conn, state, client.updates(offset), client.token.reveal(), clock()
            )
        rows = conn.execute(
            """SELECT * FROM telegram_messages WHERE bot_id=? AND user_id=?
               AND state IN ('pending','receipt') AND eligible_at<=?
               ORDER BY eligible_at, message_id LIMIT ?""",
            (bot, user, clock(), BATCH),
        ).fetchall()
        for row in rows:
            if stopping():
                break
            if row["state"] == "receipt":
                _receipt(conn, client, row, clock())
            else:
                _deliver(conn, config, client, row, clock(), stopping)
        if state["reason"]:
            with conn:
                conn.execute(
                    "UPDATE telegram_connection SET eligible_at=0, failures=0, reason='' WHERE slot=1"
                )
    except TelegramError as error:
        if error.code != "telegram_stopping":
            _cooldown(conn, state, error, clock())
            reason = error.code
    return {"received": received, "states": counts(conn, bot, user), "reason_code": reason}
