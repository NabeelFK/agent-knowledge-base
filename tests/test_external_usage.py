"""One daily allowance for every external AI request, whichever command sends it."""

import io
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import scripted
from test_queue_worker import _cfg, _synthesis_reply

from akb import (
    cli,
    external_usage,
    import_window,
    inbox,
    queue_service,
    queue_worker,
    reassessment,
    scheduler,
    storage,
)
from akb.config import ProvidersConfig
from akb.external_usage import DirectRequests, ExternalAllowanceReached
from akb.importers.instagram import parse_export
from akb.inbox_cli import route_acknowledgement
from akb.intelligence.providers import (
    ProviderError,
    ProviderRouter,
    WorkloadAuthorization,
    build_provider,
)
from akb.storage import database, now, save_import

FIXTURES = Path(__file__).parent / "fixtures"
UNCLEAR = {"subject": "Unclear", "topic": "none of these"}
RACE = """
import sys
from pathlib import Path
from akb.config import load_config
from akb.external_usage import DirectRequests, ExternalAllowanceReached
from akb.storage import database
config = load_config(Path(sys.argv[1]), environ={})
sent = 0
with database(config.database) as conn:
    requests = DirectRequests(conn, config, "race")
    print("ready", flush=True)
    sys.stdin.readline()
    try:
        for _ in range(4):
            requests.begin("claude-cli", "synthesis", "")
            sent += 1
            requests.finish(None)
    except ExternalAllowanceReached:
        pass
print(sent)
"""


class Case(unittest.TestCase):
    LIMIT = 3

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        (self.root / "workspace").mkdir()
        self.file = self.root / "config.toml"
        self.file.write_text(
            f'[paths]\nworkspace = "{(self.root / "workspace").as_posix()}"\n'
            '[providers]\ndefault = "claude-cli"\nallow_external = true\n'
            'allowed_external = ["claude-cli"]\nallow_external_reassessment = true\n'
            f"unattended_max_requests_per_day = {self.LIMIT}\n",
            encoding="utf-8",
        )
        self.config = cli.load_config(self.file, environ={})
        with database(self.config.database) as conn:
            self.job = inbox.submit_text(conn, self.config, "Synthetic note.")["job"]["id"]

    def marker(self, conn, number, *, provider="claude-cli", operation="external_synthesis", at=""):
        stamp = at or now()
        with conn:
            conn.execute(
                "INSERT INTO job_dispatch_markers (id, job_id, attempt_id, operation, provider_id, "
                "model_id, status, quota_uncertain, created_at, updated_at) "
                "VALUES (?, ?, 'attempt', ?, ?, '', 'persisted', 0, ?, ?)",
                (f"disp-{number}", self.job, operation, provider, stamp, stamp),
            )

    def used(self):
        with database(self.config.database, readonly=True) as conn:
            return external_usage.allowance(conn, self.config)["used"]

    def fill(self):
        with database(self.config.database) as conn:
            for number in range(self.LIMIT):
                self.marker(conn, number)

    def claude(self, answers):
        return patch(
            "akb.intelligence.providers.ClaudeCLIProvider.chat",
            side_effect=scripted.replies(answers),
        )

    @contextmanager
    def ready(self):
        """Present an installed client, so that the real readiness checks pass."""
        version = "akb.intelligence.providers.detect_installed_version"
        with (
            patch("shutil.which", return_value="claude"),
            patch(version, return_value="2.1.347 (Claude Code)"),
        ):
            yield

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--config", str(self.file), *args])
        return code, out.getvalue(), err.getvalue()


