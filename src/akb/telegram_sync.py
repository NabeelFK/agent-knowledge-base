"""Durable, encrypted Telegram update, inbox delivery and receipt state.

Every Telegram-derived payload is sealed with the workspace vault before it is written. Plaintext
columns hold only keyed pseudonyms and scheduling state.
"""

import codecs
import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath

from akb import capture, connectivity, inbox, telegram_privacy
from akb.credentials import TELEGRAM_TOKEN
from akb.errors import RequestError
from akb.intelligence.providers import _matches_image_signature
from akb.paths import managed_child
from akb.queue_service import redact
from akb.telegram_api import TelegramError, positive_id

BATCH = 10
MAX_PENDING = 500
MAX_ATTEMPTS = 4
# A lost connection is tried again soon, so that recovery needs no restart. Other failures of the
# service wait longer.
RECONNECT_SECONDS = (5, 60)
SERVICE_SECONDS = (30, 300)
OFFSET_LIFETIME = telegram_privacy.UPDATE_SECONDS
FILE_ID = re.compile(r"[A-Za-z0-9_-]{1,512}")
FILE_TOKEN = re.compile(TELEGRAM_TOKEN.pattern.encode("ascii"))
PAUSE_CODES = {"telegram_authentication_failed", "telegram_poll_conflict"}
# Long enough to hold any token or redaction pattern split across two download chunks.
OVERLAP = 4096


def payload_context(message_key, submissions):
    """Bind a sealed payload to its row key and its plaintext part IDs, so neither can be swapped."""
    return f"capture|{message_key}|{submissions}"


def connection(conn):
    return conn.execute("SELECT * FROM telegram_link WHERE slot = 1").fetchone()


def bind(conn, vault, bot_id, user_id):
    with conn:
        conn.execute(
            """INSERT INTO telegram_link(slot, bot_key, user_key) VALUES (1, ?, ?)
               ON CONFLICT(slot) DO UPDATE SET
                 cursor = CASE WHEN bot_key = excluded.bot_key THEN cursor END,
                 reason = CASE WHEN reason = 'telegram_rate_limited'
                               AND bot_key = excluded.bot_key THEN reason ELSE '' END,
                 eligible_at = CASE WHEN reason = 'telegram_rate_limited'
                                    AND bot_key = excluded.bot_key THEN eligible_at ELSE 0 END,
                 bot_key = excluded.bot_key, user_key = excluded.user_key, failures = 0""",
            (vault.identifier("bot", bot_id), vault.identifier("user", user_id)),
        )


def cursor(vault, state):
    if state["cursor"] is None:
        return None, 0
    value = vault.open(state["cursor"], "cursor|" + state["bot_key"])
    return value["next_offset"], value["offset_at"]


def _secret(text, token):
    return token in text or redact(text) != text


def _links(text, entities):
    """Return the links in a message and the text that is left once they are removed."""
    if re.fullmatch(r"https?://\S+", text.strip(), re.I):
        return [text.strip()], ""
    # Telegram entity offsets are measured in UTF-16 units, including astral characters.
    encoded = text.encode("utf-16-le", "surrogatepass")
    links, spans = [], []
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
                # Telegram marks a link that was typed or shared without its scheme as well.
                if not re.match(r"[a-z][a-z0-9+.-]*://", url, re.I) and re.fullmatch(
                    r"[\w.-]+\.[a-z]{2,}(?:[/?#]\S*)?", url, re.I
                ):
                    url = f"https://{url}"
                if re.fullmatch(r"https?://\S+", url, re.I):
                    spans.append((start, start + length))
                    if url not in links:
                        links.append(url)
                if len(links) == 10:
                    break
    rest = bytearray(encoded)
    for start, end in spans:
        rest[2 * start : 2 * end] = b" \x00" * (end - start)
    return links, bytes(rest).decode("utf-16-le", "surrogatepass")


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
            urls, rest = _links(content, message.get("entities", message.get("caption_entities")))
            parts.extend({"kind": "url", "text": url} for url in urls)
            # A message of links alone, as share sheets often send, holds no separate text.
            if not urls or re.search(r"\w", rest):
                parts.append({"kind": "text", "text": content})
    if (file := _file_part(message)) is not None:
        parts.append(
            {"error": "telegram_capture_credential"} if token in file.get("file_id", "") else file
        )
    return message_id, date, parts


