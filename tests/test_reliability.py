"""Queue continuation, source identity, recovery after interruption, and reuse of finished work."""

import io
import json
import os
import signal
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
from unittest.mock import Mock, patch

import scripted
from test_queue_watch import Clock
from test_queue_worker import _cfg, _FakeClient, _synthesis_reply

from akb import (
    cli,
    inbox,
    ingestion,
    processing,
    queue_service,
    queue_watch,
    queue_worker,
    reassessment,
    records,
    scheduler,
)
from akb.config import load_config
from akb.errors import AKBError, LocalServiceError, ProcessingError, RequestError
from akb.intelligence import pipeline
from akb.intelligence.evidence import (
    INSIGHT_SCHEMA,
    KNOWLEDGE_SCHEMA,
    OFF_TOPIC,
    ROUTE_SCHEMA,
    VISION_SCHEMA,
    Evidence,
    ground,
    topic_schema,
)
from akb.intelligence.preparation import synthesis_chunks
from akb.intelligence.providers import WorkloadAuthorization
from akb.intelligence.spans import display_text
from akb.models import SMALL_EN
from akb.paths import managed_child
from akb.storage import database, processor_lock

TEXT = "Use a 280ms transition for the synthetic spring animation."
OTHER = "Another synthetic drawer uses a 340ms transition."
SHORT = "https://vm.tiktok.com/ZMabc123/"
CANONICAL = "https://www.tiktok.com/@maker/video/7123456789012345678"
PAST = "2020-01-01T00:00:00+00:00"
FUTURE = "2099-01-01T00:00:00+00:00"


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cfg = _cfg(self.root)

    def connect(self):
        return database(self.cfg.database)

    def add(self, text=TEXT, priority=50):
        with self.connect() as conn:
            return inbox.submit_text(conn, self.cfg, text, priority=priority)["job"]

    def update(self, job, **values):
        names = ", ".join(f"{name} = ?" for name in values)
        with self.connect() as conn, conn:
            conn.execute(
                f"UPDATE processing_jobs SET {names} WHERE id = ?", (*values.values(), job)
            )

    def job(self, job):
        with self.connect() as conn:
            return queue_service.get_job(conn, job)

    def rows(self, sql, *params):
        with self.connect() as conn:
            return [tuple(row) for row in conn.execute(sql, params)]

    def client(self, *texts, **options):
        return _FakeClient([_synthesis_reply(text) for text in texts or (TEXT,) * 5], **options)

    def run_queue(self, client=None, **options):
        client = client or self.client()
        return queue_worker.run_queue(
            self.cfg, no_download=True, client_factory=lambda *_: client, **options
        )

    def fill(self, count, *, priority=90, **values):
        """Copy waiting jobs whose source does not exist, so none of them can run."""
        template = self.add("Template for synthetic waiting jobs.", priority=1)["id"]
        with self.connect() as conn, conn:
            row = dict(
                conn.execute("SELECT * FROM processing_jobs WHERE id = ?", (template,)).fetchone()
            )
            for _ in range(count):
                name = uuid.uuid4().hex
                copy = row | {"priority": priority, **values}
                copy |= {"id": f"job-{name}", "source_id": f"manual-{name[:24]}"}
                conn.execute(
                    f"INSERT INTO processing_jobs({', '.join(copy)})"
                    f" VALUES ({', '.join('?' * len(copy))})",
                    tuple(copy.values()),
                )
            conn.execute("DELETE FROM processing_jobs WHERE id = ?", (template,))


class ContinuationTests(Case):
    def watch(self, *texts, **options):
        clock = Clock()
        result = queue_watch.watch(
            self.cfg,
            utcnow=clock.now,
            monotonic=clock.monotonic,
            wait=clock.wait,
            client_factory=lambda *_: self.client(*texts),
            **options,
        )
        return result, clock.delays

    def test_pages_cover_every_job_once_in_priority_order(self):
        self.fill(450, priority=90)
        self.fill(5, priority=20, eligible_at=PAST)
        self.add(priority=100)
        found, position, pages = [], None, 0
        with self.connect() as conn:
            while position is not None or not pages:
                page, position = scheduler.candidate_page(
                    conn, self.cfg, after=position, now_iso=FUTURE
                )
                for entry in page:
                    # A caller may measure resources here, so no read snapshot stays open.
                    self.assertFalse(conn.in_transaction)
                    found.append(entry["job_id"])
                pages += 1
        expected = self.rows(
            "SELECT id FROM processing_jobs ORDER BY priority DESC, eligible_at, created_at, id"
        )
        self.assertEqual(found, [row[0] for row in expected])
        self.assertEqual((len(found), pages), (456, 3))

    def test_worker_and_monitor_reach_work_behind_thousands_of_blocked_jobs(self):
        self.fill(2500)
        job = self.add(priority=10)["id"]
        with self.connect() as conn:
            plan = scheduler.build_schedule_plan(conn, self.cfg)
        self.assertEqual(
            (plan["inspected"], plan["waiting_jobs"], plan["inspection_complete"]),
            (self.cfg.inbox.max_schedule_inspect, 2501, False),
        )
        result = self.run_queue(limit=1)
        self.assertEqual([item["job"]["id"] for item in result["results"]], [job])
        self.assertEqual(result["skipped_count"], 2500)
        self.assertEqual(len(result["skipped_schedule"]), queue_worker.MAX_REPORTED_SKIPS)
        second = self.add(OTHER, priority=10)["id"]
        found, delays = self.watch(OTHER, exit_when_idle=True)
        # Continuing a scan is not idle time.
        self.assertEqual((found["attempted"], delays), (1, []))
        self.assertEqual(self.job(second)["state"], "completed")

    def test_a_monitor_without_runnable_work_still_backs_off(self):
        self.fill(250)
        held = self.add(priority=5)["id"]
        self.update(held, blocked_reason="external_outcome_uncertain")
        result, delays = self.watch(max_runtime_seconds=20)
        self.assertEqual((result["attempted"], delays), (0, [2, 4, 8, 6]))
        self.assertEqual(self.job(held)["attempts"], 0)

    def test_a_console_stop_ends_a_long_idle_wait_quickly(self):
        settings = self.root / "settings.toml"
        settings.write_text(
            f'[paths]\nworkspace = "{self.cfg.workspace.as_posix()}"\n'
            "[watch]\npoll_seconds = 60\nidle_poll_seconds = 60\n",
            encoding="utf-8",
        )
        windows = os.name == "nt"
        monitor = subprocess.Popen(
            [sys.executable, "-B", "-m", "akb", "--config", str(settings)]
            + ["queue", "watch", "--json"],
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
            stdout=subprocess.PIPE,
            encoding="utf-8",
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if windows else 0,
        )
        self.addCleanup(monitor.stdout.close)
        self.addCleanup(monitor.wait, 5)
        self.addCleanup(monitor.kill)
        while json.loads(monitor.stdout.readline())["state"] != "idle":
            pass
        started = time.monotonic()
        monitor.send_signal(signal.CTRL_BREAK_EVENT if windows else signal.SIGTERM)
        self.assertEqual(monitor.wait(20), 0)
        self.assertLess(time.monotonic() - started, 10)

    def test_new_urgent_work_comes_first_after_each_job(self):
        self.fill(250)
        low = self.add(priority=10)["id"]
        added = []

        def factory(*_):
            if not added:
                added.append(self.add(OTHER, priority=95)["id"])
                return self.client(TEXT)
            return self.client(OTHER)

        self.add("A third synthetic panel uses 120ms.", priority=9)
        result = queue_worker.run_queue(self.cfg, limit=2, no_download=True, client_factory=factory)
        self.assertEqual([item["job"]["id"] for item in result["results"]], [low, *added])

    def test_a_claim_lost_to_another_change_does_not_end_the_batch(self):
        first = self.add(OTHER, priority=60)["id"]
        second = self.add()["id"]
        real = queue_service.claim_job_by_id

        def claim(conn, job, *args, **kwargs):
            if job == first:
                self.update(first, state="paused")
            return real(conn, job, *args, **kwargs)

        with patch("akb.queue_worker.claim_job_by_id", side_effect=claim):
            result = self.run_queue(limit=5)
        self.assertEqual([item["job"]["id"] for item in result["results"]], [second])
        self.assertEqual(self.job(first)["attempts"], 0)

    def test_a_stop_request_ends_a_long_scan_between_pages(self):
        self.fill(900)
        calls = iter([False, False])
        with patch(
            "akb.queue_worker.scheduler.candidate_page", wraps=scheduler.candidate_page
        ) as page:
            result = self.run_queue(limit=1, stopping=lambda: next(calls, True))
        self.assertEqual((page.call_count, result["processed"]), (2, 0))


