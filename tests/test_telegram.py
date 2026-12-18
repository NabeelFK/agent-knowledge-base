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

from akb import capture, cli, credentials, inbox, queue_watch, storage, telegram_api, telegram_cli
from akb import telegram_sync as sync
from akb.agent_operations import scoped_config
from akb.config import CaptureConfig
from akb.errors import RequestError
from akb.queue_service import redact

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


class TelegramTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.cfg = replace(_cfg(self.root), telegram_user_id=str(OWNER))
        self.bot = Bot()
        self.now = NOW
        self.client = telegram_api.Client(credentials.parse_telegram_token(TOKEN), self.bot.request)
        with storage.database(self.cfg.database) as conn:
            sync.bind(conn, BOT, OWNER)

    def run_pass(self):
        with storage.database(self.cfg.database) as conn:
            return sync.synchronize(
                conn, self.cfg, self.client, clock=lambda: self.now, stopping=lambda: False
            )

    def rows(self, table):
        with storage.database(self.cfg.database, readonly=True) as conn:
            return [dict(row) for row in conn.execute(f"SELECT * FROM {table}")]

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
        self.assertEqual(self.rows("telegram_connection")[0]["next_offset"], 17)
        self.assertEqual(self.bot.receipts, [])
        self.assertEqual(self.rows("sources"), [])
        self.assertEqual(self.rows("processing_jobs"), [])
        with storage.database(self.cfg.database, readonly=True) as conn:
            entries = inbox.list_submissions(conn)["submissions"]
        self.assertEqual({row["submission_type"] for row in entries}, {"url", "text"})
        self.assertEqual(len(entries), 3)
        for row in entries:
            self.assertEqual(row["registration_outcome"], "telegram_compliance_hold")
            self.assertEqual(row["original_ref"], "")
            self.assertTrue(inbox.verify_staged_file(self.cfg, row)["verified"])
        self.assertNotIn("fixture", json.dumps(self.rows("telegram_messages")))
        self.bot.inspect_receipt = lambda: self.assertEqual(len(self.rows("inbox_submissions")), 3)
        self.assertEqual(self.run_pass()["states"], {"sent": 2})
        self.assertEqual(self.bot.offsets, [None, 17])
        self.assertTrue(all(item["chat_id"] == OWNER for item in self.bot.receipts))
        self.assertTrue(all("Processing is on hold" in item["text"] for item in self.bot.receipts))

    def test_replay_and_smaller_offset_after_inactivity(self):
        self.bot.updates = [message(450, 1, text="note")]
        self.run_pass()
        self.now += 8 * 86400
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
        self.assertIsNone(self.rows("telegram_connection")[0]["next_offset"])
        self.assertEqual(self.rows("telegram_messages"), [])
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
        self.assertEqual(self.rows("telegram_connection")[0]["next_offset"], 3)
        self.assertEqual(self.run_pass()["received"], 3)
        self.assertEqual(self.bot.offsets[-1], 3)

    def test_file_rate_limit_preserves_pending_capture_and_longer_delay(self):
        self.bot.updates = [message(1, 1, document=document())]
        self.bot.errors["file"] = Response(
            429, {"ok": False, "parameters": {"retry_after": 95}}, {"Retry-After": "60"}
        )
        self.assertEqual(self.run_pass()["reason_code"], "telegram_rate_limited")
        self.assertEqual(self.rows("telegram_connection")[0]["eligible_at"], self.now + 95)
        self.assertEqual(self.rows("inbox_submissions"), [])
        self.assertFalse(self.bot.receipts)
        self.now += 95
        self.assertEqual(self.run_pass()["states"], {"receipt": 1})

    def test_image_metadata_with_another_bot_token_is_not_staged(self):
        other = str(BOT + 1) + ":" + "synthetic_" * 4
        self.bot.file = PNG + other.encode()
        self.bot.updates = [message(1, 1, document=document(size=len(self.bot.file)))]
        self.assertEqual(self.run_pass()["states"], {"failed": 1})
        self.assertEqual(self.rows("telegram_messages")[0]["reason"], "telegram_capture_credential")
        self.assertEqual(self.rows("inbox_submissions"), [])
        self.assertFalse((self.cfg.workspace / "inbox" / "staged").exists())
        self.assertFalse(self.bot.receipts)

    def test_failed_batch_transaction_leaves_messages_unconfirmed(self):
        self.bot.updates = [message(10, 1, text="note"), message(11, 2, text="second")]
        first = sync.parts_for(self.bot.updates[0], OWNER, TOKEN)
        with patch.object(sync, "parts_for", side_effect=[first, KeyboardInterrupt]):
            with self.assertRaises(KeyboardInterrupt):
                self.run_pass()
        self.assertEqual(self.rows("telegram_messages"), [])
        self.assertIsNone(self.rows("telegram_connection")[0]["next_offset"])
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
        self.assertEqual((self.cfg.workspace / row["staged_path"]).read_bytes(), PNG)

    def test_crash_after_inbox_commit_cannot_duplicate_inbox_or_early_receipt(self):
        self.bot.updates = [message(1, 1, document=document()), message(2, 2, text="note")]
        accept = inbox.hold_telegram

        def committed(*args):
            accept(*args)
            raise KeyboardInterrupt

        for _ in range(2):
            with patch.object(inbox, "hold_telegram", side_effect=committed):
                with self.assertRaises(KeyboardInterrupt):
                    self.run_pass()
        self.assertEqual(len(self.rows("inbox_submissions")), 2)
        self.assertFalse(self.bot.receipts)
        self.run_pass()
        self.run_pass()
        self.assertEqual(len(self.rows("inbox_submissions")), 2)
        self.assertEqual(self.bot.calls.count("file"), 1)
        self.assertEqual(len(self.bot.receipts), 2)

    def test_partial_failure_keeps_accepted_caption_without_a_receipt(self):
        self.bot.updates = [
            message(1, 1, caption="keep this", document=document("../bad.png")),
            message(2, 2, document=document("broken.png")),
        ]
        self.bot.file_path = "documents/../image.png"
        self.assertEqual(self.run_pass()["states"], {"failed": 2})
        self.assertEqual(len(self.rows("inbox_submissions")), 1)
        self.assertNotIn("file", self.bot.calls)
        self.assertFalse(self.bot.receipts)
        self.assertEqual(
            {r["reason"] for r in self.rows("telegram_messages")},
            {"invalid_attachment", "attachment_unsafe_url"},
        )

    def test_attachment_partial_response_retries_with_fresh_file_path(self):
        self.bot.updates = [
            message(1, 1, document=document(), caption="keep"),
            message(2, 2, text="independent"),
        ]
        self.bot.errors["file"] = Response(200, PNG[:3], {"Content-Length": str(len(PNG))})
        self.assertEqual(self.run_pass()["states"], {"pending": 1, "receipt": 1})
        self.assertEqual(len(self.rows("inbox_submissions")), 2)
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
        self.assertEqual(self.rows("telegram_messages")[0]["attempts"], 0)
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
        self.assertEqual(len(self.rows("processing_jobs")), 1)
        self.assertNotEqual(rows[0]["runtime_channel"], rows[1]["runtime_channel"])

    def test_ambiguous_receipt_failure_retries_without_reaccepting(self):
        self.bot.updates = [message(1, 1, text="note")]
        self.run_pass()
        for attempt in range(sync.MAX_ATTEMPTS):
            self.bot.errors["sendMessage"] = ConnectionError(TOKEN)
            self.run_pass()
            self.now += 300
        self.assertEqual(self.run_pass()["states"], {"receipt_failed": 1})
        self.assertEqual(self.bot.calls.count("sendMessage"), sync.MAX_ATTEMPTS)
        self.assertEqual(len(self.rows("inbox_submissions")), 1)
        self.assertNotIn(TOKEN, json.dumps(self.rows("telegram_messages")))

    def test_redirects_limits_and_tokens_never_reach_inbox_or_diagnostics(self):
        self.bot.updates = [
            message(1, 1, document=document(size=21_000_000)),
            message(2, 2, document=document()),
            message(3, 3, text=TOKEN),
        ]
        self.bot.errors["file"] = Response(302, b"", {"Location": "https://example.com/" + TOKEN})
        self.assertEqual(self.run_pass()["states"], {"failed": 3})
        self.assertFalse(self.rows("inbox_submissions"))
        self.assertNotIn(TOKEN, json.dumps(self.rows("telegram_messages")))
        self.assertNotIn(TOKEN, redact(f"https://api.telegram.org/file/bot{TOKEN}/example"))
        self.assertNotIn(TOKEN.replace(":", "%3A"), redact(TOKEN.replace(":", "%3A")))

    def test_gated_cli_uses_no_credentials_or_network(self):
        self.assertTrue(scoped_config("telegram.user_id"))
        with (
            patch.object(credentials, "system_store", side_effect=AssertionError("secret store")),
            patch.object(telegram_api, "HTTPSConnection", side_effect=AssertionError("network")),
        ):
            self.assertFalse(telegram_cli.status(self.cfg)["available"])
            for operation in ("setup", "sync", "disconnect"):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = cli.main(["telegram", operation, "--json"])
                self.assertNotEqual(code, 0)
                self.assertIn("telegram_not_released", out.getvalue() + err.getvalue())
            with self.assertRaises(RequestError), telegram_api.live_request("GET", "/", None):
                self.fail("live request unexpectedly entered")

    def test_pair_and_sync_with_mock_store_and_api(self):
        values = {}

        class Store:
            read = staticmethod(values.get)
            delete = staticmethod(values.pop)

            def write(self, label, token):
                values[label] = token

        old_label = credentials.account(self.cfg.workspace)
        values[old_label] = "keep Discord unchanged"
        self.bot.updates = [message(1, 1, text="note")]
        with (
            patch.object(credentials, "system_store", return_value=Store()),
            patch.object(credentials, "prompt_token", return_value=self.client.token),
            patch.object(telegram_api, "RELEASED", True),
            patch.object(telegram_api, "live_request", self.bot.request),
        ):
            self.assertEqual(telegram_cli._setup(self.cfg, True), {"paired": True})
            self.assertEqual(telegram_cli.run_sync(self.cfg)["received"], 1)
            self.assertEqual(
                values[credentials.account(self.cfg.workspace, provider="telegram")], TOKEN
            )
            telegram_cli._disconnect(self.cfg)
            self.assertEqual(values, {old_label: "keep Discord unchanged"})
        self.assertNotIn(TOKEN, json.dumps(telegram_cli.status(self.cfg)))

    def test_monitor_continues_local_capture_with_a_stalled_remote_pass(self):
        incoming = self.root / "capture"
        incoming.mkdir()
        cfg = replace(self.cfg, capture=CaptureConfig(incoming))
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
            patch.object(telegram_api, "RELEASED", True),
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


class TelegramMigrationTests(unittest.TestCase):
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
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 9)
                self.assertEqual(
                    conn.execute("SELECT channel_id FROM remote_channels").fetchone()[0], 1
                )
                self.assertEqual(conn.execute("SELECT id FROM sources").fetchone()[0], "synthetic")
                self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
