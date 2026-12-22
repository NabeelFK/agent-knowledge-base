"""Local consent, encryption keys, retention, and recoverable deletion for held Telegram captures."""

import hashlib
import json
import math
import os
import re
from pathlib import Path, PurePosixPath

from akb import capture, credentials, inbox, storage, telegram_crypto
from akb.errors import AKBError, RequestError

NOTICE = "telegram-v3"
RETENTION_SECONDS = 7 * 24 * 60 * 60
REPLAY_SECONDS = 48 * 60 * 60
UPDATE_SECONDS = 24 * 60 * 60
HELD = "telegram-held"
SEALED = ".akbt"
SUBMISSION_ID = re.compile(r"sub-[0-9a-f]{24}")
STAGED_NAME = re.compile(
    r"\.?(sub-[0-9a-f]{24})\.(txt|md|markdown|png|jpg|jpeg|webp|akbt)(?:\.tmp)?"
)
SEALED_NAME = re.compile(r"\.?sub-[0-9a-f]{24}\.akbt(?:\.tmp)?")
CAPTURE_KEY = re.compile(r"[0-9a-f]{64}")
PURGE_WARNING = (
    "Warning: purge permanently erases this workspace's Telegram encryption key. Copies of this "
    "workspace with the same workspace identity share that key, so their held captures become "
    "unreadable too. Recovery exports and external backups are not destroyed. Neither are the "
    "copies that AKB keeps in the workspace's 'backups' folder before a database upgrade. Together "
    "they can restore purged captures, so delete them separately if they must not be recovered. "
    "If no recovery export of the key remains, erasing it is irreversible."
)


