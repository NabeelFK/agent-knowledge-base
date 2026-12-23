import io
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from test_capture import PNG, Clock
from test_queue_worker import _cfg

from akb import (
    capture,
    cli,
    collections,
    credentials,
    inbox,
    notes,
    queue_watch,
    records,
    retrieval,
    search,
    setup_service,
    storage,
    telegram_api,
    telegram_cli,
    telegram_crypto,
    telegram_privacy,
    telegram_removal,
)
from akb import telegram_sync as sync
from akb.agent_operations import scoped_config
from akb.config import CaptureConfig, load_config
from akb.errors import RequestError
from akb.importers.instagram import ImportResult, parse_post
from akb.paths import LockBusy
from akb.queue_service import redact
from akb.vault import initialize

BOT, OWNER = 12345, 67890
TOKEN = str(BOT) + ":" + "synthetic_" * 4
URL = "https://example.com/synthetic"
NOW = 1_800_000_000


def message(update, message_id, **fields):
    return {
        "update_id": update,
        "message": {
            "message_id": message_id,
            "date": NOW,
            "chat": {"id": OWNER, "type": "private"},
            "from": {"id": OWNER, "is_bot": False},
            **fields,
        },
    }


def finished_record(key, picture):
    """Synthetic finished knowledge that shows one retained frame."""
    quote = {
        "display": "Synthetic summary",
        "quote": "Synthetic summary",
        "evidence_id": "caption-1",
        "offset": 0,
        "length": 17,
        "scope": "source",
    }
    names = ("concepts", "claims", "recommendations", "technical_list", "prompts", "code")
    knowledge = {name: [] for name in (*names, "screen_text", "resources", "missing")}
    knowledge.update(summary=[quote], title=f"Synthetic {key[-4:]}", category="design")
    return {
        "schema_version": 1,
        "source_id": key,
        "platform": "web",
        "source_url": URL,
        "creator": {},
        "tags": [],
        "title": knowledge["title"],
        "evidence": "evidence.json",
        "extraction": "inference",
        "routing": {"decision": "sufficient", "topic": "UI design", "anchors": []},
        "status": "complete",
        "review_status": "clear",
        "knowledge": knowledge,
        "candidates": [],
        "visual_observations": [],
        "visual_references": [
            {
                "id": picture[:-4],
                "file": f"visuals/{key}/{picture}",
                "sha256": "0" * 64,
                "seconds": 0.0,
                "frame_id": "frame-0",
                "also_at": [],
                "evidence_ids": [],
                "reasons": ["interface text"],
                "sequence": None,
                "selection": "automatic",
            }
        ],
        "spelling_conflicts": [],
        "review_flags": [],
    }


def document(name="example.png", size=len(PNG)):
    return {"file_id": "synthetic_file", "file_name": name, "file_size": size}


class Response:
    def __init__(self, status, body, headers=None):
        self.status = status
        payload = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.stream = io.BytesIO(payload)
        self.headers = {"Content-Length": str(len(payload))} if headers is None else headers

    def getheader(self, key, default=None):
        return self.headers.get(key, default)

    def read1(self, amount):
        return self.stream.read(amount)


class Bot:
    """Synthetic update queue acknowledging offsets when a request arrives."""

    def __init__(self):
        self.updates = []
        self.offsets = []
        self.calls = []
        self.receipts = []
        self.errors = {}
        self.file_path = "documents/file.png"
        self.file = PNG
        self.inspect_receipt = lambda: None

    @contextmanager
    def request(self, verb, path, body):
        fields = json.loads(body) if body else {}
        if verb == "GET":
            assert path == f"/file/bot{TOKEN}/{self.file_path}"
            method = "file"
        else:
            prefix = f"/bot{TOKEN}/"
            assert path.startswith(prefix)
            method = path.removeprefix(prefix)
        self.calls.append(method)
        if method in self.errors:
            reply = self.errors.pop(method)
            if isinstance(reply, Exception):
                raise reply
            yield reply
            return
        match method:
            case "getUpdates":
                offset = fields.get("offset")
                self.offsets.append(offset)
                if offset is not None:
                    self.updates = [
                        item for item in self.updates if item.get("update_id", offset) >= offset
                    ]
                result = self.updates[: fields["limit"]]
            case "getMe":
                result = {"id": BOT, "is_bot": True}
            case "getFile":
                result = {"file_path": self.file_path, "file_size": len(self.file)}
            case "file":
                yield Response(200, self.file)
                return
            case "sendMessage":
                self.inspect_receipt()
                self.receipts.append(fields)
                result = {"message_id": len(self.receipts) + 100}
            case _:
                raise AssertionError(method)
        yield Response(200, {"ok": True, "result": result})


class MemoryStore:
    """In-memory stand-in for the OS credential store."""

    def __init__(self, values=None):
        self.values = {} if values is None else values

    def read(self, account):
        return self.values.get(account)

    def write(self, account, value):
        self.values[account] = value

    def delete(self, account):
        self.values.pop(account, None)


def workspace_id(cfg):
    with storage.database(cfg.database, readonly=True) as conn:
        return conn.execute("SELECT workspace_id FROM telegram_vault").fetchone()[0]