def _bot(token):
    return int(token.split(":", 1)[0])


def record_updates(conn, vault, state, updates, token, user, now, gap=None):
    """Record recoverable, encrypted work before a subsequent request may confirm the batch.

    gap is the time in which AKB could not reach Telegram. A message sent in it is marked delayed.
    """
    if not updates:
        return 0
    bot = _bot(token)
    inserted = 0
    with conn:
        cutoff = telegram_privacy.replay_cutoff(conn)
        for update in updates:
            record = parts_for(update, user, token)
            if not record:
                continue
            message, date, parts = record
            key = telegram_privacy.message_key(vault, bot, user, message)
            if (
                not parts
                or date <= cutoff
                or date <= now - telegram_privacy.RETENTION_SECONDS
                or telegram_privacy.is_deleted(conn, key)
            ):
                continue
            submissions = [
                telegram_privacy.submission_for(vault, bot, user, message, index)
                for index in range(len(parts))
            ]
            payload = {"message_id": message, "sent_at": date, "parts": parts}
            if (
                gap is not None
                and date >= gap["from"] - connectivity.WRITE_SECONDS
                and now - date >= connectivity.DELAY_SECONDS
            ):
                payload["delayed"] = {"kind": gap["kind"], "received_at": now}
            listed = json.dumps(submissions)
            inserted += conn.execute(
                """INSERT OR IGNORE INTO telegram_captures
                   (message_key, expires_at, submissions, payload, state)
                   VALUES (?,?,?,?,'pending')""",
                (
                    key,
                    telegram_privacy.expires_at(date),
                    listed,
                    vault.seal(payload, payload_context(key, listed)),
                ),
            ).rowcount
        sealed = vault.seal(
            {"next_offset": updates[-1]["update_id"] + 1, "offset_at": now},
            "cursor|" + state["bot_key"],
        )
        conn.execute("UPDATE telegram_link SET cursor = ? WHERE slot = 1", (sealed,))
    return inserted


def _save(conn, vault, row, payload, state, *, attempts=0, due=0, reason=""):
    with conn:
        conn.execute(
            """UPDATE telegram_captures SET payload=?, state=?, attempts=?, eligible_at=?, reason=?
               WHERE seq=?""",
            (
                vault.seal(payload, payload_context(row["message_key"], row["submissions"])),
                state,
                attempts,
                due,
                reason,
                row["seq"],
            ),
        )


class _Scan:
    """Validate attachment bytes as they stream past, holding only a bounded window."""

    def __init__(self, ext, token, limit, writer):
        self.ext, self.token, self.limit, self.writer = ext, token, limit, writer
        self.digest, self.size, self.head, self.tail = hashlib.sha256(), 0, b"", b""
        self.text = ext in inbox.TEXT_SUFFIXES
        self.decoder = codecs.getincrementaldecoder("utf-8")() if self.text else None
        self.window = ""

    def __call__(self, chunk):
        self.size += len(chunk)
        if self.size > self.limit:
            raise RequestError("The attachment exceeds the inbox limit.", "storage_limit_exceeded")
        if FILE_TOKEN.search(self.tail + chunk):
            raise RequestError(
                "The attachment contains a credential.", "telegram_capture_credential"
            )
        self.tail = (self.tail + chunk)[-OVERLAP:]
        if len(self.head) < 16:
            self.head = (self.head + chunk)[:16]
        if self.text:
            try:
                decoded = self.decoder.decode(chunk)
            except UnicodeDecodeError:
                raise RequestError(
                    "Submitted text/Markdown file must be valid UTF-8.", "invalid_submission"
                ) from None
            window = self.window + decoded
            if _secret(window, self.token):
                raise RequestError(
                    "The attachment contains a credential.", "telegram_capture_credential"
                )
            self.window = window[-OVERLAP:]
        self.digest.update(chunk)
        self.writer.write(chunk)

    def finish(self):
        if not self.size:
            raise RequestError("Submitted file is empty.", "invalid_submission")
        if self.text:
            try:
                self.decoder.decode(b"", final=True)
            except UnicodeDecodeError:
                raise RequestError(
                    "Submitted text/Markdown file must be valid UTF-8.", "invalid_submission"
                ) from None
        elif not _matches_image_signature(self.head, self.ext):
            raise RequestError(
                f"Submitted image header does not match '{self.ext}' format.",
                "invalid_submission",
            )
        return self.digest.hexdigest()