def disclosure():
    return {
        "notice": NOTICE,
        "data": "Submitted URLs, text and files, Telegram account, bot and message identifiers, "
        "file retrieval data and delivery state. The bot token and a separate encryption key go "
        "in the OS credential store.",
        "links": "A link you send is released from the hold. AKB registers it as an ordinary "
        "source with its URL in plain text, queues it for processing and, when you allow "
        "automatic downloads, fetches the content from its original publisher. That publisher "
        "copy goes through the processing pipeline, including relevance decisions and synthesis "
        "by your configured intelligence providers, and becomes part of the search index and "
        "knowledge notes. External providers still need their own authorization.",
        "storage": "Text and files you send directly stay encrypted and held in the selected local "
        "AKB workspace. They are excluded from AI, processing, indexing and vault output.",
        "retention": "Held records expire seven days after sending, within the following hour. "
        "Run 'akb telegram expire' when the receiver is stopped. Short-lived keyed deletion "
        "fingerprints prevent replay. Sources registered from links are independent of Telegram "
        "retention and deletion. 'akb telegram remove' shows and removes them.",
        "updates": "Telegram keeps unconsumed updates for up to 24 hours. A receipt says whether "
        "each part was queued or held, never that processing finished. Resend as a new message "
        "if you did not receive a receipt.",
        "withdrawal": "Use 'akb telegram disconnect' to withdraw consent and remove the stored "
        "token, or 'akb telegram purge --yes' to also erase held captures and the encryption "
        "key. Local commands do not remove Telegram copies. Revoke the token through BotFather.",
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
               VALUES (1,?,?,?) ON CONFLICT(slot) DO UPDATE SET
               consent_user_id=excluded.consent_user_id,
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


# Encryption key lifecycle. The key never leaves the OS credential store except through an
# explicit passphrase-protected export, and it is never printed.


def _vault_row(conn):
    if not storage.telegram_encrypted(conn):
        return None
    return conn.execute("SELECT * FROM telegram_vault WHERE slot=1").fetchone()


def _key_problem(message, code):
    return RequestError(message, code)


def _check_erasure(row):
    if row is not None and row["erase_pending"]:
        raise _key_problem(
            "A purge has not finished erasing the encryption key. Unlock the credential store "
            "and run 'akb telegram purge --yes' again.",
            "telegram_key_erasure_pending",
        )


def init_key(conn, now):
    telegram_crypto.require()
    row = _vault_row(conn)
    _check_erasure(row)
    if row is None:
        with conn:
            conn.execute(
                "INSERT INTO telegram_vault(slot, workspace_id) VALUES (1, ?)",
                (os.urandom(16).hex(),),
            )
        row = _vault_row(conn)
    workspace = row["workspace_id"]
    stored = credentials.load_telegram_key(workspace)
    if row["key_check"]:
        if stored is None:
            raise _missing()
        _verified(stored, row)
        return {"initialized": True, "created": False}
    # No key check yet: a key stored under this random workspace ID can only come from an
    # earlier, interrupted initialization of this workspace, so adopting it loses nothing.
    if stored is None:
        stored = telegram_crypto.new_key()
        credentials.save_telegram_key(workspace, stored)
        if credentials.load_telegram_key(workspace) is None:
            raise _key_problem(
                "The credential store did not keep the key.", "telegram_key_unavailable"
            )
    vault = telegram_crypto.Vault(stored, workspace)
    with conn:
        conn.execute(
            "UPDATE telegram_vault SET key_check=?, created_at=? WHERE slot=1 AND key_check IS NULL",
            (vault.check, now),
        )
    return {"initialized": True, "created": True}


def _missing():
    return _key_problem(
        "The Telegram encryption key is missing from the credential store. Import a recovery "
        "export with 'akb telegram key import', or erase the unreadable captures with "
        "'akb telegram purge --yes'. AKB never creates a replacement key automatically.",
        "telegram_key_missing",
    )


def _verified(stored, row):
    vault = telegram_crypto.Vault(stored, row["workspace_id"])
    if vault.check != row["key_check"]:
        raise _key_problem(
            "The stored Telegram encryption key does not belong to this workspace.",
            "telegram_key_mismatch",
        )
    return vault


def open_vault(conn):
    """Load the workspace keys or fail closed. Never creates or replaces a key."""
    telegram_crypto.require()
    row = _vault_row(conn)
    _check_erasure(row)
    if row is None or not row["key_check"]:
        raise _key_problem(
            "Create the Telegram encryption key with 'akb telegram key init'.",
            "telegram_key_not_initialized",
        )
    stored = credentials.load_telegram_key(row["workspace_id"])
    if stored is None:
        raise _missing()
    return _verified(stored, row)


def key_status(conn):
    row = _vault_row(conn)
    result = {
        "library": telegram_crypto.available(),
        "initialized": bool(row is not None and row["key_check"]),
        "erase_pending": bool(row is not None and row["erase_pending"]),
        "stored": False,
        "matches": False,
    }
    if result["initialized"] and result["library"] and not result["erase_pending"]:
        stored = credentials.load_telegram_key(row["workspace_id"])
        result["stored"] = stored is not None
        if stored is not None:
            try:
                _verified(stored, row)
                result["matches"] = True
            except RequestError:
                pass
    return result


def export_key(conn, config, target: Path, passphrase: str):
    vault = open_vault(conn)
    row = _vault_row(conn)
    target = target.expanduser().absolute()
    try:
        target.resolve().relative_to(config.workspace.resolve())
    except ValueError:
        pass
    else:
        raise RequestError(
            "Store the recovery export outside the workspace and away from its backups.",
            "telegram_export_location",
        )
    stored = credentials.load_telegram_key(row["workspace_id"])
    data = telegram_crypto.export_key(stored, row["workspace_id"], vault.check, passphrase)
    try:
        with open(target, "xb") as handle:
            handle.write(data)
    except FileExistsError:
        raise RequestError("The export file already exists.", "telegram_export_exists") from None
    return {"exported": True, "file": str(target)}


def import_key(conn, data: bytes, passphrase: str):
    key, workspace, check = telegram_crypto.import_key(data, passphrase)
    row = _vault_row(conn)
    _check_erasure(row)
    if row is None or not row["key_check"]:
        raise _key_problem(
            "This workspace has no encryption key record to restore.",
            "telegram_key_not_initialized",
        )
    if workspace != row["workspace_id"] or check != row["key_check"]:
        raise _key_problem(
            "The recovery export belongs to another workspace or an earlier key.",
            "telegram_key_mismatch",
        )
    _verified(key, row)
    stored = credentials.load_telegram_key(workspace)
    if stored is not None:
        if stored.reveal() != key.reveal():
            raise _key_problem(
                "A different key is already stored. AKB does not replace keys.",
                "telegram_key_conflict",
            )
        return {"imported": False, "already_present": True}
    credentials.save_telegram_key(workspace, key)
    return {"imported": True, "already_present": False}


# Legacy schema 9 and 10 content was stored in plaintext. It is detected and must be purged by
# the owner before encrypted capture can start. Nothing is migrated or deleted automatically.


def legacy_plaintext(conn, config) -> bool:
    if conn is None or conn.execute("PRAGMA user_version").fetchone()[0] < 9:
        return False
    for table in ("telegram_messages", "telegram_connection"):
        if conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
            return True
    if conn.execute(
        "SELECT 1 FROM inbox_submissions WHERE runtime_channel=? AND staged_path NOT LIKE ? "
        "LIMIT 1",
        (inbox.TELEGRAM_CHANNEL, "%" + SEALED),
    ).fetchone():
        return True
    try:
        folder = _held_folder(config)
        return folder.exists() and any(
            not SEALED_NAME.fullmatch(entry.name.lower()) for entry in folder.iterdir()
        )
    except (OSError, AKBError):
        return True


def require_encrypted_ready(conn, config):
    if legacy_plaintext(conn, config):
        raise RequestError(
            "Unencrypted Telegram data from an earlier AKB version is present. Review it, then "
            "remove it with 'akb telegram purge --yes' before encrypted capture can start.",
            "telegram_plaintext_present",
        )


def _held_folder(config):
    return inbox._staging_path(config, "unused", folder=HELD).parent


def held_path(config, sub_id):
    return inbox._staging_path(config, sub_id + SEALED, folder=HELD)


def part_identity(vault, bot, user, message, index):
    return "telegram-" + vault.identifier("part", bot, user, message, index)[:32]


def submission_for(vault, bot, user, message, index):
    return capture.delivery_id(
        part_identity(vault, bot, user, message, index), "akb-capture:telegram"
    )


def message_key(vault, bot, user, message):
    return vault.identifier("message", bot, user, message)


def expires_at(sent_at):
    # Stored to the hour, so the plaintext column reveals less about when a message was sent.
    return int(math.ceil((sent_at + RETENTION_SECONDS) / 3600) * 3600)


def _legacy_submission(row, index):
    key = f"telegram:{row['bot_id']}:{row['user_id']}:{row['message_id']}:{index}"
    identity = "telegram-" + hashlib.sha256(key.encode()).hexdigest()[:32]
    return capture.delivery_id(identity, "akb-capture:telegram")


def capture_id(sub_id):
    """The capture ID under which a Telegram part enters the ordinary capture path."""
    return "telegram-" + sub_id.removeprefix("sub-")


def released_submission(sub_id):
    return capture.delivery_id(capture_id(sub_id), "akb-capture")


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
        sub_id == _legacy_submission(row, index)
        for row in conn.execute("SELECT * FROM telegram_messages")
        for index in range(len(json.loads(row["parts"])))
    )


