"""Local consent, retention, and recoverable deletion for held Telegram captures."""

import hashlib
import json
import re
from pathlib import PurePosixPath

from akb import capture, inbox, storage
from akb.errors import AKBError, RequestError

NOTICE = "telegram-hold-v1"
RETENTION_SECONDS = 7 * 24 * 60 * 60
REPLAY_SECONDS = 48 * 60 * 60
UPDATE_SECONDS = 24 * 60 * 60
SUBMISSION_ID = re.compile(r"sub-[0-9a-f]{24}")
STAGED_NAME = re.compile(r"\.?(sub-[0-9a-f]{24})\.(txt|md|markdown|png|jpg|jpeg|webp)(?:\.tmp)?")


def disclosure():
    return {
        "notice": NOTICE,
        "data": "Submitted URLs, text and files, Telegram account, bot and message identifiers, "
        "file retrieval data and delivery state. The bot token goes in the OS credential store.",
        "storage": "Held inbox files and delivery records stay in the selected local AKB workspace. "
        "They are excluded from AI, processing, indexing and vault output.",
        "retention": "Held records expire after seven days. Run 'akb telegram expire' when "
        "the receiver is stopped. Short-lived deletion fingerprints prevent replay.",
        "updates": "Telegram keeps unconsumed updates for up to 24 hours. A receipt confirms "
        "inbox acceptance only. Resend as a new message if you did not receive a receipt.",
        "withdrawal": "Use 'akb telegram disconnect' to withdraw consent and remove the stored "
        "token, or 'akb telegram purge --yes' to also erase held captures. Local commands do "
        "not remove Telegram copies. Revoke the token separately through BotFather.",
        "policy": "Review docs/telegram-privacy.md and the bot operator's published policy.",
    }


def consented(conn, user):
    if not storage.telegram_lifecycle(conn) or not user:
        return False
    return (
        conn.execute(
            "SELECT 1 FROM telegram_privacy WHERE slot=1 AND consent_user_id=? AND notice=?",
            (user, NOTICE),
        ).fetchone()
        is not None
    )


def require_consent(conn, user):
    if not consented(conn, user):
        raise RequestError(
            "Read 'akb telegram notice' and accept the current notice before connecting.",
            "telegram_consent_required",
        )


def accept(conn, user, notice, now):
    if not user:
        raise RequestError("Configure telegram.user_id first.", "telegram_not_configured")
    if notice != NOTICE:
        raise RequestError(
            "Accept the exact identifier shown by 'akb telegram notice'.",
            "telegram_notice_mismatch",
        )
    with conn:
        if not consented(conn, user):
            _raise_cutoff(conn, now)
        conn.execute(
            """INSERT INTO telegram_privacy(slot,consent_user_id,notice,consented_at)
               VALUES (1,?,?,?) ON CONFLICT(slot) DO UPDATE SET consent_user_id=excluded.consent_user_id,
               notice=excluded.notice, consented_at=excluded.consented_at""",
            (user, notice, now),
        )


def revoke(conn):
    if storage.telegram_lifecycle(conn):
        with conn:
            conn.execute(
                "UPDATE telegram_privacy SET consent_user_id=NULL, notice=NULL, "
                "consented_at=NULL WHERE slot=1"
            )


def capture_key(bot, user, message):
    return hashlib.sha256(f"telegram:{bot}:{user}:{message}".encode()).hexdigest()


def part_identity(bot, user, message, index):
    key = f"telegram:{bot}:{user}:{message}:{index}"
    return "telegram-" + hashlib.sha256(key.encode()).hexdigest()[:32]


def submission_id(row, index):
    return capture.delivery_id(part_identity(*_key(row), index), "akb-capture:telegram")


def legacy_file_held(conn, name):
    match = STAGED_NAME.fullmatch(name)
    if not match or conn.execute("PRAGMA user_version").fetchone()[0] < 9:
        return False
    sub_id = match[1]
    if conn.execute(
        "SELECT 1 FROM inbox_submissions WHERE runtime_channel=? AND id=?",
        (inbox.TELEGRAM_CHANNEL, sub_id),
    ).fetchone():
        return True
    if (
        storage.telegram_lifecycle(conn)
        and conn.execute(
            "SELECT 1 FROM telegram_cleanup WHERE submission_id=?", (sub_id,)
        ).fetchone()
    ):
        return True
    return any(
        sub_id == submission_id(row, index)
        for row in conn.execute("SELECT * FROM telegram_messages")
        for index in range(len(json.loads(row["parts"])))
    )


def replay_cutoff(conn):
    row = conn.execute("SELECT replay_before FROM telegram_privacy WHERE slot=1").fetchone()
    return row[0] if row else 0


def is_deleted(conn, bot, user, message):
    return (
        conn.execute(
            "SELECT 1 FROM telegram_tombstones WHERE capture_key=?",
            (capture_key(bot, user, message),),
        ).fetchone()
        is not None
    )


def _key(row):
    return (row["bot_id"], row["user_id"], row["message_id"])