def _write_held(config, vault, sub_id, produce):
    """Encrypt into a temporary sibling, then publish it. Plaintext never reaches the disk.

    Each attempt draws a new random file key, so a retried write never reuses a nonce.
    """
    final = telegram_privacy.held_path(config, sub_id)
    final.parent.mkdir(parents=True, exist_ok=True)
    temp = managed_child(final.parent, f".{final.name}.tmp")
    try:
        with open(temp, "wb") as handle:
            writer = vault.writer(handle, sub_id)
            result = produce(writer)
            writer.finish()
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, final)
    except BaseException:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return result, final.stat().st_size


def _verify_held(config, vault, sub_id, digest):
    path = telegram_privacy.held_path(config, sub_id)
    if not path.is_file():
        return None
    found = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for chunk in vault.read(handle, sub_id):
                found.update(chunk)
    except (OSError, RequestError):
        return None
    return path.stat().st_size if found.hexdigest() == digest else None


def _locator(sub_id):
    return f"inbox/{telegram_privacy.HELD}/{sub_id}{telegram_privacy.SEALED}"


def _hold_part(conn, config, client, vault, row, payload, index, stopping):
    parts = payload["parts"]
    part = parts[index]
    kind, ext = part["kind"], part.get("ext", ".txt")
    sub_id = json.loads(row["submissions"])[index]
    manifest = {
        "akb_capture": capture.FORMAT,
        "id": telegram_privacy.capture_id(sub_id),
        "created_at": (
            datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=payload["sent_at"])
        ).isoformat(),
        "client": "telegram",
    }
    limit = config.inbox.max_submission_bytes
    existing = conn.execute(
        "SELECT content_sha256 FROM inbox_submissions WHERE id=? AND runtime_channel=?",
        (sub_id, inbox.TELEGRAM_CHANNEL),
    ).fetchone()
    if kind == "url":
        # A link is released to the ordinary capture path: it becomes a source with a queued job,
        # and acquisition from its publisher follows the owner's download permission. Only the
        # locator leaves the encrypted ledger. Text and files sent directly stay held.
        item = capture.parse(json.dumps(manifest | {"url": part["text"]}).encode())
        if stopping():
            raise TelegramError("telegram_stopping", temporary=True)
        queued = capture.submit(conn, config, item)
        return {"submission": queued["submission_id"], "queued": queued["job_action"]}
    if kind == "text":
        item = capture.parse(json.dumps(manifest | {kind: part["text"]}).encode())
        data = item.text.encode("utf-8")
        _, _, digest = inbox._validated_file_bytes(data, ".txt", limit)
        content = vault.identifier("content", digest)
        if existing is not None and existing[0] == content:
            return sub_id
        if stopping():
            raise TelegramError("telegram_stopping", temporary=True)
        _, size = _write_held(config, vault, sub_id, lambda writer: writer.write(data))
    else:
        digest = part.get("sha256")
        if digest and existing is not None and existing[0] == vault.identifier("content", digest):
            return sub_id
        size = _verify_held(config, vault, sub_id, digest) if digest else None
        if size is None:
            token = client.token.reveal()

            def produce(writer):
                scan = _Scan(ext, token, limit, writer)
                client.download(part["file_id"], limit=limit, expected=part["size"], sink=scan)
                return scan.finish()

            found, size = _write_held(config, vault, sub_id, produce)
            if digest is not None and digest != found:
                telegram_privacy.held_path(config, sub_id).unlink(missing_ok=True)
                raise RequestError("The attachment checksum changed.", "attachment_changed")
            digest = found
            capture.parse(
                json.dumps(
                    manifest | {"attachment": {"file": manifest["id"] + ext, "sha256": digest}}
                ).encode()
            )
            if "sha256" not in part:
                part["sha256"] = digest
                _save(conn, vault, row, payload, "pending")
        content = vault.identifier("content", digest)
    if stopping():
        raise TelegramError("telegram_stopping", temporary=True)
    return inbox.record_telegram_hold(conn, sub_id, kind, content, _locator(sub_id), size)