class IdentityTests(Case):
    def short(self):
        with self.connect() as conn:
            return inbox.submit_url(conn, self.cfg, SHORT, collection_name="Motion")["job"]

    def canonical(self):
        with self.connect() as conn:
            return inbox.submit_url(conn, self.cfg, CANONICAL)["job"]

    def resolve(self, source):
        with (
            self.connect() as conn,
            patch("akb.ingestion.safe_resolve_redirect", return_value=(CANONICAL, [])),
        ):
            return ingestion.resolve_source(conn, source, workspace=self.cfg.workspace)

    def refuse(self, job, code):
        before = self.rows("SELECT * FROM processing_jobs ORDER BY id")
        with self.assertRaises(RequestError) as caught:
            self.resolve(job["source_id"])
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.rows("SELECT * FROM processing_jobs ORDER BY id"), before)
        return str(caught.exception)

    def test_jobs_in_every_settled_state_follow_the_resolved_source(self):
        for state in ("queued", "deferred", "paused", "retry_wait", "failed", "canceled"):
            with self.subTest(state=state):
                self.setUp()
                job = self.short()["id"]
                with self.connect() as conn:
                    claim = queue_service.claim_job_by_id(conn, job, "worker")
                    marker = queue_worker.record_dispatch_intent(
                        conn,
                        job_id=job,
                        attempt_id=claim["attempt_id"],
                        operation="synthesis",
                        provider_id="openai-api",
                    )
                    queue_worker.update_dispatch_marker(conn, marker, status="failed")
                self.update(job, state=state, owner_id="", lease_token="", lease_expires_at="")
                tables = ("processing_attempts", "job_dispatch_markers")
                history = [self.rows(f"SELECT * FROM {name}") for name in tables]
                before = self.job(job)
                source = self.resolve(before["source_id"])["source_id"]
                self.assertEqual(self.job(job), before | {"source_id": source})
                self.assertEqual([self.rows(f"SELECT * FROM {name}") for name in tables], history)
                for query in (
                    "SELECT id FROM sources",
                    "SELECT source_id FROM inbox_submissions",
                    "SELECT item_id FROM collection_members",
                ):
                    self.assertEqual(self.rows(query), [(source,)])

    def test_the_moved_job_can_run_and_both_links_find_it_again(self):
        job = self.short()
        source = self.resolve(job["source_id"])["source_id"]
        with self.connect() as conn:
            entry = scheduler.evaluate_job_schedule(conn, self.cfg, self.job(job["id"]))
            self.assertIn(entry["decision"], scheduler.READY)
            for url in (SHORT, CANONICAL):
                found = inbox.submit_url(conn, self.cfg, url)
                self.assertEqual(found["job"]["id"], job["id"])
                self.assertEqual(found["job_action"], "reused_active_job")
        self.assertEqual(self.rows("SELECT id FROM sources"), [(source,)])

    def test_two_active_jobs_stay_separate_until_the_owner_cancels_one(self):
        job, other = self.short(), self.canonical()
        message = self.refuse(job, "duplicate_active_job")
        self.assertIn(job["id"], message)
        self.assertIn(other["id"], message)
        with self.connect() as conn:
            queue_service.cancel_job(conn, job["id"])
        self.assertEqual(self.resolve(job["source_id"])["source_id"], other["source_id"])
        self.assertEqual(
            set(self.rows("SELECT source_id, state FROM processing_jobs")),
            {(other["source_id"], "canceled"), (other["source_id"], "queued")},
        )

    def test_uncertainty_on_either_side_blocks_the_merge(self):
        job, other = self.short(), self.canonical()
        for held in (job, other):
            self.update(held["id"], state="blocked", blocked_reason="external_outcome_uncertain")
            self.assertIn(held["id"], self.refuse(job, "reconciliation_required"))
            self.update(held["id"], state="queued", blocked_reason="")

    def test_matching_decisions_merge_and_conflicting_ones_refuse(self):
        for other, merged in (("relevant", True), ("irrelevant", False)):
            with self.subTest(other=other):
                self.setUp()
                job = self.short()
                with self.connect() as conn:
                    target = ingestion.register_url(conn, CANONICAL)["source_id"]
                    records.decide(conn, job["source_id"], "relevant", "synthetic")
                    records.decide(conn, target, other, "synthetic")
                if not merged:
                    self.refuse(job, "reconciliation_conflict")
                    continue
                self.resolve(job["source_id"])
                self.assertEqual(
                    self.rows("SELECT source_id, COUNT(*) FROM decisions GROUP BY 1"),
                    [(target, 2)],
                )


