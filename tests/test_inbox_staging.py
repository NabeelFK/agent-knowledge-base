"""Resumable file staging for repeatable deliveries, independent of any transport."""

import hashlib
import tempfile
import unittest
from pathlib import Path

from akb import capture, inbox
from akb.config import load_config
from akb.errors import RequestError
from akb.storage import database

DATA = b"# Synthetic note\n\nResumable staging keeps verified bytes.\n"


class ResumableStagingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        workspace = Path(tmp.name).resolve() / "workspace"
        workspace.mkdir()
        self.cfg = load_config(None, overrides={"paths.workspace": str(workspace)}, environ={})
        self.staged = workspace / "inbox" / "staged"

    def delivery(self, name="synthetic-1", data=DATA):
        return inbox.Delivery(
            capture.delivery_id(name, "akb-test"),
            hashlib.sha256(name.encode() + data).hexdigest(),
            hashlib.sha256(data).hexdigest(),
            {"origin": "test"},
            resumable_file=True,
        )

    def submit(self, delivery, data=DATA):
        with database(self.cfg.database) as conn:
            return inbox.submit_file(
                conn, self.cfg, Path("note.md"), content=data, delivery=delivery
            )

    def files(self):
        return sorted(path.name for path in self.staged.iterdir()) if self.staged.exists() else []

    def test_staged_name_follows_the_delivery_and_repeats_add_nothing(self):
        delivery = self.delivery()
        self.submit(delivery)
        self.assertEqual(self.files(), [delivery.submission_id + ".md"])
        self.submit(delivery)
        self.assertEqual(self.files(), [delivery.submission_id + ".md"])
        with database(self.cfg.database, readonly=True) as conn:
            rows = conn.execute("SELECT id, staged_path FROM inbox_submissions").fetchall()
        self.assertEqual(
            [tuple(row) for row in rows],
            [(delivery.submission_id, f"inbox/staged/{delivery.submission_id}.md")],
        )

    def test_complete_temporary_write_is_published_after_an_interruption(self):
        delivery = self.delivery()
        self.staged.mkdir(parents=True)
        temp = self.staged / f".{delivery.submission_id}.md.tmp"
        temp.write_bytes(DATA)
        self.assertEqual(inbox.resume_delivery_file(self.cfg, delivery, ".md"), DATA)
        self.assertEqual(self.files(), [delivery.submission_id + ".md"])
        self.submit(delivery)
        self.assertEqual(self.files(), [delivery.submission_id + ".md"])

    def test_incomplete_temporary_write_is_discarded(self):
        delivery = self.delivery()
        self.staged.mkdir(parents=True)
        temp = self.staged / f".{delivery.submission_id}.md.tmp"
        temp.write_bytes(DATA[:10])
        self.assertIsNone(inbox.resume_delivery_file(self.cfg, delivery, ".md"))
        self.assertEqual(self.files(), [])
        self.submit(delivery)
        self.assertEqual((self.staged / f"{delivery.submission_id}.md").read_bytes(), DATA)

    def test_changed_staged_bytes_are_refused(self):
        delivery = self.delivery()
        self.submit(delivery)
        (self.staged / f"{delivery.submission_id}.md").write_bytes(DATA + b"changed\n")
        with self.assertRaises(RequestError) as caught:
            inbox.resume_delivery_file(self.cfg, delivery, ".md")
        self.assertEqual(caught.exception.code, "changed_file_content")

    def test_identical_bytes_staged_earlier_are_reused(self):
        first = self.delivery("synthetic-1")
        self.submit(first)
        second = self.delivery("synthetic-2")
        with database(self.cfg.database) as conn:
            found = inbox.resume_delivery_file(self.cfg, second, ".md", conn=conn)
        self.assertEqual(found, DATA)
        self.assertEqual(self.files(), [first.submission_id + ".md"])

    def test_missing_bytes_without_a_prior_copy_need_acquisition(self):
        self.assertIsNone(inbox.resume_delivery_file(self.cfg, self.delivery(), ".md"))
        self.assertEqual(self.files(), [])


if __name__ == "__main__":
    unittest.main()
