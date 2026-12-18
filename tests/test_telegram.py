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
    credentials,
    inbox,
    queue_watch,
    storage,
    telegram_api,
    telegram_cli,
    telegram_privacy,
)
from akb import telegram_sync as sync
from akb.agent_operations import scoped_config
from akb.config import CaptureConfig
from akb.errors import RequestError
from akb.paths import LockBusy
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
            telegram_privacy.accept(conn, OWNER, telegram_privacy.NOTICE, NOW - 1)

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
            for operation in ("setup", "sync"):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = cli.main(["telegram", operation, "--json"])
                self.assertNotEqual(code, 0)
                self.assertIn("telegram_not_released", out.getvalue() + err.getvalue())
            with self.assertRaises(RequestError), telegram_api.live_request("GET", "/", None):
                self.fail("live request unexpectedly entered")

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
            patch.object(telegram_api, "RELEASED", True),
            patch.object(credentials, "prompt_token", side_effect=AssertionError("token prompt")),
            patch.object(credentials, "load_telegram", side_effect=AssertionError("token read")),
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
                telegram_privacy.accept(conn, OWNER, "outdated", NOW)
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

    def test_purge_removes_interrupted_and_orphaned_files_and_keeps_replay_floor(self):
        self.bot.updates = [message(1, 1, document=document())]
        with patch.object(
            inbox, "_record_submission_in_tx", side_effect=RuntimeError("interrupted")
        ):
            with self.assertRaises(RuntimeError):
                self.run_pass()
        held = self.cfg.workspace / "inbox" / "telegram-held"
        orphan = held / ("sub-" + "f" * 24 + ".txt")
        orphan.write_bytes(b"synthetic orphan")
        self.assertEqual(len(list(held.iterdir())), 2)
        with storage.database(self.cfg.database) as conn:
            result = telegram_privacy.maintain(conn, self.cfg, NOW, purge=True)
            self.assertEqual(result["deleted_captures"], 1)
            self.assertEqual(result["pending_file_cleanup"], 0)
            self.assertEqual(list(held.iterdir()), [])
            self.assertIsNone(sync.connection(conn))
            self.assertFalse(telegram_privacy.consented(conn, OWNER))
            sync.bind(conn, BOT, OWNER)
            telegram_privacy.accept(conn, OWNER, telegram_privacy.NOTICE, NOW + 1)
        self.now += 2
        self.bot.updates = [
            message(1, 1, document=document()),
            message(2, 3, date=NOW + 2, text="newly submitted fixture"),
        ]
        self.assertEqual(self.run_pass()["received"], 1)
        self.assertEqual(len(self.rows("inbox_submissions")), 1)
        self.assertEqual(self.rows("processing_jobs"), [])

    def test_automatic_expiry_cleans_legacy_files_and_inspection_is_paginated(self):
        with patch.object(inbox, "telegram_staging_folder", return_value="staged"):
            self.bot.updates = [
                message(1, 1, text="old fixture"),
                message(2, 2, text="other fixture"),
            ]
            self.run_pass()
        rows = self.rows("inbox_submissions")
        with storage.database(self.cfg.database) as conn:
            first = telegram_privacy.list_captures(conn, limit=1)
            second = telegram_privacy.list_captures(conn, before=first["next_before"])
            self.assertEqual(len(first["captures"]), 1)
            self.assertEqual(len(second["captures"]), 1)
            self.assertIsNone(second["next_before"])
            held_path = self.cfg.workspace / rows[0]["staged_path"]
            with self.assertRaises(RequestError):
                inbox.reject_held_path(self.cfg, held_path, conn)
        self.now += telegram_privacy.RETENTION_SECONDS
        self.run_pass()
        self.assertFalse(self.rows("inbox_submissions"))
        self.assertFalse(self.rows("telegram_messages"))
        self.assertFalse(held_path.exists())
        self.assertFalse(self.bot.receipts)

    def lifecycle(self, *argv):
        import argparse

        parser = argparse.ArgumentParser()
        telegram_cli.add_telegram_parser(parser.add_subparsers(dest="command"))
        out = io.StringIO()
        with redirect_stdout(out):
            code = telegram_cli.telegram_command(self.cfg, parser.parse_args(["telegram", *argv]))
        return code, json.loads(out.getvalue())

    def test_lifecycle_cli_entry_points_work_offline_and_refuse_unknown_keys(self):
        self.bot.updates = [message(1, 1, text="synthetic lifecycle fixture")]
        self.run_pass()
        with (
            patch.object(telegram_api, "HTTPSConnection", side_effect=AssertionError("network")),
            patch.object(credentials, "remove_telegram") as remove,
        ):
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
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.lifecycle("purge")
            self.assertEqual(self.lifecycle("disconnect")[1]["consented"], False)
            code, result = self.lifecycle("delete", listed["captures"][0]["capture_key"], "--yes")
            self.assertEqual((code, result["deleted_captures"]), (0, 1))
            self.assertEqual(
                self.lifecycle("consent", "--accept-policy", telegram_privacy.NOTICE)[0], 0
            )
            self.assertTrue(telegram_cli.status(self.cfg)["consented"])
            self.assertEqual(self.lifecycle("purge", "--yes")[1]["token_removed"], True)
            self.assertEqual(remove.call_count, 2)
        self.assertFalse(telegram_cli.status(self.cfg)["consented"])
        self.assertFalse(self.rows("inbox_submissions"))
        self.assertFalse(self.rows("telegram_connection"))

    def test_expire_does_not_create_a_workspace_database(self):
        self.cfg = replace(self.cfg, workspace=self.root / "absent")
        code, result = self.lifecycle("expire")
        self.assertEqual((code, result["deleted_captures"]), (0, 0))
        self.assertFalse(self.cfg.database.exists())

    def test_lifecycle_commands_wait_for_a_running_pass(self):
        with telegram_cli._lock(self.cfg):
            for action in (
                lambda: telegram_cli._disconnect(self.cfg),
                lambda: self.lifecycle("purge", "--yes"),
                lambda: self.lifecycle("expire"),
            ):
                with self.assertRaises(LockBusy):
                    action()
        self.assertTrue(telegram_cli.status(self.cfg)["consented"])

    def test_retention_applies_while_consent_is_withdrawn(self):
        self.bot.updates = [message(1, 1, text="synthetic retained fixture")]
        self.run_pass()
        with patch.object(credentials, "remove_telegram"):
            telegram_cli._disconnect(self.cfg)
        clock = lambda: NOW + telegram_privacy.RETENTION_SECONDS  # noqa: E731
        with (
            patch.object(telegram_api, "RELEASED", True),
            patch.object(credentials, "load_telegram", side_effect=AssertionError("token read")),
            self.assertRaises(RequestError) as error,
        ):
            telegram_cli.run_sync(self.cfg, clock=clock)
        self.assertEqual(error.exception.code, "telegram_consent_required")
        self.assertFalse(self.rows("inbox_submissions"))
        self.assertFalse(self.rows("telegram_messages"))

    def test_held_files_are_refused_by_image_attachment(self):
        self.bot.updates = [message(1, 1, document=document())]
        self.run_pass()
        held = self.cfg.workspace / self.rows("inbox_submissions")[0]["staged_path"]
        from akb import ingestion

        with storage.database(self.cfg.database) as conn:
            with self.assertRaises(RequestError) as error:
                ingestion.attach_source_images(conn, self.cfg, "manual-" + "0" * 24, [held])
        self.assertEqual(error.exception.code, "telegram_compliance_hold")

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
    def test_schema_nine_upgrade_is_atomic_and_does_not_inherit_consent(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder).resolve() / "state.sqlite3"
            with patch.object(storage, "TELEGRAM_LIFECYCLE_SCHEMA", ""):
                with storage.database(path) as conn:
                    sync.bind(conn, BOT, OWNER)
                    with conn:
                        conn.execute("UPDATE telegram_connection SET next_offset=43")
                        conn.execute(
                            """INSERT INTO telegram_messages
                               (bot_id,user_id,message_id,sent_at,parts,state)
                               VALUES (?,?,?,?,?,'pending')""",
                            (BOT, OWNER, 1, NOW, '[{"kind":"text","text":"synthetic"}]'),
                        )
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
                self.assertTrue(storage.telegram_lifecycle(conn))
                self.assertEqual(sync.connection(conn)["next_offset"], 43)
                self.assertEqual(
                    conn.execute("SELECT message_id FROM telegram_messages").fetchone()[0], 1
                )
                self.assertFalse(telegram_privacy.consented(conn, OWNER))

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
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 10)
                self.assertEqual(
                    conn.execute("SELECT channel_id FROM remote_channels").fetchone()[0], 1
                )
                self.assertEqual(conn.execute("SELECT id FROM sources").fetchone()[0], "synthetic")
                self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
