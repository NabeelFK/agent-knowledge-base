"""Capture files: format, repeatable delivery, interrupted acceptance, folder handling, limits."""

import concurrent.futures
import hashlib
import io
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from test_queue_watch import Clock as FixedClock
from test_queue_worker import _cfg, _FakeClient, _synthesis_reply

from akb import capture, cli, inbox, ingestion, queue_watch, records, retrieval
from akb.agent_operations import scoped_config
from akb.agent_queue import SUBMISSION_FIELDS
from akb.capture_cli import BROWSER_FOLDER, describe
from akb.config import CaptureConfig, load_config
from akb.errors import ProcessingError, RequestError
from akb.intelligence import pipeline
from akb.paths import LockBusy, file_lock
from akb.storage import database


class Clock(FixedClock):
    """Waits without sleeping, but follows real time, because submissions store real times."""

    def now(self):
        return datetime.now(timezone.utc) + timedelta(seconds=self.seconds)


TEXT = "Use a 280ms transition for the synthetic spring animation."
URL = "https://github.com/example/synthetic-springs"
REEL = "https://www.instagram.com/reel/SYNTHETIC01/"
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic image bytes"


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.folder = self.root / "captures"
        self.folder.mkdir()
        self.cfg = replace(_cfg(self.root), capture=CaptureConfig(self.folder))

    def document(self, **fields):
        base = {
            "akb_capture": 1,
            "id": str(uuid.uuid4()),
            "created_at": "2026-01-05T10:15:00+05:00",
            "client": "synthetic-phone",
        }
        if not fields.keys() & {"url", "text", "attachment"}:
            base["text"] = TEXT
        return {k: v for k, v in (base | fields).items() if v is not ...}

    def write(self, document, name=None):
        path = self.folder / (name or f"{document['id']}.akb.json")
        path.write_text(json.dumps(document), encoding="utf-8")
        return path

    def put(self, **fields):
        return self.write(self.document(**fields))

    def image(self, data=PNG, **fields):
        identity = fields.pop("id", str(uuid.uuid4()))
        name = f"{identity}.png"
        digest = hashlib.sha256(PNG).hexdigest()
        if data is not None:
            (self.folder / name).write_bytes(data)
        return self.put(id=identity, attachment={"file": name, "sha256": digest}, **fields)

    def scan(self, **options):
        return capture.scan(self.cfg, **options)

    def counts(self, result):
        return tuple(result[name] for name in ("accepted", "duplicate", "rejected", "waiting"))

    def rows(self, sql="SELECT * FROM inbox_submissions ORDER BY rowid"):
        with database(self.cfg.database) as conn:
            return [dict(row) for row in conn.execute(sql)]

    def jobs(self):
        return self.rows("SELECT * FROM processing_jobs ORDER BY rowid")

    def names(self, folder=None):
        return sorted(item.name for item in (folder or self.folder).iterdir())

    def reason(self, result):
        return result["results"][0]["reason_code"]


class FormatTests(Case):
    def parse(self, **fields):
        return capture.parse(json.dumps(self.document(**fields)).encode())

    def refused(self, code, **fields):
        with self.assertRaises(capture.Rejected) as caught:
            self.parse(**fields)
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        return str(caught.exception)

    def test_accepts_every_field_and_treats_empty_values_as_absent(self):
        found = self.parse(
            id="ABCDEF0123456789",
            url=f" {URL} ",
            text="",
            title="Springs",
            note="line one\nline two",
            collection="Références 日本語",
            priority=80,
            source_app="Instagram",
            attachment=None,
        )
        self.assertEqual(found.id, "abcdef0123456789")
        self.assertEqual(found.created_at, "2026-01-05T05:15:00+00:00")
        self.assertEqual((found.url, found.text, found.priority), (URL, "", 80))
        self.assertEqual(found.note, "line one\nline two")
        self.assertEqual(self.parse(created_at="2026-01-05T10:15:00Z").created_at[-6:], "+00:00")
        data = json.dumps(self.document()).encode("utf-8")
        self.assertEqual(capture.parse(b"\xef\xbb\xbf" + data).text, TEXT)

    def test_refuses_invalid_values_with_a_stable_code(self):
        self.refused("unsupported_capture_version", akb_capture=2)
        for fields in (
            {"akb_capture": "1"},
            {"akb_capture": True},
            {"akb_capture": ...},
            {"id": ...},
            {"id": "short"},
            {"id": "../../outside-folder"},
            {"id": "x" * 65},
            {"created_at": ...},
            {"created_at": "2026-01-05T10:15:00"},
            {"created_at": "yesterday"},
            {"created_at": "0001-01-01T00:00:00+14:00"},
            {"title": "x" * 201},
            {"title": "line\nbreak"},
            {"note": "x" * 1001},
            {"note": "bell \u0007"},
            {"note": 5},
            {"text": "escape \u001b[2J"},
            {"text": "half a pair \ud800"},
            {"client": "<script>"},
            {"source_app": "a/b"},
            {"collection": "two\nlines"},
            {"priority": 101},
            {"priority": True},
            {"priority": "50"},
        ):
            with self.subTest(fields=fields):
                self.refused("invalid_field", **fields)
        self.refused("invalid_content", text="  \n ")
        self.refused("invalid_content", text="a", url=URL)

    def test_has_no_field_for_commands_permissions_or_processing_options(self):
        for name in (
            "command",
            "workspace",
            "directory",
            "provider",
            "api_key",
            "authorize_external",
            "allow_download",
            "reprocess",
            "permissions",
            "approval",
        ):
            with self.subTest(name=name):
                self.assertIn(name, self.refused("unsupported_field", **{name: "value"}))
        message = self.refused("unsupported_field", **{"\u001b[2Jodd name": 1})
        self.assertNotIn("\u001b", message)

    def test_an_attachment_can_only_be_the_file_named_after_the_capture(self):
        identity, digest = "a1b2c3d4e5f60718", "0" * 64
        for name in (
            "other.png",
            "../a1b2c3d4e5f60718.png",
            "..\\a1b2c3d4e5f60718.png",
            "C:\\a1b2c3d4e5f60718.png",
            "/etc/a1b2c3d4e5f60718.png",
            "sub/a1b2c3d4e5f60718.png",
            "a1b2c3d4e5f60718.exe",
            "a1b2c3d4e5f60718.png:stream",
            "a1b2c3d4e5f60718.mp4",
            "https://example.com/a1b2c3d4e5f60718.png",
        ):
            with self.subTest(name=name):
                self.refused(
                    "invalid_attachment", id=identity, attachment={"file": name, "sha256": digest}
                )
        good = f"{identity}.PNG"
        for wrong in ({"file": good}, good, {"file": good, "sha256": "abc"}):
            self.refused("invalid_attachment", id=identity, attachment=wrong)
        self.assertTrue(
            self.parse(id=identity, attachment={"file": good, "sha256": digest}).attachment
        )

    def test_hostile_json_is_refused_without_a_crash(self):
        whole = json.dumps(self.document())
        for code, data in (
            ("duplicate_field", whole[:-1] + ', "client": "second"}'),
            ("duplicate_field", whole[:-1] + ', "attachment": {"file": "a", "file": "b"}}'),
            ("invalid_json", "[" * 200_000 + "]" * 200_000),
            ("invalid_json", whole[:-1] + ', "priority": NaN}'),
            ("invalid_json", whole[:-1] + ', "priority": ' + "9" * 5000 + "}"),
            ("invalid_json", whole + whole),
            ("invalid_json", "[1, 2]"),
            ("invalid_json", '"text"'),
            ("invalid_json", "this is an ordinary note and not a capture at all"),
            ("invalid_json", whole[:-1] + ",}"),
        ):
            with self.subTest(data=data[:40]), self.assertRaises(capture.Rejected) as caught:
                capture.parse(data.encode())
            self.assertEqual(caught.exception.code, code)
        with self.assertRaises(capture.Rejected):
            capture.parse(whole.encode("utf-16"))

    def test_every_cut_of_a_capture_counts_as_incomplete(self):
        document = self.document(attachment=None, text='Ünïcode “日本語” \\ "x" 🙂', priority=50)
        for ascii_only in (True, False):
            data = json.dumps(document, ensure_ascii=ascii_only).encode()
            capture.parse(data)
            for length in range(len(data)):
                with self.subTest(length=length), self.assertRaises(capture.Waiting):
                    capture.parse(data[:length])
                # Some tools reserve the final size first and fill it later.
                with self.assertRaises(capture.Waiting):
                    capture.parse(data[:length] + b"\0" * (len(data) - length))