# Fixed texts: a failure notice never repeats what the message contained.
FAILURE_NOTICES = {
    "unsupported_source_type": "AKB accepts links, text, and PNG, JPEG, WebP, text or Markdown "
    "files. Videos, audio and stickers are not supported yet.",
    "telegram_capture_credential": "It appears to contain a bot token, so nothing of it was "
    "stored. Revoke that token through BotFather.",
    "attachment_too_large": "The file is too large.",
    "invalid_content": "The text is too long.",
    "invalid_url": "The link is not one AKB can use. Send a public http or https link.",
}


def _utc(seconds):
    moment = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=int(seconds))
    return moment.strftime("%Y-%m-%d %H:%M UTC")


def delay_text(payload):
    """Explain a late receipt. Call this only once the parts of the message are stored."""
    delayed = payload.get("delayed")
    if not delayed:
        return ""
    queued = any(part.get("queued") not in {None, "already_completed"} for part in payload["parts"])
    cause = (
        "after a connectivity interruption"
        if delayed["kind"] == "connectivity"
        else "late, because AKB was not running when you sent it"
    )
    minutes = max(1, round((delayed["received_at"] - payload["sent_at"]) / 60))
    return (
        f"Your submission was received {cause}"
        f"{' and has been added to the queue' if queued else ''}. "
        f"Sent {_utc(payload['sent_at'])}, received {_utc(delayed['received_at'])} "
        f"({minutes} min later). "
    )


def reconnect_text(gap):
    text = (
        "AKB has reconnected to Telegram. Pending submissions are being retrieved. "
        f"It could not reach Telegram since {_utc(gap['from'])}."
    )
    if gap["to"] - gap["from"] >= telegram_privacy.UPDATE_SECONDS:
        text += (
            " Telegram keeps undelivered messages for at most 24 hours, so send older ones again."
        )
    return text


def receipt_text(parts):
    """Say what happened to each accepted part, and never that processing has finished."""
    actions = [part.get("queued") for part in parts if "submission" in part]
    existing = sum(action == "already_completed" for action in actions)
    waiting = sum(action == "reused_active_job" for action in actions)
    queued = sum(action is not None for action in actions) - existing - waiting
    held = sum(action is None for action in actions)

    def count(number, noun):
        return f"{number} {noun}{'' if number == 1 else 's'}"

    lines = []
    if queued:
        lines.append(f"Queued in AKB for processing: {count(queued, 'link')}.")
    if waiting:
        lines.append(f"Already queued in AKB: {count(waiting, 'link')}.")
    if existing:
        lines.append(f"Already in AKB, not queued again: {count(existing, 'link')}.")
    if held:
        lines.append(f"Saved in AKB and held, not processed: {count(held, 'item')}.")
    return " ".join(lines)