class DirectWorkTests(Case):
    """Direct owner commands must not repeat work whose outcome is uncertain."""

    CAPTION = "A long synthetic caption about interface spring animation."

    def setUp(self):
        super().setUp()
        self.held, self.free = (self.post(letter * 11) for letter in "AB")
        self.update(self.held["id"], state="blocked", blocked_reason="external_outcome_uncertain")

    def post(self, code):
        with self.connect() as conn:
            job = inbox.submit_url(conn, self.cfg, f"https://www.instagram.com/reel/{code}/")["job"]
            with conn:
                row = conn.execute(
                    "SELECT payload FROM sources WHERE id = ?", (job["source_id"],)
                ).fetchone()
                payload = json.loads(row["payload"])
                payload["captions"] = payload["captions_original"] = [self.CAPTION]
                conn.execute(
                    "UPDATE sources SET payload = ? WHERE id = ?",
                    (json.dumps(payload), job["source_id"]),
                )
        return job

    def test_extract_refuses_a_held_source_and_a_batch_leaves_it_out(self):
        output = io.StringIO()
        with (
            patch("akb.cli.run_source") as run,
            patch("akb.cli.Ollama"),
            redirect_stdout(output),
            redirect_stderr(output),
        ):
            code = cli.main(
                ["--workspace", str(self.cfg.workspace), "extract"]
                + ["--source-id", self.held["source_id"], "--no-download"]
            )
        self.assertNotEqual(code, 0)
        self.assertIn(f"akb queue reconcile {self.held['id']}", output.getvalue())
        run.assert_not_called()
        with self.connect() as conn:
            # The limit counts only sources that can be used.
            rows = pipeline.selected(conn, self.cfg, 1, None, False)
        self.assertEqual([row["id"] for row in rows], [self.free["source_id"]])

    def test_a_media_batch_leaves_out_held_and_interrupted_sources(self):
        states = (
            {},
            {"state": "running", "blocked_reason": "", "lease_expires_at": FUTURE},
        )
        for values in states:
            if values:
                self.update(self.held["id"], **values)
                with self.connect() as conn, conn:
                    conn.execute("UPDATE sources SET state = 'pending'")
                    self.assertEqual(queue_service.held_sources(conn), set())
            with (
                self.connect() as conn,
                patch("akb.processing.process_one", side_effect=ProcessingError("synthetic")),
            ):
                found = processing.run_batch(conn, self.cfg, 5, captions_only=True)
            self.assertEqual(found, [(self.free["source_id"], "synthetic")])

    def test_acquisition_and_reassessment_leave_the_held_source_unchanged(self):
        before = self.rows("SELECT * FROM sources ORDER BY id")
        with self.connect() as conn, self.assertRaises(RequestError) as caught:
            ingestion.acquire_source(conn, self.cfg, self.held["source_id"])
        self.assertEqual(caught.exception.code, "reconciliation_required")
        reply = {"decision": "relevant", "rule": "caption_topic", "evidence_used": []}
        with patch("akb.reassessment.classify", return_value=reply) as classify:
            found = reassessment.execute(self.cfg, reassessment.Selection(), 2)
        classify.assert_called_once()
        outcomes = {item["source_id"]: item for item in found["outcomes"]}
        held = outcomes[self.held["source_id"]]
        self.assertEqual((held["state"], held["rule"]), ("skipped", "reconciliation_required"))
        self.assertEqual(held["job_id"], self.held["id"])
        self.assertEqual(outcomes[self.free["source_id"]]["state"], "classified")
        self.assertEqual(self.rows("SELECT * FROM sources ORDER BY id"), before)

    def test_reconciliation_releases_the_source(self):
        with self.connect() as conn:
            queue_service.reconcile_job(
                conn, self.held["id"], resolution="cancel", confirm_stopped=True
            )
            rows = pipeline.selected(conn, self.cfg, 1, self.held["source_id"], False)
        self.assertEqual(len(rows), 1)


class RetryTests(Case):
    def test_a_stopped_local_service_defers_local_work_without_using_attempts(self):
        job, other = self.add(priority=60)["id"], self.add(OTHER)["id"]
        down = self.client()
        down.check = Mock(side_effect=LocalServiceError("Local Ollama did not respond."))
        result = self.run_queue(down, limit=5)
        self.assertEqual([item["job"]["id"] for item in result["results"]], [job])
        self.assertEqual(
            [item["decision"] for item in result["skipped_schedule"]], ["deferred_cooldown"]
        )
        stored = self.job(job)
        self.assertEqual(
            (stored["state"], stored["last_error_code"], down.calls),
            ("retry_wait", "service_unavailable", 0),
        )
        self.assertEqual(
            stored["max_attempts"] - stored["attempts"], self.job(other)["max_attempts"]
        )
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        back = self.client(TEXT, OTHER)
        result = self.run_queue(back, limit=5, now_iso=later.isoformat(timespec="seconds"))
        self.assertEqual(
            [item["job"]["state"] for item in result["results"]], ["completed", "completed"]
        )
        self.assertEqual(
            self.rows("SELECT consecutive_failures FROM provider_runtime_state"), [(0,)]
        )

    def test_an_unfinished_answer_backs_off_and_then_fails(self):
        job = self.add()["id"]
        waits = []
        for attempt in (1, 2, 3):
            broken = self.client(fail_exc=ProcessingError("model_crash"))
            result = self.run_queue(broken, job_id=job)["results"][0]
            self.assertEqual(result["outcome"], "incomplete")
            stored = self.job(job)
            self.assertEqual(
                (stored["attempts"], stored["last_error_code"]),
                (attempt, "synthesis_retry_required"),
            )
            if stored["state"] == "retry_wait":
                wait = datetime.fromisoformat(stored["eligible_at"]) - datetime.now(timezone.utc)
                waits.append(round(wait.total_seconds() / 60))
                self.update(job, eligible_at=PAST)
        self.assertEqual((waits, stored["state"]), ([1, 2], "failed"))
        self.assertEqual(
            self.rows(
                "SELECT status, error_code FROM job_checkpoints WHERE stage = 'knowledge_published'"
            ),
            [("failed", "synthesis_retry_required")],
        )