class DeliveryTests(Case):
    def test_url_text_and_image_reach_the_queue_with_their_origin(self):
        self.put(url=URL, note="Try this", collection="Motion", priority=70, source_app="Safari")
        self.put(text=TEXT)
        self.image(title="Synthetic screenshot")
        self.assertEqual(self.counts(self.scan()), (3, 0, 0, 0))
        self.assertEqual(self.names(), [])
        rows = self.rows()
        self.assertEqual({r["submission_type"] for r in rows}, {"url", "text", "file"})
        self.assertEqual({r["runtime_channel"] for r in rows}, {"capture"})
        self.assertEqual({r["origin"] for r in rows}, {"synthetic-phone"})
        self.assertTrue(all(r["id"].startswith("sub-") and len(r["id"]) == 28 for r in rows))
        self.assertEqual([job["state"] for job in self.jobs()], ["queued"] * 3)
        link = next(r for r in rows if r["submission_type"] == "url")
        self.assertEqual((link["note"], link["collection_name"]), ("Try this", "Motion"))
        staged = next(r for r in rows if r["submission_type"] == "file")
        self.assertTrue(inbox.verify_staged_file(self.cfg, staged)["verified"])
        sources = {r["id"]: json.loads(r["payload"]) for r in self.rows("SELECT * FROM sources")}
        for row in rows:
            events = sources[row["source_id"]]["provenance"]
            event = next(e for e in events if e.get("capture_id"))
            self.assertEqual(event["captured_at"], "2026-01-05T05:15:00+00:00")
            self.assertEqual(event["client"], "synthetic-phone")
            self.assertEqual(event["submission_id"], row["id"])

    def test_one_event_delivered_many_times_is_one_submission(self):
        document = self.document(url=URL)
        for name in (None, "x.akb (1).json", "x.akb.sync-conflict-20260105-101500-ABC.json"):
            self.write(document, name)
        path = self.folder / "pretty.akb-LAPTOP.json"
        path.write_text(json.dumps(document, indent=4, sort_keys=True), encoding="utf-8-sig")
        self.assertEqual(self.counts(self.scan()), (1, 3, 0, 0))
        self.write(document)
        self.assertEqual(self.counts(self.scan()), (0, 1, 0, 0))
        self.assertEqual((len(self.rows()), len(self.jobs()), self.names()), (1, 1, []))

    def test_separate_shares_of_one_source_keep_their_history_and_one_job(self):
        self.put(url=REEL, note="first")
        self.put(url=REEL + "?igsh=tracking", note="second", priority=100)
        self.assertEqual(self.counts(self.scan()), (2, 0, 0, 0))
        rows, jobs = self.rows(), self.jobs()
        self.assertEqual(sorted(r["note"] for r in rows), ["first", "second"])
        self.assertEqual(len({r["source_id"] for r in rows}), 1)
        self.assertEqual(len(jobs), 1)

    def test_a_capture_does_not_raise_the_priority_of_existing_work(self):
        self.put(url=REEL)
        self.scan()
        self.put(url=REEL, priority=100)
        self.scan()
        self.assertEqual([job["priority"] for job in self.jobs()], [50])

    def test_the_same_id_with_other_content_is_set_aside(self):
        identity = str(uuid.uuid4())
        self.put(id=identity, url=URL)
        self.scan()
        changes = ({"url": URL + "-2"}, {"url": URL, "note": "changed"}, {"text": TEXT})
        for number, fields in enumerate(changes):
            with self.subTest(fields=fields):
                self.put(id=identity.upper(), **fields)
                self.assertEqual(self.reason(self.scan()), "capture_id_conflict")
                self.assertEqual(len(self.names(self.folder / "rejected")), number + 1)
        self.assertEqual((len(self.rows()), self.rows()[0]["original_ref"]), (1, URL))

    def test_conflicts_are_found_even_if_another_command_replaced_the_provenance(self):
        link, text = str(uuid.uuid4()), str(uuid.uuid4())
        documents = [self.document(id=link, url=URL), self.document(id=text, text=TEXT)]
        for document in documents:
            self.write(document)
        self.scan()
        with database(self.cfg.database) as conn, conn:
            conn.execute("UPDATE sources SET payload = json_remove(payload, '$.provenance')")
        for document in documents:
            self.write(document)
        self.assertEqual(self.counts(self.scan()), (0, 2, 0, 0))
        self.put(id=link, url=URL + "-2")
        self.put(id=text, text="Other synthetic text.")
        self.assertEqual(self.counts(self.scan()), (0, 0, 2, 0))

    def test_a_repeated_image_survives_a_missing_copy_and_keeps_the_staged_file(self):
        document = json.loads(self.image().read_text(encoding="utf-8"))
        self.scan()
        staged = self.cfg.workspace / self.rows()[0]["staged_path"]
        self.write(document)
        self.assertEqual(self.counts(self.scan()), (0, 1, 0, 0))
        self.image(id=document["id"])
        self.assertEqual(self.counts(self.scan()), (0, 1, 0, 0))
        self.assertEqual((staged.read_bytes(), self.names()), (PNG, []))
        self.assertEqual(len(self.names(staged.parent)), 1)

    def test_racing_deliveries_of_one_event_store_it_once(self):
        identity = str(uuid.uuid4())
        digest = hashlib.sha256(PNG).hexdigest()
        document = self.document(
            id=identity, attachment={"file": f"{identity}.png", "sha256": digest}
        )
        paths = []
        for number in range(6):
            place = self.root / f"copy-{number}"
            place.mkdir()
            (place / f"{identity}.png").write_bytes(PNG)
            paths.append(place / "x.akb.json")
            paths[-1].write_text(json.dumps(document), encoding="utf-8")
        with database(self.cfg.database):
            pass

        def deliver(path):
            with database(self.cfg.database, timeout=30) as conn:
                return capture.deliver(conn, self.cfg, path)["state"]

        with concurrent.futures.ThreadPoolExecutor(6) as pool:
            states = sorted(pool.map(deliver, paths))
        self.assertEqual(states, ["accepted", *["duplicate"] * 5])
        row = self.rows()[0]
        staged = self.cfg.workspace / row["staged_path"]
        self.assertEqual((len(self.rows()), len(self.jobs())), (1, 1))
        self.assertEqual(staged.read_bytes(), PNG)
        self.assertEqual(len(self.names(staged.parent)), 1)

    def test_only_one_scan_works_at_a_time(self):
        self.put()
        self.cfg.workspace.mkdir(parents=True, exist_ok=True)
        with file_lock(self.cfg.workspace / "capture.lock", "busy"):
            with self.assertRaises(LockBusy):
                self.scan()
            self.assertEqual(self.counts(self.scan(dry_run=True)), (1, 0, 0, 0))
        self.assertEqual(self.counts(self.scan()), (1, 0, 0, 0))

    def test_uncertain_or_exhausted_work_keeps_the_capture_waiting(self):
        self.put(url=URL)
        self.scan()
        job = self.jobs()[0]["id"]
        for reason, attempts, code in (
            ("external_outcome_uncertain", 1, "reconciliation_required"),
            ("", 3, "attempt_limit_reached"),
        ):
            with self.subTest(code=code):
                with database(self.cfg.database) as conn, conn:
                    conn.execute(
                        "UPDATE processing_jobs SET state = 'failed', blocked_reason = ?,"
                        " attempts = ?, max_attempts = 3 WHERE id = ?",
                        (reason, attempts, job),
                    )
                path = self.put(url=URL)
                result = self.scan()
                self.assertEqual((self.counts(result), self.reason(result)), ((0, 0, 0, 1), code))
                self.assertTrue(path.exists())
                path.unlink()
        self.assertEqual((len(self.rows()), len(self.jobs())), (1, 1))

    def test_a_capture_of_active_or_finished_work_starts_nothing_new(self):
        self.put(url=URL)
        self.scan()
        job = self.jobs()[0]["id"]
        for state in ("blocked", "paused", "running", "completed"):
            with database(self.cfg.database) as conn, conn:
                conn.execute("UPDATE processing_jobs SET state = ? WHERE id = ?", (state, job))
            self.put(url=URL)
            self.assertEqual(self.counts(self.scan()), (1, 0, 0, 0))
            self.assertEqual([j["state"] for j in self.jobs()], [state])
        self.assertEqual(len(self.rows()), 5)

    def test_a_busy_database_or_failed_write_keeps_the_file(self):
        path = self.image()
        with database(self.cfg.database) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            with patch.object(
                capture, "database", lambda p, readonly: database(p, readonly=readonly, timeout=0.1)
            ):
                self.assertEqual(self.reason(self.scan()), "database_busy")
            blocker.execute("ROLLBACK")
        with patch.object(inbox.os, "replace", side_effect=OSError("disk full")):
            self.assertEqual(self.reason(self.scan()), "workspace_write_failed")
        self.assertTrue(path.exists())
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.counts(self.scan()), (1, 0, 0, 0))