def failure_notice(parts):
    """Explain a capture that was not fully accepted, naming only the reason."""
    accepted = sum("submission" in part for part in parts)
    errors = list(dict.fromkeys(part["error"] for part in parts if "error" in part))
    head = (
        f"Partly saved: {accepted} of {len(parts)} parts are in the AKB inbox."
        if accepted
        else "Not saved in AKB."
    )
    reasons = [
        FAILURE_NOTICES.get(code, f"AKB could not accept it ({code}). See 'akb telegram status'.")
        for code in errors
    ]
    return " ".join([head, *reasons])


def _deliver(conn, config, client, vault, row, now, stopping):
    payload = vault.open(row["payload"], payload_context(row["message_key"], row["submissions"]))
    parts = payload["parts"]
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
            sub = _hold_part(conn, config, client, vault, row, payload, index, stopping)
        except RequestError as error:
            if isinstance(error, TelegramError) and (
                error.retry_after is not None
                or error.code in PAUSE_CODES | {"telegram_stopping", "telegram_unreachable"}
            ):
                # Without a connection the part was not tried, so no attempt is used up.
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
            parts[index] = sub if isinstance(sub, dict) else {"submission": sub}
        _save(conn, vault, row, payload, "pending")
    if due:
        reason = next(part["reason"] for part in parts if part.get("due") == min(due))
        _save(conn, vault, row, payload, "pending", due=min(due), reason=reason)
    elif error := next((part["error"] for part in parts if "error" in part), ""):
        # The owner hears about the failure once, through the receipt step, then it stays failed.
        payload["notice"] = error
        _save(conn, vault, row, payload, "receipt", reason=error)
    else:
        _save(conn, vault, row, payload, "receipt")


def _receipt(conn, client, vault, row, user, now):
    payload = vault.open(row["payload"], payload_context(row["message_key"], row["submissions"]))
    if payload.get("sending"):
        # AKB stopped between sending and recording it. A second reply could repeat the first.
        _save(conn, vault, row, payload, "receipt_failed", reason="telegram_receipt_uncertain")
        return
    notice = payload.get("notice", "")
    parts = payload["parts"]
    text = delay_text(payload) + (failure_notice(parts) if notice else receipt_text(parts))
    attempts, due, reason = row["attempts"], row["eligible_at"], row["reason"]
    _save(
        conn,
        vault,
        row,
        payload | {"sending": True},
        "receipt",
        attempts=attempts,
        due=due,
        reason=reason,
    )
    try:
        client.receipt(user, payload["message_id"], text)
    except TelegramError as error:
        if error.retry_after is not None or error.code in PAUSE_CODES | {
            "telegram_stopping",
            "telegram_unreachable",
        }:
            # Telegram did not take the reply, so it stays due and uses up no attempt.
            _save(conn, vault, row, payload, "receipt", attempts=attempts, due=due, reason=reason)
            raise
        attempts += 1
        # Telegram has no way to recognize a repeated reply. One that may have arrived is not sent
        # again. The submission itself is already stored.
        uncertain = error.temporary and not error.answered
        retry = error.temporary and not uncertain and attempts < MAX_ATTEMPTS
        _save(
            conn,
            vault,
            row,
            payload,
            "receipt" if retry else "receipt_failed",
            attempts=attempts,
            due=now + 30 * 2 ** (attempts - 1) if retry else 0,
            reason="telegram_receipt_uncertain" if uncertain else error.code,
        )
    else:
        _save(conn, vault, row, payload, "failed" if notice else "sent", reason=notice)


def _announce(config, client, user, gap, now):
    """Tell the owner once that a longer outage is over. A lost notice is never repeated."""
    data = connectivity.read(config.workspace)
    # A notice that certainly never left this computer is still due.
    gap = data.get("unsent_gap") or gap
    if not connectivity.notice_due(data, gap, now):
        return
    # Recorded first, so that a crash while sending cannot lead to a second notice.
    connectivity.noticed(config.workspace, now, "uncertain")
    try:
        client.notice(user, reconnect_text(gap))
    except TelegramError as error:
        paused = error.retry_after is not None or error.code in PAUSE_CODES | {"telegram_stopping"}
        if paused or error.code == "telegram_unreachable":
            connectivity.noticed(config.workspace, data.get("noticed_at"), "not_sent", gap)
        if paused:
            raise
    else:
        connectivity.noticed(config.workspace, now, "sent")