class ReuseTests(Case):
    def folder(self, source):
        return records.job_path(self.cfg, source)

    def again(self, source, client):
        with self.connect() as conn:
            job = inbox.submit_source(conn, self.cfg, source, reprocess=True)["job"]
        result = self.run_queue(client, job_id=job["id"])["results"][0]
        self.assertEqual(result["job"]["state"], "completed", result)
        return records.current_record(self.folder(source))

    def test_damaged_derived_files_are_built_again(self):
        damage = (b"", b'{"fing', b"\xff\xfe\x00", b"[]", b'{"data": 3}')
        for name in ("synthesis-1.json", "candidates.json", "metrics.json", "review.json"):
            for content in damage:
                with self.subTest(name=name, content=content):
                    self.setUp()
                    folder = self.folder(self.add()["source_id"])
                    folder.mkdir(parents=True)
                    (folder / name).write_bytes(content)
                    client = self.client()
                    result = self.run_queue(client)["results"][0]
                    self.assertEqual(
                        (result["job"]["state"], result["outcome"], client.calls),
                        ("completed", "knowledge_extracted", 1),
                    )

    def test_damaged_evidence_stays_beside_the_new_evidence(self):
        folder = self.folder(self.add()["source_id"])
        folder.mkdir(parents=True)
        (folder / "evidence.json").write_bytes(b'{"text')
        self.run_queue()
        name = records.current_record(folder)["evidence"]
        self.assertNotEqual(name, "evidence.json")
        self.assertIn(TEXT, (folder / name).read_text(encoding="utf-8"))
        self.assertEqual((folder / "evidence.json").read_bytes(), b'{"text')

    def test_adding_a_file_again_replaces_a_lost_or_changed_staged_copy(self):
        path = self.root / "note.md"
        path.write_text(TEXT, encoding="utf-8")
        for damage, code in (
            (Path.unlink, "staged_missing"),
            (lambda copy: copy.write_bytes(b"changed"), "changed_file_content"),
        ):
            with self.subTest(code=code):
                self.setUp()
                with self.connect() as conn:
                    first = inbox.submit_file(conn, self.cfg, path)["job"]["id"]
                damage(next((self.cfg.workspace / "inbox" / "staged").iterdir()))
                self.run_queue()
                self.assertEqual(self.job(first)["last_error_code"], code)
                with self.connect() as conn:
                    inbox.submit_file(conn, self.cfg, path)
                result = self.run_queue()["results"][0]
                self.assertEqual(result["job"]["state"], "completed")

    def test_damaged_final_knowledge_is_never_replaced_silently(self):
        source = self.add()["source_id"]
        self.run_queue()
        final = self.folder(source) / "knowledge.json"
        damaged = final.read_bytes()[:40]
        final.write_bytes(damaged)
        with self.connect() as conn:
            again = inbox.submit_source(conn, self.cfg, source, reprocess=True)["job"]
        result = self.run_queue(job_id=again["id"])["results"][0]
        self.assertEqual(result["job"]["state"], "failed")
        self.assertEqual(final.read_bytes(), damaged)

    def test_connection_settings_keep_results_and_model_settings_do_not(self):
        source = self.add()["source_id"]
        self.run_queue()
        ollama = self.cfg.ollama
        for changes, calls in (
            ({"timeout": 5, "retries": 0, "endpoint": "http://127.0.0.1:9"}, 0),
            ({"context": ollama.context * 2}, 1),
        ):
            self.cfg = replace(self.cfg, ollama=replace(ollama, **changes))
            client = self.client()
            self.again(source, client)
            self.assertEqual(client.calls, calls, changes)

    def test_results_signed_by_an_earlier_version_are_reused(self):
        source = self.add()["source_id"]
        self.run_queue()
        path = self.folder(source) / "synthesis-1.json"
        seen = {}
        real = pipeline.inference_signatures

        def capture(*args):
            current, earlier = real(*args)
            seen[current] = earlier
            return current, earlier

        with patch("akb.intelligence.pipeline.inference_signatures", side_effect=capture):
            self.again(source, self.client())
        stored = json.loads(path.read_bytes())
        stored["fingerprint"] = seen[stored["fingerprint"]]
        path.write_text(json.dumps(stored), encoding="utf-8")
        client = self.client()
        self.again(source, client)
        self.assertEqual(client.calls, 0)

    def test_reused_answers_keep_their_own_providers(self):
        class Client(_FakeClient):
            def chat(self, *args, **kwargs):
                answer = super().chat(*args, **kwargs)
                self.last_provenance = {"provider": "ollama", "model": f"call-{self.calls}"}
                self.provenance_history.append(self.last_provenance)
                return answer

        first, second = self.add(priority=60)["source_id"], self.add(OTHER)["source_id"]
        self.run_queue(Client([_synthesis_reply(TEXT), _synthesis_reply(OTHER)]), limit=2)
        # The synthesis answer in this fake reports the provider of the answer before it.
        for source, model in ((first, "call-1"), (second, "call-2")):
            used = records.current_record(self.folder(source))["providers"]
            self.assertEqual([entry["model"] for entry in used], [model, model])
        self.assertEqual(
            [entry["model"] for entry in self.again(first, self.client())["providers"]],
            ["call-1", "call-1"],
        )


