"""Deterministic unit, checkpoint, fencing, reconciliation, authorization, and CLI tests for Phase 8.2."""

from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from akb import cli, inbox, queue_service, queue_worker, records, retrieval
from akb.config import load_config
from akb.config_schema import SETTINGS
from akb.errors import AKBError, ProcessingError, RequestError
from akb.intelligence.providers import WorkloadAuthorization
from akb.storage import (
    KNOWLEDGE_SCHEMA,
    ORGANIZATION_SCHEMA,
    QUEUE_SCHEMA,
    SCHEMA,
    SEARCH_SCHEMA,
    checkpointed,
    database,
    processor_lock,
)
from akb.vault import initialize


class _FakeClient:
    """Deterministic local/external intelligence stub (zero network, zero Ollama)."""

    def __init__(
        self, responses: list[dict], *, delay: float = 0.0, fail_exc: Exception | None = None
    ):
        self._responses = list(responses)
        self._delay = delay
        self._fail_exc = fail_exc
        self.calls = 0
        self.checked: dict[str, dict] = {"fake": {"model": "fake-model", "digest": "sha256:fake"}}
        self.provenance_history: list[dict] = [{"provider": "ollama", "model": "fake-model"}]
        self.last_metrics: dict = {"tokens_in": 10, "tokens_out": 20}

    def check(self, model: str, *, vision: bool = False, operation: str = "default") -> dict:
        return {"model": model or "fake-model", "vision": vision}

    def model_for(self, operation: str, *, vision: bool = False) -> str:
        return "fake-model"

    def selected_for(self, operation: str) -> str:
        return "ollama"

    def chat(self, *args, **kwargs) -> dict:
        self.calls += 1
        if self._delay:
            time.sleep(self._delay)
        if self._fail_exc is not None:
            raise self._fail_exc
        if self._responses:
            return self._responses.pop(0)
        return {}


def _synthesis_reply(quote: str, title: str = "Spring Motion") -> dict:
    return {
        "title": title,
        "category": "design",
        "summary": [{"evidence_id": "import-1", "quote": quote}],
        "concepts": [],
        "recommendations": [],
        "claims": [],
        "resources": [],
        "prompts": [],
        "code": [],
        "missing": [],
    }


def _cfg(root: Path, *, with_vault: bool = False):
    ws = root / "workspace"
    ws.mkdir(exist_ok=True)
    overrides = {"paths.workspace": str(ws)}
    if with_vault:
        vault = root / "vault"
        initialize(vault)
        overrides["paths.vault"] = str(vault)
    return load_config(None, overrides=overrides, environ={})