class EncryptedCase(unittest.TestCase):
    """A synthetic workspace with consent, a stored key and a pairing."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.cfg = replace(_cfg(self.root), telegram_user_id=str(OWNER))
        self.bot = Bot()
        self.now = NOW
        self.client = telegram_api.Client(credentials.parse_telegram_token(TOKEN), self.bot.request)
        self.store = MemoryStore()
        store = patch.object(credentials, "system_store", side_effect=lambda: self.store)
        store.start()
        self.addCleanup(store.stop)
        with storage.database(self.cfg.database) as conn:
            telegram_privacy.accept(conn, OWNER, telegram_privacy.NOTICE, NOW - 1)
            telegram_privacy.init_key(conn, NOW - 1)
            self.vault = telegram_privacy.open_vault(conn)
            sync.bind(conn, self.vault, BOT, OWNER)

    def run_pass(self):
        with storage.database(self.cfg.database) as conn:
            return sync.synchronize(
                conn,
                self.cfg,
                self.client,
                self.vault,
                clock=lambda: self.now,
                stopping=lambda: False,
            )

    def rows(self, table):
        with storage.database(self.cfg.database, readonly=True) as conn:
            return [dict(row) for row in conn.execute(f"SELECT * FROM {table}")]

    def offset(self):
        with storage.database(self.cfg.database, readonly=True) as conn:
            return sync.cursor(self.vault, sync.connection(conn))[0]

    def payloads(self):
        return [
            self.vault.open(
                row["payload"], sync.payload_context(row["message_key"], row["submissions"])
            )
            for row in self.rows("telegram_captures")
        ]

    def plain(self, row):
        with open(self.cfg.workspace / row["staged_path"], "rb") as handle:
            return b"".join(self.vault.read(handle, row["id"]))


@unittest.skipUnless(telegram_crypto.available(), "needs agent-knowledge-base[telegram]")
class TelegramTests(EncryptedCase):
    def test_ordered_durable_offset_authorization_and_held_inbox(self):
        mixed = "🌱 " + URL + " note"
        self.bot.updates = [
            message(11, 2, text="synthetic note"),
            message(10, 1, text=mixed, entities=[{"type": "url", "offset": 3, "length": len(URL)}]),
            message(13, 3, chat={"type": "group", "id": OWNER}, text="group fixture"),
            {"update_id": 14, "channel_post": {"text": "channel fixture"}},
            message(12, 4, **{"from": {"id": OWNER + 1, "is_bot": False}, "text": "wrong user"}),
            message(15, 5, **{"from": {"id": OWNER, "is_bot": True}, "text": "bot fixture"}),
            message(16, 6, chat={"type": "private", "id": OWNER + 1}, text="wrong chat"),
        ]
        self.assertEqual(self.run_pass()["states"], {"receipt": 2})
        self.assertEqual(self.bot.offsets, [None])
        self.assertEqual(self.offset(), 17)
        self.assertEqual(self.bot.receipts, [])
        # The link is released to the ordinary capture path: one source and one queued job.
        (source,) = self.rows("sources")
        self.assertIn(URL, source["payload"])
        self.assertEqual(len(self.rows("processing_jobs")), 1)
        recorded = json.dumps(source, default=str)
        for private in (str(OWNER), str(BOT), "synthetic note", 'note"', "🌱"):
            self.assertNotIn(private, recorded)
        with storage.database(self.cfg.database, readonly=True) as conn:
            entries = inbox.list_submissions(conn)["submissions"]
        (link,) = [row for row in entries if row["submission_type"] == "url"]
        self.assertEqual((link["origin"], link["runtime_channel"]), ("telegram", "capture"))
        self.assertEqual(link["source_id"], source["id"])
        held = [row for row in entries if row["submission_type"] != "url"]
        self.assertEqual(len(held), 2)
        contents = set()
        for row in held:
            self.assertEqual(row["registration_outcome"], "telegram_compliance_hold")
            self.assertEqual(row["original_ref"], "")
            self.assertTrue(row["staged_path"].endswith(".akbt"))
            contents.add(self.plain(row))
            with self.assertRaises(RequestError):
                inbox.verify_staged_file(self.cfg, row)
        # The text around a link stays held, encrypted and unprocessed.
        self.assertEqual(contents, {b"synthetic note", mixed.encode()})
        self.assertNotIn("fixture", json.dumps(self.rows("telegram_captures"), default=str))
        self.bot.inspect_receipt = lambda: self.assertEqual(len(self.rows("inbox_submissions")), 3)
        self.assertEqual(self.run_pass()["states"], {"sent": 2})
        self.assertEqual(self.bot.offsets, [None, 17])
        self.assertTrue(all(item["chat_id"] == OWNER for item in self.bot.receipts))
        texts = {item["reply_parameters"]["message_id"]: item["text"] for item in self.bot.receipts}
        self.assertEqual(
            texts,
            {
                1: "Queued in AKB for processing: 1 link. "
                "Saved in AKB and held, not processed: 1 item.",
                2: "Saved in AKB and held, not processed: 1 item.",
            },
        )
        # Telegram list reports the released link as accepted under its capture submission.
        with storage.database(self.cfg.database, readonly=True) as conn:
            listed = telegram_privacy.list_captures(conn)["captures"]
        parts = [part for item in listed for part in item["parts"]]
        self.assertIn({"submission": link["id"], "accepted": True, "queued": True}, parts)
        self.assertTrue(all(part["accepted"] for part in parts))

    def test_replay_and_smaller_offset_after_inactivity(self):
        self.bot.updates = [message(450, 1, text="note")]
        self.run_pass()
        self.now += 2 * 86400
        self.bot.updates = [message(5, 1, text="note"), message(6, 2, text="another note")]
        self.run_pass()
        self.assertEqual(self.bot.offsets, [None, None])
        self.assertEqual(len(self.rows("inbox_submissions")), 2)
        self.run_pass()
        self.assertEqual(self.bot.offsets[-1], 7)
        self.assertEqual(len(self.bot.receipts), 2)

    def test_invalid_batch_cannot_move_the_offset(self):
        self.bot.updates = [message(10, 1, text="note"), {"update_id": True}]
        self.assertEqual(self.run_pass()["reason_code"], "telegram_invalid_updates")
        self.assertIsNone(self.offset())
        self.assertEqual(self.rows("telegram_captures"), [])
        self.bot.updates.pop()
        self.now += 30
        self.assertEqual(self.run_pass()["received"], 1)

    def test_oversize_page_retries_at_the_same_durable_offset_with_a_smaller_limit(self):
        self.bot.updates = [message(1, 1, text="first")]
        self.run_pass()
        self.bot.updates.extend(message(i, i, text="x" * 260 + str(i)) for i in range(2, 6))
        with patch.object(telegram_api, "MAX_RESPONSE", 600):
            result = self.run_pass()
        self.assertEqual(result["received"], 1)
        self.assertEqual(result["reason_code"], "")
        self.assertGreater(len(self.bot.offsets), 2)
        self.assertEqual(set(self.bot.offsets[1:]), {2})
        self.assertEqual(self.offset(), 3)
        self.assertEqual(self.run_pass()["received"], 3)
        self.assertEqual(self.bot.offsets[-1], 3)

    def test_file_rate_limit_preserves_pending_capture_and_longer_delay(self):
        self.bot.updates = [message(1, 1, document=document())]
        self.bot.errors["file"] = Response(
            429, {"ok": False, "parameters": {"retry_after": 95}}, {"Retry-After": "60"}
        )
        self.assertEqual(self.run_pass()["reason_code"], "telegram_rate_limited")
        self.assertEqual(self.rows("telegram_link")[0]["eligible_at"], self.now + 95)
        self.assertEqual(self.rows("inbox_submissions"), [])
        self.assertFalse(self.bot.receipts)
        self.now += 95
        self.assertEqual(self.run_pass()["states"], {"receipt": 1})

    def test_image_metadata_with_another_bot_token_is_not_staged(self):
        other = str(BOT + 1) + ":" + "synthetic_" * 4
        self.bot.file = PNG + other.encode()
        self.bot.updates = [message(1, 1, document=document(size=len(self.bot.file)))]
        self.assertEqual(self.run_pass()["states"], {"receipt": 1})
        self.assertEqual(self.run_pass()["states"], {"failed": 1})
        self.assertEqual(self.rows("telegram_captures")[0]["reason"], "telegram_capture_credential")
        self.assertEqual(self.rows("inbox_submissions"), [])
        held = self.cfg.workspace / "inbox" / "telegram-held"
        self.assertEqual(list(held.iterdir()) if held.exists() else [], [])
        # The owner is told to revoke the token, and the notice repeats none of it.
        (notice,) = self.bot.receipts
        self.assertIn("Revoke that token through BotFather", notice["text"])
        self.assertNotIn(other, json.dumps(notice))

    def test_token_split_across_download_chunks_is_refused(self):
        self.bot.file = b"x" * (65536 - 10) + TOKEN.encode() + b"\n"
        self.bot.updates = [message(1, 1, document=document("note.txt", len(self.bot.file)))]
        self.assertEqual(self.run_pass()["states"], {"receipt": 1})
        self.assertEqual(self.run_pass()["states"], {"failed": 1})
        self.assertEqual(self.rows("telegram_captures")[0]["reason"], "telegram_capture_credential")
        self.assertEqual(self.rows("inbox_submissions"), [])

    def test_failed_batch_transaction_leaves_messages_unconfirmed(self):
        self.bot.updates = [message(10, 1, text="note"), message(11, 2, text="second")]
        first = sync.parts_for(self.bot.updates[0], OWNER, TOKEN)
        with patch.object(sync, "parts_for", side_effect=[first, KeyboardInterrupt]):
            with self.assertRaises(KeyboardInterrupt):
                self.run_pass()
        self.assertEqual(self.rows("telegram_captures"), [])
        self.assertIsNone(self.offset())
        self.assertEqual(self.run_pass()["received"], 2)
        self.assertEqual(self.bot.offsets, [None, None])

    def test_attachment_crash_after_staging_recovers_without_redownloading(self):
        self.bot.updates = [message(1, 3, document=document())]
        with patch.object(inbox, "_record_submission_in_tx", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_pass()
        self.assertEqual(self.rows("inbox_submissions"), [])
        self.assertEqual(self.bot.receipts, [])
        self.assertEqual(self.run_pass()["states"], {"receipt": 1})
        self.assertEqual(self.bot.calls.count("file"), 1)
        self.run_pass()
        (row,) = self.rows("inbox_submissions")
        self.assertNotIn("example", row["staged_path"])
        self.assertEqual(self.plain(row), PNG)
        self.assertNotIn(PNG, (self.cfg.workspace / row["staged_path"]).read_bytes())

    def test_interrupted_encrypted_write_leaves_no_file_and_retries_with_a_new_key(self):
        self.bot.updates = [message(1, 1, document=document())]
        writer = telegram_crypto.FileWriter.finish

        def interrupted(self):
            raise KeyboardInterrupt

        with patch.object(telegram_crypto.FileWriter, "finish", interrupted):
            with self.assertRaises(KeyboardInterrupt):
                self.run_pass()
        held = self.cfg.workspace / "inbox" / "telegram-held"
        self.assertEqual(list(held.iterdir()), [])
        self.assertIs(telegram_crypto.FileWriter.finish, writer)
        self.assertEqual(self.run_pass()["states"], {"receipt": 1})
        (row,) = self.rows("inbox_submissions")
        first = (self.cfg.workspace / row["staged_path"]).read_bytes()
        self.assertEqual(self.plain(row), PNG)
        # Rewriting the same bytes draws a fresh data key, so ciphertexts never repeat.
        with open(held / "again.akbt", "wb") as handle:
            again = self.vault.writer(handle, row["id"])
            again.write(PNG)
            again.finish()
        self.assertNotEqual((held / "again.akbt").read_bytes()[:71], first[:71])

    def test_crash_after_inbox_commit_cannot_duplicate_inbox_or_early_receipt(self):
        self.bot.updates = [message(1, 1, document=document()), message(2, 2, text="note")]
        accept = inbox.record_telegram_hold

        def committed(*args):
            accept(*args)
            raise KeyboardInterrupt

        for _ in range(2):
            with patch.object(inbox, "record_telegram_hold", side_effect=committed):
                with self.assertRaises(KeyboardInterrupt):
                    self.run_pass()
        self.assertEqual(len(self.rows("inbox_submissions")), 2)
        self.assertFalse(self.bot.receipts)
        self.run_pass()
        self.run_pass()
        self.assertEqual(len(self.rows("inbox_submissions")), 2)
        self.assertEqual(self.bot.calls.count("file"), 1)
        self.assertEqual(len(self.bot.receipts), 2)

    def test_shared_instagram_links_become_sources_and_share_links_wait_for_their_post(self):
        profile = "https://www.instagram.com/synthetic.maker/reel/AbC_123/?igsh=synthetic"
        shared = "https://www.instagram.com/share/reel/BAsynthetic/"
        text = f"{profile}\n{shared}"
        links = [
            {"type": "url", "offset": 0, "length": len(profile)},
            {"type": "url", "offset": len(profile) + 1, "length": len(shared)},
        ]
        self.bot.updates = [message(1, 1, text=text, entities=links)]
        self.run_pass()
        self.run_pass()
        reel, share = (json.loads(row["payload"]) for row in self.rows("sources"))
        self.assertEqual((reel["platform"], reel["kind"]), ("instagram", "reel"))
        self.assertEqual(reel["url"], "https://www.instagram.com/reel/AbC_123/")
        self.assertEqual((share["url"], share["identity_resolved"]), (shared, False))
        (notice,) = self.bot.receipts
        self.assertIn("2 links", notice["text"])
        # Nothing was held for the text, because the message held only links.
        self.assertEqual(len(self.rows("inbox_submissions")), 2)

    def test_partial_failure_keeps_accepted_caption_and_explains_the_rest(self):
        self.bot.updates = [
            message(1, 1, caption="keep this", document=document("../bad.png")),
            message(2, 2, document=document("broken.png")),
        ]
        self.bot.file_path = "documents/../image.png"
        self.assertEqual(self.run_pass()["states"], {"receipt": 2})
        self.assertEqual(self.run_pass()["states"], {"failed": 2})
        self.assertEqual(len(self.rows("inbox_submissions")), 1)
        self.assertNotIn("file", self.bot.calls)
        notices = sorted(self.bot.receipts, key=lambda r: r["reply_parameters"]["message_id"])
        self.assertTrue(notices[0]["text"].startswith("Partly saved: 1 of 2 parts"))
        self.assertTrue(notices[1]["text"].startswith("Not saved in AKB."))
        self.assertNotIn("keep this", json.dumps(notices))
        # A notice is sent once. Later passes leave the failed captures alone.
        self.run_pass()
        self.assertEqual(len(self.bot.receipts), 2)
        self.assertEqual(
            {r["reason"] for r in self.rows("telegram_captures")},
            {"invalid_attachment", "attachment_unsafe_url"},
        )

    def test_an_unsupported_video_is_explained_without_storing_it(self):
        self.bot.updates = [message(1, 1, video={"file_id": "synthetic_video", "file_size": 9})]
        self.run_pass()
        self.assertEqual(self.run_pass()["states"], {"failed": 1})
        self.assertEqual(self.rows("inbox_submissions"), [])
        (notice,) = self.bot.receipts
        self.assertIn("Videos, audio and stickers are not supported yet", notice["text"])

    def test_attachment_partial_response_retries_with_fresh_file_path(self):
        self.bot.updates = [
            message(1, 1, document=document(), caption="keep"),
            message(2, 2, text="independent"),
        ]
        self.bot.errors["file"] = Response(200, PNG[:3], {"Content-Length": str(len(PNG))})
        self.assertEqual(self.run_pass()["states"], {"pending": 1, "receipt": 1})
        self.assertEqual(len(self.rows("inbox_submissions")), 2)
        self.assertEqual(len(list((self.cfg.workspace / "inbox" / "telegram-held").iterdir())), 2)
        self.run_pass()
        self.assertEqual(len(self.bot.receipts), 1)
        self.now += 30
        self.bot.file_path = "documents/fresh.png"
        self.assertEqual(self.run_pass()["states"], {"receipt": 1, "sent": 1})
        self.assertEqual(self.bot.calls.count("getFile"), 2)
        self.assertEqual(len(self.rows("inbox_submissions")), 3)

    def test_rate_limit_survives_reopen_and_is_not_charged_to_receipt(self):
        self.bot.updates = [message(1, 1, text="one")]
        self.run_pass()
        self.bot.errors["sendMessage"] = Response(
            429, {"ok": False, "parameters": {"retry_after": 75}}
        )
        self.assertEqual(self.run_pass()["reason_code"], "telegram_rate_limited")
        self.assertEqual(self.rows("telegram_captures")[0]["attempts"], 0)
        calls = len(self.bot.calls)
        self.now += 74
        self.assertEqual(self.run_pass()["reason_code"], "telegram_rate_limited")
        self.assertEqual(len(self.bot.calls), calls)
        self.now += 1
        self.assertEqual(self.run_pass()["states"], {"sent": 1})
        self.assertEqual(len(self.rows("inbox_submissions")), 1)

    def test_pending_work_applies_backpressure_before_further_acknowledgement(self):
        self.bot.updates = [message(1, 1, text="first")]
        self.run_pass()
        self.bot.updates.append(message(2, 2, text="second"))
        with patch.object(sync, "MAX_PENDING", 1):
            self.assertEqual(self.run_pass()["states"], {"sent": 1})
            self.assertEqual(self.bot.offsets, [None])
            self.assertEqual(self.run_pass()["received"], 1)
        self.assertEqual(self.bot.offsets, [None, 2])

    def test_independent_local_attachment_does_not_reuse_held_telegram_staging(self):
        self.bot.updates = [message(1, 1, document=document())]
        self.run_pass()
        local = self.root / "separate.png"
        local.write_bytes(PNG)
        with storage.database(self.cfg.database) as conn:
            inbox.submit_file(conn, self.cfg, local)
        rows = self.rows("inbox_submissions")
        self.assertEqual(len({row["staged_path"] for row in rows}), 2)
        self.assertEqual(len({row["content_sha256"] for row in rows}), 2)
        self.assertEqual(len(self.rows("processing_jobs")), 1)
        self.assertNotEqual(rows[0]["runtime_channel"], rows[1]["runtime_channel"])

    def test_ambiguous_receipt_failure_is_not_repeated_or_reaccepted(self):
        self.bot.updates = [message(1, 1, text="note")]
        self.run_pass()
        for _ in range(sync.MAX_ATTEMPTS):
            self.bot.errors["sendMessage"] = ConnectionError(TOKEN)
            self.run_pass()
            self.now += 300
        self.assertEqual(self.run_pass()["states"], {"receipt_failed": 1})
        # The connection broke after the reply was sent, so a second one could be a duplicate.
        self.assertEqual(self.bot.calls.count("sendMessage"), 1)
        self.assertEqual(self.rows("telegram_captures")[0]["reason"], "telegram_receipt_uncertain")
        self.assertEqual(len(self.rows("inbox_submissions")), 1)
        self.assertNotIn(TOKEN, json.dumps(self.payloads()))

    def test_redirects_limits_and_tokens_never_reach_inbox_or_diagnostics(self):
        self.bot.updates = [
            message(1, 1, document=document(size=21_000_000)),
            message(2, 2, document=document()),
            message(3, 3, text=TOKEN),
        ]
        self.bot.errors["file"] = Response(302, b"", {"Location": "https://example.com/" + TOKEN})
        self.assertEqual(self.run_pass()["states"], {"receipt": 3})
        self.assertEqual(self.run_pass()["states"], {"failed": 3})
        self.assertNotIn(TOKEN, json.dumps(self.bot.receipts))
        self.assertFalse(self.rows("inbox_submissions"))
        self.assertNotIn(TOKEN, json.dumps(self.payloads()))
        self.assertNotIn(TOKEN, json.dumps(telegram_cli.status(self.cfg)))
        self.assertNotIn(TOKEN, redact(f"https://api.telegram.org/file/bot{TOKEN}/example"))
        self.assertNotIn(TOKEN.replace(":", "%3A"), redact(TOKEN.replace(":", "%3A")))

    def test_gated_cli_uses_no_credentials_or_network(self):
        self.assertTrue(scoped_config("telegram.user_id"))
        with (
            patch.object(credentials, "system_store", side_effect=AssertionError("secret store")),
            patch.object(telegram_api, "HTTPSConnection", side_effect=AssertionError("network")),
        ):
            self.assertFalse(telegram_cli.status(self.cfg)["enabled"])
            for operation in ("setup", "sync"):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = cli.main(["telegram", operation, "--json"])
                self.assertNotEqual(code, 0)
                self.assertIn("telegram_disabled", out.getvalue() + err.getvalue())

    def test_consent_is_versioned_user_bound_and_revoked_before_store_access(self):
        self.bot.updates = [message(1, 1, text="synthetic held capture")]
        self.run_pass()
        with (
            patch.object(credentials, "remove_telegram", side_effect=RequestError("Locked store")),
            self.assertRaises(RequestError),
        ):
            telegram_cli._disconnect(self.cfg)
        self.assertFalse(telegram_cli.status(self.cfg)["consented"])
        self.assertEqual(len(self.rows("inbox_submissions")), 1)
        previous = self.bot.calls[:]
        with (
            patch.object(self, "cfg", replace(self.cfg, telegram_enabled=True)),
            patch.object(credentials, "prompt_token", side_effect=AssertionError("token prompt")),
            patch.object(credentials, "load_telegram", side_effect=AssertionError("token read")),
            patch.object(credentials, "load_telegram_key", side_effect=AssertionError("key read")),
        ):
            for action in (
                lambda: telegram_cli._setup(self.cfg, True),
                lambda: telegram_cli.run_sync(self.cfg),
                self.run_pass,
            ):
                with self.assertRaises(RequestError) as error:
                    action()
                self.assertEqual(error.exception.code, "telegram_consent_required")
        self.assertEqual(self.bot.calls, previous)
        with storage.database(self.cfg.database) as conn:
            with self.assertRaises(RequestError):
                telegram_privacy.accept(conn, OWNER, "telegram-hold-v1", NOW)
            telegram_privacy.accept(conn, OWNER + 1, telegram_privacy.NOTICE, NOW)
        self.assertFalse(telegram_cli.status(self.cfg)["consented"])

    def test_delete_a_message_recovers_locked_files_without_replay_or_local_loss(self):
        self.bot.updates = [message(1, 1, caption="fixture caption", document=document())]
        self.run_pass()
        with storage.database(self.cfg.database) as conn:
            local = inbox.submit_text(conn, self.cfg, "synthetic local capture")
            entry = telegram_privacy.list_captures(conn)["captures"][0]
            self.assertNotIn("fixture caption", str(entry))
            ids = {part["submission"] for part in entry["parts"]}
            held = [row for row in self.rows("inbox_submissions") if row["id"] in ids]
            self.assertEqual(len(held), 2)
            for row in held:
                path = self.cfg.workspace / row["staged_path"]
                self.assertEqual(path.parent.name, "telegram-held")
                with self.assertRaises(RequestError) as error:
                    inbox.submit_file(conn, self.cfg, path)
                self.assertEqual(error.exception.code, "telegram_compliance_hold")
                with self.assertRaises(RequestError):
                    inbox.get_submission(conn, row["id"], include_held=False)
            self.assertEqual(inbox.list_submissions(conn, include_held=False)["total"], 1)
            self.assertEqual(inbox.inbox_stats(conn, include_held=False)["total"], 1)
            path = self.cfg.workspace / held[-1]["staged_path"]
            sidecar = path.with_name(f".{path.name}.tmp")
            sidecar.write_bytes(b"synthetic partial")
            unlink = Path.unlink

            def locked(self, **args):
                if self == sidecar:
                    raise PermissionError("synthetic sharing violation")
                return unlink(self, **args)

            with patch.object(type(path), "unlink", locked):
                result = telegram_privacy.maintain(conn, self.cfg, NOW, key=entry["capture_key"])
            self.assertEqual(result["deleted_captures"], 1)
            self.assertEqual(result["pending_file_cleanup"], 1)
            self.assertTrue(sidecar.is_file())
        self.assertEqual(
            [row["id"] for row in self.rows("inbox_submissions")], [local["submission"]["id"]]
        )
        self.assertEqual(len(self.rows("processing_jobs")), 1)
        self.bot.updates = [message(2, 1, caption="fixture caption", document=document())]
        self.assertEqual(self.run_pass()["received"], 0)
        self.assertFalse(self.rows("telegram_cleanup"))
        self.assertFalse(sidecar.exists())
        self.assertFalse(self.bot.receipts)
        for row in held:
            self.assertFalse((self.cfg.workspace / row["staged_path"]).exists())
        # Once tombstones are pruned, the persisted time cutoff still rejects old messages.
        self.now += telegram_privacy.REPLAY_SECONDS + 1
        self.bot.updates = [message(1, 1, text="delayed fixture")]
        self.assertEqual(self.run_pass()["received"], 0)
        self.assertEqual(self.rows("telegram_tombstones"), [])

    def test_purge_removes_files_erases_the_key_and_keeps_replay_floor(self):
        self.bot.updates = [message(1, 1, document=document())]
        with patch.object(
            inbox, "_record_submission_in_tx", side_effect=RuntimeError("interrupted")
        ):
            with self.assertRaises(RuntimeError):
                self.run_pass()
        held = self.cfg.workspace / "inbox" / "telegram-held"
        orphan = held / ("sub-" + "f" * 24 + ".akbt")
        orphan.write_bytes(b"synthetic orphan")
        self.assertEqual(len(list(held.iterdir())), 2)
        account = credentials.key_account(workspace_id(self.cfg))
        other = credentials.key_account("c" * 32)
        self.store.values[other] = "another workspace"
        self.store.values[credentials.account(self.cfg.workspace, provider="discord")] = "discord"
        with storage.database(self.cfg.database) as conn:
            result = telegram_privacy.maintain(conn, self.cfg, NOW, purge=True, erase=True)
            self.assertEqual(result["deleted_captures"], 1)
            self.assertEqual(result["pending_file_cleanup"], 0)
            self.assertTrue(result["key_erased"])
            self.assertFalse(result["pending_key_erasure"])
            self.assertEqual(list(held.iterdir()), [])
            self.assertIsNone(sync.connection(conn))
            self.assertFalse(telegram_privacy.consented(conn, OWNER))
        self.assertNotIn(account, self.store.values)
        self.assertEqual(self.store.values[other], "another workspace")
        self.assertEqual(
            self.store.values[credentials.account(self.cfg.workspace, provider="discord")],
            "discord",
        )
        self.assertEqual(self.rows("telegram_vault"), [])
        with storage.database(self.cfg.database) as conn:
            telegram_privacy.accept(conn, OWNER, telegram_privacy.NOTICE, NOW + 1)
            self.assertTrue(telegram_privacy.init_key(conn, NOW + 1)["created"])
            self.vault = telegram_privacy.open_vault(conn)
            sync.bind(conn, self.vault, BOT, OWNER)
        self.assertNotEqual(credentials.key_account(workspace_id(self.cfg)), account)
        self.now += 2
        self.bot.updates = [
            message(1, 1, document=document()),
            message(2, 3, date=NOW + 2, text="newly submitted fixture"),
        ]
        self.assertEqual(self.run_pass()["received"], 1)
        self.assertEqual(len(self.rows("inbox_submissions")), 1)
        self.assertEqual(self.rows("processing_jobs"), [])

    def test_purge_with_unavailable_store_finishes_erasure_on_retry(self):
        self.bot.updates = [message(1, 1, text="synthetic purge fixture")]
        self.run_pass()
        account = credentials.key_account(workspace_id(self.cfg))
        with storage.database(self.cfg.database) as conn:
            with patch.object(
                credentials, "remove_telegram_key", side_effect=RequestError("locked", "locked")
            ):
                result = telegram_privacy.maintain(conn, self.cfg, NOW, purge=True, erase=True)
            self.assertFalse(result["key_erased"])
            self.assertTrue(result["pending_key_erasure"])
            self.assertFalse(self.rows("inbox_submissions"))
            for action in (
                lambda: telegram_privacy.init_key(conn, NOW),
                lambda: telegram_privacy.open_vault(conn),
            ):
                with self.assertRaises(RequestError) as error:
                    action()
                self.assertEqual(error.exception.code, "telegram_key_erasure_pending")
            self.assertIn(account, self.store.values)
            result = telegram_privacy.maintain(conn, self.cfg, NOW, erase=True)
            self.assertTrue(result["key_erased"])
        self.assertNotIn(account, self.store.values)

    def test_automatic_expiry_and_paginated_inspection(self):
        self.bot.updates = [message(1, 1, text="old fixture"), message(2, 2, text="other fixture")]
        self.run_pass()
        rows = self.rows("inbox_submissions")
        with storage.database(self.cfg.database) as conn:
            first = telegram_privacy.list_captures(conn, limit=1)
            second = telegram_privacy.list_captures(conn, before=first["next_before"])
            self.assertEqual(len(first["captures"]), 1)
            self.assertEqual(len(second["captures"]), 1)
            self.assertIsNone(second["next_before"])
            self.assertTrue(first["captures"][0]["parts"][0]["accepted"])
            self.assertEqual(first["captures"][0]["expires_at"] % 3600, 0)
            held_path = self.cfg.workspace / rows[0]["staged_path"]
            with self.assertRaises(RequestError):
                inbox.reject_held_path(self.cfg, held_path, conn)
        self.now += telegram_privacy.RETENTION_SECONDS - 1
        self.run_pass()
        self.assertEqual(len(self.rows("inbox_submissions")), 2)
        self.now += 3600
        self.run_pass()
        self.assertFalse(self.rows("inbox_submissions"))
        self.assertFalse(self.rows("telegram_captures"))
        self.assertFalse(held_path.exists())
        self.assertEqual(len(self.bot.receipts), 2)

    def lifecycle(self, *argv):
        import argparse

        parser = argparse.ArgumentParser()
        telegram_cli.add_telegram_parser(parser.add_subparsers(dest="command"))
        out = io.StringIO()
        with redirect_stdout(out), patch("sys.stdin", io.StringIO("")):
            code = telegram_cli.telegram_command(self.cfg, parser.parse_args(["telegram", *argv]))
        return code, json.loads(out.getvalue())

    def test_receipts_say_whether_a_link_was_queued_or_already_known(self):
        self.bot.updates = [message(1, 1, text=URL)]
        self.run_pass()
        self.run_pass()
        self.bot.updates = [message(2, 2, text=URL)]
        self.run_pass()
        self.run_pass()
        with storage.database(self.cfg.database) as conn, conn:
            conn.execute("UPDATE processing_jobs SET state='completed'")
        self.bot.updates = [message(3, 3, text=URL)]
        self.run_pass()
        self.run_pass()
        self.assertEqual(
            [item["text"] for item in self.bot.receipts],
            [
                "Queued in AKB for processing: 1 link.",
                "Already queued in AKB: 1 link.",
                "Already in AKB, not queued again: 1 link.",
            ],
        )
        self.assertEqual((len(self.rows("sources")), len(self.rows("processing_jobs"))), (1, 1))
        self.assertFalse(
            any("process" in t and "finished" in t for t in map(str, self.bot.receipts))
        )

    def test_an_interrupted_release_is_resumed_without_a_second_job(self):
        self.bot.updates = [message(1, 1, text=URL)]
        original = sync._save
        calls = []

        def interrupt_after_release(*args, **kwargs):
            # The first save after the link entered the inbox is lost, as in a crash.
            if self.rows("inbox_submissions") and not calls:
                calls.append(1)
                raise KeyboardInterrupt
            return original(*args, **kwargs)

        with patch.object(sync, "_save", side_effect=interrupt_after_release):
            with self.assertRaises(KeyboardInterrupt):
                self.run_pass()
        self.now += 60
        self.run_pass()
        self.run_pass()
        self.assertEqual(len(self.rows("inbox_submissions")), 1)
        self.assertEqual(len(self.rows("processing_jobs")), 1)
        self.assertEqual(
            [item["text"] for item in self.bot.receipts], ["Queued in AKB for processing: 1 link."]
        )

    def test_telegram_deletion_and_purge_leave_released_sources(self):
        link = [{"type": "url", "offset": 0, "length": len(URL)}]
        self.bot.updates = [message(1, 1, text=URL + " synthetic held words", entities=link)]
        self.run_pass()
        self.run_pass()
        (row,) = self.rows("telegram_captures")
        code, _ = self.lifecycle("delete", row["message_key"], "--yes")
        self.assertEqual(code, 0)
        self.assertEqual(self.rows("telegram_captures"), [])
        (left,) = self.rows("inbox_submissions")
        self.assertEqual((left["submission_type"], left["runtime_channel"]), ("url", "capture"))
        self.assertEqual((len(self.rows("sources")), len(self.rows("processing_jobs"))), (1, 1))
        code, _ = self.lifecycle("purge", "--yes")
        self.assertEqual(code, 0)
        self.assertEqual((len(self.rows("sources")), len(self.rows("processing_jobs"))), (1, 1))
        self.assertEqual(len(self.rows("inbox_submissions")), 1)

    def captured(self, *links):
        """Send links and one held text through the bot, then process every source."""
        self.cfg = replace(self.cfg, vault=self.root / "vault")
        if not self.cfg.vault.exists():
            initialize(self.cfg.vault)
        self.bot.updates = [message(n, n, text=link) for n, link in enumerate(links, 1)]
        self.bot.updates.append(message(50, 50, text="synthetic held words"))
        self.run_pass()
        self.run_pass()
        return [row["id"] for row in self.rows("sources")]

    def knowledge(self, key):
        """Store synthetic finished knowledge with a frame, a resource and a note."""
        picture = f"visual-{key[-24:]}.png"
        record = finished_record(key, picture)
        job = self.cfg.workspace / "extractions" / key
        job.mkdir(parents=True)
        (job / "knowledge.json").write_text(json.dumps(record), encoding="utf-8")
        for name in ("artifacts", "visuals"):
            folder = self.cfg.workspace / name / key
            folder.mkdir(parents=True)
            (folder / picture).write_bytes(PNG)
        with storage.database(self.cfg.database) as conn:
            notes.refresh(conn, self.cfg, key, vault=True)
            search.update(conn, self.cfg)
            path = notes.note_paths(self.cfg.vault)[key]
        image = self.cfg.vault.joinpath(*notes.ATTACHMENTS, picture)
        self.assertTrue(image.is_file())
        return path, image

    def found(self, word):
        with storage.database(self.cfg.database, readonly=True) as conn:
            return len(retrieval.search(conn, self.cfg, word)["results"])

    def test_remove_takes_only_what_telegram_alone_added(self):
        links = [f"https://example.com/synthetic-{n}" for n in range(4)]
        gone, edited, again, queued = self.captured(*links)
        paths = {key: self.knowledge(key) for key in (gone, edited, again)}
        # The owner edits one note, shows its image in another note and adds a source again.
        note, image = paths[edited]
        note.write_text(note.read_text(encoding="utf-8") + "\nMy words\n", encoding="utf-8")
        with storage.database(self.cfg.database) as conn:
            inbox.submit_url(conn, self.cfg, links[2])
            collection = collections.create(conn, "Synthetic")["id"]
            collections.change_members(conn, collection, [("source", gone)], add=True)
            records.decide(conn, gone, "relevant", "synthetic")
            search.update(conn, self.cfg)
        self.assertEqual(self.found("synthetic"), 3)

        def files():
            return sorted(
                p for p in self.root.rglob("*") if p.is_file() and ".sqlite" not in p.name
            )

        before = files()
        code, preview = self.lifecycle("remove", "--dry-run")
        self.assertEqual((code, files()), (0, before))
        self.assertEqual([i["source_id"] for i in preview["remove"]], [gone, edited, queued])
        self.assertEqual([i["source_id"] for i in preview["keep"]], [again])
        actions = [item["note"] and item["note"]["action"] for item in preview["remove"]]
        self.assertEqual(actions, ["remove", "keep, you edited it", None])
        # Without a terminal and without --yes it lists the removal and changes nothing.
        with redirect_stderr(io.StringIO()) as shown, self.assertRaises(RequestError) as error:
            self.lifecycle("remove")
        self.assertEqual(error.exception.code, "telegram_remove_unconfirmed")
        self.assertIn(gone, shown.getvalue())
        self.assertEqual(files(), before)

        with patch.object(telegram_cli.time, "time", return_value=self.now):
            code, result = self.lifecycle("remove", "--yes")
        self.assertEqual((code, result["removed_sources"]), (0, [gone, edited, queued]))
        self.assertEqual(result["deleted_captures"], 5)
        self.assertEqual([i["source_id"] for i in result["kept_sources"]], [again])
        self.assertEqual([row["id"] for row in self.rows("sources")], [again])
        for table in ("records", "processing_jobs", "inbox_submissions", "visuals"):
            self.assertEqual({row["source_id"] for row in self.rows(table)}, {again}, table)
        for table in ("decisions", "collection_members", "telegram_captures", "search_pending"):
            self.assertEqual(self.rows(table), [], table)
        self.assertEqual(self.found("synthetic"), 1)
        left = {p.name for p in (self.cfg.workspace / "extractions").iterdir()}
        self.assertEqual(left, {again})
        self.assertFalse(paths[gone][0].exists() or paths[gone][1].exists())
        self.assertTrue(note.read_text(encoding="utf-8").endswith("My words\n"))
        self.assertTrue(image.exists() and paths[again][0].exists() and paths[again][1].exists())
        # Nothing is left to remove, and Telegram cannot deliver the same messages again.
        self.assertEqual(self.lifecycle("remove", "--yes")[1]["remove"], [])
        self.bot.updates = [message(60, 1, text=links[0])]
        self.run_pass()
        self.assertEqual(len(self.rows("sources")), 1)

    def test_remove_keeps_exported_sources_and_attached_resources(self):
        link = "https://www.instagram.com/reel/SyNTh01/"
        first, second = self.captured(link, "https://example.com/synthetic-tool")
        with storage.database(self.cfg.database) as conn:
            row = {"timestamp": 1, "label_values": [{"label": "URL", "value": link, "href": link}]}
            storage.save_import(conn, ImportResult([parse_post(row)], []))
            stamp = storage.now()
            for key, verified in (("res-mine", "verified"), ("res-found", "unverified")):
                conn.execute(
                    "INSERT INTO resources(id, type, name, availability, verification, created_at, "
                    "updated_at) VALUES (?, 'tool', ?, 'missing', ?, ?, ?)",
                    (key, key, verified, stamp, stamp),
                )
                conn.execute(
                    "INSERT INTO resource_references(resource_id, source_id, access, evidence, "
                    "created_at) VALUES (?, ?, 'comment-dm', '[]', ?)",
                    (key, second, stamp),
                )
            conn.commit()
        code, result = self.lifecycle("remove", "--yes")
        self.assertEqual((code, result["removed_sources"]), (0, [second]))
        self.assertEqual([row["id"] for row in self.rows("sources")], [first])
        self.assertEqual([row["id"] for row in self.rows("resources")], ["res-mine"])
        self.assertEqual(self.rows("resource_references"), [])

    def test_remove_leaves_unsettled_and_blocked_sources_for_a_later_run(self):
        blocked, running = self.captured(URL, URL + "-2")
        path, _ = self.knowledge(blocked)
        with storage.database(self.cfg.database) as conn:
            conn.execute(
                "UPDATE processing_jobs SET state = 'running' WHERE source_id = ?", (running,)
            )
            conn.commit()
        with patch.object(telegram_removal.shutil, "rmtree", side_effect=PermissionError):
            code, result = self.lifecycle("remove", "--yes")
        self.assertEqual((code, result["removed_sources"]), (1, []))
        self.assertEqual({i["source_id"] for i in result["failed_sources"]}, {blocked, running})
        self.assertEqual(len(self.rows("sources")), 2)
        # The next run finishes the one whose files were in use. The uncertain job still waits.
        code, result = self.lifecycle("remove", "--yes")
        self.assertEqual((code, result["removed_sources"]), (1, [blocked]))
        self.assertIn("akb queue reconcile", result["failed_sources"][0]["reason"])
        self.assertFalse(path.exists())

    def test_remove_refuses_without_the_configured_vault(self):
        self.captured(URL)
        self.cfg = replace(self.cfg, vault=self.root / "unplugged")
        with self.assertRaises(RequestError) as error:
            self.lifecycle("remove", "--yes")
        self.assertEqual(error.exception.code, "vault_unavailable")
        self.assertEqual(len(self.rows("sources")), 1)

    def test_lifecycle_cli_entry_points_work_offline_and_refuse_unknown_keys(self):
        self.bot.updates = [message(1, 1, text="synthetic lifecycle fixture")]
        self.run_pass()
        token_account = credentials.account(self.cfg.workspace, provider="telegram")
        self.store.values[token_account] = TOKEN
        key_account = credentials.key_account(workspace_id(self.cfg))
        with patch.object(telegram_api, "HTTPSConnection", side_effect=AssertionError("network")):
            self.assertEqual(
                self.lifecycle("notice", "--json")[1]["notice"], telegram_privacy.NOTICE
            )
            code, listed = self.lifecycle("list", "--json")
            self.assertEqual(code, 0)
            self.assertNotIn("synthetic lifecycle fixture", json.dumps(listed))
            with self.assertRaises(RequestError) as error:
                self.lifecycle("delete", "0" * 64, "--yes")
            self.assertEqual(error.exception.code, "not_found")
            with self.assertRaises(RequestError):
                self.lifecycle("delete", "not-a-key", "--yes")
            with (
                redirect_stderr(io.StringIO()) as warning,
                self.assertRaises(RequestError) as error,
            ):
                self.lifecycle("purge")
            self.assertEqual(error.exception.code, "telegram_purge_unconfirmed")
            self.assertIn("same workspace identity", warning.getvalue())
            code, result = self.lifecycle("disconnect")
            self.assertEqual((result["consented"], result["encryption_key_kept"]), (False, True))
            self.assertNotIn(token_account, self.store.values)
            self.assertIn(key_account, self.store.values)
            code, result = self.lifecycle("delete", listed["captures"][0]["capture_key"], "--yes")
            self.assertEqual((code, result["deleted_captures"]), (0, 1))
            self.assertEqual(
                self.lifecycle("consent", "--accept-policy", telegram_privacy.NOTICE)[0], 0
            )
            self.assertTrue(telegram_cli.status(self.cfg)["consented"])
            code, result = self.lifecycle("purge", "--yes")
            self.assertEqual((code, result["token_removed"], result["key_erased"]), (0, True, True))
            self.assertIn("Recovery exports", result["warning"])
        self.assertNotIn(key_account, self.store.values)
        self.assertFalse(telegram_cli.status(self.cfg)["consented"])
        self.assertFalse(self.rows("inbox_submissions"))
        self.assertFalse(self.rows("telegram_link"))

    def test_expire_does_not_create_a_workspace_database(self):
        self.cfg = replace(self.cfg, workspace=self.root / "absent")
        code, result = self.lifecycle("expire")
        self.assertEqual((code, result["deleted_captures"]), (0, 0))
        self.assertFalse(self.cfg.database.exists())

    def test_lifecycle_commands_report_a_pass_that_outlasts_the_wait(self):
        with patch.object(telegram_cli, "LOCK_WAIT_SECONDS", 0), telegram_cli._lock(self.cfg):
            for action in (
                lambda: telegram_cli._disconnect(self.cfg),
                lambda: self.lifecycle("purge", "--yes"),
                lambda: self.lifecycle("expire"),
                lambda: self.lifecycle("key", "init"),
            ):
                with self.assertRaises(LockBusy):
                    action()
        self.assertTrue(telegram_cli.status(self.cfg)["consented"])

    def test_lifecycle_commands_wait_for_a_long_poll_to_finish(self):
        import threading

        held, release = threading.Event(), threading.Event()

        def receiver():
            with telegram_cli._lock(self.cfg, wait=0):
                held.set()
                release.wait(5)

        thread = threading.Thread(target=receiver)
        thread.start()
        self.addCleanup(thread.join)
        held.wait(5)
        threading.Timer(0.5, release.set).start()
        code, _ = self.lifecycle("expire")
        self.assertEqual(code, 0)
        # The receiver never waits: it reports busy and retries on its next pass.
        with telegram_cli._lock(self.cfg), self.assertRaises(LockBusy):
            with telegram_cli._lock(self.cfg, wait=0):
                pass

    def test_retention_applies_while_consent_is_withdrawn(self):
        self.bot.updates = [message(1, 1, text="synthetic retained fixture")]
        self.run_pass()
        telegram_cli._disconnect(self.cfg)
        clock = lambda: NOW + telegram_privacy.RETENTION_SECONDS + 3600  # noqa: E731
        with (
            patch.object(self, "cfg", replace(self.cfg, telegram_enabled=True)),
            patch.object(credentials, "load_telegram", side_effect=AssertionError("token read")),
            self.assertRaises(RequestError) as error,
        ):
            telegram_cli.run_sync(self.cfg, clock=clock)
        self.assertEqual(error.exception.code, "telegram_consent_required")
        self.assertFalse(self.rows("inbox_submissions"))
        self.assertFalse(self.rows("telegram_captures"))

    def test_held_files_are_refused_by_image_attachment(self):
        self.bot.updates = [message(1, 1, document=document())]
        self.run_pass()
        held = self.cfg.workspace / self.rows("inbox_submissions")[0]["staged_path"]
        from akb import ingestion

        with storage.database(self.cfg.database) as conn:
            with self.assertRaises(RequestError) as error:
                ingestion.attach_source_images(conn, self.cfg, "manual-" + "0" * 24, [held])
        self.assertEqual(error.exception.code, "telegram_compliance_hold")

    def test_owner_show_decrypts_one_part(self):
        self.bot.updates = [message(1, 1, document=document())]
        self.run_pass()
        (row,) = self.rows("inbox_submissions")
        out = io.BytesIO()
        self.assertEqual(telegram_cli._show(self.cfg, row["id"], out), len(PNG))
        self.assertEqual(out.getvalue(), PNG)
        with self.assertRaises(RequestError):
            telegram_cli._show(self.cfg, "sub-" + "0" * 24, io.BytesIO())

    def test_show_writes_exact_bytes_to_a_new_file_only(self):
        from argparse import Namespace

        self.bot.updates = [message(1, 1, document=document())]
        self.run_pass()
        (row,) = self.rows("inbox_submissions")

        def show(submission, target):
            args = Namespace(
                telegram_action="show", submission_id=submission, output=target, json=True
            )
            with redirect_stdout(io.StringIO()):
                return telegram_cli.telegram_command(self.cfg, args)

        target = self.root / "shown.png"
        self.assertEqual(show(row["id"], target), 0)
        self.assertEqual(target.read_bytes(), PNG)
        # An existing file is never overwritten.
        with self.assertRaises(RequestError):
            show(row["id"], target)
        self.assertEqual(target.read_bytes(), PNG)
        # A failed decryption leaves no partial file behind.
        missing = self.root / "missing.png"
        with self.assertRaises(RequestError):
            show("sub-" + "0" * 24, missing)
        self.assertFalse(missing.exists())

    def test_pair_and_sync_with_mock_store_and_api(self):
        old_label = credentials.account(self.cfg.workspace, provider="discord")
        self.store.values[old_label] = "keep Discord unchanged"
        key_account = credentials.key_account(workspace_id(self.cfg))
        self.bot.updates = [message(1, 1, text="note")]
        with (
            patch.object(credentials, "prompt_token", return_value=self.client.token),
            patch.object(self, "cfg", replace(self.cfg, telegram_enabled=True)),
            patch.object(telegram_api, "live_request", self.bot.request),
        ):
            self.assertEqual(telegram_cli._setup(self.cfg, True), {"paired": True})
            self.assertEqual(telegram_cli.run_sync(self.cfg)["received"], 1)
            self.assertEqual(
                self.store.values[credentials.account(self.cfg.workspace, provider="telegram")],
                TOKEN,
            )
            telegram_cli._disconnect(self.cfg)
            self.assertEqual(set(self.store.values), {old_label, key_account})
        self.assertNotIn(TOKEN, json.dumps(telegram_cli.status(self.cfg)))

    def test_monitor_continues_local_capture_with_a_stalled_remote_pass(self):
        incoming = self.root / "capture"
        incoming.mkdir()
        cfg = replace(self.cfg, capture=CaptureConfig(incoming), telegram_enabled=True)
        stop, started, finished = queue_watch.StopRequest(), threading.Event(), threading.Event()
        clock = Clock()

        def remote(_config, *, clock, stopping):
            started.set()
            self.assertTrue(stop.stop.wait(5))
            self.assertTrue(stopping())
            finished.set()
            return {}

        def wait(seconds):
            self.assertTrue(started.wait(5))
            if not list(incoming.iterdir()):
                capture.create(cfg, incoming, text="local note")
            clock.wait(seconds)

        def emit(event):
            if event["state"] == "captured":
                self.assertFalse(finished.is_set())
                stop.request()

        with (
            patch.object(telegram_cli, "run_sync", side_effect=remote),
        ):
            queue_watch.watch(
                cfg,
                stop=stop,
                wait=wait,
                utcnow=clock.now,
                monotonic=clock.monotonic,
                on_event=emit,
                max_runtime_seconds=20,
            )
        self.assertTrue(finished.is_set())
        self.assertEqual(len(self.rows("inbox_submissions")), 1)
        self.assertEqual(self.rows("inbox_submissions")[0]["runtime_channel"], "capture")


class ShareSheetMessageTests(unittest.TestCase):
    """Messages shaped like those that phone share sheets send, without encryption or a bot."""

    def parts(self, text, *spans):
        encoded = len(text.encode("utf-16-le")) // 2
        entities = []
        for found in spans:
            start = len(text[: text.index(found)].encode("utf-16-le")) // 2
            entities.append({"type": "url", "offset": start, "length": len(found)})
        self.assertLessEqual(max([0, *(e["offset"] for e in entities)]), encoded)
        return sync.parts_for(message(1, 1, text=text, entities=entities), OWNER, TOKEN)[2]

    def test_a_link_alone_or_with_only_spacing_holds_no_text(self):
        reel = "https://www.instagram.com/reel/AbC_123/?igsh=synthetic"
        self.assertEqual(self.parts(f"  {reel}\n"), [{"kind": "url", "text": reel}])
        tiktok = "https://vm.tiktok.com/ZM8abcXYZ/"
        self.assertEqual(
            self.parts(f"{reel}\n\n{tiktok} ", reel, tiktok),
            [{"kind": "url", "text": reel}, {"kind": "url", "text": tiktok}],
        )

    def test_words_around_a_shared_link_stay_held_as_text(self):
        text = "🌱 Synthetic caption from a share sheet https://vm.tiktok.com/ZM8abcXYZ/"
        found = self.parts(text, "https://vm.tiktok.com/ZM8abcXYZ/")
        self.assertEqual(found[0], {"kind": "url", "text": "https://vm.tiktok.com/ZM8abcXYZ/"})
        self.assertEqual(found[1], {"kind": "text", "text": text})

    def test_a_link_without_its_scheme_is_completed(self):
        text = "instagram.com/reel/AbC_123/"
        self.assertEqual(
            self.parts(text, text), [{"kind": "url", "text": "https://instagram.com/reel/AbC_123/"}]
        )
        # Something Telegram marks as a link but that is no web address stays text.
        self.assertEqual(self.parts("ftp://x", "ftp://x"), [{"kind": "text", "text": "ftp://x"}])


class ActivationTests(unittest.TestCase):
    """telegram.enabled stays off by default; identify finds the owner's numeric user ID."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cfg = _cfg(Path(folder.name).resolve())

    def test_telegram_is_off_by_default_and_only_the_owner_can_turn_it_on(self):
        from akb import config_schema

        self.assertFalse(self.cfg.telegram_enabled)
        setting = config_schema.SETTINGS["telegram.enabled"]
        self.assertIs(setting.default, False)
        # Sensitive settings with external access are refused to agents.
        self.assertTrue(setting.sensitive and setting.external_access)

    def test_identify_returns_private_sender_ids_only_and_confirms_nothing(self):
        bot = Bot()
        group = message(3, 12, text="group")
        group["message"]["chat"] = {"id": -5, "type": "group"}
        group["message"]["from"] = {"id": 444, "is_bot": False}
        odd = message(4, 13, text="odd")
        odd["message"]["from"] = "not an object"
        bot.updates = [message(1, 10, text="hello"), message(2, 11, text="again"), group, odd]
        with (
            patch.object(self, "cfg", replace(self.cfg, telegram_enabled=True)),
            patch.object(telegram_api, "live_request", bot.request),
            patch.object(credentials, "prompt_token", return_value=credentials.Secret(TOKEN)),
        ):
            found = telegram_cli.identify(self.cfg, False)
        self.assertEqual(found, {"user_ids": [OWNER]})
        self.assertNotIn("hello", json.dumps(found))
        # No offset is sent, so Telegram keeps every update pending for the real receiver.
        self.assertEqual((bot.calls, bot.offsets), (["getUpdates"], [None]))

    def test_identify_waits_for_a_running_pass_instead_of_competing(self):
        bot = Bot()
        with (
            patch.object(self, "cfg", replace(self.cfg, telegram_enabled=True)),
            patch.object(telegram_api, "live_request", bot.request),
            patch.object(credentials, "prompt_token", return_value=credentials.Secret(TOKEN)),
            patch.object(telegram_cli, "LOCK_WAIT_SECONDS", 0),
            telegram_cli._lock(self.cfg),
            self.assertRaises(LockBusy),
        ):
            telegram_cli.identify(self.cfg, False)
        self.assertEqual(bot.calls, [])

    def test_identify_stays_closed_without_the_gate(self):
        with (
            patch.object(self, "cfg", replace(self.cfg, telegram_enabled=False)),
            patch.object(credentials, "prompt_token", side_effect=AssertionError("prompted")),
        ):
            with self.assertRaises(RequestError) as caught:
                telegram_cli.identify(self.cfg, False)
        self.assertEqual(caught.exception.code, "telegram_disabled")