class MediaTests(Case):
    def setUp(self):
        super().setUp()
        with self.connect() as conn:
            self.found = inbox.submit_url(
                conn, self.cfg, "https://www.instagram.com/reel/CCCCCCCCCCC/"
            )["job"]
            records.decide(conn, self.found["source_id"], "relevant", "synthetic")

    def attempt(self, process, tools=None):
        with (
            patch("akb.intelligence.pipeline.media_tools", side_effect=tools),
            patch("akb.intelligence.pipeline.process_one", side_effect=process),
            patch("akb.intelligence.pipeline.release_models"),
        ):
            result = queue_worker.run_queue(
                self.cfg, job_id=self.found["id"], client_factory=lambda *_: self.client()
            )
        markers = self.rows("SELECT operation, status FROM job_dispatch_markers")
        return result["results"][0]["job"], markers

    def test_a_known_failure_waits_and_an_unknown_outcome_is_held(self):
        job, markers = self.attempt(ProcessingError("rate_limited", retryable=True))
        self.assertEqual((job["state"], markers), ("retry_wait", [("media_acquisition", "failed")]))
        wait = datetime.fromisoformat(job["eligible_at"]) - datetime.now(timezone.utc)
        self.assertGreater(wait.total_seconds(), 120)
        self.setUp()
        job, markers = self.attempt(ProcessingError("download_timeout", retryable=True))
        self.assertEqual(job["blocked_reason"], "external_outcome_uncertain")
        self.assertEqual(markers, [("media_acquisition", "uncertain")])

    def test_a_missing_tool_records_no_request(self):
        job, markers = self.attempt(AssertionError, tools=AKBError("No FFmpeg."))
        self.assertEqual((job["state"], markers), ("failed", []))

    def test_failed_speech_keeps_the_download(self):
        downloads = []

        def process(config, post, mode, tools, conn, *, destination):
            downloads.append(mode)
            (destination / "frames").mkdir(parents=True)
            (destination / "audio.wav").write_bytes(b"RIFF synthetic")
            (destination / "frames" / "frame_000000.png").write_bytes(b"synthetic")
            frames = [{"file": "frames/frame_000000.png", "seconds": 0.0}]
            (destination / "frames.json").write_text(json.dumps({"frames": frames}))
            extraction = {"mode": mode, "frames": 1, "audio": "extracted"}
            extraction["transcription"] = "disabled"
            (destination / "source.json").write_text(
                json.dumps({"schema_version": 1, "source": post, "extraction": extraction})
            )
            return destination

        failure = ProcessingError("transcription_failed", retryable=True)
        with patch("akb.intelligence.pipeline.cached_speech", side_effect=failure):
            job, markers = self.attempt(process)
        self.assertEqual(job["state"], "retry_wait")
        self.assertEqual(markers, [("media_acquisition", "persisted")])
        self.update(self.found["id"], eligible_at=PAST)
        with patch("akb.intelligence.pipeline.cached_speech", return_value=TEXT) as speech:
            _, markers = self.attempt(process)
        speech.assert_called()
        self.assertEqual((downloads, len(markers)), (["media"], 1))


# The actual order of durable steps for a text source: patch target and which call to stop at.
BOUNDARIES = (
    ("akb.queue_worker.record_checkpoint", "source_validated"),
    ("akb.queue_worker.record_checkpoint", "staged_verified"),
    ("akb.queue_worker.record_checkpoint", "provider_authorized"),
    ("akb.intelligence.pipeline.save_record", "evidence.json"),
    ("test_queue_worker._FakeClient.chat", ""),
    ("akb.intelligence.pipeline.save_record", "synthesis-1.json"),
    ("akb.intelligence.pipeline.save_record", "knowledge.json"),
    ("akb.queue_worker.record_checkpoint", "evidence_extracted"),
    ("akb.queue_worker.record_checkpoint", "knowledge_published"),
    ("akb.queue_worker.notes.refresh", ""),
    ("akb.queue_worker.queries.update_index", ""),
    ("akb.queue_worker.record_checkpoint", "derived_finalized"),
    ("akb.queue_worker.complete_attempt", ""),
)
ANSWER_SAVED = 5
KILLED = 73
CHILD = f"""
import os, pkgutil, sys
from pathlib import Path
from unittest.mock import patch
from test_queue_worker import _cfg, _FakeClient, _synthesis_reply
from test_reliability import external
from akb import queue_worker

root, target, label, when, text, mode = sys.argv[1:]
real = pkgutil.resolve_name(target)

def stop(*args, **kwargs):
    chosen = not label or kwargs.get("stage") == label
    chosen = chosen or any(getattr(item, "name", "") == label for item in args)
    if chosen and when == "before":
        os._exit({KILLED})
    result = real(*args, **kwargs)
    if chosen:
        os._exit({KILLED})
    return result

with patch(target, stop):
    reply = _synthesis_reply(text)
    if mode == "fresh":
        reply["category"] = "tools"
    client = _FakeClient([reply])
    config, options = _cfg(Path(root)), dict(fresh=mode == "fresh")
    if mode == "external":
        config, options["workload_auth"] = external(config)
    with patch("akb.scheduler.provider_readiness", return_value=dict(available=True)):
        queue_worker.run_queue(
            config, no_download=True, client_factory=lambda *_: client, **options
        )
"""


def external(config):
    """Route synthesis to an external provider that the tests replace, with the owner's approval."""
    providers = replace(config.providers, allow_external=True, synthesis="claude-cli")
    approval = WorkloadAuthorization(
        provider="claude-cli",
        model="",
        operations=("synthesis",),
        evidence_categories=("text",),
        source_ids=(),
        max_sources=1,
        max_requests=2,
        expires_at=FUTURE,
        acknowledgement_token="synthetic",
    )
    return replace(config, providers=providers), approval