def _cooldown(conn, state, error, now):
    failures = min(state["failures"] + 1, 8)
    first, most = 30, 3600
    if error.code in connectivity.UNREACHED:
        first, most = SERVICE_SECONDS if error.answered else RECONNECT_SECONDS
    delay = (
        error.retry_after
        if error.retry_after is not None
        else min(first * 2 ** (failures - 1), most)
    )
    if error.code in PAUSE_CODES:
        delay = float("inf")
    with conn:
        conn.execute(
            "UPDATE telegram_link SET eligible_at=?, failures=?, reason=? WHERE slot=1",
            (now + delay, failures, error.code),
        )
    return now + delay


def counts(conn):
    return {
        row["state"]: row["count"]
        for row in conn.execute(
            "SELECT state, COUNT(*) AS count FROM telegram_captures GROUP BY state"
        )
    }


def check_link(conn, config, vault, token=None):
    """Confirm the pairing belongs to the configured account and, with a token, the same bot."""
    state = connection(conn)
    user = int(config.telegram_user_id) if config.telegram_user_id else 0
    if state is None or state["user_key"] != vault.identifier("user", user):
        raise RequestError(
            "Run 'akb telegram setup' for the configured user.", "telegram_not_set_up"
        )
    if token is not None and state["bot_key"] != vault.identifier("bot", _bot(token)):
        raise RequestError(
            "The stored bot differs from the paired bot.", "telegram_identity_changed"
        )
    return state, user


def synchronize(conn, config, client, vault, *, clock, stopping):
    telegram_privacy.require_consent(conn, config.telegram_user_id)
    token = client.token.reveal()
    state, user = check_link(conn, config, vault, token)
    telegram_privacy.require_encrypted_ready(conn, config)
    now = clock()
    telegram_privacy.maintain(conn, config, now)
    received, reason = 0, ""
    if now < state["eligible_at"]:
        connectivity.alive(config.workspace, now)
        return {"received": 0, "states": counts(conn), "reason_code": state["reason"]}
    try:
        backlog = counts(conn)
        if not stopping() and backlog.get("pending", 0) + backlog.get("receipt", 0) < MAX_PENDING:
            offset, offset_at = cursor(vault, state)
            offset = offset if 0 <= now - offset_at < OFFSET_LIFETIME else None
            updates = client.updates(offset)
            now = clock()
            # The outage is closed only after the messages that waited in it are stored.
            gap = connectivity.gap(connectivity.read(config.workspace), now)
            received = record_updates(conn, vault, state, updates, token, user, now, gap)
            connectivity.reached(config.workspace, now)
            _announce(config, client, user, gap, now)
        elif not stopping():
            connectivity.alive(config.workspace, now)
        rows = conn.execute(
            """SELECT * FROM telegram_captures WHERE state IN ('pending','receipt')
               AND eligible_at<=? ORDER BY eligible_at, seq LIMIT ?""",
            (clock(), BATCH),
        ).fetchall()
        for row in rows:
            if stopping():
                break
            if row["state"] == "receipt":
                _receipt(conn, client, vault, row, user, clock())
            else:
                _deliver(conn, config, client, vault, row, clock(), stopping)
        if state["reason"]:
            with conn:
                conn.execute(
                    "UPDATE telegram_link SET eligible_at=0, failures=0, reason='' WHERE slot=1"
                )
    except TelegramError as error:
        if error.code != "telegram_stopping":
            retry_at = _cooldown(conn, state, error, clock())
            reason = error.code
            connectivity.failed(
                config.workspace,
                clock(),
                reason,
                offline=error.offline,
                retry_at=retry_at,
                kind="problem" if error.answered and reason == "telegram_unavailable" else "",
            )
    return {"received": received, "states": counts(conn), "reason_code": reason}