class CountTests(Case):
    def test_only_external_inference_of_today_counts(self):
        with database(self.config.database) as conn:
            self.marker(conn, 1)
            self.marker(conn, 2, operation="synthesis")
            self.marker(conn, 3, provider="ollama")
            self.marker(conn, 4, provider="instagram", operation="media_acquisition")
            self.marker(conn, 5, at="2020-01-01T10:00:00+00:00")
            requests = DirectRequests(conn, self.config, "extract")
            requests.begin("claude-cli", "vision", "sonnet")
            requests.finish(None)
        self.assertEqual(self.used(), 3)

    def test_every_retry_counts_and_the_limit_stops_the_next_one(self):
        with database(self.config.database) as conn:
            requests = DirectRequests(conn, self.config, "extract")
            requests.begin("openai-api", "synthesis", "model")
            requests.retry()
            requests.retry()
            with self.assertRaises(ExternalAllowanceReached):
                requests.retry()
            states = [row[0] for row in conn.execute("SELECT status FROM external_requests")]
        self.assertEqual(states, ["uncertain"] * 3)

    def test_outcomes_are_kept_apart(self):
        failed = ProviderError("synthetic", "rate_limited", provider="claude-cli")
        unknown = ProviderError("synthetic", "timeout", provider="claude-cli")
        with database(self.config.database) as conn:
            requests = DirectRequests(conn, self.config, "extract")
            for error in (failed, unknown, KeyboardInterrupt()):
                requests.begin("claude-cli", "synthesis", "")
                requests.finish(error)
            states = [row[0] for row in conn.execute("SELECT status FROM external_requests")]
        self.assertEqual(states, ["failed", "uncertain", "uncertain"])

    def test_a_transport_retry_is_reported_before_it_is_sent(self):
        provider = build_provider(
            replace(self.config, providers=replace(self.config.providers, retries=2)), "openai-api"
        )
        seen = []
        provider.before_retry = lambda: seen.append("retry")
        broken = HTTPError("https://api.example.invalid", 503, "busy", None, None)
        with (
            patch("akb.intelligence.providers.build_opener") as opener,
            patch("akb.intelligence.providers.time.sleep"),
            self.assertRaises(ProviderError),
        ):
            opener.return_value.open.side_effect = [broken, URLError("lost"), broken]
            provider._post_json("https://api.example.invalid", {}, {})
        self.assertEqual(seen, ["retry", "retry"])

    def test_concurrent_processes_share_the_last_requests(self):
        environment = {**os.environ, "PYTHONPATH": str(Path(cli.__file__).parents[1])}
        workers = [
            subprocess.Popen(
                [sys.executable, "-B", "-c", RACE, str(self.file)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                env=environment,
                text=True,
            )
            for _ in range(4)
        ]
        for worker in workers:
            self.assertEqual(worker.stdout.readline().strip(), "ready")
        for worker in workers:
            worker.stdin.write("go\n")
            worker.stdin.flush()
        sent = [int(worker.communicate(timeout=60)[0]) for worker in workers]
        self.assertEqual(sum(sent), self.LIMIT)
        self.assertEqual(self.used(), self.LIMIT)


class CommandTests(Case):
    def setUp(self):
        super().setUp()
        self.posts = parse_export(FIXTURES / "instagram-posts.json")
        with database(self.config.database) as conn:
            save_import(conn, self.posts)

    def test_direct_extraction_counts_and_stops_cleanly(self):
        with self.ready(), self.claude([UNCLEAR] * 9) as chat:
            self.run_cli("extract", "--limit", "1", "--no-download")
            self.assertGreater(chat.call_count, 0)
            self.assertEqual(self.used(), chat.call_count)
        self.fill()
        with self.ready(), self.claude([]) as chat:
            code, _, err = self.run_cli("extract", "--limit", "5", "--no-download")
            chat.assert_not_called()
        self.assertEqual(code, 1)
        self.assertIn("allowance is used", err)
        # Nothing was marked as failed, so the sources stay eligible.
        saved = list((self.config.workspace / "extractions").glob("*/failure.json"))
        self.assertEqual(saved, [])

    def test_setup_processing_reports_the_used_allowance(self):
        self.fill()
        with self.ready(), self.claude([]) as chat:
            result = import_window.run(self.file, {"action": "process", "limit": 1})
            chat.assert_not_called()
        self.assertIn("allowance is used", result["error"])

    def test_reassessment_stops_and_resumes_where_it_was(self):
        with database(self.config.database) as conn:
            self.marker(conn, 1)
            self.marker(conn, 2)
        selection = reassessment.Selection()
        with self.ready(), self.claude([UNCLEAR] * 9) as chat:
            result = reassessment.execute(self.config, selection, 2)
            self.assertEqual(chat.call_count, 1, result)
            self.assertEqual(result["stopped"], external_usage.DAILY_LIMIT)
            self.assertEqual(result["totals"]["failed"] if "failed" in result["totals"] else 0, 0)
            raised = replace(
                self.config,
                providers=replace(self.config.providers, unattended_max_requests_per_day=9),
            )
            again = reassessment.resume(raised, result["run_id"])
            self.assertEqual(chat.call_count, 2)
        self.assertNotIn("stopped", again)
        self.assertEqual(self.used(), 4)

    def test_the_owner_can_raise_the_allowance_without_a_new_default(self):
        name = "providers.unattended_max_requests_per_day"
        self.assertEqual(ProvidersConfig().unattended_max_requests_per_day, 50)
        for value, code in (("4000", 0), ("5000", 0), ("5001", 2), ("0", 2)):
            with (
                self.subTest(value=value),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(
                    cli.main(["--config", str(self.file), "config", "set", name, value]), code
                )

    def test_a_provider_test_is_one_request(self):
        args = ("providers", "test", "claude-cli", "--yes", "--allow-external")
        with self.ready(), self.claude([{"ok": True}]):
            code, _, err = self.run_cli(*args)
        self.assertEqual((code, self.used()), (0, 1), err)
        self.fill()
        with self.ready(), self.claude([]) as chat:
            code, _, err = self.run_cli(*args)
            chat.assert_not_called()
        self.assertNotEqual(code, 0)
        self.assertIn("allowance is used", err)

    def test_local_requests_are_free_even_at_the_limit(self):
        self.fill()
        local = replace(self.config, providers=replace(self.config.providers, default="ollama"))
        with database(local.database) as conn:
            router = ProviderRouter(local, accounting=DirectRequests(conn, local, "extract"))
            with patch("akb.intelligence.providers.OllamaProvider.chat", return_value={"ok": True}):
                router.chat("system", {}, {"type": "object"}, operation="synthesis")
        self.assertEqual(self.used(), self.LIMIT)

    def approval(self):
        return WorkloadAuthorization(
            provider="claude-cli",
            model="",
            operations=("relevance", "synthesis"),
            evidence_categories=("text",),
            source_ids=(),
            max_sources=1,
            max_requests=9,
            expires_at="2999-01-01T00:00:00+00:00",
            acknowledgement_token=route_acknowledgement("claude-cli"),
            supervised=True,
        )

    def queue_run(self, config):
        with patch("akb.scheduler.provider_readiness", return_value={"available": True}):
            return queue_worker.run_queue(
                config, job_id=self.job, no_download=True, workload_auth=self.approval()
            )

    def test_a_manual_queue_run_waits_for_the_next_day(self):
        self.fill()
        with (
            database(self.config.database) as conn,
            patch("akb.scheduler.provider_readiness", return_value={"available": True}),
        ):
            job = queue_service.get_job(conn, self.job)
            found = scheduler.evaluate_job_schedule(
                conn, self.config, job, workload_auth=self.approval()
            )
        self.assertEqual(found["decision"], "deferred_budget")
        self.assertEqual(found["reason_code"], external_usage.DAILY_LIMIT)
        self.assertTrue(found["next_eligible_at"].endswith("T00:00:00+00:00"))
        self.assertEqual(self.queue_run(self.config)["processed"], 0)
        with database(self.config.database) as conn:
            self.assertEqual(queue_service.get_job(conn, self.job)["attempts"], 0)

    def test_a_manual_queue_run_stops_at_the_limit_between_two_requests(self):
        with database(self.config.database) as conn:
            self.marker(conn, 1)
            self.marker(conn, 2)
        answer = _synthesis_reply("Synthetic note.")
        with self.ready(), self.claude([answer, scripted.insight()]) as chat:
            result = self.queue_run(self.config)["results"][0]
            self.assertEqual(chat.call_count, 1)
        self.assertEqual(result.get("error_code"), external_usage.DAILY_LIMIT, result)
        self.assertIn(result["job"]["state"], {"retry_wait", "deferred"})
        # The first answer was received and saved, so nothing waits for reconciliation.
        self.assertFalse(result["job"]["blocked_reason"])
        self.assertEqual(self.used(), self.LIMIT)


class MigrationTests(Case):
    def downgrade(self, conn):
        with conn:
            conn.execute("DROP TRIGGER keep_external_requests")
            conn.execute("DROP TABLE external_requests")
            conn.execute("PRAGMA user_version = 12")

    def snapshot(self):
        with closing(sqlite3.connect(self.config.database)) as conn:
            tables = [
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT LIKE '%fts%' "
                    "AND name != 'external_requests' ORDER BY name"
                )
            ]
            return {name: conn.execute(f'SELECT * FROM "{name}"').fetchall() for name in tables}

    def test_an_earlier_database_keeps_every_row_and_its_usage(self):
        with database(self.config.database) as conn:
            save_import(conn, parse_export(FIXTURES / "instagram-posts.json"))
        with self.ready(), self.claude([UNCLEAR] * 2):
            reassessment.execute(self.config, reassessment.Selection(), 1)
        with database(self.config.database) as conn:
            self.marker(conn, 1)
            self.downgrade(conn)
        before = self.snapshot()
        self.assertTrue(before["reassessment_items"])
        # An older database is still readable, and nothing changes until a command writes.
        self.assertEqual(self.used(), 1)
        self.assertEqual(self.snapshot(), before)
        with database(self.config.database) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], storage.VERSION)
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.used(), 1)

    def test_an_interrupted_upgrade_changes_nothing(self):
        with database(self.config.database) as conn:
            self.downgrade(conn)
        before = self.snapshot()
        broken = storage.REQUEST_LEDGER_SCHEMA.replace(
            "PRAGMA user_version = 13;", "SELECT nonexistent();"
        )
        with (
            patch.object(storage, "REQUEST_LEDGER_SCHEMA", broken),
            self.assertRaises(sqlite3.Error),
            database(self.config.database),
        ):
            self.fail("The upgrade should not succeed.")
        self.assertEqual(self.snapshot(), before)
        with database(self.config.database) as conn:
            self.assertTrue(storage.request_ledger(conn))

    def test_removing_a_job_keeps_its_requests_counted_once(self):
        with database(self.config.database) as conn:
            self.marker(conn, 1)
            self.marker(conn, 2, provider="ollama")
            with conn:
                source = queue_service.get_job(conn, self.job)["source_id"]
                conn.execute("DELETE FROM processing_jobs WHERE source_id = ?", (source,))
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM job_dispatch_markers").fetchone()[0], 0
            )
        self.assertEqual(self.used(), 1)