class InterruptionTests(Case):
    def kill(self, target, label="", when="before", mode=""):
        """End a real worker process at one step, without any cleanup of its own."""
        tests = Path(__file__).resolve().parent
        path = os.pathsep.join((str(tests.parent / "src"), str(tests)))
        done = subprocess.run(
            [sys.executable, "-B", "-c", CHILD, str(self.root), target, label, when, TEXT, mode],
            env={**os.environ, "PYTHONPATH": path},
            capture_output=True,
            encoding="utf-8",
            timeout=60,
            check=False,
        )
        self.assertEqual(done.returncode, KILLED, done.stderr)

    def release(self, job):
        """Nothing takes the job over until its lease ends and the owner confirms."""
        self.assertEqual(self.run_queue()["processed"], 0)
        self.update(job, lease_expires_at=PAST)
        self.assertEqual(self.run_queue()["processed"], 0)
        self.assertEqual(self.job(job)["blocked_reason"], "lease_expired_reconciliation_required")
        with self.connect() as conn:
            queue_service.reconcile_job(conn, job, confirm_stopped=True)

    def test_a_killed_worker_recovers_at_every_boundary(self):
        for index, (target, label) in enumerate(BOUNDARIES):
            for when in ("before", "after"):
                with self.subTest(target=target, label=label, when=when):
                    self.setUp()
                    job = self.add()["id"]
                    self.kill(target, label, when)
                    stored = self.job(job)
                    if target.endswith("complete_attempt") and when == "after":
                        self.assertEqual(stored["state"], "completed")
                        continue
                    self.assertEqual((stored["state"], stored["attempts"]), ("running", 1))
                    self.release(job)
                    client = self.client()
                    result = self.run_queue(client)["results"][0]
                    self.assertEqual(
                        (result["job"]["state"], result["outcome"]),
                        ("completed", "knowledge_extracted"),
                    )
                    # A complete answer file is enough to avoid a second request.
                    saved = index > ANSWER_SAVED or (index == ANSWER_SAVED and when == "after")
                    self.assertEqual(client.calls, 0 if saved else 1)
                    folder = records.job_path(self.cfg, stored["source_id"])
                    self.assertEqual(records.current_record(folder)["status"], "complete")
                    self.assertEqual(self.rows("SELECT COUNT(*) FROM records"), [(1,)])

    def test_published_knowledge_is_finalized_without_the_pipeline(self):
        job = self.add()["id"]
        self.kill("akb.queue_worker.notes.refresh")
        with processor_lock(self.cfg.workspace):
            pass
        self.release(job)
        with patch("akb.queue_worker.pipeline.run_source", side_effect=AssertionError):
            result = self.run_queue()["results"][0]
        self.assertEqual(result["reused_stages"], ["knowledge_published"])
        self.assertEqual(result["job"]["state"], "completed")

    def test_a_killed_reprocess_keeps_the_earlier_knowledge(self):
        for target, label, when, replaced in (
            ("test_queue_worker._FakeClient.chat", "", "before", False),
            ("akb.intelligence.pipeline.save_record", "synthesis-1.json", "after", False),
            ("akb.intelligence.pipeline.save_record", "knowledge.json", "before", False),
            ("akb.intelligence.pipeline.save_record", "knowledge.json", "after", True),
            ("akb.queue_worker.record_checkpoint", "knowledge_published", "after", True),
        ):
            with self.subTest(target=target, label=label, when=when):
                self.setUp()
                source = self.add()["source_id"]
                self.run_queue()
                folder = records.job_path(self.cfg, source)
                earlier = (folder / "knowledge.json").read_bytes()
                with self.connect() as conn:
                    job = inbox.submit_source(conn, self.cfg, source, reprocess=True)["job"]["id"]
                self.kill(target, label, when, "fresh")
                current = (folder / "knowledge.json").read_bytes()
                self.assertEqual(json.loads(current)["status"], "complete")
                self.assertEqual(current != earlier, replaced)
                kept = [path.read_bytes() for path in folder.glob("history/knowledge-*.json")]
                self.assertIn(earlier, [current, *kept])
                self.release(job)
                self.assertEqual(self.run_queue()["results"][0]["job"]["state"], "completed")

    def test_a_worker_killed_during_an_external_request_never_repeats_it_alone(self):
        job = self.add()["id"]
        self.kill("test_queue_worker._FakeClient.chat", mode="external")
        local = self.cfg
        self.cfg, approval = external(local)
        client = self.client()
        self.update(job, lease_expires_at=PAST)
        with patch("akb.scheduler.provider_readiness", return_value={"available": True}):
            for options in ({"workload_auth": approval}, {"unattended": True}, {"fresh": True}):
                self.assertEqual(self.run_queue(client, **options)["processed"], 0)
            self.assertEqual(self.job(job)["state"], "blocked")
            with self.connect() as conn:
                found = queue_service.reconcile_job(conn, job, dry_run=True)
                self.assertEqual(len(found["uncertain_external_dispatches"]), 1)
                queue_service.reconcile_job(conn, job, confirm_stopped=True)
            # The decision frees the job, but it does not renew the approval.
            self.run_queue(client)
            self.assertEqual(client.calls, 0)
            result = self.run_queue(client, job_id=job, workload_auth=approval)["results"][0]
        self.assertEqual((client.calls, result["job"]["state"]), (1, "completed"))
        states = self.rows("SELECT status FROM job_dispatch_markers ORDER BY rowid")
        self.assertEqual(states[0], ("uncertain",))

    def test_ownership_lost_during_the_file_write_publishes_nothing_else(self):
        """The check and the file write are two steps. Only the file can be written in between."""
        job = self.add()
        real = pipeline.store_record

        def store(folder, record):
            self.update(job["id"], owner_id="other-worker", lease_token="other")
            real(folder, record)

        with (
            patch("akb.intelligence.pipeline.store_record", store),
            patch("akb.queue_worker.notes.refresh", side_effect=AssertionError),
        ):
            result = self.run_queue()["results"][0]
        self.assertEqual(result["outcome"], "ownership_lost")
        folder = records.job_path(self.cfg, job["source_id"])
        self.assertEqual(records.current_record(folder)["status"], "complete")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM records"), [(0,)])
        stages = self.rows("SELECT stage FROM job_checkpoints WHERE status = 'completed'")
        self.assertNotIn(("knowledge_published",), stages)


LONG_LINES = {
    "prompt": "Act as a careful motion designer. Explain each 280 ms easing choice in detail. "
    * 120,
    "code": "const spring=(a,b)=>{return a.map(x=>x*b).filter(Boolean)};" * 160,
    "json": json.dumps([{"name": f"token-{n}", "value": n * 8, "unit": "px"} for n in range(220)]),
    "svg": '<svg viewBox="0 0 24 24"><path d="' + "M12 2L2 22h20z" * 640 + '"/></svg>',
    "css": ".card{transition:transform 280ms cubic-bezier(.22,1,.36,1);color:#111827}" * 130,
    "shell": "ffmpeg -i in.mp4 " + "-vf scale=1280:-2 -map 0:v:0 " * 320 + "out.mp4",
    "no boundary": "a" * 9000,
    "japanese": "バネのアニメーションは二百八十ミリ秒で終わる。" * 400,
    "emoji": "👩🏽\u200d💻🇨🇦🏳️\u200d🌈" * 1000,
    "combining": "e\u0301a\u0308" * 4800,
    "wrongly decoded": "Ã©â\x80\x99ð\x9f\x98\x80" * 3300,
    "windows line ends": "Keep each easing token short.\r\n" * 300,
}