class WorkerExecutionAndPipelineTests(unittest.TestCase):
    def test_bounded_execution_priority_local_markdown_indexing_and_vault_note(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cfg = _cfg(root, with_vault=True)
            md1 = root / "low.md"
            md1.write_text("Low priority CSS grid gap 12px.", encoding="utf-8")
            md2 = root / "high.md"
            md2.write_text("Spring easing cubic-bezier(0.22, 1, 0.36, 1) 280ms.", encoding="utf-8")

            with database(cfg.database) as conn:
                r_low = inbox.submit_file(conn, cfg, md1, title="Grid Gap", priority=20)
                r_high = inbox.submit_file(conn, cfg, md2, title="Spring Easing", priority=90)
                j_low = r_low["job"]["id"]
                j_high = r_high["job"]["id"]

            # Bounded --limit 1 runs only the highest-priority job
            client = _FakeClient(
                [
                    _synthesis_reply(
                        "Spring easing cubic-bezier(0.22, 1, 0.36, 1) 280ms.", "Spring Easing"
                    )
                ]
            )
            events: list[dict] = []
            run1 = queue_worker.run_queue(
                cfg,
                limit=1,
                no_download=True,
                write_note=True,
                client_factory=lambda _c, _w: client,
                on_progress=events.append,
            )
            self.assertEqual(run1["processed"], 1)
            self.assertEqual(run1["results"][0]["job"]["id"], j_high)
            self.assertEqual(run1["results"][0]["job"]["state"], "completed")
            self.assertEqual(run1["results"][0]["outcome"], "knowledge_extracted")
            self.assertEqual(run1["results"][0]["note_outcome"], "created")
            self.assertTrue(len(events) >= 1)

            # Knowledge is indexed and searchable; low-priority job remains queued
            with database(cfg.database, readonly=True) as conn:
                self.assertEqual(queue_service.get_job(conn, j_low)["state"], "queued")
                chks = queue_worker.list_checkpoints(conn, j_high)["checkpoints"]
                stages = {c["stage"] for c in chks}
                self.assertTrue(
                    {
                        "source_validated",
                        "staged_verified",
                        "knowledge_published",
                        "derived_finalized",
                    }.issubset(stages)
                )
                found = retrieval.search(conn, cfg, "280ms")
                self.assertEqual(len(found["results"]), 1)
                self.assertEqual(found["results"][0]["id"], r_high["submission"]["source_id"])

            # Empty queue or paused job does not execute
            with database(cfg.database) as conn:
                queue_service.pause_job(conn, j_low)
            run_empty = queue_worker.run_queue(
                cfg, limit=3, no_download=True, client_factory=lambda _c, _w: _FakeClient([])
            )
            self.assertEqual(run_empty["processed"], 0)
            with self.assertRaises(RequestError) as pctx:
                queue_worker.run_queue(
                    cfg,
                    job_id=j_low,
                    no_download=True,
                    client_factory=lambda _c, _w: _FakeClient([]),
                )
            self.assertEqual(pctx.exception.code, "job_not_eligible")

    def test_manual_irrelevant_override_and_caption_first_irrelevant_skip_media(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cfg = _cfg(root)
            with database(cfg.database) as conn:
                r = inbox.submit_url(conn, cfg, "https://www.instagram.com/reel/Irrel999/")
                sid = r["submission"]["source_id"]
                jid = r["job"]["id"]
                records.decide(conn, sid, "irrelevant", "Not relevant to workspace")

            with patch(
                "akb.intelligence.pipeline.obtain_media", side_effect=AssertionError("no dl")
            ):
                res = queue_worker.run_queue(
                    cfg, job_id=jid, client_factory=lambda _c, _w: _FakeClient([])
                )
            self.assertEqual(res["results"][0]["outcome"], "irrelevant_manual_override")
            self.assertEqual(res["results"][0]["job"]["state"], "completed")

    def test_tampered_staged_file_fails_without_reading_original_file(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cfg = _cfg(root)
            orig = root / "doc.md"
            orig.write_text("Original technical note 42ms.", encoding="utf-8")
            with database(cfg.database) as conn:
                r = inbox.submit_file(conn, cfg, orig)
                jid = r["job"]["id"]
                staged = cfg.workspace / r["submission"]["staged_path"]
            staged.write_text("CORRUPTED", encoding="utf-8")

            res = queue_worker.run_queue(
                cfg, job_id=jid, no_download=True, client_factory=lambda _c, _w: _FakeClient([])
            )
            self.assertEqual(res["results"][0]["job"]["state"], "failed")
            self.assertEqual(res["results"][0]["outcome"], "changed_file_content")
            self.assertTrue(orig.is_file())


class CheckpointRecoveryAndFencingTests(unittest.TestCase):
    def test_checkpoint_validation_invalidation_and_finalization_recovery_without_resynthesis(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cfg = _cfg(root)
            with database(cfg.database) as conn:
                r = inbox.submit_text(conn, cfg, "Recoverable technical note 144Hz.")
                jid = r["job"]["id"]

            # Attempt 1: synthesis succeeds and publishes knowledge.json, then derived note/refresh fails
            client1 = _FakeClient(
                [_synthesis_reply("Recoverable technical note 144Hz.", "Refresh Rate")]
            )
            with patch("akb.notes.refresh", side_effect=RuntimeError("simulated note failure")):
                res1 = queue_worker.run_queue(
                    cfg, job_id=jid, no_download=True, client_factory=lambda _c, _w: client1
                )
            self.assertEqual(client1.calls, 1)
            self.assertEqual(res1["results"][0]["job"]["state"], "failed")

            # Retry & recover: knowledge_published checkpoint is valid -> finalizes WITHOUT calling model again!
            with database(cfg.database) as conn:
                queue_service.retry_job(conn, jid)
            client2 = _FakeClient([], fail_exc=AssertionError("synthesis must not rerun"))
            res2 = queue_worker.run_queue(
                cfg, job_id=jid, no_download=True, client_factory=lambda _c, _w: client2
            )
            self.assertEqual(client2.calls, 0)
            self.assertEqual(res2["results"][0]["job"]["state"], "completed")
            self.assertIn("knowledge_published", res2["results"][0]["reused_stages"])

            # Verify validate_checkpoint detects missing, corrupted, config-changed & dependency-invalidated
            with database(cfg.database, readonly=True) as conn:
                chks = {
                    c["stage"]: c for c in queue_worker.list_checkpoints(conn, jid)["checkpoints"]
                }
            kp = chks["knowledge_published"]
            ok, reason = queue_worker.validate_checkpoint(
                cfg,
                kp,
                expected_input_digest=kp["input_digest"],
                expected_config_fingerprint=kp["config_fingerprint"],
            )
            self.assertTrue(ok)
            self.assertEqual(reason, "valid")
            ok_cfg, r_cfg = queue_worker.validate_checkpoint(
                cfg,
                kp,
                expected_input_digest=kp["input_digest"],
                expected_config_fingerprint="different-fp",
            )
            self.assertFalse(ok_cfg)
            self.assertEqual(r_cfg, "config_changed")
            ok_dep, r_dep = queue_worker.validate_checkpoint(
                cfg,
                kp,
                expected_input_digest=kp["input_digest"],
                expected_config_fingerprint=kp["config_fingerprint"],
                dependency_valid=False,
            )
            self.assertFalse(ok_dep)
            self.assertEqual(r_dep, "dependency_invalidated")
            # Tamper artifact -> artifact_corrupted; delete -> artifact_missing
            art = cfg.workspace / kp["artifact_path"]
            art.write_text("{}", encoding="utf-8")
            ok_tamper, r_tamper = queue_worker.validate_checkpoint(
                cfg,
                kp,
                expected_input_digest=kp["input_digest"],
                expected_config_fingerprint=kp["config_fingerprint"],
            )
            self.assertFalse(ok_tamper)
            self.assertEqual(r_tamper, "artifact_corrupted")
            art.unlink()
            ok_miss, r_miss = queue_worker.validate_checkpoint(
                cfg,
                kp,
                expected_input_digest=kp["input_digest"],
                expected_config_fingerprint=kp["config_fingerprint"],
            )
            self.assertFalse(ok_miss)
            self.assertEqual(r_miss, "artifact_missing")

    def test_lease_heartbeat_stale_publication_fencing_and_direct_cli_lock(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cfg = _cfg(root)
            fast_cfg = replace(
                cfg, inbox=replace(cfg.inbox, lease_seconds=10, lease_renew_seconds=5)
            )
            with database(fast_cfg.database) as conn:
                r = inbox.submit_text(conn, fast_cfg, "Heartbeat and fencing test 60fps.")
                jid = r["job"]["id"]

            # Test background lease heartbeat renews active lease during slow work
            orig_init = queue_worker._LeaseHeartbeat.__init__

            def _fast_hb(self, *args, **kwargs):
                kwargs["renew_interval"] = 0.05
                orig_init(self, *args, **kwargs)

            with patch.object(queue_worker._LeaseHeartbeat, "__init__", _fast_hb):
                client = _FakeClient(
                    [_synthesis_reply("Heartbeat and fencing test 60fps.", "Frame Rate")],
                    delay=0.25,
                )
                res = queue_worker.run_queue(
                    fast_cfg, job_id=jid, no_download=True, client_factory=lambda _c, _w: client
                )
            self.assertEqual(res["results"][0]["job"]["state"], "completed")
            self.assertGreaterEqual(res["results"][0]["lease_renewals"], 1)

            # Stale worker publication fencing: if ownership is invalidated mid-run,
            # NEITHER knowledge.json NOR derived SQLite is written!
            with database(cfg.database) as conn:
                r2 = inbox.submit_text(conn, cfg, "Fenced stale worker note 90fps.")
                jid2 = r2["job"]["id"]
                sid2 = r2["submission"]["source_id"]

            def _steal_lease(*args, **kwargs):
                with database(cfg.database) as steal_conn:
                    steal_conn.execute(
                        "UPDATE processing_jobs SET owner_id = 'other-worker', lease_token = 'stolen' WHERE id = ?",
                        (jid2,),
                    )
                    steal_conn.commit()
                return _synthesis_reply("Fenced stale worker note 90fps.", "Stale Note")

            stale_client = _FakeClient([])
            stale_client.chat = _steal_lease  # type: ignore[method-assign]
            with patch(
                "akb.notes.refresh", side_effect=AssertionError("stale worker must not publish")
            ):
                fenced = queue_worker.run_queue(
                    cfg, job_id=jid2, no_download=True, client_factory=lambda _c, _w: stale_client
                )
            self.assertEqual(fenced["results"][0]["outcome"], "ownership_lost")
            self.assertFalse((records.job_path(cfg, sid2) / "knowledge.json").exists())
            with database(cfg.database, readonly=True) as conn:
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM records WHERE source_id = ?", (sid2,)
                    ).fetchone()[0],
                    0,
                )

            # Direct CLI concurrency protection: holding processor_lock blocks concurrent queue_worker
            with processor_lock(cfg.workspace):
                with self.assertRaises(AKBError):
                    queue_worker.run_queue(cfg, limit=1, no_download=True)

    def test_failed_reprocess_preserves_existing_completed_knowledge(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cfg = _cfg(root)
            with database(cfg.database) as conn:
                r = inbox.submit_text(conn, cfg, "Preserve completed knowledge 120Hz.")
                sid = r["submission"]["source_id"]
                j1 = r["job"]["id"]

            res1 = queue_worker.run_queue(
                cfg,
                job_id=j1,
                no_download=True,
                client_factory=lambda _c, _w: _FakeClient(
                    [_synthesis_reply("Preserve completed knowledge 120Hz.", "V1")]
                ),
            )
            self.assertEqual(res1["results"][0]["job"]["state"], "completed")
            kpath = records.job_path(cfg, sid) / "knowledge.json"
            v1_bytes = kpath.read_bytes()

            with database(cfg.database) as conn:
                rp = inbox.submit_source(conn, cfg, sid, reprocess=True)
                j2 = rp["job"]["id"]

            res2 = queue_worker.run_queue(
                cfg,
                job_id=j2,
                no_download=True,
                fresh=True,
                client_factory=lambda _c, _w: _FakeClient(
                    [], fail_exc=ProcessingError("model_crash", retryable=False)
                ),
            )
            self.assertEqual(res2["results"][0]["outcome"], "incomplete")
            self.assertEqual(kpath.read_bytes(), v1_bytes)


class AuthorizationReconciliationAndCLITests(unittest.TestCase):
    def test_external_provider_authorization_and_no_ollama_init_for_fully_external(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws = root / "workspace"
            ws.mkdir()
            settings_path = root / "settings.toml"
            settings_path.write_text(
                f'[paths]\nworkspace = "{ws.as_posix()}"\n'
                "[providers]\n"
                "allow_external = true\n"
                'relevance = "claude-cli"\n'
                'synthesis = "claude-cli"\n'
                'vision = "claude-cli"\n'
                'reassessment = "claude-cli"\n',
                encoding="utf-8",
            )
            cfg = load_config(settings_path, environ={})
            with database(cfg.database) as conn:
                r = inbox.submit_text(conn, cfg, "External auth gate test 300ms.")
                jid = r["job"]["id"]

            # Without WorkloadAuthorization -> blocked (authorization_required), zero Ollama init
            with (
                patch("akb.intelligence.providers.Ollama", side_effect=AssertionError("no ollama")),
                patch(
                    "akb.queue_worker.provider_readiness",
                    return_value={"state": "ready", "provider": "claude-cli"},
                ),
            ):
                blocked = queue_worker.run_queue(cfg, job_id=jid, no_download=True)
            self.assertEqual(blocked["results"][0]["job"]["state"], "blocked")
            self.assertEqual(blocked["results"][0]["outcome"], "authorization_required")

            # Revoked WorkloadAuthorization is also rejected
            with database(cfg.database) as conn:
                queue_service.retry_job(conn, jid)
            revoked = WorkloadAuthorization(
                provider="claude-cli",
                model="",
                operations=("relevance", "synthesis"),
                evidence_categories=("text",),
                source_ids=(),
                max_sources=1,
                max_requests=2,
                expires_at="2099-01-01T00:00:00+00:00",
                acknowledgement_token="tok",
                revoked=True,
            )
            with (
                patch("akb.intelligence.providers.Ollama", side_effect=AssertionError("no ollama")),
                patch(
                    "akb.queue_worker.provider_readiness",
                    return_value={"state": "ready", "provider": "claude-cli"},
                ),
            ):
                rev_res = queue_worker.run_queue(
                    cfg, job_id=jid, no_download=True, workload_auth=revoked
                )
            self.assertEqual(rev_res["results"][0]["job"]["state"], "blocked")
            self.assertEqual(rev_res["results"][0]["outcome"], "authorization_revoked")

    def test_cancellation_ctrl_c_and_external_uncertainty_reconciliation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cfg = _cfg(root)
            with database(cfg.database) as conn:
                r = inbox.submit_text(conn, cfg, "External interrupt test.")
                jid = r["job"]["id"]

            # Simulate Ctrl+C during an external-mode dispatch -> blocked (external_outcome_uncertain) + dispatch marker
            ext_cfg = replace(
                cfg,
                providers=replace(
                    cfg.providers,
                    allow_external=True,
                    relevance="claude-cli",
                    synthesis="claude-cli",
                ),
            )
            auth = WorkloadAuthorization(
                provider="claude-cli",
                model="",
                operations=("relevance", "synthesis"),
                evidence_categories=("text",),
                source_ids=(),
                max_sources=1,
                max_requests=2,
                expires_at="2099-01-01T00:00:00+00:00",
                acknowledgement_token="tok",
            )
            with (
                patch(
                    "akb.queue_worker.provider_readiness",
                    return_value={"state": "ready", "provider": "claude-cli"},
                ),
                self.assertRaises(KeyboardInterrupt),
            ):
                queue_worker.run_queue(
                    ext_cfg,
                    job_id=jid,
                    no_download=True,
                    workload_auth=auth,
                    client_factory=lambda _c, _w: _FakeClient([], fail_exc=KeyboardInterrupt()),
                )

            with database(cfg.database, readonly=True) as conn:
                j = queue_service.get_job(conn, jid)
                self.assertEqual(j["state"], "blocked")
                self.assertEqual(j["blocked_reason"], "external_outcome_uncertain")
                chk_info = queue_worker.list_checkpoints(conn, jid)
                self.assertEqual(len(chk_info["dispatch_markers"]), 1)
                self.assertEqual(chk_info["dispatch_markers"][0]["status"], "uncertain")
                self.assertEqual(chk_info["dispatch_markers"][0]["quota_uncertain"], 1)

                # Dry-run reconcile reports warning & uncertain dispatch without mutating
                recon_dry = queue_service.reconcile_job(conn, jid, dry_run=True)
                self.assertTrue(recon_dry["dry_run"])
                self.assertEqual(len(recon_dry["uncertain_external_dispatches"]), 1)

            # Live reconcile requires confirm_stopped=True
            with database(cfg.database) as conn:
                with self.assertRaises(RequestError) as cctx:
                    queue_service.reconcile_job(conn, jid, confirm_stopped=False)
                self.assertEqual(cctx.exception.code, "reconciliation_confirmation_required")
                reconciled = queue_service.reconcile_job(
                    conn, jid, resolution="requeue", confirm_stopped=True, note="Verified stopped"
                )
                self.assertEqual(reconciled["job"]["state"], "queued")

    def test_v5_to_v6_migration_interrupted_rollback_and_cli_commands(self):
        self.assertTrue(SETTINGS["inbox.lease_renew_seconds"].sensitive)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cfg = _cfg(root)
            # Create genuine v5 database
            conn = sqlite3.connect(cfg.database)
            try:
                conn.executescript(
                    SCHEMA + KNOWLEDGE_SCHEMA + SEARCH_SCHEMA + ORGANIZATION_SCHEMA + QUEUE_SCHEMA
                )
                conn.execute("INSERT INTO sources(id, payload) VALUES ('instagram-v5', '{}')")
                conn.commit()
            finally:
                conn.close()

            # Read-only open does NOT migrate v5 -> v6
            with database(cfg.database, readonly=True) as rconn:
                self.assertFalse(checkpointed(rconn))
                plan = queue_worker.plan_queue_run(rconn, cfg)
                self.assertTrue(plan["dry_run"])
                self.assertFalse(plan["live_provider_verified"])

            # Interrupted v6 migration rolls back cleanly
            before = cfg.database.read_bytes()
            broken = "BEGIN IMMEDIATE; CREATE TABLE job_checkpoints(id); SELECT nope; COMMIT;"
            with patch("akb.storage.CHECKPOINT_SCHEMA", broken):
                with self.assertRaises(sqlite3.OperationalError):
                    with database(cfg.database):
                        pass
            self.assertEqual(cfg.database.read_bytes(), before)

            # Writable open upgrades v5 -> v6 and preserves existing rows
            with database(cfg.database) as wconn:
                self.assertTrue(checkpointed(wconn))
                self.assertEqual(
                    wconn.execute(
                        "SELECT COUNT(*) FROM sources WHERE id = 'instagram-v5'"
                    ).fetchone()[0],
                    1,
                )

            # CLI dry-run, checkpoints, and reconcile commands
            def _run(*args):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    rc = cli.main(["--workspace", str(cfg.workspace), *args])
                return rc, out.getvalue(), err.getvalue()

            rc, out, _ = _run("inbox", "add", "--text", "CLI queue run dry-run test", "--json")
            self.assertEqual(rc, 0)
            jid = json.loads(out)["job"]["id"]

            rc, out, err = _run("queue", "run", "--dry-run", "--json")
            self.assertEqual(rc, 0)
            self.assertEqual(err, "")
            plan_json = json.loads(out)
            self.assertEqual(plan_json["eligible_count"], 1)
            self.assertEqual(plan_json["selected"][0]["job_id"], jid)

            rc, out, _ = _run("queue", "checkpoints", jid, "--json")
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["job_id"], jid)

    def test_active_async_cancellation_halts_before_store_record(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cfg = _cfg(root)
            with database(cfg.database) as conn:
                r = inbox.submit_text(conn, cfg, "Async cancel check 240Hz.")
                jid = r["job"]["id"]
                sid = r["submission"]["source_id"]

            def _cancel_while_running(*args, **kwargs):
                with database(cfg.database) as cconn:
                    queue_service.cancel_job(cconn, jid)
                return _synthesis_reply("Async cancel check 240Hz.", "Canceled")

            client = _FakeClient([])
            client.chat = _cancel_while_running  # type: ignore[method-assign]
            res = queue_worker.run_queue(
                cfg, job_id=jid, no_download=True, client_factory=lambda _c, _w: client
            )
            self.assertEqual(res["results"][0]["outcome"], "canceled")
            self.assertEqual(res["results"][0]["job"]["state"], "canceled")
            self.assertFalse((records.job_path(cfg, sid) / "knowledge.json").exists())

    def test_per_operation_dispatch_markers_and_mid_run_auth_revocation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cfg = _cfg(root)
            ext_cfg = replace(
                cfg,
                providers=replace(
                    cfg.providers,
                    allow_external=True,
                    relevance="claude-cli",
                    synthesis="claude-cli",
                ),
            )
            with database(cfg.database) as conn:
                r = inbox.submit_url(conn, ext_cfg, "https://www.instagram.com/reel/ExtOp123/")
                sid = r["submission"]["source_id"]
                jid = r["job"]["id"]
                # Add a technical caption so relevance + synthesis both dispatch
                row = conn.execute("SELECT payload FROM sources WHERE id = ?", (sid,)).fetchone()
                post = json.loads(row["payload"])
                post["captions_original"] = ["Use cubic-bezier(0.22, 1, 0.36, 1) 280ms for UI."]
                post["captions"] = list(post["captions_original"])
                conn.execute("UPDATE sources SET payload = ? WHERE id = ?", (json.dumps(post), sid))
                conn.commit()

            # Revoke WorkloadAuthorization AFTER relevance call, BEFORE synthesis call
            auth = WorkloadAuthorization(
                provider="claude-cli",
                model="",
                operations=("relevance", "synthesis"),
                evidence_categories=("text",),
                source_ids=(),
                max_sources=1,
                max_requests=4,
                expires_at="2099-01-01T00:00:00+00:00",
                acknowledgement_token="tok",
            )
            calls: list[str] = []

            class _RevokingClient(_FakeClient):
                def selected_for(self, operation: str = "default") -> str:
                    return "claude-cli"

                def chat(self, *args, **kwargs) -> dict:
                    op = kwargs.get("operation", "synthesis")
                    calls.append(op)
                    if op == "relevance" and len(calls) == 1:
                        return {
                            "subject": "UI easing",
                            "topic": ext_cfg.intelligence.scope[0],
                        }
                    if op == "relevance" and len(calls) == 2:
                        # Revoke authorization before synthesis dispatches!
                        object.__setattr__(auth, "revoked", True)
                        return {
                            "decision": "sufficient",
                            "anchors": [
                                {
                                    "evidence_id": "caption-1",
                                    "quote": "Use cubic-bezier(0.22, 1, 0.36, 1) 280ms for UI.",
                                }
                            ],
                            "visual_needed": False,
                        }
                    raise AssertionError("synthesis must not be dispatched after revocation")

            with patch(
                "akb.queue_worker.provider_readiness",
                return_value={"state": "ready", "provider": "claude-cli"},
            ):
                res = queue_worker.run_queue(
                    ext_cfg,
                    job_id=jid,
                    no_download=True,
                    workload_auth=auth,
                    client_factory=lambda _c, _w: _RevokingClient([]),
                )
            self.assertEqual(res["results"][0]["outcome"], "authorization_revoked")
            self.assertEqual(res["results"][0]["job"]["state"], "blocked")
            self.assertNotIn("synthesis", calls)
            with database(cfg.database, readonly=True) as conn:
                markers = queue_worker.list_checkpoints(conn, jid)["dispatch_markers"]
                self.assertGreaterEqual(len(markers), 2)
                self.assertTrue(all(m["operation"] == "external_relevance" for m in markers))

    def test_cross_process_lock_blocks_queue_run_and_reconcile(self):
        import subprocess
        import sys

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cfg = _cfg(root)
            with database(cfg.database) as conn:
                r = inbox.submit_text(conn, cfg, "Cross-process lock test.")
                jid = r["job"]["id"]
                c = queue_service.claim_next_job(
                    conn, "worker-old", lease_seconds=5, now_iso="2030-01-01T00:00:00+00:00"
                )
                assert c is not None
                queue_service.reclaim_expired_leases(conn, now_iso="2030-01-01T00:05:00+00:00")

            # Spawn child process holding processor_lock(cfg.workspace)
            holder_code = (
                "import sys\n"
                "from pathlib import Path\n"
                "from akb.storage import processor_lock\n"
                "with processor_lock(Path(sys.argv[1])):\n"
                "    print('LOCKED', flush=True)\n"
                "    sys.stdin.readline()\n"
            )
            env = {**dict(__import__("os").environ), "PYTHONPATH": str(Path("src").resolve())}
            with subprocess.Popen(
                [sys.executable, "-c", holder_code, str(cfg.workspace)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            ) as proc:
                try:
                    line = proc.stdout.readline().strip() if proc.stdout else ""
                    self.assertEqual(line, "LOCKED")
                    with self.assertRaises(AKBError):
                        queue_worker.run_queue(cfg, limit=1, no_download=True)
                    out, err = io.StringIO(), io.StringIO()
                    with redirect_stdout(out), redirect_stderr(err):
                        rc = cli.main(
                            [
                                "--workspace",
                                str(cfg.workspace),
                                "queue",
                                "reconcile",
                                jid,
                                "--confirm-stopped",
                            ]
                        )
                    self.assertNotEqual(rc, 0)
                finally:
                    if proc.stdin and proc.poll() is None:
                        try:
                            proc.stdin.write("\n")
                            proc.stdin.flush()
                        except OSError:
                            pass
                    proc.wait(timeout=5)

    def test_lease_config_cross_validation_reassess_rejection_and_web_reference_outcome(self):
        from akb.config_schema import resolve_settings

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            # Invalid: lease_renew_seconds * 2 > lease_seconds
            bad = resolve_settings(
                {"inbox": {"lease_seconds": 30, "lease_renew_seconds": 20}},
                root,
                environ={},
            )
            self.assertTrue(any(e.get("key") == "inbox.lease_renew_seconds" for e in bad.errors))
            good = resolve_settings(
                {"inbox": {"lease_seconds": 30, "lease_renew_seconds": 15}},
                root,
                environ={},
            )
            self.assertEqual(good.errors, [])

            cfg = _cfg(root)
            with database(cfg.database) as conn:
                rw = inbox.submit_url(conn, cfg, "https://example.com/design-guide")
                web_jid = rw["job"]["id"]
                reassess_job = queue_service.enqueue_job(
                    conn, cfg, rw["submission"]["source_id"], job_type="reassess"
                )["job"]["id"]

            # Reassessment job explicitly rejected as unsupported_operation
            res_r = queue_worker.run_queue(
                cfg,
                job_id=reassess_job,
                no_download=True,
                client_factory=lambda _c, _w: _FakeClient([]),
            )
            self.assertEqual(res_r["results"][0]["outcome"], "unsupported_operation")
            self.assertEqual(res_r["results"][0]["job"]["state"], "failed")

            # Generic web reference with no captions -> needs_review (NOT falsely knowledge_extracted)
            res_w = queue_worker.run_queue(
                cfg, job_id=web_jid, no_download=True, client_factory=lambda _c, _w: _FakeClient([])
            )
            self.assertEqual(res_w["results"][0]["outcome"], "needs_review")
            self.assertEqual(res_w["results"][0]["job"]["state"], "completed")


if __name__ == "__main__":
    unittest.main()
