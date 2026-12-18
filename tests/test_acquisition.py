"""Rules of automatic media acquisition: recovery, settled jobs, permission and isolation."""

import ast
import tempfile
import unittest
from argparse import Namespace
from dataclasses import replace
from pathlib import Path

from test_queue_worker import _cfg

from akb import acquisition, cli, ingestion, queue_service
from akb.agent_operations import scoped_config
from akb.config import load_config
from akb.records import job_path
from akb.storage import database

SRC = Path(__file__).resolve().parents[1] / "src" / "akb"
REEL = {
    "id": "instagram-53594e5448455449433031",
    "platform": "instagram",
    "kind": "reel",
    "captions_original": [],
}


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cfg = _cfg(self.root)


class RecoveryRuleTests(Case):
    def check(self, flags, *, post=REEL, status="needs_review"):
        return acquisition.recoverable(
            self.cfg, post, {"status": status, "review_flags": sorted(flags)}
        )

    def test_a_result_that_lacked_only_permission_is_recovered(self):
        self.assertTrue(self.check({"media_download_not_permitted", "media_evidence_unavailable"}))
        self.assertTrue(self.check({"media_download_not_permitted"}, status="incomplete"))

    def test_results_written_before_automatic_acquisition_are_recognized(self):
        # A captionless video was left for the reader, never downloaded.
        self.assertTrue(self.check({"caption_routing_unconfirmed"}))
        # A video whose detail is in the media was left without it.
        captioned = {**REEL, "captions_original": ["Spring timing"]}
        self.assertTrue(self.check({"media_evidence_unavailable"}, post=captioned))
        # A caption the model could not settle is the reader's question, not a download's.
        self.assertFalse(self.check({"caption_routing_unconfirmed"}, post=captioned))

    def test_attempted_or_settled_results_are_never_recovered(self):
        for failed in acquisition.ACQUISITION_FAILED:
            with self.subTest(flag=failed):
                self.assertFalse(self.check({failed, "media_evidence_unavailable"}))
        for status in ("complete", "irrelevant"):
            with self.subTest(status=status):
                self.assertFalse(self.check({"media_download_not_permitted"}, status=status))
        self.assertFalse(acquisition.recoverable(self.cfg, REEL, None))

    def test_unsupported_or_already_acquired_media_is_not_recovered(self):
        image = {**REEL, "kind": "image"}
        short = {
            **REEL,
            "platform": "tiktok",
            "kind": "short_unresolved",
            "identity_resolved": False,
        }
        for post in (image, short):
            with self.subTest(kind=post["kind"]):
                self.assertFalse(self.check({"media_download_not_permitted"}, post=post))
        (job_path(self.cfg, REEL["id"]) / "media").mkdir(parents=True)
        self.assertFalse(self.check({"media_download_not_permitted"}))


class SettledJobTests(Case):
    """A finished attempt whose source still needs work does not count as settled."""

    def source(self, conn):
        found = ingestion.register_url(conn, "https://www.instagram.com/reel/SYNTHETIC01/")
        return found["source_id"]

    def finish(self, conn, job, outcome):
        with conn:
            conn.execute(
                "UPDATE processing_jobs SET state = 'completed', outcome_summary = ? WHERE id = ?",
                (outcome, job["id"]),
            )

    def test_only_settled_outcomes_stop_a_new_job(self):
        for outcome, action in (
            ("needs_review", "created_job"),
            ("incomplete", "created_job"),
            ("knowledge_extracted", "already_completed"),
            ("complete_missing_resources", "already_completed"),
            ("irrelevant", "already_completed"),
            ("irrelevant_manual_override", "already_completed"),
            # A job from before outcome summaries existed stays settled.
            ("", "already_completed"),
        ):
            with self.subTest(outcome=outcome), database(self.cfg.database) as conn:
                key = self.source(conn)
                with conn:
                    conn.execute("DELETE FROM processing_jobs")
                first = queue_service.enqueue_job(conn, self.cfg, key)["job"]
                self.finish(conn, first, outcome)
                again = queue_service.enqueue_job(conn, self.cfg, key)
                self.assertEqual(again["action"], action)
                preview = queue_service.enqueue_job(conn, self.cfg, key, dry_run=True)
                expected = "would_reuse_active_job" if action == "created_job" else action
                self.assertEqual(preview["action"], expected)


class PermissionTests(Case):
    def test_the_setting_is_off_by_default_and_outside_agent_scope(self):
        self.assertFalse(self.cfg.automatic_download)
        self.assertTrue(scoped_config("media.automatic_download"))
        file = self.root / "config.toml"
        file.write_text("[media]\nautomatic_download = true\n", encoding="utf-8")
        self.assertTrue(load_config(file, environ={}).automatic_download)

    def test_the_session_flag_is_three_way(self):
        parser = cli.parser()
        for flags, expected in (
            ([], None),
            (["--allow-download"], True),
            (["--no-download"], False),
        ):
            with self.subTest(flags=flags):
                parsed = parser.parse_args(["queue", "watch", *flags])
                self.assertIs(parsed.allow_download, expected)
        from akb.inbox_cli import _downloads

        on = replace(self.cfg, automatic_download=True)
        for config, flag, expected in (
            (self.cfg, None, False),
            (on, None, True),
            (on, False, False),
            (self.cfg, True, True),
        ):
            with self.subTest(setting=config.automatic_download, flag=flag):
                self.assertIs(_downloads(config, Namespace(allow_download=flag)), expected)

    def test_a_missing_workspace_reports_nothing_and_creates_nothing(self):
        self.assertEqual(acquisition.recover(self.cfg, permitted=True), {})
        self.assertFalse(self.cfg.database.exists())


class IsolationTests(unittest.TestCase):
    def test_acquisition_depends_on_no_capture_transport(self):
        for name in ("acquisition.py", "intelligence/pipeline.py"):
            with self.subTest(module=name):
                tree = ast.parse((SRC / name).read_text(encoding="utf-8"))
                imported = set()
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom):
                        imported.add(node.module or "")
                        imported.update(alias.name for alias in node.names)
                    elif isinstance(node, ast.Import):
                        imported.update(alias.name for alias in node.names)
                self.assertFalse({m for m in imported if "telegram" in m or "discord" in m})


if __name__ == "__main__":
    unittest.main()