class LongTextTests(Case):
    def chunks(self, *texts, total=100_000, limit=5200):
        items = [Evidence(f"import-{n}", "caption", text) for n, text in enumerate(texts, 1)]
        return items, synthesis_chunks(items, total, limit)

    def test_every_part_is_bounded_and_together_they_cover_the_text(self):
        for name, text in LONG_LINES.items():
            for limit in (256, 5200):
                with self.subTest(name=name, limit=limit):
                    _, found = self.chunks(text, limit=limit)
                    spans = [span["import-1"] for span in found.spans]
                    self.assertEqual("".join(text[slice(*span)] for span in spans), text)
                    self.assertFalse(found.limited)
                    for sent, (start, end) in zip(found.texts, spans, strict=True):
                        self.assertLessEqual(len(sent["import-1"]) + 20, limit)
                        self.assertEqual(sent["import-1"], display_text(text[start:end]))
                    self.assertLessEqual(len(spans), 4 * len(text) // limit + 2)
                    self.assertEqual(found.line_divided, name != "windows line ends")

    def test_a_part_never_ends_inside_a_character(self):
        for name in ("emoji", "combining", "wrongly decoded", "windows line ends"):
            for limit in range(256, 290):
                with self.subTest(name=name, limit=limit):
                    _, found = self.chunks(LONG_LINES[name], limit=limit)
                    joined = "".join(sent["import-1"] for sent in found.texts)
                    self.assertEqual(joined, display_text(LONG_LINES[name]))

    def test_short_evidence_is_sent_as_before(self):
        items, found = self.chunks("One short text.\nSecond line.", "Another text.")
        self.assertEqual(found.texts, [{item.id: item.raw for item in items}])
        self.assertEqual((found.spans, found.limited, found.line_divided), ([{}], False, False))

    def test_the_total_budget_still_bounds_the_requests(self):
        long, short = LONG_LINES["prompt"] * 9, "A short caption about a 280 ms spring."
        _, found = self.chunks(long, short, total=12_000)
        self.assertTrue(found.limited)
        self.assertLessEqual(len(found.texts), 4)
        self.assertLessEqual(
            sum(len(text) for sent in found.texts for text in sent.values()), 12_000
        )
        # The rest of the long text must not displace other evidence.
        self.assertIn(short, [sent.get("import-2") for sent in found.texts])

    def run_text(self, text, choose):
        """Process a text with a model that quotes what choose returns for each request."""
        sent = []

        class Client(_FakeClient):
            def chat(self, _prompt, payload, _schema, **options):
                if _schema == INSIGHT_SCHEMA:
                    return dict(scripted.EMPTY_INSIGHT)
                self.calls += 1
                sent.append(payload["text_evidence"]["import-1"])
                return choose(sent[-1])

        job, client = self.add(text), Client([])
        result = self.run_queue(client, job_id=job["id"])["results"][0]
        self.assertEqual(result["job"]["state"], "completed")
        folder = records.job_path(self.cfg, job["source_id"])
        record = records.current_record(folder)
        evidence = json.loads((folder / record["evidence"]).read_bytes())
        return record, evidence["text"][0]["raw"], sent

    def test_quotes_from_a_later_part_point_to_their_own_place(self):
        repeated = "Keep the drawer spring at 280 ms."
        filler = "Nothing in this sentence matters for the synthetic result. " * 110
        text = f"{repeated} {filler}{repeated} The last rule limits overshoot to 4 percent."

        def choose(part):
            reply = _synthesis_reply(repeated if part.endswith("percent.") else part[:33])
            if part.endswith("percent."):
                reply["claims"] = [
                    {
                        "evidence_id": "import-1",
                        "quote": "The last rule limits overshoot to 4 percent.",
                    }
                ]
            return reply

        record, raw, sent = self.run_text(text, choose)
        self.assertEqual((raw, len(sent)), (text, 2))
        found = record["knowledge"]["claims"] + record["knowledge"]["summary"]
        for item in found:
            self.assertEqual(raw[item["offset"] :][: item["length"]], item["quote"])
        self.assertIn(text.rindex("The last rule"), [item["offset"] for item in found])
        self.assertIn("long_line_divided", record["review_flags"])
        self.assertNotIn("text_evidence_budget_limited", record["review_flags"])

    def test_a_repeated_phrase_belongs_to_the_part_that_was_read(self):
        raw = "Keep the spring at 280 ms. " * 2
        quote = {"evidence_id": "import-1", "quote": "Keep the spring at 280 ms."}
        answer = {key: [] for key in KNOWLEDGE_SCHEMA["properties"]}
        answer |= {"category": "design", "claims": [quote]}
        part = {"import-1": raw[27:]}
        grounded, _ = ground(answer, part, {"import-1": raw}, {"import-1": (27, len(raw))})
        self.assertEqual([item["offset"] for item in grounded["claims"]], [27])

    def test_a_link_cut_by_a_part_is_not_published(self):
        raw = "See https://example.com/spring/guide for the tokens."
        link = "https://example.com/spring"
        answer = {key: [] for key in KNOWLEDGE_SCHEMA["properties"]}
        resource = {"kind": "other", "availability": "visible_link", "url": link}
        resource |= {"evidence_id": "import-1", "quote": "See " + link}
        answer |= {"category": "design", "resources": [resource]}
        end = raw.index("/guide")
        grounded, _ = ground(
            answer, {"import-1": raw[:end]}, {"import-1": raw}, {"import-1": (0, end)}
        )
        self.assertNotIn(link, [item["url"] for item in grounded["resources"]])

    def test_a_text_beyond_the_budget_stays_stored_and_is_reported(self):
        text = (LONG_LINES["prompt"] * 4).strip()
        record, raw, sent = self.run_text(text, lambda part: _synthesis_reply(part[:33]))
        self.assertEqual(raw, text)
        self.assertLessEqual(len(sent), 4)
        self.assertIn("text_evidence_budget_limited", record["review_flags"])
        self.assertEqual(record["review_status"], "needs_review")


class FingerprintTests(unittest.TestCase):
    INFO = {"name": "synthetic", "digest": "sha256:1"}

    def signed(self, *, info=None, schema=None, **ollama):
        config = load_config(None, environ={})
        config = replace(config, ollama=replace(config.ollama, **ollama))
        info = info or self.INFO
        return pipeline.inference_signatures(
            config, info, lambda settings: [settings, info], schema
        )

    def test_the_address_counts_only_without_a_model_digest(self):
        other = {"endpoint": "http://127.0.0.1:9"}
        self.assertEqual(self.signed()[0], self.signed(**other)[0])
        unknown = {"name": "synthetic", "digest": None}
        first, second = self.signed(info=unknown), self.signed(info=unknown, **other)
        self.assertFalse(set(first) & set(second))
        outside = {"name": "synthetic", "provider": "claude-cli"}
        self.assertEqual(self.signed(info=outside)[0], self.signed(info=outside, **other)[0])

    def test_a_changed_response_schema_refuses_earlier_results(self):
        current_topic = topic_schema(())
        earlier_topic = {
            **current_topic,
            "properties": {
                **current_topic["properties"],
                "topic": {"type": "string", "enum": [OFF_TOPIC]},
            },
        }
        for schema in (ROUTE_SCHEMA, earlier_topic, VISION_SCHEMA):
            with self.subTest(schema=sorted(schema["properties"])):
                earlier = self.signed()[-1]
                self.assertIn(earlier, self.signed(schema=schema))
                changed = {**schema, "description": "changed"}
                self.assertFalse(set(self.signed(schema=schema)) & set(self.signed(schema=changed)))
        self.assertFalse(
            set(self.signed(schema=earlier_topic)) & set(self.signed(schema=current_topic))
        )

    def test_a_stored_transcript_follows_the_speech_settings(self):
        with tempfile.TemporaryDirectory() as name:
            media = Path(name).resolve()
            config = load_config(None, environ={})
            made = {"language": config.language, "model_sha256": SMALL_EN.sha256}
            for extraction, changes, outdated in (
                (made, {}, False),
                ({}, {"language": "de"}, False),
                (made, {"language": "de"}, True),
                (made, {"model_sha256": "0" * 64}, True),
            ):
                with self.subTest(changes=changes, extraction=extraction):
                    (media / "source.json").write_text(json.dumps({"extraction": extraction}))
                    now = replace(config, **changes)
                    self.assertEqual(pipeline.transcript_outdated(now, media), outdated)

    def test_a_failed_new_transcription_keeps_the_stored_one(self):
        with tempfile.TemporaryDirectory() as name:
            media = Path(name).resolve()
            (media / "transcript.txt").write_text(TEXT, encoding="utf-8")
            (media / "audio.wav").write_bytes(b"RIFF synthetic")
            made = {"mode": "media-and-transcript", "language": "en"}
            (media / "source.json").write_text(json.dumps({"extraction": made}))
            config = replace(load_config(None, environ={}), language="de")
            for outcome, expected in ((["Neuer Text."], "Neuer Text."), (AKBError("x"), TEXT)):
                flags = set()
                with (
                    patch("akb.intelligence.pipeline.cached_speech", side_effect=outcome),
                    patch("akb.intelligence.pipeline.frames_from", return_value=[]),
                    patch("akb.intelligence.pipeline.frame_evidence", return_value=([], [], None)),
                ):
                    timings = pipeline.Timings(media, lambda _: None)
                    found = pipeline.media_evidence(
                        config, _FakeClient([]), timings, media, [], flags
                    )
                self.assertEqual(found[0], expected)
                self.assertEqual("speech_backend_unavailable" in flags, expected == TEXT)


class ManagedPathTests(unittest.TestCase):
    def test_a_file_being_deleted_is_checked_again_and_a_redirect_is_refused(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            child = root / "state.sqlite3-journal"
            moved = Path(root.anchor) / "$Extend" / "$Deleted" / "0001"
            real = Path.resolve

            def resolving(answers):
                return lambda path: next(answers) if path == child else real(path)

            with patch.object(Path, "resolve", resolving(iter([moved, moved, child]))):
                self.assertEqual(managed_child(root, child.name), child)
            with patch.object(Path, "resolve", resolving(iter([moved] * 99))):
                with self.assertRaises(AKBError):
                    managed_child(root, child.name)

    def test_database_rechecks_a_sidecar_unlinked_during_stat(self):
        for replace_with_link in (False, True):
            with self.subTest(replace_with_link=replace_with_link):
                with tempfile.TemporaryDirectory() as name:
                    cfg = _cfg(Path(name).resolve())
                    with database(cfg.database):
                        pass
                    journal = cfg.database.with_name(cfg.database.name + "-journal")
                    journal.touch()
                    original_stat = Path.stat
                    observed_unlink = False

                    def stat_during_unlink(path, *args, **kwargs):
                        nonlocal observed_unlink
                        if (
                            path != journal
                            or observed_unlink
                            or sys._getframe(1).f_globals["__name__"] != "akb.storage"
                        ):
                            return original_stat(path, *args, **kwargs)
                        metadata = list(original_stat(path, *args, **kwargs))
                        path.unlink()
                        if replace_with_link:
                            os.link(cfg.database, path)
                        observed_unlink = True
                        metadata[3] = 0  # POSIX may report the inode after its last unlink.
                        return os.stat_result(metadata)

                    with patch.object(Path, "stat", stat_during_unlink):
                        if replace_with_link:
                            with (
                                self.assertRaisesRegex(AKBError, "regular files"),
                                database(cfg.database, readonly=True),
                            ):
                                self.fail("Opened a database with a hard-linked journal")
                        else:
                            with database(cfg.database, readonly=True) as conn:
                                self.assertEqual(
                                    conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0], 0
                                )
                    self.assertTrue(observed_unlink)

    def test_many_processes_can_open_the_database_while_one_writes(self):
        with tempfile.TemporaryDirectory() as name:
            cfg = _cfg(Path(name).resolve())
            code = (
                "import sys, time\n"
                "from pathlib import Path\n"
                "from akb.storage import database\n"
                "end = time.monotonic() + 2\n"
                "while time.monotonic() < end:\n"
                "    with database(Path(sys.argv[1]), readonly=True) as conn:\n"
                "        conn.execute('SELECT COUNT(*) FROM sources').fetchone()\n"
            )
            with database(cfg.database) as conn:
                env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
                readers = [
                    subprocess.Popen(
                        [sys.executable, "-B", "-c", code, str(cfg.database)],
                        env=env,
                        stderr=subprocess.PIPE,
                        encoding="utf-8",
                    )
                    for _ in range(2)
                ]
                while any(reader.poll() is None for reader in readers):
                    with conn:
                        conn.execute("UPDATE processor SET next_request = next_request")
            for reader in readers:
                self.assertEqual(reader.returncode, 0, reader.communicate()[1])


class StageResourceTests(unittest.TestCase):
    def test_each_stage_states_only_what_it_needs(self):
        for stage, name in (
            ("synthesis chunk 12", "inference"),
            ("OCR", "visual_media"),
            ("speech from cached audio", "video_media"),
        ):
            work = queue_watch.stage_work(stage)
            self.assertEqual([key for key, needed in work.items() if needed], [name])
        self.assertFalse(any(queue_watch.stage_work("media acquisition").values()))
        self.assertIsNone(queue_watch.stage_work("source_validated"))

    def test_every_known_stage_is_one_that_the_pipeline_reports(self):
        source = Path(pipeline.__file__).read_text(encoding="utf-8")
        for stage in queue_watch.STAGE_RESOURCES:
            self.assertIn(f'"{stage}', source)


if __name__ == "__main__":
    unittest.main()
