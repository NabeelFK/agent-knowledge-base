import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from test_queue_worker import _cfg, _FakeClient, _synthesis_reply

from akb import cli, inbox, queue_service, queue_watch, queue_worker, records, retrieval, scheduler
from akb.config import load_config
from akb.errors import RequestError
from akb.intelligence import pipeline
from akb.intelligence.ollama import Ollama
from akb.intelligence.providers import WorkloadAuthorization, _run_bounded_subprocess
from akb.paths import LockBusy
from akb.process_control import cancellation_check, run_child
from akb.storage import database, processor_lock
from akb.watch_resources import ResourceObserver

SYNTHETIC = "Use a 280ms transition for the synthetic spring animation."


class Clock:
    def __init__(self):
        self.start = datetime.now(timezone.utc)
        self.seconds = 0
        self.delays = []

    def now(self):
        return self.start + timedelta(seconds=self.seconds)

    def monotonic(self):
        return self.seconds

    def wait(self, seconds):
        self.delays.append(seconds)
        self.seconds += seconds


class WatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cfg = _cfg(self.root)
        self.clock = Clock()
        self.stop = queue_watch.StopRequest()
        self.events = []

    def add(self, text=SYNTHETIC, priority=50):
        with database(self.cfg.database) as conn:
            return inbox.submit_text(conn, self.cfg, text, priority=priority)

    def watch(self, **kwargs):
        options = dict(
            stop=self.stop,
            utcnow=self.clock.now,
            monotonic=self.clock.monotonic,
            wait=self.clock.wait,
            on_event=self.events.append,
            client_factory=lambda _cfg, _auth: _FakeClient([_synthesis_reply(SYNTHETIC)]),
        )
        return queue_watch.watch(self.cfg, **(options | kwargs))

    def command(self, *args):
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
        return subprocess.run(
            [sys.executable, "-B", "-m", "akb", "--workspace", str(self.cfg.workspace), *args],
            cwd=self.root,
            env=env,
            capture_output=True,
            encoding="utf-8",
            timeout=20,
            check=False,
        )

    def test_idle_backoff_shutdown_and_restart_without_database_or_providers(self):
        factory = Mock(side_effect=AssertionError("idle initialized a provider"))
        result = self.watch(max_runtime_seconds=40, client_factory=factory)
        self.assertEqual(self.clock.delays, [2, 4, 8, 15, 11])
        self.assertEqual(result["stop_reason"], "max_runtime")
        self.assertEqual(
            [event["state"] for event in self.events], ["starting", "idle", "stopping", "stopped"]
        )
        self.assertFalse(self.cfg.database.exists())
        self.assertEqual(queue_watch.monitor_status(self.cfg.workspace), {"active": False})
        self.assertEqual(self.watch(exit_when_idle=True)["stop_reason"], "no_runnable_work")
        factory.assert_not_called()

    def test_new_work_from_other_process_priority_and_idle_ownership(self):
        low = "Use a 340ms transition for the other synthetic drawer."

        def submit(seconds):
            self.clock.wait(seconds)
            probe = self.command("queue", "monitor-status", "--json")
            self.assertTrue(json.loads(probe.stdout)["active"])
            duplicate = self.command("queue", "watch", "--exit-when-idle")
            self.assertNotEqual(duplicate.returncode, 0)
            self.assertIn("monitor is active", duplicate.stderr)
            with processor_lock(self.cfg.workspace):
                for text, priority in ((low, "10"), (SYNTHETIC, "90")):
                    added = self.command(
                        "inbox", "add", "--text", text, "--priority", priority, "--json"
                    )
                    self.assertEqual(added.returncode, 0, added.stderr)
            # These submissions used another process's wall clock.
            self.clock.start = datetime.now(timezone.utc) - timedelta(seconds=self.clock.seconds)

        def factory(_cfg, _auth):
            return _FakeClient([_synthesis_reply(SYNTHETIC), _synthesis_reply(low)])

        result = self.watch(wait=submit, max_jobs=1, client_factory=factory)
        self.assertEqual(result["stop_reason"], "max_jobs")
        with database(self.cfg.database, readonly=True) as conn:
            jobs = queue_service.list_jobs(conn)["jobs"]
            self.assertEqual(
                [(job["priority"], job["state"]) for job in jobs],
                [(90, "completed"), (10, "queued")],
            )
            self.assertEqual(len(retrieval.search(conn, self.cfg, "280ms")["results"]), 1)
        self.assertNotIn(SYNTHETIC, json.dumps(self.events))

    def test_resources_defer_without_claim_and_recover(self):
        self.add()
        self.cfg = replace(
            self.cfg, watch=replace(self.cfg.watch, min_memory_mib=1000, resource_seconds=3)
        )
        memory = Mock(side_effect=[100, 2000])
        observer = ResourceObserver(
            memory=memory,
            disk=lambda _: 1000,
            monotonic=self.clock.monotonic,
            utcnow=self.clock.now,
        )

        def wait(seconds):
            with database(self.cfg.database, readonly=True) as conn:
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM processing_attempts").fetchone()[0], 0
                )
            self.clock.wait(seconds)

        result = self.watch(resources=observer, wait=wait, max_jobs=1)
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["deferred"], 1)
        self.assertEqual(memory.call_count, 2)
        self.assertIn(["insufficient_memory"], [event.get("reason_codes") for event in self.events])

    def test_window_refresh_and_stop_during_idle(self):
        self.add()
        local = self.clock.now().astimezone()
        start = (local + timedelta(hours=2)).strftime("%H:%M")
        finish = (local + timedelta(hours=3)).strftime("%H:%M")
        paused = replace(self.cfg, watch=replace(self.cfg.watch, window=f"{start}-{finish}"))
        result = self.watch(
            reload_config=lambda: paused if self.clock.seconds == 0 else self.cfg, max_jobs=1
        )
        self.assertEqual(result["completed"], 1)
        self.assertIn("paused_by_schedule", [event["state"] for event in self.events])
        result = self.watch(wait=lambda _: self.stop.request())
        self.assertEqual(result["stop_reason"], "stop_requested")
        for hour, expected in ((21, False), (22, True), (1, True), (6, False)):
            self.assertEqual(
                queue_watch.window_open("22:00-06:00", local.replace(hour=hour, minute=0)), expected
            )

    def test_local_work_during_external_cooldown_and_owner_required(self):
        source = self.add()["submission"]["source_id"]
        self.cfg = replace(
            self.cfg,
            providers=replace(
                self.cfg.providers,
                reassessment="openai-api",
                allow_external=True,
                allowed_external=("openai-api",),
            ),
        )
        with database(self.cfg.database) as conn:
            job = inbox.submit_source(conn, self.cfg, source, reassess=True, priority=100)["job"]
            scheduler.record_provider_failure(
                conn,
                self.cfg,
                "openai-api",
                error_code="rate_limited",
                retry_after_seconds=20,
            )
        # Measured from the job, because slow storage can submit it well after setUp.
        due = datetime.fromisoformat(job["eligible_at"])
        clock_now = due + timedelta(seconds=1)
        with patch(
            "akb.scheduler.provider_readiness", side_effect=AssertionError("provider probe")
        ):
            early = queue_watch.inspect_queue(
                self.cfg,
                ResourceObserver(disk=lambda _: 1000),
                instant=due - timedelta(seconds=1),
                no_download=True,
                write_note=False,
            )
            self.assertNotIn(job["id"], [entry["job_id"] for entry in early["skipped"]])
            first = queue_watch.inspect_queue(
                self.cfg,
                ResourceObserver(disk=lambda _: 1000),
                instant=clock_now,
                no_download=True,
                write_note=False,
            )
            self.assertEqual(first["skipped"][0]["decision"], "deferred_cooldown")
            self.assertEqual(self.watch(max_jobs=1, utcnow=lambda: clock_now)["completed"], 1)
            with database(self.cfg.database) as conn:
                self.assertEqual(queue_service.get_job(conn, job["id"])["attempts"], 0)
                scheduler.record_provider_failure(
                    conn, self.cfg, "openai-api", error_code="quota_exhausted"
                )
            second = queue_watch.inspect_queue(
                self.cfg,
                ResourceObserver(disk=lambda _: 1000),
                instant=clock_now + timedelta(days=1),
                no_download=True,
                write_note=False,
            )
            self.assertTrue(second["skipped"][0]["owner_action_required"])
            self.assertEqual(second["skipped"][0]["decision"], "blocked_provider_unavailable")

    def test_external_jobs_and_acknowledged_experimental_authority_stay_blocked(self):
        self.add()
        for provider in ("claude-cli", "openai-api", "codex-cli", "antigravity-cli"):
            with self.subTest(provider=provider):
                self.cfg = replace(
                    self.cfg,
                    providers=replace(
                        self.cfg.providers,
                        synthesis=provider,
                        allow_external=True,
                        allowed_external=(provider,),
                        allow_experimental=True,
                    ),
                )
                with patch("akb.scheduler.provider_readiness", side_effect=AssertionError("probe")):
                    result = self.watch(exit_when_idle=True)
                self.assertEqual(result["attempted"], 0)
        grant = WorkloadAuthorization(
            "codex-cli",
            "",
            ("synthesis",),
            ("text",),
            (),
            1,
            2,
            "2099-01-01T00:00:00+00:00",
            "",
            supervised=True,
        )
        self.assertEqual(
            scheduler.authorize_dispatch(
                self.cfg, "codex-cli", "synthesis", workload_auth=grant, unattended=True
            )[1],
            "unattended_execution_denied",
        )

    def test_finalization_bypasses_inference_resources_and_provider(self):
        sub = self.add()
        job_id = sub["job"]["id"]
        with patch("akb.notes.refresh", side_effect=OSError("synthetic finalization failure")):
            queue_worker.run_queue(
                self.cfg,
                job_id=job_id,
                no_download=True,
                client_factory=lambda *_: _FakeClient([_synthesis_reply(SYNTHETIC)]),
            )
        with database(self.cfg.database) as conn:
            queue_service.retry_job(conn, job_id)
        self.cfg = replace(
            self.cfg,
            providers=replace(self.cfg.providers, synthesis="openai-api"),
            watch=replace(self.cfg.watch, min_memory_mib=1000, min_gpu_mib=1000),
        )
        fail = Mock(side_effect=AssertionError("unexpected inference resource"))
        result = self.watch(
            max_jobs=1, resources=ResourceObserver(memory=fail, gpu=fail), client_factory=fail
        )
        self.assertEqual(result["completed"], 1)
        self.assertIn(
            "knowledge_published",
            next(event["reused_stages"] for event in self.events if event["state"] == "settled"),
        )
        fail.assert_not_called()

    def test_dry_run_is_read_only_and_live_json_is_lines(self):
        original = set(self.cfg.workspace.iterdir())
        for params in (["--dry-run"], ["--exit-when-idle"]):
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                rc = cli.main(
                    ["--workspace", str(self.cfg.workspace), "queue", "watch", "--json", *params]
                )
            self.assertEqual(rc, 0, out.getvalue())
            if params == ["--dry-run"]:
                self.assertTrue(json.loads(out.getvalue())["dry_run"])
                self.assertEqual(set(self.cfg.workspace.iterdir()), original)
            else:
                self.assertEqual(json.loads(out.getvalue().splitlines()[-1])["state"], "stopped")

    def test_duplicate_lock_and_changed_workspace_fail_closed(self):
        with queue_watch.file_lock(self.cfg.workspace / "watch.lock", "monitor in use"):
            with self.assertRaises(LockBusy):
                self.watch(exit_when_idle=True)
        other = self.root / "other"
        with self.assertRaises(RequestError):
            self.watch(reload_config=lambda: replace(self.cfg, workspace=other))
        self.assertFalse(other.exists())

    def test_processing_can_drain_current_job_without_claiming_next(self):
        self.add()
        self.add("Separate synthetic CSS spacing.", 10)

        def factory(_cfg, _auth):
            self.stop.request()
            return _FakeClient([_synthesis_reply(SYNTHETIC)])

        self.assertEqual(self.watch(client_factory=factory)["completed"], 1)
        self.assertEqual(queue_watch.monitor_status(self.cfg.workspace), {"active": False})
        with database(self.cfg.database, readonly=True) as conn:
            self.assertEqual(queue_service.queue_status(conn)["by_state"]["queued"], 1)

    def test_cancel_local_child_during_inference_and_stop_followup(self):
        job_id = self.add()["job"]["id"]
        trigger = self.root / "child-ready"
        config = self.cfg

        class LocalClient(_FakeClient):
            def chat(self, *_a, **_kw):
                def check():
                    if trigger.exists():
                        with database(config.database) as conn:
                            queue_service.cancel_job(conn, job_id)
                    original()

                original = cancellation_check.get()
                token = cancellation_check.set(check)
                try:
                    run_child(
                        [
                            sys.executable,
                            "-B",
                            "-c",
                            "from pathlib import Path; import sys,time; Path(sys.argv[1]).touch(); time.sleep(30)",
                            str(trigger),
                        ],
                        timeout=10,
                        cwd=self_root,
                    )
                finally:
                    cancellation_check.reset(token)
                raise AssertionError("child was not canceled")

        self_root = self.root
        result = self.watch(max_jobs=1, client_factory=lambda *_: LocalClient([]))
        self.assertEqual(result["canceled"], 1)
        self.assertTrue(trigger.exists())
        with database(self.cfg.database, readonly=True) as conn:
            self.assertEqual(queue_worker.list_checkpoints(conn, job_id)["dispatch_markers"], [])

    def test_cancel_external_cli_retains_uncertainty_and_reconciliation(self):
        job_id = self.add()["job"]["id"]
        self.cfg = replace(
            self.cfg,
            providers=replace(
                self.cfg.providers,
                synthesis="claude-cli",
                allow_external=True,
                allowed_external=("claude-cli",),
            ),
        )
        cfg = self.cfg
        grant = WorkloadAuthorization(
            "claude-cli",
            "",
            ("synthesis",),
            ("text",),
            (),
            1,
            1,
            "2099-01-01T00:00:00+00:00",
            "",
        )
        root = self.root
        ready = root / "started"

        class ExternalClient(_FakeClient):
            def chat(self, *_a, **_kw):
                original = cancellation_check.get()

                def check():
                    if ready.exists():
                        with database(cfg.database) as conn:
                            queue_service.cancel_job(conn, job_id)
                    original()

                token = cancellation_check.set(check)
                try:
                    return _run_bounded_subprocess(
                        [
                            sys.executable,
                            "-B",
                            "-c",
                            "import sys,time; from pathlib import Path; Path(sys.argv[1]).touch(); time.sleep(30)",
                            str(ready),
                        ],
                        cwd=str(root),
                        stdin_text="",
                        timeout=10,
                        provider_id="claude-cli",
                    )
                finally:
                    cancellation_check.reset(token)

        with patch("akb.scheduler.provider_readiness", return_value={"available": True}):
            outcome = queue_worker.run_queue(
                cfg,
                job_id=job_id,
                no_download=True,
                workload_auth=grant,
                client_factory=lambda *_: ExternalClient([]),
            )["results"][0]
        self.assertEqual(outcome["job"]["blocked_reason"], "cancellation_unconfirmed")
        with database(cfg.database) as conn:
            markers = queue_worker.list_checkpoints(conn, job_id)["dispatch_markers"]
            self.assertEqual(
                [(m["status"], m["quota_uncertain"]) for m in markers], [("uncertain", 1)]
            )
            with self.assertRaises(RequestError):
                queue_service.retry_job(conn, job_id)
        self.assertEqual(self.watch(exit_when_idle=True)["attempted"], 0)

    def test_storage_full_preserves_prior_knowledge(self):
        sub = self.add()
        self.watch(max_jobs=1)
        source = sub["submission"]["source_id"]
        record = records.job_path(self.cfg, source) / "knowledge.json"
        before = record.read_bytes()
        with database(self.cfg.database) as conn:
            inbox.submit_source(conn, self.cfg, source, reprocess=True)
        with patch(
            "akb.queue_worker.pipeline.run_source", side_effect=OSError(28, "synthetic disk full")
        ):
            result = self.watch(max_jobs=1)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(record.read_bytes(), before)
        self.assertEqual(
            next(
                event["outcome"] for event in reversed(self.events) if event["state"] == "settled"
            ),
            "storage_full",
        )

    def test_cancel_after_authoritative_write_keeps_reusable_checkpoint(self):
        submission = self.add()
        job_id = submission["job"]["id"]
        write = pipeline.store_record

        def publish_then_cancel(*args):
            write(*args)
            with database(self.cfg.database) as conn:
                queue_service.cancel_job(conn, job_id)

        with patch("akb.intelligence.pipeline.store_record", side_effect=publish_then_cancel):
            self.assertEqual(self.watch(max_jobs=1)["canceled"], 1)
        with database(self.cfg.database) as conn:
            checkpoint_names = {
                row["stage"] for row in queue_worker.list_checkpoints(conn, job_id)["checkpoints"]
            }
            self.assertIn("knowledge_published", checkpoint_names)
            self.assertNotIn("derived_finalized", checkpoint_names)
            queue_service.retry_job(conn, job_id)
        with patch(
            "akb.intelligence.pipeline.run_source", side_effect=AssertionError("repeat inference")
        ):
            self.assertEqual(self.watch(max_jobs=1)["completed"], 1)

    def test_local_http_cancellation_at_response_boundary_prevents_retry(self):
        client = Ollama(self.cfg.ollama)
        child = Mock()
        canceled = False

        def read(*_):
            nonlocal canceled
            canceled = True
            return b'{"answer":"synthetic"}'

        def check():
            if canceled:
                raise RuntimeError("stop at response boundary")

        child.__enter__ = Mock(return_value=child)
        child.__exit__ = Mock(return_value=False)
        child.read.side_effect = read
        token = cancellation_check.set(check)
        try:
            with patch.object(client.opener, "open", return_value=child) as opened:
                with self.assertRaisesRegex(RuntimeError, "response boundary"):
                    client.request("/synthetic", {})
            opened.assert_called_once()
        finally:
            cancellation_check.reset(token)

    def test_controlled_tree_cancellation_leaves_unrelated_process_alive(self):
        ready = self.root / "descendant-ready"
        descendant_done = self.root / "descendant-finished"
        pid_text = self.root / "descendant-pid"
        # A Windows venv python.exe is a launcher. Terminating it can leave its child running for a
        # moment, which still holds the temporary folder. Start the real interpreter instead.
        interpreter = getattr(sys, "_base_executable", None) or sys.executable
        sibling = subprocess.Popen(
            [interpreter, "-B", "-c", "import time; time.sleep(20)"],
            cwd=self.root,
            stdin=subprocess.DEVNULL,
        )
        descendant = (
            "import os,sys,time; from pathlib import Path; "
            "Path(sys.argv[1]).write_text(str(os.getpid())); Path(sys.argv[2]).touch(); "
            "time.sleep(5); Path(sys.argv[3]).touch()"
        )
        parent = (
            "import subprocess,sys; "
            "subprocess.run([sys.executable, '-B', '-c', sys.argv[1], *sys.argv[2:]])"
        )

        def check():
            if ready.exists():
                raise RuntimeError("cancel owned tree")

        token = cancellation_check.set(check)
        try:
            with self.assertRaisesRegex(RuntimeError, "owned tree"):
                run_child(
                    [
                        sys.executable,
                        "-B",
                        "-c",
                        parent,
                        descendant,
                        str(pid_text),
                        str(ready),
                        str(descendant_done),
                    ],
                    timeout=10,
                    cwd=self.root,
                )
            self.assertIsNone(sibling.poll())
            self.assertFalse(descendant_done.exists())
            if os.name == "posix" and sys.platform.startswith("linux"):
                # The kernel finishes a killed process shortly after the signal was sent, and its
                # entry can vanish between two reads. A survivor would still be asleep here.
                stat = Path(f"/proc/{int(pid_text.read_text())}/stat")
                deadline = time.monotonic() + 2
                state = ""
                while state not in {"gone", "Z"} and time.monotonic() < deadline:
                    try:
                        state = stat.read_text().rpartition(") ")[2].split()[0]
                    except (FileNotFoundError, ProcessLookupError):
                        state = "gone"
                    time.sleep(0.01)
                self.assertIn(state, {"gone", "Z"})
        finally:
            cancellation_check.reset(token)
            sibling.terminate()
            sibling.wait(timeout=5)