class FolderTests(Case):
    def test_only_capture_names_are_touched(self):
        for name in (
            "package.json",
            "notes.md",
            ".x.akb.json",
            "~syncthing~x.akb.json.tmp",
            "a.akb.json.part",
        ):
            (self.folder / name).write_text("{}", encoding="utf-8")
        (self.folder / "folder.akb.json").mkdir()
        result = self.scan()
        self.assertEqual((self.counts(result), result["other_files"]), ((0, 0, 0, 0), 6))
        self.assertEqual(len(self.names()), 6)
        self.assertFalse(self.cfg.database.exists())

    def test_a_partial_file_waits_and_is_accepted_when_complete(self):
        data = json.dumps(self.document()).encode()
        path = self.folder / "late.akb.json"
        memory = capture.Memory()
        for part in (b"", data[:40], data[:-1]):
            path.write_bytes(part)
            self.assertEqual(self.reason(self.scan(memory=memory)), "incomplete_capture")
            self.assertTrue(path.exists())
        path.write_bytes(data)
        self.assertEqual(self.counts(self.scan(memory=memory)), (1, 0, 0, 0))

    def test_an_unchanged_incomplete_file_has_a_bounded_retry_budget(self):
        path = self.folder / "broken.akb.json"
        path.write_bytes(b'{"akb_capture": 1')
        # A writer can preserve the original time, so arrival time counts as well.
        os.utime(path, (0, 0))
        memory = capture.Memory()
        self.assertFalse(self.scan(memory=memory, clock=lambda: 0)["results"][0]["stalled"])
        with patch.object(capture, "_read", side_effect=AssertionError("read again")):
            self.assertEqual(self.counts(self.scan(memory=memory, clock=lambda: 1)), (0, 0, 0, 1))
        with patch.object(capture, "_read", wraps=capture._read) as read:
            for cycle in range(1, 8):
                moment = cycle * capture.RETRY_SECONDS
                found = self.scan(memory=memory, clock=lambda: moment)
                self.assertEqual(self.counts(found), (0, 0, 0, 1))
            self.assertEqual(read.call_count, 3)
        with patch.object(capture, "STALLED_SECONDS", 0):
            self.assertTrue(self.scan()["results"][0]["stalled"])
        self.assertTrue(path.exists())
        path.write_text(json.dumps(self.document()), encoding="utf-8")
        self.assertEqual(self.counts(self.scan(memory=memory)), (1, 0, 0, 0))

    def test_an_image_waits_for_its_complete_content(self):
        memory = capture.Memory()
        path = self.image(data=None)
        image = path.with_name(path.name.replace(".akb.json", ".png"))
        for data, reason in (
            (None, "attachment_missing"),
            (PNG[:20], "attachment_incomplete"),
            (PNG[:20] + b"\0" * (len(PNG) - 20), "attachment_incomplete"),
        ):
            if data is not None:
                image.write_bytes(data)
            result = self.scan(memory=memory)
            self.assertEqual((self.counts(result), self.reason(result)), ((0, 0, 0, 1), reason))
        image.write_bytes(PNG)
        os.utime(image)
        self.assertEqual(self.counts(self.scan(memory=memory)), (1, 0, 0, 0))
        self.assertEqual(self.names(), [])

    def test_an_image_that_arrives_during_the_check_is_not_overlooked(self):
        memory = capture.Memory()
        path = self.image(data=None)
        image = path.with_name(path.name.replace(".akb.json", ".png"))
        real = os.path.lexists

        def late(target):
            found = real(target)
            if Path(target) == image and not found:
                image.write_bytes(PNG)
            return found

        with patch.object(capture.os.path, "lexists", late):
            self.assertEqual(self.reason(self.scan(memory=memory)), "attachment_missing")
        self.assertEqual(self.counts(self.scan(memory=memory)), (1, 0, 0, 0))

    def test_completed_sidecar_is_retried_even_if_the_writer_preserves_metadata(self):
        partial = PNG[:20] + b"\0" * (len(PNG) - 20)
        path = self.image(data=partial)
        image = path.with_suffix("").with_suffix(".png")
        memory = capture.Memory()
        look = capture._look
        initial = look(image)

        # Simulate a client that fills preallocated bytes and preserves the file timestamps.
        with patch.object(capture, "_look", lambda p: initial if p == image else look(p)):
            self.assertEqual(
                self.reason(self.scan(memory=memory, clock=lambda: 0)), "attachment_incomplete"
            )
            image.write_bytes(PNG)
            self.assertEqual(self.counts(self.scan(memory=memory, clock=lambda: 1)), (0, 0, 0, 1))
            retry = self.scan(memory=memory, clock=lambda: capture.RETRY_SECONDS)
            self.assertEqual(self.counts(retry), (1, 0, 0, 0))
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.names(), [])

    def test_invalid_captures_move_aside_once(self):
        self.put(url="http://127.0.0.1/private")
        self.put(url="https://user:secret@example.com/")
        self.put(akb_capture=9)
        self.put(command="run")
        self.assertEqual(self.counts(self.scan()), (0, 0, 4, 0))
        self.assertEqual(self.names(), ["rejected"])
        self.assertEqual(self.counts(self.scan()), (0, 0, 0, 0))
        total, found = capture.rejected(self.cfg)
        self.assertEqual(total, 4)
        self.assertEqual(
            {item["reason_code"] for item in found},
            {
                "invalid_url",
                "unsupported_capture_version",
                "unsupported_field",
            },
        )
        self.assertNotIn("secret", json.dumps(found))
        self.assertEqual(self.rows(), [])

    def test_a_refused_file_that_cannot_be_moved_stops_retrying(self):
        path = self.put(akb_capture=9)
        memory = capture.Memory()
        with patch.object(capture, "_set_aside", return_value=False) as move:
            for cycle in range(8):
                self.scan(memory=memory, clock=lambda: cycle * capture.RETRY_SECONDS)
            self.assertEqual(move.call_count, 4)
        self.assertTrue(path.exists())
        self.assertEqual(self.counts(self.scan()), (0, 0, 1, 0))

    def test_a_wrong_image_moves_aside_with_its_capture(self):
        data = b"this is not an image"
        identity = str(uuid.uuid4())
        (self.folder / f"{identity}.png").write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        self.put(id=identity, attachment={"file": f"{identity}.png", "sha256": digest})
        self.assertEqual(self.reason(self.scan()), "invalid_submission")
        self.assertEqual(
            self.names(self.folder / "rejected"), [f"{identity}.akb.json", f"{identity}.png"]
        )

    def test_quarantine_leaves_an_attachment_replaced_after_validation(self):
        data = b"this is not an image"
        identity = str(uuid.uuid4())
        image = self.folder / f"{identity}.png"
        image.write_bytes(data)
        self.put(
            id=identity, attachment={"file": image.name, "sha256": hashlib.sha256(data).hexdigest()}
        )
        set_aside = capture._set_aside

        def replace_sidecar(directory, path):
            image.write_bytes(PNG)
            return set_aside(directory, path)

        with patch.object(capture, "_set_aside", side_effect=replace_sidecar):
            self.assertEqual(self.counts(self.scan()), (0, 0, 1, 0))
        self.assertEqual(image.read_bytes(), PNG)
        self.assertEqual(self.names(self.folder / "rejected"), [f"{identity}.akb.json"])

    def test_rejected_names_never_overwrite_each_other(self):
        for number in range(3):
            self.write(self.document(priority=200 + number), "same.akb.json")
            self.scan()
        kept = self.folder / "rejected"
        self.assertEqual(self.names(kept), ["same.akb-2.json", "same.akb-3.json", "same.akb.json"])
        self.assertEqual(
            {json.loads(p.read_text())["priority"] for p in kept.iterdir()}, {200, 201, 202}
        )
        # A corrected file can simply move back.
        shutil.move(kept / "same.akb-2.json", self.folder / "same.akb-2.json")
        self.write(self.document(), "same.akb-2.json")
        self.assertEqual(self.counts(self.scan()), (1, 0, 0, 0))

    def test_size_limits(self):
        (self.folder / "big.akb.json").write_bytes(b"{" + b" " * capture.MAX_CAPTURE_BYTES)
        self.assertEqual(self.reason(self.scan()), "capture_too_large")
        self.cfg = replace(self.cfg, inbox=replace(self.cfg.inbox, max_submission_bytes=1024))
        data = PNG + b"x" * 2000
        identity = str(uuid.uuid4())
        (self.folder / f"{identity}.png").write_bytes(data)
        digest = hashlib.sha256(data).hexdigest()
        self.put(id=identity, attachment={"file": f"{identity}.png", "sha256": digest})
        self.assertEqual(self.reason(self.scan()), "attachment_too_large")
        self.assertEqual(self.names(), ["rejected"])

    def test_links_are_never_followed(self):
        secret = self.root / "secret.txt"
        secret.write_text(json.dumps(self.document()), encoding="utf-8")
        os.link(secret, self.folder / "hard.akb.json")
        expected = 1
        try:
            os.symlink(secret, self.folder / "soft.akb.json")
            expected = 2
        except OSError:
            pass
        result = self.scan()
        self.assertEqual({r["reason_code"] for r in result["results"]}, {"unsafe_file"})
        self.assertEqual(self.counts(result), (0, 0, expected, 0))
        self.assertTrue(secret.exists())
        self.assertEqual(self.rows(), [])

    @unittest.skipUnless(os.name == "nt", "Windows junctions")
    def test_a_redirected_rejected_folder_receives_nothing(self):
        outside = self.root / "outside"
        outside.mkdir()
        link = self.folder / "rejected"
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(outside)], check=True, capture_output=True
        )
        self.addCleanup(os.rmdir, link)
        path = self.put(priority=200)
        self.assertTrue(self.scan()["results"][0]["cleanup_pending"])
        self.assertEqual((self.names(outside), path.exists()), ([], True))

    @unittest.skipUnless(os.name == "nt", "Windows file attributes")
    def test_a_file_that_is_only_in_the_cloud_is_not_fetched(self):
        path = self.put()
        memory = capture.Memory()
        subprocess.run(["attrib", "+O", str(path)], check=True, capture_output=True)
        with patch.object(capture.os, "open", side_effect=AssertionError("opened")):
            self.assertEqual(self.reason(self.scan(memory=memory)), "cloud_placeholder")
        subprocess.run(["attrib", "-O", str(path)], check=True, capture_output=True)
        self.assertEqual(self.counts(self.scan(memory=memory)), (1, 0, 0, 0))

    def test_files_managed_by_a_sync_client_are_regular_files(self):
        real = os.lstat(self.put())

        class Info:
            st_mode, st_nlink = real.st_mode, 1

        for tag, plain in ((0, True), (0x9000701A, True), (0xA000000C, False), (0xA0000003, False)):
            Info.st_reparse_tag = tag
            self.assertEqual(capture._plain(Info), plain, hex(tag))

    def test_a_file_that_changes_or_cannot_be_opened_is_tried_again(self):
        path = self.put()
        other = self.root / "other"
        other.write_text("{}", encoding="utf-8")
        with patch.object(capture.os, "fstat", lambda _fd: os.stat(other)):
            self.assertEqual(self.reason(self.scan()), "file_changing")
        with patch.object(capture.os, "open", side_effect=PermissionError):
            self.assertEqual(self.reason(self.scan()), "file_unavailable")
        self.assertTrue(path.exists())

    def test_a_file_replaced_after_acceptance_is_not_deleted(self):
        path = self.put()
        real = capture._finish

        def finish(*args):
            self.write(self.document(text="Newer synthetic text."), path.name)
            real(*args)

        with patch.object(capture, "_finish", finish):
            self.assertTrue(self.scan()["results"][0]["cleanup_pending"])
        self.assertTrue(path.exists())
        self.assertEqual(self.counts(self.scan()), (1, 0, 0, 0))
        self.assertEqual(len(self.rows()), 2)

    def test_a_large_folder_is_handled_in_bounded_steps(self):
        (self.folder / "0.akb.json").write_bytes(b"{")
        os.utime(self.folder / "0.akb.json", (0, 0))
        for number in range(12):
            self.put(text=f"Synthetic note {number}.")
        memory = capture.Memory()
        first = self.scan(limit=5, memory=memory)
        self.assertEqual((self.counts(first), first["remaining"]), ((4, 0, 0, 1), 8))
        second = self.scan(limit=5, memory=memory)
        self.assertEqual((second["accepted"], second["remaining"]), (5, 3))
        stopped = self.scan(memory=memory, stopping=lambda: True)
        self.assertEqual((stopped["accepted"], stopped["remaining"]), (0, 3))
        self.assertEqual(self.scan(memory=memory)["accepted"], 3)