def replay_cutoff(conn):
    row = conn.execute("SELECT replay_before FROM telegram_privacy WHERE slot=1").fetchone()
    return row[0] if row else 0


def is_deleted(conn, key):
    return (
        conn.execute("SELECT 1 FROM telegram_tombstones WHERE capture_key=?", (key,)).fetchone()
        is not None
    )


def list_captures(conn, *, limit=50, before=0):
    """Inspect captures without the key: only pseudonymous IDs and delivery state."""
    if not 1 <= limit <= 200 or before < 0:
        raise RequestError("Use a limit from 1 to 200 and a nonnegative cursor.", "invalid_limit")
    if not storage.telegram_encrypted(conn):
        return {"captures": [], "next_before": None}
    rows = conn.execute(
        """SELECT * FROM telegram_captures WHERE (?=0 OR seq<?)
           ORDER BY seq DESC LIMIT ?""",
        (before, before, limit + 1),
    ).fetchall()
    accepted = {
        row[0]
        for row in conn.execute(
            "SELECT id FROM inbox_submissions WHERE runtime_channel=?", (inbox.TELEGRAM_CHANNEL,)
        )
    }

    def part(sub):
        # A released link is an ordinary capture submission, with an ID derived from the part ID.
        link = released_submission(sub)
        if conn.execute(
            "SELECT 1 FROM inbox_submissions WHERE id=? AND runtime_channel=?",
            (link, inbox.CAPTURE_CHANNEL),
        ).fetchone():
            return {"submission": link, "accepted": True, "queued": True}
        return {"submission": sub, "accepted": sub in accepted}

    items = [
        {
            "capture_key": row["message_key"],
            "expires_at": row["expires_at"],
            "state": row["state"],
            "reason_code": row["reason"],
            "parts": [part(sub) for sub in json.loads(row["submissions"])],
        }
        for row in rows[:limit]
    ]
    next_before = rows[limit - 1]["seq"] if len(rows) > limit else None
    return {"captures": items, "next_before": next_before}


def show(conn, config, vault, submission_id, out):
    """Write one held part's decrypted bytes to an owner-chosen stream."""
    if not SUBMISSION_ID.fullmatch(submission_id):
        raise RequestError("Use a part ID from 'akb telegram list'.", "invalid_submission")
    row = conn.execute(
        "SELECT staged_path FROM inbox_submissions WHERE id=? AND runtime_channel=?",
        (submission_id, inbox.TELEGRAM_CHANNEL),
    ).fetchone()
    if row is None or row["staged_path"] != f"inbox/{HELD}/{submission_id}{SEALED}":
        raise RequestError("No encrypted held part has that ID.", "not_found")
    written = 0
    with open(held_path(config, submission_id), "rb") as handle:
        for chunk in vault.read(handle, submission_id):
            out.write(chunk)
            written += len(chunk)
    return written


def _raise_cutoff(conn, cutoff):
    conn.execute(
        """INSERT INTO telegram_privacy(slot,replay_before) VALUES (1,?)
           ON CONFLICT(slot) DO UPDATE SET
           replay_before=MAX(replay_before,excluded.replay_before)""",
        (cutoff,),
    )