def list_captures(conn, *, limit=50, before=0):
    if not 1 <= limit <= 200 or before < 0:
        raise RequestError("Use a limit from 1 to 200 and a nonnegative cursor.", "invalid_limit")
    if conn is None or conn.execute("PRAGMA user_version").fetchone()[0] < 9:
        return {"captures": [], "next_before": None}
    rows = conn.execute(
        """SELECT rowid AS cursor, * FROM telegram_messages WHERE (?=0 OR rowid<?)
           ORDER BY rowid DESC LIMIT ?""",
        (before, before, limit + 1),
    ).fetchall()
    items = [
        {
            "capture_key": capture_key(*_key(row)),
            "sent_at": row["sent_at"],
            "state": row["state"],
            "reason_code": row["reason"],
            "parts": [
                part if "submission" in part or "error" in part else {"kind": part["kind"]}
                for part in json.loads(row["parts"])
            ],
        }
        for row in rows[:limit]
    ]
    return {
        "captures": items,
        "next_before": rows[limit - 1]["cursor"] if len(rows) > limit else None,
    }


def _raise_cutoff(conn, cutoff):
    conn.execute(
        """INSERT INTO telegram_privacy(slot,replay_before) VALUES (1,?)
           ON CONFLICT(slot) DO UPDATE SET replay_before=MAX(replay_before,excluded.replay_before)""",
        (cutoff,),
    )


def _schedule_file(conn, sub_id):
    if SUBMISSION_ID.fullmatch(sub_id):
        conn.execute("INSERT OR IGNORE INTO telegram_cleanup VALUES (?)", (sub_id,))


def _delete_message(conn, row, now):
    key = _key(row)
    for index in range(len(json.loads(row["parts"]))):
        sub_id = submission_id(row, index)
        conn.execute(
            "DELETE FROM inbox_submissions WHERE id=? AND runtime_channel=?",
            (sub_id, inbox.TELEGRAM_CHANNEL),
        )
        _schedule_file(conn, sub_id)
    conn.execute("DELETE FROM telegram_messages WHERE bot_id=? AND user_id=? AND message_id=?", key)
    conn.execute(
        "INSERT OR REPLACE INTO telegram_tombstones VALUES (?,?)",
        (capture_key(*key), max(now, row["sent_at"]) + REPLAY_SECONDS),
    )


def _remove_files(conn, config):
    # Delete only the receiver's deterministic filenames. Never follow a stored locator to unlink.
    rows = conn.execute("SELECT submission_id FROM telegram_cleanup").fetchall()
    for row in rows:
        sub_id = row[0]
        if not SUBMISSION_ID.fullmatch(sub_id):
            continue
        try:
            for folder in ("telegram-held", "staged"):
                # Protect unrelated inbox records even if their identifiers or locators collide.
                for ext in inbox.SUPPORTED_FILE_SUFFIXES:
                    filename = sub_id + ext
                    for name in (filename, f".{filename}.tmp"):
                        locator = PurePosixPath("inbox", folder, name).as_posix()
                        other = conn.execute(
                            "SELECT 1 FROM inbox_submissions WHERE id=? OR lower(staged_path)=?",
                            (sub_id, locator),
                        ).fetchone()
                        if other is None:
                            inbox._staging_path(config, name, folder=folder).unlink(missing_ok=True)
        except (OSError, AKBError):
            continue
        with conn:
            conn.execute("DELETE FROM telegram_cleanup WHERE submission_id=?", (sub_id,))
    return conn.execute("SELECT COUNT(*) FROM telegram_cleanup").fetchone()[0]


def maintain(conn, config, now, *, key=None, purge=False):
    """Commit deletion intent and replay protection before unlinking bytes."""
    conn.execute("PRAGMA secure_delete=ON")
    deleted = 0
    scan_pending = False
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        if key is not None or purge:
            rows = conn.execute("SELECT * FROM telegram_messages").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM telegram_messages WHERE sent_at<=?", (now - RETENTION_SECONDS,)
            ).fetchall()
        for row in rows:
            if key is None or key == capture_key(*_key(row)):
                _delete_message(conn, row, now)
                deleted += 1
        if purge:
            for row in conn.execute(
                "SELECT id FROM inbox_submissions WHERE runtime_channel=?",
                (inbox.TELEGRAM_CHANNEL,),
            ):
                _schedule_file(conn, row["id"])
            try:
                folder = inbox._staging_path(config, "unused", folder="telegram-held").parent
                if folder.exists():
                    for entry in folder.iterdir():
                        if match := STAGED_NAME.fullmatch(entry.name.lower()):
                            _schedule_file(conn, match[1])
            except (OSError, AKBError):
                scan_pending = True
            conn.execute(
                "DELETE FROM inbox_submissions WHERE runtime_channel=?", (inbox.TELEGRAM_CHANNEL,)
            )
            conn.execute("DELETE FROM telegram_connection")
            conn.execute(
                "UPDATE telegram_privacy SET consent_user_id=NULL, notice=NULL, "
                "consented_at=NULL WHERE slot=1"
            )
            _raise_cutoff(conn, now)
            conn.execute("DELETE FROM telegram_tombstones WHERE expires_at<=?", (now,))
        elif conn.execute("DELETE FROM telegram_tombstones WHERE expires_at<=?", (now,)).rowcount:
            _raise_cutoff(conn, now - UPDATE_SECONDS)
    remaining = _remove_files(conn, config)
    return {
        "deleted_captures": deleted,
        "pending_file_cleanup": remaining,
        "pending_directory_scan": scan_pending,
    }
