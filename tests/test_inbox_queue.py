"""Deterministic unit, concurrency, migration, security, and CLI tests for Phase 8.1."""

import io
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from akb import cli, collections, inbox, queue_service
from akb.config import load_config
from akb.config_schema import SETTINGS
from akb.errors import RequestError
from akb.storage import (
    KNOWLEDGE_SCHEMA,
    ORGANIZATION_SCHEMA,
    SCHEMA,
    SEARCH_SCHEMA,
    database,
    json_text,
    queued,
)


def _cfg(root: Path):
    ws = root / "workspace"
    ws.mkdir(exist_ok=True)
    return load_config(None, overrides={"paths.workspace": str(ws)}, environ={})


class InboxSubmissionTests(unittest.TestCase):
    def test_url_submission_dedup_provenance_and_collection_attachment(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td).resolve())
            with database(cfg.database) as conn:
                r1 = inbox.submit_url(
                    conn,
                    cfg,
                    "https://www.instagram.com/reel/AbC123/?igsh=tracking",
                    title="Spring Card",
                    note="First note",
                    collection_name="Motion",
                    priority=60,
                    origin="ios_shortcut",
                )
                self.assertEqual(r1["submission"]["status"], "accepted")
                self.assertEqual(r1["job_action"], "created_job")
                self.assertFalse(r1["network_accessed"])

                # Equivalent URL variant deduplicates source & reuses active job, preserves note & raises priority
                r2 = inbox.submit_url(
                    conn,
                    cfg,
                    "https://instagram.com/reel/AbC123/",
                    note="Second note on duplicate",
                    collection_name="UI",
                    priority=80,
                    origin="desktop_browser",
                )
                self.assertEqual(r2["submission"]["status"], "deduplicated")
                self.assertEqual(r2["submission"]["source_id"], r1["submission"]["source_id"])
                self.assertEqual(r2["job"]["id"], r1["job"]["id"])
                self.assertEqual(r2["job_action"], "reused_active_job")
                self.assertEqual(r2["job"]["priority"], 80)

                # Both submission records & notes are preserved
                subs = inbox.list_submissions(conn, source_id=r1["submission"]["source_id"])
                self.assertEqual(subs["total"], 2)
                notes = {s["note"] for s in subs["submissions"]}
                self.assertEqual(notes, {"First note", "Second note on duplicate"})

                # Both collections attached
                cols = collections.list_collections(conn)
                self.assertEqual({c["name"] for c in cols["collections"]}, {"Motion", "UI"})

                # Explicit reprocess creates a distinct reprocess job without colliding with extract
                r3 = inbox.submit_source(
                    conn, cfg, r1["submission"]["source_id"], reprocess=True, priority=70
                )
                self.assertEqual(r3["job"]["job_type"], "reprocess")
                self.assertEqual(r3["job_action"], "created_job")
                self.assertNotEqual(r3["job"]["id"], r1["job"]["id"])

    def test_file_staging_validation_integrity_and_unsafe_rejections(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cfg = _cfg(root)
            md = root / "guide.md"
            md.write_text("# Spring Physics\nUse 280ms.\n", encoding="utf-8")
            png = root / "ui.png"
            png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
            spoofed = root / "fake.png"
            spoofed.write_bytes(b"NOT_A_PNG_1234567890")
            exe = root / "script.ps1"
            exe.write_text("Write-Host 'nope'\n", encoding="utf-8")
            big = root / "big.txt"
            big.write_bytes(b"A" * 4096)

            with database(cfg.database) as conn:
                # Valid Markdown & PNG succeed and stage immutable copies
                rm = inbox.submit_file(conn, cfg, md, note="Local doc")
                self.assertEqual(rm["submission"]["status"], "accepted")
                self.assertTrue(rm["submission"]["staged_path"].startswith("inbox/staged/"))
                self.assertTrue(inbox.verify_staged_file(cfg, rm["submission"])["verified"])

                rp = inbox.submit_file(conn, cfg, png)
                self.assertEqual(rp["submission"]["status"], "accepted")

                # Executable rejected
                with self.assertRaises(RequestError) as ectx:
                    inbox.submit_file(conn, cfg, exe)
                self.assertEqual(ectx.exception.code, "unsupported_source_type")

                # Spoofed image header rejected
                with self.assertRaises(RequestError) as sctx:
                    inbox.submit_file(conn, cfg, spoofed)
                self.assertEqual(sctx.exception.code, "invalid_submission")

                # Directory rejected
                with self.assertRaises(RequestError) as dctx:
                    inbox.submit_file(conn, cfg, root)
                self.assertEqual(dctx.exception.code, "invalid_submission")

                # Oversized file rejected
                small_cfg = replace(cfg, inbox=replace(cfg.inbox, max_submission_bytes=1024))
                with self.assertRaises(RequestError) as bctx:
                    inbox.submit_file(conn, small_cfg, big)
                self.assertEqual(bctx.exception.code, "storage_limit_exceeded")

                # Tampering with staged file detected by verify_staged_file
                staged_file = cfg.workspace / rm["submission"]["staged_path"]
                staged_file.write_text("TAMPERED", encoding="utf-8")
                with self.assertRaises(RequestError) as tctx:
                    inbox.verify_staged_file(cfg, rm["submission"])
                self.assertEqual(tctx.exception.code, "changed_file_content")

                # Missing staged file detected
                staged_file.unlink()
                with self.assertRaises(RequestError) as mctx:
                    inbox.verify_staged_file(cfg, rm["submission"])
                self.assertEqual(mctx.exception.code, "staged_missing")

                # Original user file untouched
                self.assertTrue(md.is_file())

    def test_dry_run_creates_no_db_or_staged_files_and_no_provider_calls(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cfg = _cfg(root)
            md = root / "note.md"
            md.write_text("Hello world", encoding="utf-8")
            with (
                patch("akb.intelligence.providers.Ollama", side_effect=AssertionError("no ollama")),
                database(cfg.database, readonly=True) as conn,
            ):
                self.assertIsNone(conn)
                res_url = inbox.submit_url(
                    conn, cfg, "https://github.com/openai/codex", dry_run=True
                )
                self.assertTrue(res_url["dry_run"])
                res_file = inbox.submit_file(conn, cfg, md, dry_run=True)
                self.assertTrue(res_file["dry_run"])
            self.assertFalse(cfg.database.exists())
            self.assertFalse((cfg.workspace / "inbox").exists())


class QueueLifecycleAndConcurrencyTests(unittest.TestCase):
    def test_state_transitions_priority_attempts_and_error_sanitization(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td).resolve())
            with database(cfg.database) as conn:
                r_low = inbox.submit_text(conn, cfg, "Low priority note", priority=20)
                r_high = inbox.submit_text(conn, cfg, "High priority note", priority=90)
                j_low = r_low["job"]["id"]
                j_high = r_high["job"]["id"]

                # Priority ordering
                listed = queue_service.list_jobs(conn)
                self.assertEqual([j["id"] for j in listed["jobs"]], [j_high, j_low])

                # Pause & resume
                paused = queue_service.pause_job(conn, j_low)
                self.assertEqual(paused["job"]["state"], "paused")
                with self.assertRaises(RequestError) as ictx:
                    queue_service.retry_job(conn, j_low)
                self.assertEqual(ictx.exception.code, "retry_not_permitted")
                resumed = queue_service.resume_job(conn, j_low)
                self.assertEqual(resumed["job"]["state"], "queued")

                # Claim highest priority job atomically
                claimed = queue_service.claim_next_job(conn, "worker-1", lease_seconds=60)
                self.assertIsNotNone(claimed)
                assert claimed is not None
                self.assertEqual(claimed["job"]["id"], j_high)
                self.assertEqual(claimed["job"]["state"], "running")
                self.assertEqual(claimed["attempt_number"], 1)

                # Ownership mismatch rejected
                with self.assertRaises(RequestError) as octx:
                    queue_service.complete_attempt(
                        conn, j_high, "worker-2", claimed["lease_token"], outcome="completed"
                    )
                self.assertEqual(octx.exception.code, "job_ownership_mismatch")

                # Lease renewal succeeds for real owner
                renewed = queue_service.renew_lease(
                    conn, j_high, "worker-1", claimed["lease_token"], lease_seconds=120
                )
                self.assertEqual(renewed["job_id"], j_high)

                # Failed attempt sanitizes secrets from persisted error summary
                failed = queue_service.complete_attempt(
                    conn,
                    j_high,
                    "worker-1",
                    claimed["lease_token"],
                    outcome="failed",
                    error_code="provider_error",
                    error_summary="Failed with key sk-secret1234567890 and Bearer tok_abc123",
                )
                self.assertEqual(failed["job"]["state"], "failed")
                self.assertNotIn("sk-secret", failed["job"]["last_error_summary"])
                self.assertNotIn("tok_abc123", failed["job"]["last_error_summary"])
                self.assertIn("[redacted]", failed["job"]["last_error_summary"])

                # Retry re-queues failed job & preserves attempt history
                retried = queue_service.retry_job(conn, j_high)
                self.assertEqual(retried["job"]["state"], "queued")
                atts = queue_service.job_attempts(conn, j_high)
                self.assertEqual(len(atts["attempts"]), 1)
                self.assertEqual(atts["attempts"][0]["outcome"], "failed")

                # Re-claim & complete -> terminal state refuses further transitions
                claimed2 = queue_service.claim_next_job(conn, "worker-1")
                assert claimed2 is not None
                done = queue_service.complete_attempt(
                    conn,
                    j_high,
                    "worker-1",
                    claimed2["lease_token"],
                    outcome="completed",
                    outcome_summary="incomplete",
                )
                self.assertEqual(done["job"]["state"], "completed")
                self.assertEqual(done["job"]["outcome_summary"], "incomplete")
                with self.assertRaises(RequestError) as tctx:
                    queue_service.cancel_job(conn, j_high)
                self.assertEqual(tctx.exception.code, "invalid_state_transition")

    def test_lease_expiration_recovery_and_concurrent_claims(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td).resolve())
            with database(cfg.database) as conn:
                r = inbox.submit_text(conn, cfg, "Lease expiry test", priority=75)
                jid = r["job"]["id"]
                c1 = queue_service.claim_next_job(
                    conn, "worker-dead", lease_seconds=10, now_iso="2030-01-01T12:00:00+00:00"
                )
                assert c1 is not None
                # After lease expiry, job transitions to blocked for reconciliation (never auto-redispatched)
                c2 = queue_service.claim_next_job(
                    conn, "worker-alive", lease_seconds=60, now_iso="2030-01-01T12:05:00+00:00"
                )
                self.assertIsNone(c2)
                blocked = queue_service.get_job(conn, jid)
                self.assertEqual(blocked["state"], "blocked")
                self.assertEqual(blocked["blocked_reason"], "lease_expired_reconciliation_required")
                self.assertEqual(blocked["owner_id"], "")
                atts = queue_service.job_attempts(conn, jid)["attempts"]
                self.assertEqual(len(atts), 1)
                self.assertEqual(atts[0]["outcome"], "lease_expired")

                # Stale worker cannot renew or complete after lease invalidation
                with self.assertRaises(RequestError) as rctx:
                    queue_service.renew_lease(
                        conn,
                        jid,
                        "worker-dead",
                        c1["lease_token"],
                        now_iso="2030-01-01T12:06:00+00:00",
                    )
                self.assertEqual(rctx.exception.code, "job_ownership_mismatch")
                with self.assertRaises(RequestError) as lctx:
                    queue_service.complete_attempt(
                        conn,
                        jid,
                        "worker-dead",
                        c1["lease_token"],
                        outcome="completed",
                        now_iso="2030-01-01T12:06:00+00:00",
                    )
                self.assertEqual(lctx.exception.code, "job_ownership_mismatch")

                # Ordinary retry_job MUST refuse reconciliation-required jobs
                with self.assertRaises(RequestError) as recon_ctx:
                    queue_service.retry_job(conn, jid)
                self.assertEqual(recon_ctx.exception.code, "reconciliation_required")

                # Explicit owner-confirmed reconciliation re-queues & allows attempt #2
                queue_service.reconcile_job(conn, jid, resolution="requeue", confirm_stopped=True)
                c3 = queue_service.claim_next_job(
                    conn, "worker-alive", lease_seconds=60, now_iso="2030-01-01T12:07:00+00:00"
                )
                assert c3 is not None
                self.assertEqual(c3["job"]["id"], jid)
                self.assertEqual(c3["attempt_number"], 2)

            # Concurrent claim attempts across threads: exactly one worker wins each job
            with database(cfg.database) as conn:
                for i in range(4):
                    inbox.submit_text(conn, cfg, f"Concurrent job {i}")
            claimed_ids: list[str] = []
            lock = threading.Lock()

            def _worker(idx: int):
                with database(cfg.database) as wconn:
                    wconn.execute("PRAGMA busy_timeout = 5000")
                    while True:
                        try:
                            res = queue_service.claim_next_job(wconn, f"thread-{idx}")
                        except RequestError:
                            continue
                        if res is None:
                            break
                        with lock:
                            claimed_ids.append(res["job"]["id"])

            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(len(claimed_ids), 4)
            self.assertEqual(len(set(claimed_ids)), 4)

    def test_stale_worker_rejected_after_expiry_even_before_reclamation(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td).resolve())
            with database(cfg.database) as conn:
                r = inbox.submit_text(conn, cfg, "Stale lease direct rejection")
                jid = r["job"]["id"]
                c1 = queue_service.claim_next_job(
                    conn, "worker-1", lease_seconds=30, now_iso="2030-01-01T12:00:00+00:00"
                )
                assert c1 is not None
                # Even before reclaim_expired_leases runs, stale worker cannot renew or complete
                with self.assertRaises(RequestError) as rctx:
                    queue_service.renew_lease(
                        conn,
                        jid,
                        "worker-1",
                        c1["lease_token"],
                        now_iso="2030-01-01T12:01:00+00:00",
                    )
                self.assertEqual(rctx.exception.code, "job_ownership_mismatch")
                with self.assertRaises(RequestError) as cctx:
                    queue_service.complete_attempt(
                        conn,
                        jid,
                        "worker-1",
                        c1["lease_token"],
                        outcome="completed",
                        now_iso="2030-01-01T12:01:00+00:00",
                    )
                self.assertEqual(cctx.exception.code, "job_ownership_mismatch")

    def test_retry_conflicts_completed_source_guard_and_canceled_resubmission(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td).resolve())
            with database(cfg.database) as conn:
                r1 = inbox.submit_text(conn, cfg, "Retry conflict source")
                sid = r1["submission"]["source_id"]
                j1 = r1["job"]["id"]

                # Cancel j1, then resubmit -> creates distinct active job j2
                queue_service.cancel_job(conn, j1)
                r2 = inbox.submit_text(conn, cfg, "Retry conflict source")
                j2 = r2["job"]["id"]
                self.assertNotEqual(j2, j1)
                self.assertEqual(r2["job_action"], "created_job")

                # Retrying canceled j1 while j2 is active fails cleanly (both dry-run and live)
                with self.assertRaises(RequestError) as dctx:
                    queue_service.retry_job(conn, j1, dry_run=True)
                self.assertEqual(dctx.exception.code, "duplicate_active_job")
                with self.assertRaises(RequestError) as lctx:
                    queue_service.retry_job(conn, j1)
                self.assertEqual(lctx.exception.code, "duplicate_active_job")

                # Complete j2 -> resubmitting without reprocess=True does NOT reprocess
                c = queue_service.claim_next_job(conn, "worker-1")
                assert c is not None
                queue_service.complete_attempt(
                    conn, j2, "worker-1", c["lease_token"], outcome="completed"
                )
                r3 = inbox.submit_text(
                    conn, cfg, "Retry conflict source", note="Extra note", collection_name="Saved"
                )
                self.assertEqual(r3["job_action"], "already_completed")
                self.assertEqual(r3["submission"]["status"], "deduplicated")
                self.assertEqual(queue_service.queue_status(conn)["active"], 0)
                # Explicit reprocess creates a distinct reprocess job
                r4 = inbox.submit_source(conn, cfg, sid, reprocess=True)
                self.assertEqual(r4["job_action"], "created_job")
                self.assertEqual(r4["job"]["job_type"], "reprocess")

    def test_concurrent_duplicate_submissions_and_fault_injected_atomicity(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cfg = _cfg(root)
            with database(cfg.database):
                pass

            # Concurrent duplicate submissions from 4 threads -> 4 submissions, 1 active job
            results: list[dict] = []
            errors: list[Exception] = []
            lock = threading.Lock()

            def _submit(i: int):
                with database(cfg.database) as wconn:
                    wconn.execute("PRAGMA busy_timeout = 5000")
                    for _ in range(5):
                        try:
                            res = inbox.submit_text(
                                wconn, cfg, "Shared duplicate body", note=f"n{i}"
                            )
                            with lock:
                                results.append(res)
                            return
                        except RequestError as exc:
                            if exc.code == "database_busy":
                                continue
                            with lock:
                                errors.append(exc)
                            return

            threads = [threading.Thread(target=_submit, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            self.assertEqual(len(results), 4)
            self.assertEqual(len({r["job"]["id"] for r in results}), 1)

            # Fault injection: failure during submission recording rolls back job + collection + staged file
            f = root / "rollback.md"
            f.write_text("# Atomic check\n", encoding="utf-8")
            with (
                database(cfg.database) as conn,
                patch("akb.inbox._record_submission_in_tx", side_effect=RuntimeError("boom")),
            ):
                with self.assertRaises(RuntimeError):
                    inbox.submit_file(conn, cfg, f, collection_name="NeverCommitted")
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM knowledge_collections WHERE name = 'NeverCommitted'"
                    ).fetchone()[0],
                    0,
                )
                staged_dir = cfg.workspace / "inbox" / "staged"
                staged_files = list(staged_dir.iterdir()) if staged_dir.exists() else []
                self.assertEqual(staged_files, [])
                self.assertTrue(f.is_file())

            # Duplicate local file reuses staged copy, reports accurate unique_staged_files, detects orphans & missing sha
            with database(cfg.database) as conn:
                rf1 = inbox.submit_file(conn, cfg, f, note="First file note")
                rf2 = inbox.submit_file(conn, cfg, f, note="Second file note")
                self.assertEqual(rf1["submission"]["staged_path"], rf2["submission"]["staged_path"])
                stats = inbox.inbox_stats(conn)
                self.assertEqual(stats["unique_staged_files"], 1)
                self.assertEqual(stats["staged_bytes"], len(f.read_bytes()))
                # Missing integrity hash rejected
                bad_sub = dict(rf1["submission"], content_sha256="")
                with self.assertRaises(RequestError) as hctx:
                    inbox.verify_staged_file(cfg, bad_sub)
                self.assertEqual(hctx.exception.code, "changed_file_content")
                # Orphan staged file detected safely
                orphan = cfg.workspace / "inbox" / "staged" / "sub-orphan.md"
                orphan.write_text("orphan", encoding="utf-8")
                self.assertEqual(
                    inbox.find_orphaned_staged_files(conn, cfg),
                    ["inbox/staged/sub-orphan.md"],
                )


class MigrationAndCLITests(unittest.TestCase):
    def test_v4_migration_preserves_data_and_readonly_reports_migration_required(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cfg = _cfg(root)
            # Create a genuine schema v4 database directly
            conn = sqlite3.connect(cfg.database)
            try:
                conn.executescript(SCHEMA + KNOWLEDGE_SCHEMA + SEARCH_SCHEMA + ORGANIZATION_SCHEMA)
                conn.execute(
                    "INSERT INTO sources(id, payload) VALUES (?, ?)",
                    (
                        "instagram-legacy1",
                        json_text(
                            {"id": "instagram-legacy1", "url": "https://instagram.com/reel/leg1/"}
                        ),
                    ),
                )
                conn.execute(
                    "INSERT INTO knowledge_collections(id, name, name_key, description, created_at, updated_at) "
                    "VALUES ('col-1', 'Saved', 'saved', '', '2026-12-15T00:00:00Z', '2026-12-15T00:00:00Z')"
                )
                conn.commit()
            finally:
                conn.close()

            # Read-only open does NOT migrate and returns actionable migration_required
            with database(cfg.database, readonly=True) as rconn:
                self.assertFalse(queued(rconn))
                with self.assertRaises(RequestError) as mctx:
                    queue_service.list_jobs(rconn)
                self.assertEqual(mctx.exception.code, "migration_required")

            # Writable open migrates additively v4 -> v5 and preserves existing sources & collections
            with database(cfg.database) as wconn:
                self.assertTrue(queued(wconn))
                self.assertEqual(
                    wconn.execute(
                        "SELECT COUNT(*) FROM sources WHERE id = 'instagram-legacy1'"
                    ).fetchone()[0],
                    1,
                )
                self.assertEqual(
                    wconn.execute(
                        "SELECT COUNT(*) FROM knowledge_collections WHERE id = 'col-1'"
                    ).fetchone()[0],
                    1,
                )

    def test_interrupted_v5_migration_rolls_back_and_recovers(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cfg = _cfg(root)
            conn = sqlite3.connect(cfg.database)
            try:
                conn.executescript(SCHEMA + KNOWLEDGE_SCHEMA + SEARCH_SCHEMA + ORGANIZATION_SCHEMA)
                conn.execute("INSERT INTO sources(id, payload) VALUES ('instagram-keep', '{}')")
                conn.commit()
            finally:
                conn.close()
            before = cfg.database.read_bytes()
            broken = (
                "BEGIN IMMEDIATE; CREATE TABLE inbox_submissions(id); SELECT invalid_col; COMMIT;"
            )
            with patch("akb.storage.QUEUE_SCHEMA", broken):
                with self.assertRaises(sqlite3.OperationalError):
                    with database(cfg.database):
                        pass
            self.assertEqual(cfg.database.read_bytes(), before)
            with database(cfg.database) as wconn:
                self.assertTrue(queued(wconn))
                self.assertEqual(
                    wconn.execute(
                        "SELECT COUNT(*) FROM sources WHERE id = 'instagram-keep'"
                    ).fetchone()[0],
                    1,
                )

    def test_agent_gateway_blocks_sensitive_inbox_config_updates(self):
        from akb import authorization

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws = root / "workspace"
            ws.mkdir()
            settings_path = root / "settings.toml"
            settings_path.write_text(f'[paths]\nworkspace = "{ws.as_posix()}"\n', encoding="utf-8")
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(
                    cli.main(
                        [
                            "--config",
                            str(settings_path),
                            "permissions",
                            "profile",
                            "knowledge-editor",
                            "--yes",
                        ]
                    ),
                    0,
                )
                for perm in ("config.read", "config.write"):
                    self.assertEqual(
                        cli.main(
                            ["--config", str(settings_path), "permissions", "grant", perm, "--yes"]
                        ),
                        0,
                    )
            gateway, _ = authorization.open_agent(
                settings_path, overrides={"paths.workspace": str(ws)}, environ={}
            )
            for key, value in (
                ("inbox.max_submission_bytes", 2048),
                ("inbox.default_max_attempts", 9),
                ("inbox.lease_seconds", 30),
            ):
                with self.subTest(key=key):
                    with self.assertRaises((authorization.AuthorizationError, RequestError)) as ctx:
                        gateway.invoke("config.update", {"updates": {key: value}})
                    self.assertIn(
                        ctx.exception.code,
                        {
                            "sensitive_setting_denied",
                            "permission_denied",
                            "forbidden",
                            "sensitive_configuration",
                            "sensitive_setting",
                        },
                    )
            # Non-sensitive inbox.default_priority succeeds when config.write is granted
            ok = gateway.invoke("config.update", {"updates": {"inbox.default_priority": 65}})
            self.assertTrue(ok["applied"])
            self.assertEqual(load_config(settings_path, environ={}).inbox.default_priority, 65)

    def test_cli_inbox_and_queue_commands_and_config_schema(self):
        self.assertTrue(SETTINGS["inbox.max_submission_bytes"].sensitive)
        self.assertTrue(SETTINGS["inbox.default_max_attempts"].sensitive)
        self.assertTrue(SETTINGS["inbox.lease_seconds"].sensitive)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws = root / "workspace"
            ws.mkdir()

            def _run(*args):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    rc = cli.main(["--workspace", str(ws), *args])
                return rc, out.getvalue(), err.getvalue()

            rc, out, _ = _run(
                "inbox", "add", "https://github.com/openai/codex", "--priority", "75", "--json"
            )
            self.assertEqual(rc, 0)
            added = json.loads(out)
            sub_id = added["submission"]["id"]
            job_id = added["job"]["id"]

            rc, out, _ = _run("inbox", "get", sub_id, "--json")
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["id"], sub_id)

            rc, out, _ = _run("inbox", "stats", "--json")
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["total"], 1)

            rc, out, _ = _run("queue", "status", "--json")
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["active"], 1)

            rc, out, _ = _run("queue", "priority", job_id, "95", "--json")
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["job"]["priority"], 95)

            rc, out, _ = _run("queue", "pause", job_id, "--json")
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["job"]["state"], "paused")

            rc, out, _ = _run("queue", "resume", job_id, "--json")
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["job"]["state"], "queued")

            rc, out, _ = _run("queue", "cancel", job_id, "--json")
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["job"]["state"], "canceled")

            rc, out, _ = _run("queue", "retry", job_id, "--json")
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["job"]["state"], "queued")

            rc, out, _ = _run("queue", "attempts", job_id, "--json")
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["attempts"], [])


if __name__ == "__main__":
    unittest.main()