def _schedule_file(conn, sub_id):
    if SUBMISSION_ID.fullmatch(sub_id):
        conn.execute("INSERT OR IGNORE INTO telegram_cleanup VALUES (?)", (sub_id,))


def _forget_part(conn, sub_id):
    conn.execute(
        "DELETE FROM inbox_submissions WHERE id=? AND runtime_channel=?",
        (sub_id, inbox.TELEGRAM_CHANNEL),
    )
    _schedule_file(conn, sub_id)


def _delete_capture(conn, row, now):
    for sub_id in json.loads(row["submissions"]):
        _forget_part(conn, sub_id)
    conn.execute("DELETE FROM telegram_captures WHERE seq=?", (row["seq"],))
    conn.execute(
        "INSERT OR REPLACE INTO telegram_tombstones VALUES (?,?)",
        (row["message_key"], now + REPLAY_SECONDS),
    )


def _delete_legacy(conn, row, now):
    for index in range(len(json.loads(row["parts"]))):
        _forget_part(conn, _legacy_submission(row, index))
    conn.execute(
        "DELETE FROM telegram_messages WHERE bot_id=? AND user_id=? AND message_id=?",
        (row["bot_id"], row["user_id"], row["message_id"]),
    )


def _remove_files(conn, config):
    # Delete only the receiver's deterministic filenames. Never follow a stored locator to unlink.
    rows = conn.execute("SELECT submission_id FROM telegram_cleanup").fetchall()
    for row in rows:
        sub_id = row[0]
        if not SUBMISSION_ID.fullmatch(sub_id):
            continue
        try:
            for folder in (HELD, "staged"):
                # Protect unrelated inbox records even if their identifiers or locators collide.
                for ext in (*inbox.SUPPORTED_FILE_SUFFIXES, SEALED):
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


def _erase_key(conn):
    """Finish a purge by deleting this workspace's key entry, then its record."""
    row = _vault_row(conn)
    if row is None or not row["erase_pending"]:
        return None
    try:
        credentials.remove_telegram_key(row["workspace_id"])
    except RequestError:
        return False
    with conn:
        conn.execute("DELETE FROM telegram_vault WHERE slot=1 AND erase_pending=1")
    return True


def maintain(conn, config, now, *, key=None, purge=False, erase=False):
    """Commit deletion intent and replay protection before unlinking bytes or erasing the key.

    Needs no encryption key, so deletion, expiry and purge work while the key is unavailable.
    """
    conn.execute("PRAGMA secure_delete=ON")
    deleted = 0
    scan_pending = False
    encrypted = storage.telegram_encrypted(conn)
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        if encrypted:
            if purge:
                rows = conn.execute("SELECT * FROM telegram_captures").fetchall()
            elif key is not None:
                rows = conn.execute(
                    "SELECT * FROM telegram_captures WHERE message_key=?", (key,)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM telegram_captures WHERE expires_at<=?", (now,)
                ).fetchall()
            for row in rows:
                _delete_capture(conn, row, now)
                deleted += 1
        if key is None:
            legacy = conn.execute(
                "SELECT * FROM telegram_messages" + ("" if purge else " WHERE sent_at<=?"),
                () if purge else (now - RETENTION_SECONDS,),
            ).fetchall()
            for row in legacy:
                _delete_legacy(conn, row, now)
                deleted += 1
        if purge:
            for row in conn.execute(
                "SELECT id FROM inbox_submissions WHERE runtime_channel=?",
                (inbox.TELEGRAM_CHANNEL,),
            ):
                _schedule_file(conn, row["id"])
            try:
                folder = _held_folder(config)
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
            if encrypted:
                conn.execute("DELETE FROM telegram_link")
                conn.execute("UPDATE telegram_vault SET erase_pending=1 WHERE slot=1")
            conn.execute(
                "UPDATE telegram_privacy SET consent_user_id=NULL, notice=NULL, "
                "consented_at=NULL WHERE slot=1"
            )
            _raise_cutoff(conn, now)
            conn.execute("DELETE FROM telegram_tombstones WHERE expires_at<=?", (now,))
        elif conn.execute("DELETE FROM telegram_tombstones WHERE expires_at<=?", (now,)).rowcount:
            _raise_cutoff(conn, now - UPDATE_SECONDS)
    erased = _erase_key(conn) if encrypted and (purge or erase) else None
    remaining = _remove_files(conn, config)
    result = {
        "deleted_captures": deleted,
        "pending_file_cleanup": remaining,
        "pending_directory_scan": scan_pending,
        "pending_key_erasure": bool(
            encrypted and (row := _vault_row(conn)) and row["erase_pending"]
        ),
    }
    if erased is not None:
        result["key_erased"] = erased
    return result