class CooldownTests(unittest.TestCase):
    def test_clearing_ends_the_owner_hold_and_nothing_else(self):
        with tempfile.TemporaryDirectory() as temp:
            config = _cfg(Path(temp).resolve())
            config = replace(
                config, providers=replace(config.providers, unattended_max_requests_per_day=9)
            )
            with database(config.database) as conn:
                job = inbox.submit_text(conn, config, "Synthetic note.")["job"]["id"]
                with conn:
                    conn.execute(
                        "UPDATE processing_jobs SET state = 'blocked', "
                        "blocked_reason = 'external_outcome_uncertain' WHERE id = ?",
                        (job,),
                    )
                    conn.execute(
                        "INSERT INTO job_dispatch_markers (id, job_id, attempt_id, operation, "
                        "provider_id, model_id, status, quota_uncertain, created_at, updated_at) "
                        "VALUES ('disp-1', ?, 'attempt', 'external_vision', 'claude-cli', '', "
                        "'uncertain', 1, ?, ?)",
                        (job, now(), now()),
                    )
                for code in ("authentication_required", "billing_required", "rate_limited"):
                    with self.subTest(code=code):
                        scheduler.record_provider_failure(
                            conn, config, "claude-cli", error_code=code, error_summary="synthetic"
                        )
                        self.assertIsNotNone(
                            scheduler.active_cooldown_for(conn, "claude-cli", now())
                        )
                        scheduler.clear_provider_cooldown(conn, "claude-cli")
                        self.assertIsNone(scheduler.active_cooldown_for(conn, "claude-cli", now()))
                        state = scheduler.get_provider_runtime(conn, "claude-cli")["states"][0]
                        self.assertFalse(state["owner_action_required"])
                        self.assertEqual(state["availability"], "unknown")
                        self.assertEqual(state["last_error_code"], code)
                stored = queue_service.get_job(conn, job)
                self.assertEqual(stored["state"], "blocked")
                self.assertEqual(stored["blocked_reason"], "external_outcome_uncertain")
                self.assertEqual(queue_service.unreconciled_job(conn, stored["source_id"]), job)
                self.assertEqual(external_usage.allowance(conn, config)["used"], 1)
                status = conn.execute("SELECT status FROM job_dispatch_markers").fetchone()[0]
                self.assertEqual(status, "uncertain")


if __name__ == "__main__":
    unittest.main()