class TelegramMonitorTests(unittest.TestCase):
    """Monitor gating and pacing of remote passes. Needs no encryption library."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.incoming = self.root / "capture"
        self.incoming.mkdir()
        self.cfg = replace(
            _cfg(self.root), telegram_user_id=str(OWNER), capture=CaptureConfig(self.incoming)
        )

    def test_closed_gate_runs_no_remote_pass_and_reads_no_credential(self):
        capture.create(self.cfg, self.incoming, url="https://example.org/local")
        stop, clock = queue_watch.StopRequest(), Clock()
        refused = AssertionError("remote pass or credential read")
        with (
            patch.object(self, "cfg", replace(self.cfg, telegram_enabled=False)),
            patch.object(telegram_cli, "run_sync", side_effect=refused),
            patch.object(credentials, "system_store", side_effect=refused),
        ):
            queue_watch.watch(self.cfg, stop=stop, utcnow=clock.now, wait=lambda _: stop.request())
        self.assertFalse(list(self.incoming.iterdir()))
        with storage.database(self.cfg.database, readonly=True) as conn:
            count = conn.execute("SELECT count(*) FROM inbox_submissions").fetchone()[0]
        self.assertEqual(count, 1)

    def test_receipts_keep_flowing_while_a_job_is_processed(self):
        # A long job runs in the monitor loop. Telegram passes continue on their own thread.
        passes, release = [], threading.Event()
        stop = queue_watch.StopRequest()

        def remote(_config, *, clock, stopping):
            passes.append(1)
            if len(passes) == 3:
                release.set()
            return {"received": 0, "states": {}, "reason_code": ""}

        def long_job(*_args, **_kwargs):
            # The job only finishes after three Telegram passes have run beside it.
            self.assertTrue(release.wait(10))
            stop.request()
            return {"results": []}

        with storage.database(self.cfg.database) as conn:
            inbox.submit_text(conn, self.cfg, "synthetic queued work")
        with (
            patch.object(self, "cfg", replace(self.cfg, telegram_enabled=True)),
            patch.object(telegram_cli, "run_sync", side_effect=remote),
            patch.object(queue_watch.queue_worker, "run_queue", side_effect=long_job),
        ):
            queue_watch.watch(self.cfg, stop=stop, max_runtime_seconds=30)
        self.assertGreaterEqual(len(passes), 3)

    def test_disabling_telegram_stops_remote_polling_during_a_job(self):
        config_file = self.root / "config.toml"
        config_file.write_text(
            f'[paths]\nworkspace = "{self.cfg.workspace.as_posix()}"\n'
            f'[telegram]\nenabled = true\nuser_id = "{OWNER}"\n',
            encoding="utf-8",
        )
        config = load_config(config_file, environ={})
        with storage.database(config.database) as conn:
            inbox.submit_text(conn, config, "synthetic queued work")
        entered, saved, checked = threading.Event(), threading.Event(), threading.Event()
        stop = queue_watch.StopRequest()

        def reload_config():
            current = load_config(config_file, environ={})
            if not current.telegram_enabled:
                checked.set()
            return current

        def remote(_config, *, clock, stopping):
            if entered.is_set():
                # Release the job so an unexpected second poll fails the assertion below.
                checked.set()
            else:
                entered.set()
                self.assertTrue(saved.wait(10))
            return {"received": 0, "states": {}, "reason_code": ""}

        def long_job(*_args, **_kwargs):
            try:
                self.assertTrue(entered.wait(10))
                setup_service.apply_setup_plan(config_file, updates={"telegram.enabled": False})
            finally:
                saved.set()
            self.assertTrue(checked.wait(10))
            stop.request()
            return {"results": []}

        with (
            patch.object(telegram_cli, "POLL_SECONDS", 0.05),
            patch.object(telegram_cli, "run_sync", side_effect=remote) as poll,
            patch.object(queue_watch.queue_worker, "run_queue", side_effect=long_job),
        ):
            result = queue_watch.watch(config, reload_config=reload_config, stop=stop)
        self.assertEqual(result["stop_reason"], "stop_requested")
        poll.assert_called_once()
        self.assertFalse(load_config(config_file, environ={}).telegram_enabled)

    def test_busy_and_failing_passes_are_reported_and_paced(self):
        outcomes = [
            LockBusy("busy"),
            RequestError("Unavailable.", "service_unavailable"),
            RequestError("Unavailable.", "service_unavailable"),
        ]
        stop, clock, events = queue_watch.StopRequest(), Clock(), []

        def remote(_config, *, clock, stopping):
            raise outcomes.pop(0) if outcomes else AssertionError("too many passes")

        def report(event):
            events.append(event)
            if len([e for e in events if e["state"] == "telegram_checked"]) == 3:
                stop.request()

        with (
            patch.object(self, "cfg", replace(self.cfg, telegram_enabled=True)),
            patch.object(telegram_cli, "run_sync", side_effect=remote),
        ):
            result = queue_watch.watch(
                self.cfg,
                stop=stop,
                monotonic=clock.monotonic,
                utcnow=clock.now,
                wait=lambda seconds: (threading.Event().wait(0.01), clock.wait(seconds)),
                on_event=report,
                # Passes pace themselves in real time on their own thread; the fake clock runs ahead.
                max_runtime_seconds=100_000,
            )
        self.assertEqual(result["stop_reason"], "stop_requested")
        checks = [e["telegram"]["reason_code"] for e in events if e["state"] == "telegram_checked"]
        self.assertEqual(checks, ["telegram_busy", "service_unavailable", "service_unavailable"])
        self.assertGreaterEqual(clock.monotonic(), 2 * telegram_cli.POLL_SECONDS)
        self.assertFalse(queue_watch.monitor_status(self.cfg.workspace)["active"])


class FailClosedWithoutLibraryTests(unittest.TestCase):
    """Runs with or without the optional package by simulating its absence."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.cfg = replace(_cfg(self.root), telegram_user_id=str(OWNER))
        missing = patch.object(
            telegram_crypto,
            "_library",
            side_effect=RequestError("missing", "telegram_encryption_unavailable"),
        )
        missing.start()
        self.addCleanup(missing.stop)
        with storage.database(self.cfg.database) as conn:
            telegram_privacy.accept(conn, OWNER, telegram_privacy.NOTICE, NOW - 1)
            inbox.submit_text(conn, self.cfg, "synthetic local capture")

    def test_capture_fails_closed_and_lifecycle_still_works(self):
        with (
            patch.object(self, "cfg", replace(self.cfg, telegram_enabled=True)),
            patch.object(credentials, "system_store", side_effect=AssertionError("store")),
            patch.object(telegram_api, "HTTPSConnection", side_effect=AssertionError("network")),
        ):
            for action in (
                lambda: telegram_cli.run_sync(self.cfg),
                lambda: telegram_cli._setup(self.cfg, True),
            ):
                with self.assertRaises(RequestError) as error:
                    action()
                self.assertEqual(error.exception.code, "telegram_encryption_unavailable")
            with storage.database(self.cfg.database) as conn:
                with self.assertRaises(RequestError):
                    telegram_privacy.init_key(conn, NOW)
                self.assertEqual(
                    telegram_privacy.maintain(conn, self.cfg, NOW)["deleted_captures"], 0
                )
            status = telegram_cli.status(self.cfg)
        self.assertFalse(status["encryption"]["library"])
        with storage.database(self.cfg.database, readonly=True) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM processing_jobs").fetchone()[0], 1)