class ResourceTests(unittest.TestCase):
    def test_measurements_cached_and_unavailable_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            cfg = _cfg(root, with_vault=True)
            cfg = replace(
                cfg,
                watch=replace(cfg.watch, min_gpu_mib=100, min_memory_mib=100),
                ocr=replace(cfg.ocr, enabled=True, device="gpu:0"),
            )
            clock = Clock()
            memory = Mock(side_effect=[None, 150, 150])
            disk = Mock(side_effect=lambda path: 100 if path == cfg.vault else 2048)
            gpu = Mock(side_effect=[50, 500, None])
            observer = ResourceObserver(
                memory=memory, disk=disk, gpu=gpu, monotonic=clock.monotonic
            )
            work = dict(inference=True, visual_media=True, video_media=False)
            self.assertEqual(
                observer.evaluate(cfg, work, write_note=True)["reason_code"],
                "memory_observation_unavailable",
            )
            result = observer.evaluate(cfg, work, write_note=True)
            self.assertTrue(all(entry["cached"] for entry in result["observations"]))
            self.assertIn(cfg.vault, [call.args[0] for call in disk.call_args_list])
            clock.wait(cfg.watch.resource_seconds)
            self.assertEqual(
                observer.evaluate(cfg, work, write_note=True)["reason_code"],
                "insufficient_vault_disk",
            )
            self.assertTrue(observer.evaluate(cfg, work, write_note=False)["ready"])
            clock.wait(cfg.watch.resource_seconds)
            self.assertEqual(
                observer.evaluate(cfg, work, write_note=False)["reason_code"],
                "gpu_observation_unavailable",
            )

    def test_cpu_and_text_only_skip_nvidia_and_window_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(Path(tmp).resolve())
            cfg = replace(cfg, watch=replace(cfg.watch, min_gpu_mib=500))
            gpu = Mock(side_effect=AssertionError("unexpected GPU measurement"))
            observer = ResourceObserver(gpu=gpu, disk=lambda _: 1000)
            for visual in (True, False):
                self.assertTrue(
                    observer.evaluate(
                        cfg,
                        dict(inference=True, visual_media=visual, video_media=False),
                        write_note=False,
                    )["ready"]
                )
            gpu.assert_not_called()
            for window in ("25:00-03:00", "00:00-00:00"):
                with self.assertRaises(RequestError):
                    load_config(None, environ={}, overrides={"watch.window": window})


if __name__ == "__main__":
    unittest.main()