class InterruptionTests(Case):
    """A real process ends at the named step. A later scan completes the delivery exactly once."""

    CHILD = """
import os, sys
from dataclasses import replace
from pathlib import Path
from akb import capture, inbox
from akb.config import CaptureConfig, load_config
folder, workspace, step = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
config = load_config(overrides={"paths.workspace": workspace})
config = replace(config, capture=CaptureConfig(folder))
def die(*args, **kwargs):
    os._exit(42)
def after(module, name, calls=1):
    real, seen = getattr(module, name), []
    def run(*args, **kwargs):
        result = real(*args, **kwargs)
        seen.append(1)
        return die() if len(seen) == calls else result
    setattr(module, name, run)
if step == "before staging":
    inbox._atomic_stage_bytes = die
elif step == "after staging":
    after(inbox, "_atomic_stage_bytes")
elif step == "before commit":
    after(inbox, "_record_submission_in_tx")
elif step == "after commit":
    capture._finish = die
elif step == "between removals":
    after(capture, "_remove")
elif step == "after removal":
    after(capture, "_finish")
capture.scan(config)
"""

    def kill_at(self, step):
        source = Path(__file__).resolve().parents[1] / "src"
        done = subprocess.run(
            [sys.executable, "-B", "-c", self.CHILD, self.folder, self.cfg.workspace, step],
            cwd=self.root,
            env={**os.environ, "PYTHONPATH": str(source)},
            capture_output=True,
            encoding="utf-8",
            timeout=60,
            check=False,
        )
        self.assertEqual(done.returncode, 42, done.stderr)

    def test_every_boundary_recovers_without_loss_or_duplicate_work(self):
        for step, stored, files in (
            ("before staging", 0, 2),
            ("after staging", 0, 2),
            ("before commit", 0, 2),
            ("after commit", 1, 2),
            ("between removals", 1, 1),
            ("after removal", 1, 0),
        ):
            with self.subTest(step=step):
                self.image()
                self.kill_at(step)
                self.assertEqual((len(self.rows()), len(self.names())), (stored, files))
                expected = (1 - stored, stored, 0, 0) if files else (0, 0, 0, 0)
                self.assertEqual(self.counts(self.scan()), expected)
                rows = self.rows()
                self.assertEqual((len(rows), len(self.jobs()), self.names()), (1, 1, []))
                self.assertTrue(inbox.verify_staged_file(self.cfg, rows[0])["verified"])
                with database(self.cfg.database) as conn:
                    check = conn.execute("PRAGMA integrity_check").fetchone()[0]
                self.assertEqual(check, "ok")
                shutil.rmtree(self.cfg.workspace)

    def test_an_interrupted_producer_leaves_no_capture(self):
        with (
            patch.object(capture.os, "replace", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            capture.create(self.cfg, self.folder, text=TEXT)
        self.assertEqual(self.names(), [])


class MonitorTests(Case):
    def watch(self, config=None, **options):
        clock, events = Clock(), []
        defaults = {
            "utcnow": clock.now,
            "monotonic": clock.monotonic,
            "wait": clock.wait,
            "client_factory": lambda *_: _FakeClient([_synthesis_reply(TEXT)] * 4),
        }
        result = queue_watch.watch(
            config or self.cfg, on_event=events.append, **(defaults | options)
        )
        return result, events

    def test_waiting_captures_are_collected_processed_and_searchable(self):
        self.put(text=TEXT)
        self.put(text=TEXT, note="shared again")
        self.put(priority=500)
        result, events = self.watch(exit_when_idle=True)
        self.assertEqual((result["completed"], result["stop_reason"]), (1, "no_runnable_work"))
        event = next(e for e in events if e["state"] == "captured")
        self.assertEqual((event["accepted"], event["duplicate"], event["rejected"]), (2, 0, 1))
        self.assertEqual(event["reason_codes"], ["invalid_field"])
        self.assertNotIn(TEXT, json.dumps(events))
        self.assertNotIn(self.folder.name, json.dumps(events).replace('"captures"', ""))
        self.assertEqual(len(self.rows()), 2)
        with database(self.cfg.database, readonly=True) as conn:
            self.assertEqual(len(retrieval.search(conn, self.cfg, "280ms")["results"]), 1)

    def test_sharing_processed_material_again_keeps_it_searchable(self):
        self.put(text=TEXT)
        self.watch(exit_when_idle=True)
        self.put(text=TEXT)
        self.assertEqual(self.counts(self.scan()), (1, 0, 0, 0))
        with database(self.cfg.database) as conn:
            self.assertEqual(len(retrieval.search(conn, self.cfg, "280ms")["results"]), 1)
            with conn:
                conn.execute("UPDATE sources SET payload = json_set(payload, '$.title', 'Changed')")
            # A problem with the index never undoes the submission that caused the update.
            with patch.object(inbox.search, "update", side_effect=sqlite3.DatabaseError):
                inbox.submit_text(conn, self.cfg, TEXT)
            self.assertEqual(len(retrieval.search(conn, self.cfg, "280ms")["results"]), 0)
            inbox.submit_text(conn, self.cfg, TEXT)
            self.assertEqual(len(retrieval.search(conn, self.cfg, "280ms")["results"]), 1)

    def test_captures_from_a_slow_collection_are_processed_before_an_idle_exit(self):
        self.put(text=TEXT)
        real = capture.scan

        def slow(*args, **options):
            # New jobs carry the time of their submission, which is later than the scan's start.
            time.sleep(1.1)
            return real(*args, **options)

        with patch.object(capture, "scan", slow):
            result, _ = self.watch(exit_when_idle=True)
        self.assertEqual(result["completed"], 1)

    def test_a_capture_that_arrives_while_idle_is_found(self):
        clock = Clock()

        def wait(seconds):
            clock.wait(seconds)
            if not self.names():
                self.put(text=TEXT)

        result, events = self.watch(
            wait=wait, monotonic=clock.monotonic, max_jobs=1, utcnow=clock.now
        )
        self.assertEqual(result["attempted"], 1)
        states = [e["state"] for e in events]
        self.assertLess(states.index("idle"), states.index("captured"))

    def test_delayed_local_files_reach_the_monitor_once(self):
        outbox = self.root / "outbox"
        outbox.mkdir()
        source = self.root / "original.png"
        source.write_bytes(PNG)
        url = capture.create(self.cfg, outbox, url=URL)
        note = capture.create(self.cfg, outbox, text=TEXT)
        image = capture.create(self.cfg, outbox, file=source)
        manifest = outbox / image["file"]
        sidecar = outbox / f"{image['id']}.png"
        self.assertEqual(self.names(), [])
        self.assertFalse(self.cfg.database.exists())

        # Publish the inputs in stages while the monitor is idle.
        pending = self.folder / manifest.name
        received = self.folder / sidecar.name
        temp = self.folder / ".incoming.tmp"

        def stage_manifests():
            for item in (url, note):
                shutil.copyfile(outbox / item["file"], self.folder / item["file"])
            temp.write_bytes(manifest.read_bytes()[:20])

        def commit_manifest():
            shutil.copyfile(manifest, temp)
            temp.replace(pending)

        def replay_manifest():
            shutil.copyfile(manifest, self.folder / f"{image['id']} (conflict).akb.json")

        delivery_steps = iter(
            (
                stage_manifests,
                commit_manifest,
                lambda: received.write_bytes(PNG[:20]),
                lambda: shutil.copyfile(sidecar, received),
                replay_manifest,
            )
        )
        clock = Clock()

        def wait(seconds):
            clock.wait(seconds)
            next(delivery_steps, lambda: None)()

        with (
            patch.object(queue_watch, "window_open", return_value=False),
            patch.object(socket.socket, "connect", side_effect=AssertionError("network")),
            patch.object(socket, "getaddrinfo", side_effect=AssertionError("lookup")),
        ):
            result, events = self.watch(
                wait=wait, monotonic=clock.monotonic, utcnow=clock.now, max_runtime_seconds=60
            )
        collected = [event for event in events if event["state"] == "captured"]
        self.assertEqual(
            [(e["accepted"], e["duplicate"]) for e in collected], [(2, 0), (1, 0), (0, 1)]
        )
        reasons = {
            reason
            for event in events
            for reason in event.get("captures", {}).get("reason_codes", [])
        }
        self.assertTrue({"attachment_missing", "attachment_incomplete"} <= reasons)
        self.assertEqual(len(self.rows()), 3)
        self.assertEqual(len(self.jobs()), 3)
        self.assertEqual(result["attempted"], 0)
        self.assertNotIn(TEXT, json.dumps(events))
        self.assertNotIn(URL, json.dumps(events))
        self.assertEqual(self.names(), [])

    def test_every_batch_is_collected_before_an_idle_exit(self):
        for number in range(7):
            self.put(url=f"https://example.com/{number}")
        with (
            patch.object(capture, "BATCH", 3),
            patch.object(queue_watch, "window_open", return_value=False),
        ):
            result, _ = self.watch(exit_when_idle=True)
        # The processing window limits jobs. Captures are stored at any time.
        self.assertEqual((len(self.rows()), result["attempted"]), (7, 0))

    def test_a_missing_folder_or_busy_scan_does_not_stop_other_work(self):
        with database(self.cfg.database) as conn:
            inbox.submit_text(conn, self.cfg, TEXT)
        self.folder.rmdir()
        result, events = self.watch(max_runtime_seconds=3)
        self.assertEqual(result["completed"], 1)
        waiting = next(e for e in events if "captures" in e)
        self.assertEqual(waiting["captures"]["reason_codes"], ["capture_unavailable"])
        self.assertFalse(self.folder.exists())
        self.folder.mkdir()
        self.put(url=URL)
        with file_lock(self.cfg.workspace / "capture.lock", "busy"):
            _, events = self.watch(max_runtime_seconds=3)
        self.assertEqual(events[1]["captures"]["reason_codes"], ["capture_busy"])

    def test_a_locked_database_does_not_end_the_monitor(self):
        self.put(url=URL)
        with database(self.cfg.database):
            pass
        real, locked = capture.database, []

        def busy(path, **options):
            if len(locked) < 2 and not options.get("readonly"):
                locked.append(path)
                blocker = sqlite3.connect(path)
                self.addCleanup(blocker.close)
                blocker.execute("BEGIN EXCLUSIVE")
                try:
                    with real(path, timeout=0.1):
                        self.fail("The database was not locked.")
                finally:
                    blocker.rollback()
            return real(path, **options)

        with patch.object(capture, "database", busy):
            result, events = self.watch(max_runtime_seconds=30)
        self.assertEqual((len(locked), len(self.rows())), (2, 1))
        waiting = next(e for e in events if "captures" in e)
        self.assertEqual(waiting["captures"]["reason_codes"], ["database_busy"])
        self.assertEqual(result["stop_reason"], "max_runtime")

    def test_a_stop_request_ends_collection_after_the_current_file(self):
        for number in range(5):
            self.put(text=f"Synthetic note {number}.")
        stop, real = queue_watch.StopRequest(), capture._finish

        def finish(*args):
            real(*args)
            stop.request()

        with patch.object(capture, "_finish", finish):
            result, _ = self.watch(stop=stop)
        self.assertEqual((result["stop_reason"], len(self.rows())), ("stop_requested", 1))
        self.assertEqual(len(self.names()), 4)
        self.assertEqual([job["state"] for job in self.jobs()], ["queued"])

    def test_the_monitor_is_unchanged_without_a_folder(self):
        with patch.object(capture, "scan", side_effect=AssertionError("scanned")):
            _, events = self.watch(
                config=replace(self.cfg, capture=CaptureConfig()), exit_when_idle=True
            )
        self.assertFalse(any("captures" in event for event in events))

    def test_capture_contacts_no_service_and_starts_no_program(self):
        self.put(url=REEL)
        self.put(url="https://vm.tiktok.com/ZMabc123/")
        self.image()
        with (
            patch.object(socket.socket, "connect", side_effect=AssertionError("network")),
            patch.object(socket, "getaddrinfo", side_effect=AssertionError("lookup")),
            patch.object(subprocess, "Popen", side_effect=AssertionError("program")),
        ):
            self.assertEqual(self.counts(self.scan()), (3, 0, 0, 0))
        self.assertEqual({job["attempts"] for job in self.jobs()}, {0})


class _SchemaClient(_FakeClient):
    """Answer the topic check and synthesis by the schema that each request carries."""

    def __init__(self, topic: dict, synthesis: dict):
        super().__init__([])
        self.answers = (topic, synthesis)

    def chat(self, prompt, payload, schema, **options) -> dict:
        self.calls += 1
        return dict(self.answers[0 if "subject" in schema.get("properties", {}) else 1])


class SocialMediaTests(Case):
    """Captured video links through the real monitor. Only the download itself is replaced."""

    LINKS = (REEL, "https://www.tiktok.com/@maker/video/7123456789012345678")

    def setUp(self):
        super().setUp()
        self.downloads = []
        self.topic = "software development"

    def redirect(self, url, *, allowed_hosts):
        raise AssertionError("A short link was resolved without a synthetic redirect.")

    def fetch(self, config, post, mode, tools, conn, *, destination):
        self.downloads.append(post["id"])
        (destination / "frames").mkdir(parents=True)
        (destination / "audio.wav").write_bytes(b"RIFF synthetic")
        (destination / "frames" / "frame_000000.png").write_bytes(PNG)
        frames = [{"file": "frames/frame_000000.png", "seconds": 0.0}]
        (destination / "frames.json").write_text(json.dumps({"frames": frames}))
        extraction = {"mode": mode, "frames": 1, "audio": "extracted", "transcription": "disabled"}
        (destination / "source.json").write_text(
            json.dumps({"schema_version": 1, "source": post, "extraction": extraction})
        )
        return destination

    def watch(self, *, downloads, config=None, reload_config=None):
        """Run one monitor session and return the sources it downloaded and the last outcome.

        The model first answers the topic check of a captionless video, then any synthesis.
        """
        self.downloads, events, clock = [], [], Clock()
        self.events = events
        reply = _synthesis_reply(TEXT)
        reply["summary"][0]["evidence_id"] = "speech-1"
        topic = {"subject": "Spring animation timing", "topic": self.topic}
        with (
            patch.object(pipeline, "media_tools"),
            patch.object(pipeline, "process_one", side_effect=self.fetch),
            patch.object(pipeline, "release_models"),
            patch.object(pipeline, "cached_speech", return_value=TEXT),
            patch.object(pipeline, "frame_evidence", return_value=([], [], None)),
            patch.object(ingestion, "safe_resolve_redirect", side_effect=self.redirect),
            patch.object(socket.socket, "connect", side_effect=AssertionError("network")),
            patch.object(socket, "getaddrinfo", side_effect=AssertionError("lookup")),
        ):
            queue_watch.watch(
                config or self.cfg,
                reload_config=reload_config,
                no_download=None if downloads is None else not downloads,
                exit_when_idle=True,
                on_event=events.append,
                utcnow=clock.now,
                monotonic=clock.monotonic,
                wait=clock.wait,
                client_factory=lambda *_: _SchemaClient(topic, reply),
            )
        outcomes = [event["outcome"] for event in events if event["state"] == "settled"]
        return len(self.downloads), outcomes

    def mark_relevant(self, key):
        with database(self.cfg.database) as conn:
            records.decide(conn, key, "relevant", "synthetic")

    def again(self, key):
        with database(self.cfg.database) as conn:
            inbox.submit_source(conn, self.cfg, key, reprocess=True)

    def found(self):
        with database(self.cfg.database, readonly=True) as conn:
            return len(retrieval.search(conn, self.cfg, "280ms")["results"])

    def fresh(self, link, **fields):
        shutil.rmtree(self.cfg.workspace, ignore_errors=True)
        self.put(url=link, **fields)
        self.assertEqual(self.counts(self.scan()), (1, 0, 0, 0))
        self.assertEqual(self.jobs()[0]["state"], "queued")
        return self.rows()[0]["source_id"]

    def test_allowed_downloads_supply_the_evidence_of_a_bare_link(self):
        for link in self.LINKS:
            with self.subTest(link=link):
                self.fresh(link, note="Why I saved this spring animation")
                # Without a caption the video itself decides relevance, without the reader.
                self.assertEqual(self.watch(downloads=True), (1, ["knowledge_extracted"]))
                self.assertEqual(self.found(), 1)
                # Another share is recorded, but a settled source is neither downloaded nor run.
                self.put(url=link)
                self.assertEqual(self.watch(downloads=True), (0, []))
                self.assertEqual((len(self.rows()), len(self.jobs())), (2, 1))

    def test_downloaded_evidence_outside_the_topics_is_irrelevant_and_not_repeated(self):
        self.topic = "none of these"
        long_text = "Our family trip to the coast had sunny weather, quiet beaches and fresh food."
        for link in self.LINKS:
            with (
                self.subTest(link=link),
                patch.object(pipeline, "cached_speech", return_value=long_text),
            ):
                self.fresh(link)
                self.assertEqual(self.watch(downloads=True), (1, ["irrelevant"]))
                self.put(url=link)
                self.assertEqual(self.watch(downloads=True), (0, []))
                self.assertEqual(self.found(), 0)

    def test_a_reviewed_link_is_processed_after_it_is_queued_again(self):
        for link in self.LINKS:
            with self.subTest(link=link):
                key = self.fresh(link)
                self.assertEqual(self.watch(downloads=False), (0, ["needs_review"]))
                self.mark_relevant(key)
                self.again(key)
                # Without consent nothing is downloaded, and the source stays recoverable.
                self.assertEqual(self.watch(downloads=False), (0, ["incomplete"]))
                self.assertEqual(self.found(), 0)
                self.again(key)
                self.assertEqual(self.watch(downloads=True), (1, ["knowledge_extracted"]))
                self.assertEqual(self.found(), 1)
                # A later share neither downloads again nor hides the result.
                self.put(url=link)
                self.assertEqual(self.watch(downloads=True), (0, []))
                self.assertEqual(self.found(), 1)

    def test_a_link_marked_before_its_first_job_needs_no_second_one(self):
        for link in self.LINKS:
            with self.subTest(link=link):
                self.mark_relevant(self.fresh(link))
                self.assertEqual(self.watch(downloads=True), (1, ["knowledge_extracted"]))
                self.assertEqual((len(self.jobs()), self.found()), (1, 1))

    def acquisition_events(self):
        return [e["acquisition"] for e in self.events if e["state"] == "acquisition_checked"]

    def flags(self):
        with database(self.cfg.database, readonly=True) as conn:
            key = conn.execute("SELECT id FROM sources").fetchone()[0]
        return records.current_record(records.job_path(self.cfg, key))["review_flags"]

    def test_the_standing_setting_permits_downloads_and_a_session_flag_overrides_it(self):
        automatic = replace(self.cfg, automatic_download=True)
        self.fresh(REEL)
        # An explicit --no-download keeps this session local.
        self.assertEqual(self.watch(downloads=False, config=automatic), (0, ["needs_review"]))
        self.assertIn("media_download_not_permitted", self.flags())
        self.fresh(REEL)
        self.assertEqual(self.watch(downloads=None, config=automatic), (1, ["knowledge_extracted"]))
        # Without the setting, a monitor without a flag downloads nothing.
        self.fresh(REEL)
        self.assertEqual(self.watch(downloads=None), (0, ["needs_review"]))

    def test_enabling_the_setting_recovers_earlier_captures_once(self):
        automatic = replace(self.cfg, automatic_download=True)
        for link in self.LINKS:
            with self.subTest(link=link):
                self.fresh(link)
                self.assertEqual(self.watch(downloads=None), (0, ["needs_review"]))
                # The monitor says why the capture waits instead of leaving it silently.
                self.assertEqual(
                    self.acquisition_events(), [{"waiting_for_download_permission": 1}]
                )
                self.assertEqual(
                    self.watch(downloads=None, config=automatic), (1, ["knowledge_extracted"])
                )
                self.assertEqual(self.acquisition_events(), [{"requeued": 1}])
                self.assertEqual((len(self.jobs()), self.found()), (2, 1))
                # A settled source is never queued again by the recovery.
                self.assertEqual(self.watch(downloads=None, config=automatic), (0, []))
                self.assertEqual(self.acquisition_events(), [])

    def test_enabling_the_setting_in_a_running_monitor_adds_no_duplicate_work(self):
        automatic = replace(self.cfg, automatic_download=True)
        self.fresh(REEL)
        self.put(url=REEL, note="shared twice")
        scans = []

        def reload_config():
            # The owner turns the setting on after the first job of this session has settled.
            scans.append(None)
            return automatic if len(scans) > 1 else self.cfg

        downloads, outcomes = self.watch(downloads=None, reload_config=reload_config)
        self.assertEqual(downloads, 1)
        self.assertEqual(outcomes, ["needs_review", "knowledge_extracted"])
        self.assertEqual(self.acquisition_events()[-1], {"requeued": 1})
        self.assertEqual([j["state"] for j in self.jobs()], ["completed", "completed"])
        self.assertEqual(self.found(), 1)

    def test_a_refused_download_is_recorded_and_not_queued_again(self):
        automatic = replace(self.cfg, automatic_download=True)

        def refused(config, post, mode, tools, conn, *, destination):
            self.downloads.append(post["id"])
            raise ProcessingError("access_unavailable")

        self.fetch = refused
        self.fresh(REEL)
        self.assertEqual(self.watch(downloads=None, config=automatic), (1, ["needs_review"]))
        self.assertTrue({"access_unavailable", "media_evidence_unavailable"} <= set(self.flags()))
        self.assertEqual(self.watch(downloads=None, config=automatic), (0, []))
        self.assertEqual(len(self.jobs()), 1)

    def test_a_temporary_download_failure_keeps_the_job_for_a_retry(self):
        def limited(config, post, mode, tools, conn, *, destination):
            self.downloads.append(post["id"])
            raise ProcessingError("rate_limited", retryable=True)

        self.fetch = limited
        self.fresh(REEL)
        self.watch(downloads=True)
        settled = [e for e in self.events if e["state"] == "settled"]
        self.assertEqual([e["job_state"] for e in settled], ["retry_wait"])
        self.assertEqual([j["state"] for j in self.jobs()], ["retry_wait"])
        with database(self.cfg.database, readonly=True) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM records").fetchone()[0], 0)

    def test_sources_of_every_platform_are_listed_and_indexed(self):
        for link, creator in (
            (self.LINKS[1], "maker"),
            (URL, "example"),
            ("https://example.com/a", "example.com"),
            (REEL, None),
        ):
            with self.subTest(link=link):
                key = self.fresh(link)
                self.watch(downloads=False)
                with database(self.cfg.database) as conn:
                    self.assertEqual(inbox.search.update(conn, self.cfg), [])
                    self.assertEqual(inbox.search.pending(conn), 0)
                    listed = retrieval.source(conn, self.cfg, key)
                    self.assertEqual(listed["creator"], creator)

    def test_a_tiktok_short_link_needs_its_real_address_first(self):
        self.mark_relevant(self.fresh("https://vm.tiktok.com/ZMabc123/"))
        # Without download permission the monitor resolves nothing and downloads nothing.
        self.assertEqual(self.watch(downloads=False), (0, ["incomplete"]))

    def test_allowed_downloads_resolve_a_new_short_link_before_its_job(self):
        target = self.LINKS[1]
        self.redirect = lambda url, *, allowed_hosts: (target, [url])
        self.fresh("https://vm.tiktok.com/ZMabc123/")
        self.assertEqual(self.watch(downloads=True), (1, ["knowledge_extracted"]))
        checked = [e["reason_code"] for e in self.events if e["state"] == "link_checked"]
        self.assertEqual(checked, ["link_resolved"])
        with database(self.cfg.database, readonly=True) as conn:
            sources = [row[0] for row in conn.execute("SELECT id FROM sources")]
            moved = {row[0] for row in conn.execute("SELECT source_id FROM processing_jobs")}
        self.assertEqual(len(sources), 1)
        self.assertTrue(sources[0].startswith("tiktok-"))
        self.assertEqual(moved, set(sources))

    def test_allowed_downloads_resolve_an_instagram_share_link(self):
        self.redirect = lambda url, *, allowed_hosts, found: (REEL, [url, REEL])
        key = self.fresh("https://www.instagram.com/share/reel/BAsynthetic/")
        self.assertTrue(key.startswith("instagram-share-"))
        self.assertEqual(self.watch(downloads=True), (1, ["knowledge_extracted"]))
        self.assertEqual({row["source_id"] for row in self.rows()}, {self.downloads[0]})

    def test_an_instagram_share_link_that_needs_a_login_is_reported(self):
        def login(url, *, allowed_hosts, found):
            return "https://www.instagram.com/accounts/login/", [url]

        self.redirect = login
        key = self.fresh("https://www.instagram.com/share/reel/BAsynthetic/")
        self.assertEqual(self.watch(downloads=True), (0, ["needs_review"]))
        flags = records.current_record(records.job_path(self.cfg, key))["review_flags"]
        self.assertIn("source_identity_unresolved", flags)

    def test_a_short_link_that_cannot_be_resolved_is_reported_and_not_downloaded(self):
        def refuse(url, *, allowed_hosts):
            raise RequestError("Redirect left the allowed hosts.", "unsupported_url")

        self.redirect = refuse
        self.fresh("https://vm.tiktok.com/ZMabc123/")
        self.assertEqual(self.watch(downloads=True), (0, ["needs_review"]))
        checked = [e["reason_code"] for e in self.events if e["state"] == "link_checked"]
        self.assertEqual(checked, ["unsupported_url"])
        with database(self.cfg.database, readonly=True) as conn:
            key = conn.execute("SELECT id FROM sources").fetchone()[0]
        flags = records.current_record(records.job_path(self.cfg, key))["review_flags"]
        self.assertIn("source_identity_unresolved", flags)


BROWSER = Path(capture.__file__).parent / "browser"


class CommandTests(Case):
    def setUp(self):
        super().setUp()
        self.file = self.root / "config.toml"
        self.configure(f"[capture]\ndirectory = '{self.folder}'\n")

    def configure(self, extra=""):
        text = f"[paths]\nworkspace = '{self.cfg.workspace}'\n{extra}"
        self.file.write_text(text, encoding="utf-8")

    def run_cli(self, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            found = cli.main(["--config", str(self.file), "capture", *map(str, args)])
        self.assertEqual(found, code, out.getvalue() + err.getvalue())
        return out.getvalue() + err.getvalue()

    def tree(self):
        return {
            p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()
        }

    def test_read_only_commands_write_nothing(self):
        good = self.put(url=URL)
        self.put(priority=500)
        (self.folder / "late.akb.json").write_bytes(b"{")
        before = self.tree()
        preview = json.loads(self.run_cli("scan", "--dry-run", "--json"))
        self.assertEqual(self.counts(preview), (1, 0, 1, 1))
        status = json.loads(self.run_cli("status", "--json"))
        self.assertEqual(
            [status[k] for k in ("ready", "invalid", "waiting", "rejected")], [1, 1, 1, 0]
        )
        self.assertIn("Valid:", self.run_cli("validate", good))
        self.run_cli("validate", self.folder / "late.akb.json", code=2)
        self.assertEqual(self.tree(), before)
        self.assertFalse(self.cfg.database.exists())

    def test_create_scan_and_status(self):
        (self.root / "photo.png").write_bytes(PNG)
        made = json.loads(self.run_cli("create", "--file", self.root / "photo.png", "--json"))
        self.run_cli("create", "--text", TEXT, "--title", "Springs", "--collection", "Motion")
        self.run_cli("create", "--url", URL, "--priority", "80")
        self.assertIn(made["file"], self.names())
        self.assertFalse(self.cfg.database.exists())
        result = json.loads(self.run_cli("scan", "--limit", "2", "--json"))
        self.assertEqual((result["accepted"], result["remaining"]), (2, 1))
        self.assertIn("accepted 1", self.run_cli("scan"))
        self.assertIn("monitor is not running", self.run_cli("status"))
        self.assertEqual(len(self.jobs()), 3)
        for wrong in (("--url", "http://localhost/"), ("--text", "x", "--priority", "101")):
            self.run_cli("create", *wrong, code=2)
        self.assertEqual(self.names(), [])

    def test_import_takes_one_file_from_anywhere_and_leaves_it(self):
        path = self.put(url=URL).replace(self.root / "from-usb.json")
        self.configure()
        self.assertIn("accepted", self.run_cli("import", path))
        self.assertIn("duplicate", self.run_cli("import", path))
        self.assertTrue(path.exists())
        self.assertIn("Capture is off", self.run_cli("status"))
        self.run_cli("scan", code=2)

    def test_names_from_other_devices_cannot_control_the_terminal(self):
        item = {"state": "waiting", "file": "a\x1b[2J\u202eb", "reason_code": "x", "message": "y"}
        line = describe(item)
        self.assertNotIn("\x1b", line)
        self.assertNotIn("\u202e", line)

    # The browser button.

    def test_the_command_shows_the_packaged_button_and_changes_nothing(self):
        before = self.tree()
        found = json.loads(self.run_cli("browser", "--json"))
        self.assertTrue((Path(found["extension"]) / "manifest.json").is_file())
        self.assertIn("Load unpacked", self.run_cli("browser"))
        self.assertEqual(self.tree(), before)

    def test_the_button_can_only_save_files_after_a_click(self):
        manifest = json.loads((BROWSER / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(
            manifest["permissions"], ["activeTab", "contextMenus", "downloads", "storage"]
        )
        for name in ("host_permissions", "optional_host_permissions", "content_scripts"):
            self.assertNotIn(name, manifest)
        code = "".join(p.read_text(encoding="utf-8") for p in BROWSER.glob("*.js"))
        for call in ("fetch(", "XMLHttpRequest", "WebSocket", "sendNativeMessage", "eval("):
            self.assertNotIn(call, code)
        self.assertIn(f'FOLDER = "{BROWSER_FOLDER}"', code)
        # The settings page loads nothing from the network.
        self.assertNotIn("http", (BROWSER / "options.html").read_text(encoding="utf-8"))

    @unittest.skipUnless(shutil.which("node"), "Node.js runs the browser code")
    def test_the_button_accepts_only_folders_inside_the_download_folder(self):
        good = {"AKB Capture": "AKB Capture", " Work\\AKB / ": "Work/AKB", "Ünï/a-b_c": "Ünï/a-b_c"}
        bad = ["", " ", "C:\\Downloads\\AKB", "D:", "/home/me", "\\\\server\\share", "~/x"]
        bad += [
            "../up",
            "a/../b",
            "a//b",
            ".hidden",
            "a.",
            "CON",
            "com1.txt",
            "a:b",
            "a?",
            "%TEMP%",
        ]
        bad += ["a\u202eb", "x" * 121]
        paths = [
            "C:\\Downloads\\AKB Capture",
            "/home/me/Downloads/AKB Capture",
            "/tmp/$HOME",
            'a"b',
        ]
        found = self.run_browser_code(
            "folder.js",
            "({ checkFolder, akbCommand, parentFolder }, [names, paths]) => [names.map(checkFolder),"
            " paths.map(akbCommand), paths.map((p) => parentFolder(p + '/x.akb.json'))]",
            [[*good, *bad], paths],
        )
        self.assertEqual([item.get("folder") for item in found[0][: len(good)]], [*good.values()])
        self.assertTrue(all(item.keys() == {"error"} for item in found[0][len(good) :]), found[0])
        self.assertEqual(
            found[1], [f'akb config set capture.directory "{p}"' for p in paths[:2]] + [None] * 2
        )
        self.assertEqual(found[2], paths)

    def run_browser_code(self, module, function, value):
        script = """
            let input = ""; for await (const part of process.stdin) input += part;
            const found = await import(process.argv[1]);
            console.log(JSON.stringify((%s)(found, JSON.parse(input))));
        """
        done = subprocess.run(
            ["node", "--input-type=module", "-e", script % function, (BROWSER / module).as_uri()],
            input=json.dumps(value),
            capture_output=True,
            encoding="utf-8",
            check=True,
            timeout=60,
        )
        return json.loads(done.stdout)

    def test_captures_are_collected_from_any_folder_the_user_chooses(self):
        for name in ("Downloads/AKB Capture", "Ünïcode & more/Work/AKB"):
            with self.subTest(name):
                self.folder = self.root / name
                self.folder.mkdir(parents=True)
                self.configure()
                self.assertIn("Capture is off", self.run_cli("status"))
                out = io.StringIO()
                with redirect_stdout(out):
                    code = cli.main(
                        ["--config", str(self.file), "config", "set", "capture.directory"]
                        + [str(self.folder)]
                    )
                self.assertEqual(code, 0, out.getvalue())
                self.put(url=URL)
                self.assertIn("accepted 1", self.run_cli("scan"))
                self.assertEqual(self.names(), [])

    @unittest.skipUnless(shutil.which("node"), "Node.js runs the browser code")
    def test_files_from_the_button_are_accepted(self):
        page = {"url": URL, "title": "  Synthetic\u0000 \U0001f331 " + "x" * 300}
        text = {"url": "https://example.com/a", "text": "One\r\ntwo\u0007 \ud800", "title": "T"}
        refused = [{"url": "chrome://settings"}, {}, {"url": "https://e.co/" + "a" * 2048}]
        refused.append({"text": "x" * 1024 * 1024})
        made = self.run_browser_code(
            "capture.js",
            "({ buildCapture }, items) => items.map((item) =>"
            " buildCapture(item, crypto.randomUUID(), new Date().toISOString()))",
            [page, text, *refused],
        )
        self.assertEqual(made[2:], [None] * 4)
        self.assertEqual(len(made[0]["title"]), 200)
        self.assertEqual(made[1]["text"], "One\ntwo \ufffd")
        self.assertEqual(made[1]["note"], "Selected on https://example.com/a")
        for document in made[:2]:
            self.write(document)
        # A download that is still being written has another name.
        (self.folder / "x.akb.json.crdownload").write_text("{", encoding="utf-8")
        self.assertEqual(self.counts(self.scan()), (2, 0, 0, 0))
        self.assertEqual(self.names(), ["x.akb.json.crdownload"])


class SettingTests(Case):
    def load(self, text):
        file = self.root / "config.toml"
        file.write_text(text, encoding="utf-8")
        return load_config(file, environ={})

    def test_capture_is_off_until_a_safe_folder_is_set(self):
        self.assertIsNone(self.load("").capture.directory)
        self.assertEqual(
            self.load("[capture]\ndirectory = 'captures'\n").capture.directory, self.folder
        )
        for text in (
            "[capture]\ndirectory = '.akb/captures'\n",
            "[capture]\ndirectory = '.akb'\n",
            "[capture]\ndirectory = 'https://example.com/x'\n",
            "[capture]\ndirectory = 5\n",
        ):
            with self.subTest(text=text), self.assertRaises(RequestError):
                self.load(text)
        with self.assertRaises(RequestError) as caught:
            capture.scan(replace(self.cfg, capture=CaptureConfig()))
        self.assertEqual(caught.exception.code, "capture_not_configured")

    def test_agents_see_captured_work_but_neither_the_folder_nor_the_note(self):
        self.assertTrue(scoped_config("capture.directory"))
        self.put(url=URL, note="private note")
        self.scan()
        visible = {name: self.rows()[0][name] for name in SUBMISSION_FIELDS}
        self.assertEqual(visible["runtime_channel"], "capture")
        self.assertNotIn("private note", json.dumps(visible))


if __name__ == "__main__":
    unittest.main()