class TelegramMigrationTests(unittest.TestCase):
    def legacy_workspace(self, path, version):
        """Create a synthetic schema 9 or 10 workspace holding plaintext Telegram state."""
        patches = [
            patch.object(storage, "TELEGRAM_ENCRYPTED_SCHEMA", ""),
            patch.object(storage, "AGENT_EXECUTION_SCHEMA", ""),
            patch.object(storage, "REQUEST_LEDGER_SCHEMA", ""),
        ]
        if version == 9:
            patches.append(patch.object(storage, "TELEGRAM_LIFECYCLE_SCHEMA", ""))
        for item in patches:
            item.start()
        try:
            with storage.database(path) as conn, conn:
                conn.execute(
                    "INSERT INTO telegram_connection(slot,bot_id,user_id,next_offset) "
                    "VALUES (1,?,?,43)",
                    (BOT, OWNER),
                )
                conn.execute(
                    """INSERT INTO telegram_messages
                       (bot_id,user_id,message_id,sent_at,parts,state)
                       VALUES (?,?,?,?,?,'pending')""",
                    (BOT, OWNER, 1, NOW, '[{"kind":"text","text":"synthetic"}]'),
                )
                conn.execute("INSERT INTO sources(id,payload) VALUES ('synthetic', '{}')")
        finally:
            for item in patches:
                item.stop()

    def test_schema_nine_upgrade_is_atomic_and_does_not_inherit_consent(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder).resolve() / "state.sqlite3"
            self.legacy_workspace(path, 9)
            broken = storage.TELEGRAM_LIFECYCLE_SCHEMA.replace(
                "PRAGMA user_version = 10;", "SELECT nonexistent();"
            )
            with patch.object(storage, "TELEGRAM_LIFECYCLE_SCHEMA", broken):
                with self.assertRaises(sqlite3.Error), storage.database(path):
                    self.fail("Unexpected upgrade success")
            with storage.database(path, readonly=True) as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 9)
                self.assertFalse(telegram_privacy.consented(conn, OWNER))
                tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema")}
                self.assertTrue(storage.TELEGRAM_LIFECYCLE_TABLES.isdisjoint(tables))
            with storage.database(path) as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], storage.VERSION)
                self.assertEqual(
                    conn.execute("SELECT next_offset FROM telegram_connection").fetchone()[0], 43
                )
                self.assertFalse(telegram_privacy.consented(conn, OWNER))

    def test_schema_ten_upgrade_is_atomic_preserves_data_and_blocks_plaintext(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            cfg = replace(_cfg(root), telegram_user_id=str(OWNER))
            cfg.workspace.mkdir(parents=True, exist_ok=True)
            self.legacy_workspace(cfg.database, 10)
            broken = storage.TELEGRAM_ENCRYPTED_SCHEMA.replace(
                "PRAGMA user_version = 11;", "SELECT nonexistent();"
            )
            with patch.object(storage, "TELEGRAM_ENCRYPTED_SCHEMA", broken):
                with self.assertRaises(sqlite3.Error), storage.database(cfg.database):
                    self.fail("Unexpected upgrade success")
            with storage.database(cfg.database, readonly=True) as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 10)
                names = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema")}
                self.assertTrue(storage.TELEGRAM_ENCRYPTED_TABLES.isdisjoint(names))
            with storage.database(cfg.database) as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], storage.VERSION)
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM telegram_messages").fetchone()[0], 1
                )
                self.assertEqual(conn.execute("SELECT id FROM sources").fetchone()[0], "synthetic")
                self.assertTrue(telegram_privacy.legacy_plaintext(conn, cfg))
                with self.assertRaises(RequestError) as error:
                    telegram_privacy.require_encrypted_ready(conn, cfg)
                self.assertEqual(error.exception.code, "telegram_plaintext_present")
            self.assertTrue(telegram_cli.status(cfg)["plaintext_legacy"])
            with storage.database(cfg.database) as conn:
                result = telegram_privacy.maintain(conn, cfg, NOW, purge=True)
                self.assertEqual(result["deleted_captures"], 1)
                self.assertFalse(telegram_privacy.legacy_plaintext(conn, cfg))
                self.assertEqual(conn.execute("SELECT id FROM sources").fetchone()[0], "synthetic")

    def test_plaintext_held_file_alone_blocks_capture(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = replace(_cfg(Path(folder).resolve()), telegram_user_id=str(OWNER))
            held = cfg.workspace / "inbox" / "telegram-held"
            held.mkdir(parents=True)
            with storage.database(cfg.database) as conn:
                self.assertFalse(telegram_privacy.legacy_plaintext(conn, cfg))
                (held / ("sub-" + "a" * 24 + ".png")).write_bytes(PNG)
                self.assertTrue(telegram_privacy.legacy_plaintext(conn, cfg))

    def test_additive_upgrade_and_rollback_from_schema_eight(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder).resolve() / "state.sqlite3"
            with closing(sqlite3.connect(path)) as old, old:
                old.executescript(
                    storage.SCHEMA
                    + storage.KNOWLEDGE_SCHEMA
                    + storage.SEARCH_SCHEMA
                    + storage.ORGANIZATION_SCHEMA
                    + storage.QUEUE_SCHEMA
                    + storage.CHECKPOINT_SCHEMA
                    + storage.SCHEDULER_SCHEMA
                    + storage.REMOTE_SCHEMA
                )
                old.execute("INSERT INTO sources(id,payload) VALUES ('synthetic', '{}')")
                old.execute(
                    "INSERT INTO remote_channels(channel_id,setup_id,start_id,cursor_id,senders,created_at) VALUES (1,2,2,2,'[]','synthetic')"
                )
            with storage.database(path, readonly=True) as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 8)
            broken = storage.TELEGRAM_SCHEMA.replace(
                "PRAGMA user_version = 9;", "SELECT nonexistent();"
            )
            with patch.object(storage, "TELEGRAM_SCHEMA", broken), self.assertRaises(sqlite3.Error):
                with storage.database(path):
                    self.fail("Unexpected upgrade success")
            with storage.database(path, readonly=True) as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 8)
                names = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema")}
                self.assertTrue(storage.TELEGRAM_TABLES.isdisjoint(names))
            with storage.database(path) as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], storage.VERSION)
                self.assertEqual(
                    conn.execute("SELECT channel_id FROM remote_channels").fetchone()[0], 1
                )
                self.assertEqual(conn.execute("SELECT id FROM sources").fetchone()[0], "synthetic")
                self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
