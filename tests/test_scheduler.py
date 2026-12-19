"""Deterministic Phase 8.3 tests: provider-aware scheduling, cooldowns, authorization, and queued reassessment."""

from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import scripted
from test_queue_worker import _cfg, _FakeClient, _synthesis_reply

from akb import cli, inbox, queue_service, queue_worker, reassessment, records, scheduler
from akb.config import Config
from akb.config_schema import SETTINGS, resolve_settings
from akb.errors import RequestError
from akb.intelligence.evidence import INSIGHT_SCHEMA
from akb.intelligence.providers import (
    ProviderError,
    ProviderRouter,
    WorkloadAuthorization,
    WorkloadRoute,
    model_for_provider,
)
from akb.storage import (
    CHECKPOINT_SCHEMA,
    KNOWLEDGE_SCHEMA,
    ORGANIZATION_SCHEMA,
    QUEUE_SCHEMA,
    SCHEMA,
    SEARCH_SCHEMA,
    database,
    scheduled,
)


class _RateLimitError(ProviderError):
    def __init__(
        self,
        message: str,
        code: str = "rate_limited",
        *,
        provider: str = "claude-cli",
        retry_after_seconds: int | None = None,
        reset_at: str | None = None,
    ) -> None:
        super().__init__(message, code, provider=provider)
        self.retry_after_seconds = retry_after_seconds
        self.reset_at = reset_at


class ProviderErrorAndCooldownTests(unittest.TestCase):
    def test_error_classification_and_unknown_reset_semantics(self):
        # Verified rate limit with Retry-After -> retry_time_known=True
        c_ra = scheduler.classify_provider_error("rate_limited", retry_after_seconds=120)
        self.assertEqual(c_ra["cooldown_source"], "retry_after")
        self.assertTrue(c_ra["retry_time_known"])
        self.assertEqual(c_ra["cooldown_seconds"], 120)
        self.assertTrue(c_ra["retryable"])

        # Subscription limit with unknown reset -> conservative unknown_reset deferral, owner_action=True
        c_sub = scheduler.classify_provider_error("subscription_limit")
        self.assertEqual(c_sub["cooldown_source"], "unknown_reset")
        self.assertFalse(c_sub["retry_time_known"])
        self.assertTrue(c_sub["owner_action_required"])
        self.assertEqual(c_sub["cooldown_seconds"], 900)

        # Auth & billing -> never auto-retried, owner_action=True
        for code, expected in (
            ("authentication_rejected", "auth_required"),
            ("billing_required", "billing_required"),
            ("timeout", "uncertain_external"),
            ("totally_unknown_err", "unknown"),
        ):
            info = scheduler.classify_provider_error(code)
            self.assertEqual(info["category"], expected)
            self.assertFalse(info["retryable"])
            self.assertTrue(info["owner_action_required"])

    def test_scenario_a_hybrid_rate_limit_fairness_and_cooldown_expiry(self):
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
                r1 = inbox.submit_text(conn, ext_cfg, "Job 1 succeeds 100ms.", priority=90)
                r2 = inbox.submit_text(conn, ext_cfg, "Job 2 hits rate limit 200ms.", priority=80)
                r3 = inbox.submit_url(
                    conn, ext_cfg, "https://www.instagram.com/reel/LocalSkip1/", priority=40
                )
                records.decide(conn, r3["submission"]["source_id"], "irrelevant", "Skip locally")
                j1, j2, j3 = r1["job"]["id"], r2["job"]["id"], r3["job"]["id"]

            auth = WorkloadAuthorization(
                provider="claude-cli",
                model="",
                operations=("relevance", "synthesis"),
                evidence_categories=("text",),
                source_ids=(),
                max_sources=5,
                max_requests=5,
                expires_at="2099-01-01T00:00:00+00:00",
                acknowledgement_token="tok",
            )

            class _SeqClient(_FakeClient):
                call_num = 0

                def selected_for(self, operation: str = "default") -> str:
                    return "claude-cli"

                def chat(self, *args, **kwargs) -> dict:
                    if len(args) > 2 and args[2] == INSIGHT_SCHEMA:
                        return dict(scripted.EMPTY_INSIGHT)
                    _SeqClient.call_num += 1
                    if _SeqClient.call_num == 1:
                        return _synthesis_reply("Job 1 succeeds 100ms.", "J1")
                    if _SeqClient.call_num == 2:
                        raise _RateLimitError(
                            "429 Too Many Requests",
                            "rate_limited",
                            provider="claude-cli",
                            retry_after_seconds=300,
                        )
                    return _synthesis_reply("Job 2 hits rate limit 200ms.", "J2")

            with patch(
                "akb.scheduler.provider_readiness",
                return_value={"available": True, "provider": "claude-cli"},
            ):
                # Run 3 jobs at t=12:00: j1 completes, j2 hits 429 & sets cooldown until 12:05,
                # j3 (manual irrelevant -> ready_local!) STILL executes despite claude-cli cooldown!
                res = queue_worker.run_queue(
                    ext_cfg,
                    limit=3,
                    no_download=True,
                    workload_auth=auth,
                    now_iso="2030-01-01T12:00:00+00:00",
                    client_factory=lambda _c, _w: _SeqClient([]),
                )
            self.assertEqual(res["processed"], 3)
            by_id = {x["job"]["id"]: x for x in res["results"]}
            self.assertEqual(by_id[j1]["job"]["state"], "completed")
            self.assertEqual(by_id[j2]["outcome"], "deferred_cooldown")
            self.assertEqual(by_id[j2]["job"]["state"], "retry_wait")
            self.assertEqual(by_id[j3]["outcome"], "irrelevant_manual_override")
            self.assertEqual(by_id[j3]["job"]["state"], "completed")

            # At t=12:02 (during cooldown), j2 is skipped (deferred_cooldown) without calling provider
            with patch(
                "akb.scheduler.provider_readiness",
                return_value={"available": True, "provider": "claude-cli"},
            ):
                during = queue_worker.run_queue(
                    ext_cfg,
                    job_id=j2,
                    no_download=True,
                    workload_auth=auth,
                    now_iso="2030-01-01T12:02:00+00:00",
                    client_factory=lambda _c, _w: _FakeClient(
                        [], fail_exc=AssertionError("must not call during cooldown")
                    ),
                )
            self.assertEqual(during["processed"], 0)
            self.assertIn(
                during["skipped_schedule"][0]["decision"],
                {"deferred_cooldown", "deferred_eligible_at"},
            )

            # At t=12:10 (after cooldown expires), j2 resumes and completes!
            with patch(
                "akb.scheduler.provider_readiness",
                return_value={"available": True, "provider": "claude-cli"},
            ):
                after = queue_worker.run_queue(
                    ext_cfg,
                    job_id=j2,
                    no_download=True,
                    workload_auth=auth,
                    now_iso="2030-01-01T12:10:00+00:00",
                    client_factory=lambda _c, _w: _SeqClient([]),
                )
            self.assertEqual(after["processed"], 1)
            self.assertEqual(after["results"][0]["job"]["state"], "completed")


class AuthorizationFinalizationAndReassessmentTests(unittest.TestCase):
    def test_scenario_c_d_e_budget_finalization_during_outage_and_experimental_supervision(self):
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
            # Scenario C: WorkloadAuthorization budget, source, and model enforcement
            auth_tight = WorkloadAuthorization(
                provider="claude-cli",
                model="sonnet",
                operations=("synthesis",),
                evidence_categories=("text",),
                source_ids=("src-allowed",),
                max_sources=1,
                max_requests=1,
                expires_at="2099-01-01T00:00:00+00:00",
                acknowledgement_token="tok",
            )
            with patch(
                "akb.scheduler.provider_readiness",
                return_value={"available": True, "provider": "claude-cli"},
            ):
                ok_src, code_src, _ = scheduler.authorize_dispatch(
                    ext_cfg,
                    "claude-cli",
                    "synthesis",
                    source_id="src-other",
                    workload_auth=auth_tight,
                )
                self.assertFalse(ok_src)
                self.assertEqual(code_src, "authorization_required")
                ok_bud, code_bud, _ = scheduler.authorize_dispatch(
                    ext_cfg,
                    "claude-cli",
                    "synthesis",
                    source_id="src-allowed",
                    model_id="sonnet",
                    workload_auth=auth_tight,
                    requests_used=1,
                )
                self.assertFalse(ok_bud)
                self.assertEqual(code_bud, "authorization_budget_exhausted")

            # Scenario D: Finalization-only job runs while provider is auth_required/rate_limited
            with database(cfg.database) as conn:
                r = inbox.submit_text(conn, cfg, "Finalization during outage 120Hz.")
                jid = r["job"]["id"]
            with patch("akb.notes.refresh", side_effect=RuntimeError("note fail")):
                queue_worker.run_queue(
                    cfg,
                    job_id=jid,
                    no_download=True,
                    client_factory=lambda _c, _w: _FakeClient(
                        [_synthesis_reply("Finalization during outage 120Hz.", "F")]
                    ),
                )
            with database(cfg.database) as conn:
                queue_service.retry_job(conn, jid)
                scheduler.record_provider_failure(
                    conn,
                    ext_cfg,
                    "claude-cli",
                    error_code="authentication_rejected",
                    error_summary="Expired session",
                )
                ev = scheduler.evaluate_job_schedule(
                    conn, ext_cfg, queue_service.get_job(conn, jid)
                )
            self.assertEqual(ev["decision"], "ready_local")
            self.assertEqual(ev["reason_code"], "finalization_only_checkpoint_valid")

            fin = queue_worker.run_queue(
                ext_cfg,
                job_id=jid,
                no_download=True,
                client_factory=lambda _c, _w: _FakeClient(
                    [], fail_exc=AssertionError("must not call provider for finalization")
                ),
            )
            self.assertEqual(fin["results"][0]["job"]["state"], "completed")
            self.assertIn("knowledge_published", fin["results"][0]["reused_stages"])

            # Scenario E: Experimental codex-cli blocked when unattended even if ready & authorized
            exp_cfg = replace(
                cfg,
                providers=replace(
                    cfg.providers,
                    allow_external=True,
                    allow_experimental=True,
                    relevance="codex-cli",
                    synthesis="codex-cli",
                ),
            )
            exp_auth = WorkloadAuthorization(
                provider="codex-cli",
                model="",
                operations=("synthesis",),
                evidence_categories=("text",),
                source_ids=(),
                max_sources=1,
                max_requests=2,
                expires_at="2099-01-01T00:00:00+00:00",
                acknowledgement_token="tok",
                supervised=False,
            )
            with patch(
                "akb.scheduler.provider_readiness",
                return_value={"available": True, "provider": "codex-cli"},
            ):
                ok_exp, code_exp, _ = scheduler.authorize_dispatch(
                    exp_cfg, "codex-cli", "synthesis", workload_auth=exp_auth, unattended=True
                )
            self.assertFalse(ok_exp)
            self.assertEqual(code_exp, "unattended_execution_denied")

    def test_scenario_f_queued_reassessment_preserves_overrides_and_enforces_consent(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cfg = _cfg(root)
            with database(cfg.database) as conn:
                r = inbox.submit_url(conn, cfg, "https://www.instagram.com/reel/Reass123/")
                sid = r["submission"]["source_id"]
                row = conn.execute("SELECT payload FROM sources WHERE id = ?", (sid,)).fetchone()
                post = json.loads(row["payload"])
                post["captions_original"] = ["Use cubic-bezier(0.22, 1, 0.36, 1) 280ms for UI."]
                post["captions"] = list(post["captions_original"])
                conn.execute("UPDATE sources SET payload = ? WHERE id = ?", (json.dumps(post), sid))
                conn.commit()
                rj = queue_service.enqueue_job(conn, cfg, sid, job_type="reassess")["job"]["id"]

            # External reassessment blocked when allow_external_reassessment=False (even if allow_external=True!)
            ext_no_re = replace(
                cfg,
                providers=replace(
                    cfg.providers,
                    allow_external=True,
                    allow_external_reassessment=False,
                    reassessment="claude-cli",
                ),
            )
            with patch(
                "akb.scheduler.provider_readiness",
                return_value={"available": True, "provider": "claude-cli"},
            ):
                ok_re, code_re, _ = scheduler.authorize_dispatch(
                    ext_no_re, "claude-cli", "reassessment"
                )
            self.assertFalse(ok_re)
            self.assertEqual(code_re, "external_reassessment_consent_required")

            # Local reassessment runs through existing reassessment service with zero media downloads
            class _ReassessClient(_FakeClient):
                def chat(self, *args, **kwargs) -> dict:
                    if len(args) > 2 and args[2] == INSIGHT_SCHEMA:
                        return dict(scripted.EMPTY_INSIGHT)
                    return {"subject": "UI easing", "topic": cfg.intelligence.scope[0]}

            with patch("akb.processing.process_one", side_effect=AssertionError("no download")):
                res = queue_worker.run_queue(
                    cfg,
                    job_id=rj,
                    no_download=True,
                    client_factory=lambda _c, _w: _ReassessClient([]),
                )
            self.assertEqual(res["results"][0]["job"]["state"], "completed")
            self.assertEqual(res["results"][0]["outcome"], "reassessed:classified")
            with database(cfg.database, readonly=True) as conn:
                cnt = conn.execute("SELECT COUNT(*) FROM reassessment_runs").fetchone()[0]
                self.assertEqual(cnt, 1)


class SchemaV7ConfigAndCLITests(unittest.TestCase):
    def test_v6_to_v7_migration_rollback_config_validation_and_cli_commands(self):
        self.assertTrue(SETTINGS["inbox.retry_backoff_seconds"].sensitive)
        self.assertTrue(SETTINGS["inbox.max_retry_backoff_seconds"].sensitive)
        self.assertTrue(SETTINGS["inbox.unknown_reset_defer_seconds"].sensitive)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            # Cross-field validation: retry_backoff_seconds > max_retry_backoff_seconds rejected
            bad = resolve_settings(
                {"inbox": {"retry_backoff_seconds": 600, "max_retry_backoff_seconds": 300}},
                root,
                environ={},
            )
            self.assertTrue(any(e.get("key") == "inbox.retry_backoff_seconds" for e in bad.errors))

            cfg = _cfg(root)
            # Create genuine v6 database
            conn = sqlite3.connect(cfg.database)
            try:
                conn.executescript(
                    SCHEMA
                    + KNOWLEDGE_SCHEMA
                    + SEARCH_SCHEMA
                    + ORGANIZATION_SCHEMA
                    + QUEUE_SCHEMA
                    + CHECKPOINT_SCHEMA
                )
                conn.execute("INSERT INTO sources(id, payload) VALUES ('instagram-v6', '{}')")
                conn.commit()
            finally:
                conn.close()

            # Read-only open does NOT migrate v6 -> v7
            with database(cfg.database, readonly=True) as rconn:
                self.assertFalse(scheduled(rconn))
                rt = scheduler.get_provider_runtime(rconn)
                self.assertFalse(rt["live_probed"])
                self.assertEqual(rt["states"], [])

            # Interrupted v7 migration rolls back cleanly
            before = cfg.database.read_bytes()
            broken = (
                "BEGIN IMMEDIATE; CREATE TABLE provider_runtime_state(id); SELECT nope; COMMIT;"
            )
            with patch("akb.storage.SCHEDULER_SCHEMA", broken):
                with self.assertRaises(sqlite3.OperationalError):
                    with database(cfg.database):
                        pass
            self.assertEqual(cfg.database.read_bytes(), before)

            # Writable open migrates v6 -> v7 and preserves existing rows
            with database(cfg.database) as wconn:
                self.assertTrue(scheduled(wconn))
                self.assertEqual(
                    wconn.execute(
                        "SELECT COUNT(*) FROM sources WHERE id = 'instagram-v6'"
                    ).fetchone()[0],
                    1,
                )
                scheduler.record_provider_failure(
                    wconn,
                    cfg,
                    "claude-cli",
                    error_code="rate_limited",
                    error_summary="429",
                    retry_after_seconds=300,
                )

            # CLI: providers runtime, providers clear-cooldown, queue plan
            def _run(*args):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    rc = cli.main(["--workspace", str(cfg.workspace), *args])
                return rc, out.getvalue(), err.getvalue()

            rc, out, err = _run("providers", "runtime", "--json")
            self.assertEqual(rc, 0)
            self.assertEqual(err, "")
            rt_json = json.loads(out)
            self.assertEqual(len(rt_json["states"]), 1)
            self.assertTrue(rt_json["states"][0]["cooldown_active"])

            rc, out, _ = _run("providers", "clear-cooldown", "claude-cli", "--dry-run", "--json")
            self.assertEqual(rc, 0)
            self.assertFalse(json.loads(out)["grants_authorization"])

            rc, out, _ = _run(
                "providers", "clear-cooldown", "claude-cli", "--note", "checked", "--json"
            )
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["state"]["cooldown_source"], "manual_clear")
            self.assertEqual(json.loads(out)["state"]["last_error_code"], "rate_limited")

            rc, out, err = _run("queue", "plan", "--json")
            self.assertEqual(rc, 0)
            self.assertEqual(err, "")
            self.assertFalse(json.loads(out)["live_provider_verified"])

    def test_owner_cli_reassess_submission_and_bounded_external_auth_flags(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws = root / "workspace"
            ws.mkdir()
            settings_path = root / "settings.toml"
            settings_path.write_text(
                f'[paths]\nworkspace = "{ws.as_posix()}"\n'
                "[providers]\n"
                "allow_external = true\n"
                'allowed_external = ["claude-cli"]\n'
                'relevance = "claude-cli"\n'
                'synthesis = "claude-cli"\n',
                encoding="utf-8",
            )

            def _run(*args):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    rc = cli.main(["--config", str(settings_path), *args])
                return rc, out.getvalue(), err.getvalue()

            rc, out, _ = _run("inbox", "add", "https://www.instagram.com/reel/CliReass1/", "--json")
            self.assertEqual(rc, 0)
            sid = json.loads(out)["submission"]["source_id"]

            # Owner CLI --reassess creates a queued reassess job cleanly
            rc, out, _ = _run("inbox", "add", "--source-id", sid, "--reassess", "--json")
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["job"]["job_type"], "reassess")

            # --authorize-external without --max-requests fails closed
            rc, _, _ = _run("queue", "run", "--authorize-external", "claude-cli", "--json")
            self.assertNotEqual(rc, 0)

    def test_live_config_file_revocation_between_external_requests(self):
        from akb.config import load_config
        from akb.config_service import ConfigurationService

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws = root / "workspace"
            ws.mkdir()
            settings_path = root / "settings.toml"
            settings_path.write_text(
                f'[paths]\nworkspace = "{ws.as_posix()}"\n'
                "[providers]\n"
                "allow_external = true\n"
                'allowed_external = ["claude-cli"]\n'
                'relevance = "claude-cli"\n'
                'synthesis = "claude-cli"\n',
                encoding="utf-8",
            )
            cfg = load_config(settings_path, environ={})
            with database(cfg.database) as conn:
                r = inbox.submit_url(conn, cfg, "https://www.instagram.com/reel/LiveRev1/")
                sid = r["submission"]["source_id"]
                jid = r["job"]["id"]
                row = conn.execute("SELECT payload FROM sources WHERE id = ?", (sid,)).fetchone()
                post = json.loads(row["payload"])
                post["captions_original"] = ["Use cubic-bezier(0.22, 1, 0.36, 1) 280ms for UI."]
                post["captions"] = list(post["captions_original"])
                conn.execute("UPDATE sources SET payload = ? WHERE id = ?", (json.dumps(post), sid))
                conn.commit()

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

            class _FileRevokingClient(_FakeClient):
                def selected_for(self, operation: str = "default") -> str:
                    return "claude-cli"

                def chat(self, *args, **kwargs) -> dict:
                    if len(args) > 2 and args[2] == INSIGHT_SCHEMA:
                        return dict(scripted.EMPTY_INSIGHT)
                    op = kwargs.get("operation", "synthesis")
                    calls.append(op)
                    if op == "relevance" and len(calls) == 1:
                        return {"subject": "UI easing", "topic": cfg.intelligence.scope[0]}
                    if op == "relevance" and len(calls) == 2:
                        # Another owner CLI process revokes providers.allow_external on disk!
                        svc = ConfigurationService(settings_path)
                        prepared = svc.prepare(updates={"providers.allow_external": False})
                        svc.apply(prepared)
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
                    raise AssertionError("synthesis must not run after config file revocation")

            with (
                patch("akb.intelligence.providers.shutil.which", return_value="claude"),
                patch("akb.intelligence.providers.detect_installed_version", return_value="2.0"),
            ):
                res = queue_worker.run_queue(
                    cfg,
                    job_id=jid,
                    no_download=True,
                    workload_auth=auth,
                    config_file=settings_path,
                    client_factory=lambda _c, _w: _FileRevokingClient([]),
                )
            self.assertEqual(res["results"][0]["job"]["state"], "blocked")
            self.assertEqual(res["results"][0]["outcome"], "authorization_required")
            self.assertNotIn("synthesis", calls)

    def test_http_429_retry_after_router_timeout_no_fallback_owner_action_and_fairness_paging(self):
        from urllib.error import HTTPError

        from akb.intelligence.providers import OpenAIAPIProvider, ProviderRouter

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cfg = _cfg(root)

            # 1. Real _HTTPAPIProvider parses HTTP 429 Retry-After header
            api_prov = OpenAIAPIProvider(cfg)
            hdrs = {"Retry-After": "180"}
            http_err = HTTPError("https://api.openai.com/v1/chat", 429, "Too Many", hdrs, None)

            class _FakeOpener:
                def open(self, *a, **kw):
                    raise http_err

            with patch("akb.intelligence.providers.build_opener", return_value=_FakeOpener()):
                with self.assertRaises(ProviderError) as err_ctx:
                    api_prov._post_json(
                        "https://api.openai.com/v1/chat", {"Authorization": "Bearer x"}, {}
                    )
            self.assertEqual(err_ctx.exception.code, "rate_limited")
            self.assertEqual(err_ctx.exception.retry_after_seconds, 180)

            # 2. ProviderRouter refuses fallback on uncertain timeout & calls dispatch hooks
            fb_cfg = replace(
                cfg,
                providers=replace(
                    cfg.providers,
                    allow_external=True,
                    allowed_external=("claude-cli",),
                    default="claude-cli",
                    synthesis="claude-cli",
                    fallback="local_only",
                ),
            )
            hook_events: list[tuple] = []
            router = ProviderRouter(
                fb_cfg,
                before_dispatch=lambda p, o, m, img: hook_events.append(("before", p, o)),
                after_dispatch=lambda p, o, m, img, e: hook_events.append(("after", p, o, bool(e))),
            )

            class _TimeoutProv:
                last_metrics: dict = {}
                last_provenance: dict = {}

                def chat(self, *a, **kw):
                    if len(a) > 2 and a[2] == INSIGHT_SCHEMA:
                        return dict(scripted.EMPTY_INSIGHT)
                    raise ProviderError("timed out", "timeout", provider="claude-cli")

            router._instances["claude-cli"] = _TimeoutProv()  # type: ignore[assignment]
            router._instances["ollama"] = _FakeClient(
                [], fail_exc=AssertionError("must not fall back on uncertain timeout")
            )  # type: ignore[assignment]
            with self.assertRaises(ProviderError) as tctx:
                router.chat("sys", {}, {}, operation="synthesis")
            self.assertEqual(tctx.exception.code, "timeout")
            self.assertEqual(
                hook_events,
                [("before", "claude-cli", "synthesis"), ("after", "claude-cli", "synthesis", True)],
            )

            # 3. Unknown subscription reset stays blocked (owner_action_required) AFTER 900s deferral expires!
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
                r_sub = inbox.submit_text(conn, ext_cfg, "Unknown reset test 100ms.", priority=90)
                j_sub = r_sub["job"]["id"]
                scheduler.record_provider_failure(
                    conn,
                    ext_cfg,
                    "claude-cli",
                    error_code="subscription_limit",
                    error_summary="limit reached",
                    now_iso="2030-01-01T12:00:00+00:00",
                )
                # During 900s deferral -> deferred_cooldown
                ev_during = scheduler.evaluate_job_schedule(
                    conn,
                    ext_cfg,
                    queue_service.get_job(conn, j_sub),
                    now_iso="2030-01-01T12:05:00+00:00",
                )
                self.assertEqual(ev_during["decision"], "deferred_cooldown")
                self.assertTrue(ev_during["owner_action_required"])
                # AFTER 900s deferral expires -> STILL blocked (owner_action_required=True)!
                ev_after = scheduler.evaluate_job_schedule(
                    conn,
                    ext_cfg,
                    queue_service.get_job(conn, j_sub),
                    now_iso="2030-01-01T12:30:00+00:00",
                )
                self.assertEqual(ev_after["decision"], "blocked_provider_unavailable")
                self.assertTrue(ev_after["owner_action_required"])

            # 4. Fairness paging: runnable local job at rank #4 is NOT starved when max_schedule_inspect=2
            paged_cfg = replace(ext_cfg, inbox=replace(ext_cfg.inbox, max_schedule_inspect=2))
            with database(cfg.database) as conn:
                for i in range(2):
                    inbox.submit_text(conn, paged_cfg, f"Blocked external job {i}", priority=85)
                r_loc = inbox.submit_url(
                    conn, paged_cfg, "https://www.instagram.com/reel/Rank4Local/", priority=10
                )
                records.decide(conn, r_loc["submission"]["source_id"], "irrelevant", "local skip")
                j_loc = r_loc["job"]["id"]

            run_fair = queue_worker.run_queue(
                paged_cfg,
                limit=1,
                no_download=True,
                now_iso="2030-01-01T12:05:00+00:00",
                client_factory=lambda _c, _w: _FakeClient([]),
            )
            self.assertEqual(run_fair["processed"], 1)
            self.assertEqual(run_fair["results"][0]["job"]["id"], j_loc)
            self.assertEqual(run_fair["results"][0]["job"]["state"], "completed")

    def test_individual_dispatch_persistence_rejection_crash_and_reconcile_guard(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            cfg = replace(
                cfg,
                providers=replace(
                    cfg.providers,
                    allow_external=True,
                    allowed_external=("claude-cli",),
                    default="claude-cli",
                    relevance="claude-cli",
                    synthesis="claude-cli",
                    relevance_model="fake-model",
                    synthesis_model="fake-model",
                ),
            )
            with database(cfg.database) as conn:
                sub1 = inbox.submit_text(conn, cfg, "Spring duration 280ms.")
                j1 = sub1["job"]["id"]
                s1 = sub1["submission"]["source_id"]
                sub2 = inbox.submit_text(conn, cfg, "Crash between response and persistence.")
                j2 = sub2["job"]["id"]
                s2 = sub2["submission"]["source_id"]

            # A received response that yields a review record has no accepted-response attribution.
            auth1 = WorkloadAuthorization(
                provider="claude-cli",
                model="fake-model",
                operations=("relevance", "synthesis"),
                evidence_categories=("caption", "text"),
                source_ids=(s1,),
                max_sources=1,
                max_requests=4,
                expires_at="2099-01-01T00:00:00+00:00",
                acknowledgement_token="",
                allow_images=False,
                max_failures=2,
            )
            rejected_rec = {
                "source_id": s1,
                "status": "needs_review",
                "evidence": "evidence.json",
                "providers": [{"provider": "claude-cli", "model": "(client-default)"}],
            }

            def _fake_rejected_pipeline(conn, config, post, client, **kw):
                client.chat("sys", {}, {}, operation="synthesis")
                # Immediately after response receipt, marker must be 'response_received', not 'persisted'
                rows = conn.execute(
                    "SELECT status FROM job_dispatch_markers WHERE job_id = ?", (j1,)
                ).fetchall()
                self.assertEqual([r["status"] for r in rows], ["response_received"])
                job_dir = records.job_path(config, s1)
                job_dir.mkdir(parents=True, exist_ok=True)
                (job_dir / "evidence.json").write_text("{}", encoding="utf-8")
                (job_dir / "review.json").write_text("{}", encoding="utf-8")
                return rejected_rec

            with (
                patch("shutil.which", return_value="claude"),
                patch("akb.intelligence.providers.detect_installed_version", return_value="2.0"),
                patch("akb.queue_worker.pipeline.run_source", side_effect=_fake_rejected_pipeline),
            ):
                r1 = queue_worker.run_queue(
                    cfg,
                    job_id=j1,
                    no_download=True,
                    workload_auth=auth1,
                    client_factory=lambda _c, _w: _FakeClient([{"ok": True}]),
                )
            self.assertEqual(r1["processed"], 1)
            with database(cfg.database) as conn:
                m1 = conn.execute(
                    "SELECT status, quota_uncertain FROM job_dispatch_markers WHERE job_id = ?",
                    (j1,),
                ).fetchall()
                self.assertEqual(len(m1), 1)
                self.assertEqual(m1[0]["status"], "response_received")
                self.assertEqual(m1[0]["quota_uncertain"], 0)

            # 2. Crash AFTER response_received BEFORE durable persistence -> marker becomes uncertain,
            #    job is blocked for reconciliation, and ordinary retry_job refuses it.
            auth2 = WorkloadAuthorization(
                provider="claude-cli",
                model="fake-model",
                operations=("relevance", "synthesis"),
                evidence_categories=("caption", "text"),
                source_ids=(s2,),
                max_sources=1,
                max_requests=4,
                expires_at="2099-01-01T00:00:00+00:00",
                acknowledgement_token="",
                allow_images=False,
                max_failures=2,
            )

            def _fake_crash_after_response(conn, config, post, client, **kw):
                client.chat("sys", {}, {}, operation="synthesis")
                raise KeyboardInterrupt("simulated crash before durable write")

            with (
                patch("shutil.which", return_value="claude"),
                patch("akb.intelligence.providers.detect_installed_version", return_value="2.0"),
                patch(
                    "akb.queue_worker.pipeline.run_source",
                    side_effect=_fake_crash_after_response,
                ),
            ):
                with self.assertRaises(KeyboardInterrupt):
                    queue_worker.run_queue(
                        cfg,
                        job_id=j2,
                        no_download=True,
                        workload_auth=auth2,
                        client_factory=lambda _c, _w: _FakeClient([{"ok": True}]),
                    )
            with database(cfg.database) as conn:
                m2 = conn.execute(
                    "SELECT status, quota_uncertain FROM job_dispatch_markers WHERE job_id = ?",
                    (j2,),
                ).fetchall()
                self.assertEqual(len(m2), 1)
                self.assertEqual(m2[0]["status"], "uncertain")
                self.assertEqual(m2[0]["quota_uncertain"], 1)
                j2_row = queue_service.get_job(conn, j2)
                self.assertEqual(j2_row["state"], "blocked")
                self.assertEqual(j2_row["blocked_reason"], "external_outcome_uncertain")
                with self.assertRaises(RequestError) as rerr:
                    queue_service.retry_job(conn, j2)
                self.assertEqual(rerr.exception.code, "reconciliation_required")
                self.assertEqual(
                    queue_service.reconcile_job(conn, j2, dry_run=True)[
                        "uncertain_external_dispatches"
                    ][0]["status"],
                    "uncertain",
                )
                self.assertIsNone(queue_service.claim_next_job(conn, "other-worker"))
                queue_service.reconcile_job(conn, j2, confirm_stopped=True)
                self.assertEqual(
                    queue_service.claim_job_by_id(conn, j2, "owner-retry")["job"]["state"],
                    "running",
                )

    def test_reassessment_transaction_boundaries_heartbeat_and_stale_fence(self):
        for invalidate in ("cancel", "ownership", "override"):
            with self.subTest(invalidate=invalidate), tempfile.TemporaryDirectory() as td:
                cfg = _cfg(Path(td))
                cfg = replace(
                    cfg, inbox=replace(cfg.inbox, lease_seconds=10, lease_renew_seconds=1)
                )
                caption = "Use a spring stiffness of 320 and damping of 28 for the drawer."
                with database(cfg.database) as conn:
                    sub = inbox.submit_url(
                        conn, cfg, "https://www.instagram.com/reel/ReassBoundary/"
                    )
                    source_id = sub["submission"]["source_id"]
                    post = json.loads(
                        conn.execute(
                            "SELECT payload FROM sources WHERE id = ?", (source_id,)
                        ).fetchone()[0]
                    )
                    post.update(captions=[caption], captions_original=[caption])
                    with conn:
                        conn.execute(
                            "UPDATE sources SET payload = ? WHERE id = ?",
                            (json.dumps(post), source_id),
                        )
                    job_id = inbox.submit_source(conn, cfg, source_id, reassess=True)["job"]["id"]

                renewed = threading.Event()
                renew = queue_service.renew_lease

                def record_renewal(*args, **kwargs):
                    result = renew(*args, **kwargs)
                    renewed.set()
                    return result

                class ReassessmentClient(_FakeClient):
                    def chat(inner, *args, **kwargs):
                        if len(args) > 2 and args[2] == INSIGHT_SCHEMA:
                            return dict(scripted.EMPTY_INSIGHT)
                        self.assertEqual(kwargs["operation"], "reassessment")
                        self.assertTrue(
                            renewed.wait(5), "Heartbeat could not renew during inference"
                        )
                        with database(cfg.database) as second:
                            second.execute("PRAGMA busy_timeout = 2000")
                            if invalidate == "cancel":
                                queue_service.cancel_job(second, job_id)
                            elif invalidate == "ownership":
                                with second:
                                    second.execute(
                                        "UPDATE processing_jobs SET lease_token = 'replaced' WHERE id = ?",
                                        (job_id,),
                                    )
                            else:
                                records.decide(second, source_id, "irrelevant")
                        return {"subject": "Drawer animation", "topic": cfg.intelligence.scope[0]}

                with patch("akb.queue_worker.renew_lease", side_effect=record_renewal):
                    result = queue_worker.run_queue(
                        cfg,
                        job_id=job_id,
                        no_download=True,
                        client_factory=lambda _c, _w: ReassessmentClient([]),
                    )["results"][0]
                self.assertGreaterEqual(result["lease_renewals"], 1)
                self.assertEqual(
                    result["outcome"],
                    {
                        "cancel": "canceled",
                        "ownership": "ownership_lost",
                        "override": "reassessed:skipped",
                    }[invalidate],
                )
                with database(cfg.database, readonly=True) as conn:
                    run_id, scope = conn.execute(
                        "SELECT id, scope_fingerprint FROM reassessment_runs"
                    ).fetchone()
                    self.assertTrue(scope)
                    state, decision = conn.execute(
                        "SELECT state, decision FROM reassessment_items WHERE source_id = ?",
                        (source_id,),
                    ).fetchone()
                    self.assertEqual(state, "skipped" if invalidate == "override" else "pending")
                    self.assertIsNone(decision)
                with self.assertRaises(RequestError) as caught:
                    reassessment.resume(cfg, run_id)
                self.assertEqual(caught.exception.code, "queued_reassessment")

    def test_abandoned_response_survives_reopen_and_cooldown_eligibility(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            cfg = replace(
                cfg, providers=replace(cfg.providers, allow_external=True, synthesis="claude-cli")
            )
            with database(cfg.database) as conn:
                sub = inbox.submit_text(conn, cfg, "A synthetic abandoned response.")
                job_id = sub["job"]["id"]
                source_id = sub["submission"]["source_id"]
                claim = queue_service.claim_job_by_id(conn, job_id, "old-worker", lease_seconds=60)
                auth = WorkloadAuthorization(
                    "claude-cli",
                    "fake-model",
                    ("synthesis",),
                    ("text",),
                    (source_id,),
                    1,
                    1,
                    "2099-01-01T00:00:00+00:00",
                    "",
                )
                client = queue_worker._FencedTrackingClient(
                    _FakeClient([{"reply": True}]),
                    conn=conn,
                    config=cfg,
                    job_id=job_id,
                    attempt_id=claim["attempt_id"],
                    source_id=source_id,
                    fence=lambda: None,
                    workload_auth=auth,
                )
                with patch("akb.scheduler.provider_readiness", return_value={"available": True}):
                    client.chat("system", {}, {}, operation="synthesis")
            # Reopen without the worker's catch/finally path. Even an eligible retry cannot claim it.
            with database(cfg.database) as conn:
                marker = queue_worker.list_checkpoints(conn, job_id)["dispatch_markers"][0]
                self.assertEqual(
                    (marker["status"], marker["quota_uncertain"]), ("response_received", 1)
                )
                with conn:
                    conn.execute(
                        "UPDATE processing_jobs SET state = 'retry_wait', eligible_at = '' WHERE id = ?",
                        (job_id,),
                    )
                self.assertIsNone(queue_service.claim_next_job(conn, "new-worker"))
                for action in (
                    lambda: queue_service.claim_job_by_id(conn, job_id, "new-worker"),
                    lambda: queue_service.retry_job(conn, job_id),
                ):
                    with self.assertRaises(RequestError) as caught:
                        action()
                    self.assertEqual(caught.exception.code, "reconciliation_required")
                job = queue_service.get_job(conn, job_id)
                plan = scheduler.evaluate_job_schedule(conn, cfg, job)
                self.assertEqual(plan["decision"], "blocked_reconciliation")
                queue_service.reconcile_job(conn, job_id, confirm_stopped=True)
                self.assertIsNotNone(queue_service.claim_next_job(conn, "new-worker"))
                marker = queue_worker.list_checkpoints(conn, job_id)["dispatch_markers"][0]
                self.assertEqual((marker["status"], marker["quota_uncertain"]), ("uncertain", 0))

    def test_bounded_rest_transport_timeout_uses_one_request_and_requires_reconciliation(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            cfg = replace(
                cfg,
                providers=replace(
                    cfg.providers,
                    allow_external=True,
                    allowed_external=("openai-api",),
                    synthesis="openai-api",
                    retries=3,
                ),
            )
            with database(cfg.database) as conn:
                sub = inbox.submit_text(conn, cfg, "Use synthetic timing of 200 milliseconds.")
            job_id = sub["job"]["id"]
            source_id = sub["submission"]["source_id"]
            auth = WorkloadAuthorization(
                "openai-api",
                model_for_provider(cfg, "openai-api", operation="synthesis"),
                ("synthesis",),
                ("text",),
                (source_id,),
                1,
                2,
                "2099-01-01T00:00:00+00:00",
                "",
            )
            transport = Mock()
            transport.open.side_effect = TimeoutError()
            with (
                patch.dict("os.environ", {"OPENAI_API_KEY": "test-fixture"}),
                patch("akb.intelligence.providers.build_opener", return_value=transport),
            ):
                result = queue_worker.run_queue(
                    cfg, job_id=job_id, no_download=True, workload_auth=auth
                )["results"][0]
            self.assertEqual(result["job"]["blocked_reason"], "external_outcome_uncertain")
            transport.open.assert_called_once()
            with database(cfg.database) as conn:
                markers = queue_worker.list_checkpoints(conn, job_id)["dispatch_markers"]
                self.assertEqual(
                    [(m["provider_id"], m["status"]) for m in markers],
                    [("openai-api", "uncertain")],
                )

    def test_request_budget_spans_jobs_and_complete_knowledge_keeps_receipt_status(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            cfg = replace(
                cfg,
                providers=replace(
                    cfg.providers,
                    allow_external=True,
                    allowed_external=("claude-cli",),
                    synthesis="claude-cli",
                    synthesis_model="fake-model",
                ),
            )
            sentence = "Use a 260ms transition for the synthetic drawer."
            with database(cfg.database) as conn:
                first = inbox.submit_text(conn, cfg, sentence, priority=90)
                second = inbox.submit_text(conn, cfg, "Another synthetic animation.", priority=80)
            source_ids = tuple(item["submission"]["source_id"] for item in (first, second))
            auth = WorkloadAuthorization(
                provider="claude-cli",
                model="fake-model",
                operations=("synthesis",),
                evidence_categories=("text",),
                source_ids=source_ids,
                max_sources=2,
                max_requests=1,
                expires_at="2099-01-01T00:00:00+00:00",
                acknowledgement_token="",
            )
            client = _FakeClient([_synthesis_reply(sentence)])
            with (
                patch("akb.intelligence.providers.shutil.which", return_value="claude"),
                patch("akb.intelligence.providers.detect_installed_version", return_value="2.0"),
            ):
                results = queue_worker.run_queue(
                    cfg,
                    limit=2,
                    no_download=True,
                    workload_auth=auth,
                    client_factory=lambda _c, _w: client,
                )["results"]
            self.assertEqual(client.calls, 1)
            self.assertTrue((records.job_path(cfg, source_ids[0]) / "knowledge.json").is_file())
            # Optional synthesis never exceeds the owner's budget or blocks the job.
            record = records.current_record(records.job_path(cfg, source_ids[0]))
            self.assertIn("insight_budget_exhausted", record["review_flags"])
            self.assertEqual(results[0]["job"]["state"], "completed")
            self.assertEqual(results[1]["job"]["blocked_reason"], "authorization_budget_exhausted")
            with database(cfg.database) as conn:
                markers = queue_worker.list_checkpoints(conn, first["job"]["id"])[
                    "dispatch_markers"
                ]
                self.assertEqual(
                    [(m["status"], m["quota_uncertain"]) for m in markers],
                    [("response_received", 0)],
                )
                self.assertEqual(
                    queue_worker.list_checkpoints(conn, second["job"]["id"])["dispatch_markers"], []
                )

    def test_fallback_authorization_fail_closed_and_request_budget_accounting(self):
        with tempfile.TemporaryDirectory() as td:
            # 1. Single-provider WorkloadAuthorization for claude-cli MUST fail closed on external fallback
            cfg = _cfg(Path(td))
            cfg = replace(
                cfg,
                providers=replace(
                    cfg.providers,
                    allow_external=True,
                    allowed_external=("claude-cli", "openai-api"),
                    default="claude-cli",
                    synthesis="claude-cli",
                    fallback="explicit_external",
                ),
            )
            auth = WorkloadAuthorization(
                provider="claude-cli",
                model=model_for_provider(cfg, "claude-cli", operation="synthesis")
                or "(client-default)",
                operations=("synthesis",),
                evidence_categories=("caption", "text"),
                source_ids=("src-fb",),
                max_sources=1,
                max_requests=2,
                expires_at="2099-01-01T00:00:00+00:00",
                acknowledgement_token="",
                allow_images=False,
                max_failures=2,
            )
            router = ProviderRouter(cfg, workload_authorization=auth)

            class _RateLimitedPrimary:
                last_metrics: dict = {}
                last_provenance: dict = {}

                def chat(self, *a, **kw):
                    if len(a) > 2 and a[2] == INSIGHT_SCHEMA:
                        return dict(scripted.EMPTY_INSIGHT)
                    raise ProviderError("rate limited", "rate_limited", provider="claude-cli")

            fallback_called = []

            class _ForbiddenFallback:
                last_metrics: dict = {}
                last_provenance: dict = {}

                def chat(self, *a, **kw):
                    if len(a) > 2 and a[2] == INSIGHT_SCHEMA:
                        return dict(scripted.EMPTY_INSIGHT)
                    fallback_called.append(True)
                    return {"ok": True}

            router._instances["claude-cli"] = _RateLimitedPrimary()  # type: ignore[assignment]
            router._instances["openai-api"] = _ForbiddenFallback()  # type: ignore[assignment]
            with self.assertRaises(ProviderError) as err_ctx:
                router.chat("sys", {}, {}, operation="synthesis", source_id="src-fb")
            self.assertEqual(err_ctx.exception.code, "rate_limited")
            self.assertEqual(fallback_called, [])
            # Primary external request consumed exactly 1 request from budget BEFORE dispatch
            self.assertEqual(router._workload_requests_used, 1)

            # 2. Local ollama fallback consumes 0 external budget and records primary failure independently
            cfg = replace(cfg, providers=replace(cfg.providers, fallback="local_only"))
            with database(cfg.database) as conn:
                sub = inbox.submit_text(conn, cfg, "Hybrid fallback test.")
                j_fb = sub["job"]["id"]
                s_fb = sub["submission"]["source_id"]
                claim = queue_service.claim_next_job(conn, owner_id="w1", lease_seconds=60)
                attempt_id = claim["attempt_id"]

                auth_loc = WorkloadAuthorization(
                    provider="claude-cli",
                    model=model_for_provider(cfg, "claude-cli", operation="synthesis"),
                    operations=("synthesis",),
                    evidence_categories=("caption", "text"),
                    source_ids=(s_fb,),
                    max_sources=1,
                    max_requests=1,
                    expires_at="2099-01-01T00:00:00+00:00",
                    acknowledgement_token="",
                    allow_images=False,
                    max_failures=2,
                )
                r2 = ProviderRouter(cfg, workload_authorization=auth_loc)
                r2._instances["claude-cli"] = _RateLimitedPrimary()  # type: ignore[assignment]
                r2._instances["ollama"] = _FakeClient([{"subject": "local ok"}])  # type: ignore[assignment]
                tracker = queue_worker._FencedTrackingClient(
                    r2,
                    conn=conn,
                    config=cfg,
                    job_id=j_fb,
                    attempt_id=attempt_id,
                    source_id=s_fb,
                    fence=lambda: None,
                    workload_auth=auth_loc,
                    unattended=False,
                )
                with patch("akb.scheduler.provider_readiness", return_value={"available": True}):
                    out = tracker.chat("sys", {}, {}, operation="synthesis", source_id=s_fb)
                self.assertEqual(out["subject"], "local ok")
                # Exactly 1 external request used (primary); local fallback consumed 0 external budget
                self.assertEqual(r2._workload_requests_used, 0)
                self.assertEqual(tracker.budget.requests_used, 1)
                markers = conn.execute(
                    "SELECT provider_id, status FROM job_dispatch_markers WHERE job_id = ?",
                    (j_fb,),
                ).fetchall()
                # Primary claude-cli marker recorded as 'failed' (independent of local fallback success)
                self.assertEqual(
                    [(m["provider_id"], m["status"]) for m in markers], [("claude-cli", "failed")]
                )

    def test_exact_routes_bind_operation_model_and_fallback_role(self):
        cfg = Config(Path("unused"))
        routes = (
            WorkloadRoute("openai-api", "model-a", "relevance"),
            WorkloadRoute("anthropic-api", "model-b", "synthesis"),
            WorkloadRoute("gemini-api", "model-c", "synthesis", fallback=True),
        )
        auth = WorkloadAuthorization(
            "",
            "",
            (),
            ("text",),
            ("manual-example",),
            1,
            3,
            "2099-01-01T00:00:00+00:00",
            "",
            routes=routes,
        )
        with patch("akb.scheduler.provider_readiness", return_value={"available": True}):
            for route in routes:
                args = dict(
                    source_id="manual-example",
                    model_id=route.model,
                    fallback=route.fallback,
                    workload_auth=auth,
                )

                def call(**overrides):
                    return scheduler.authorize_dispatch(
                        cfg, route.provider, route.operation, **(args | overrides)
                    )[0]

                self.assertTrue(call())
                self.assertFalse(call(model_id="other"))
                self.assertFalse(call(fallback=not route.fallback))
                self.assertFalse(call(source_id="manual-other"))
                self.assertFalse(call(requests_used=3))

    def test_authorized_external_fallback_has_its_own_boundary(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = _cfg(Path(td))
            cfg = replace(
                cfg,
                providers=replace(
                    cfg.providers,
                    allow_external=True,
                    allowed_external=("claude-cli",),
                    fallback="explicit_external",
                ),
            )
            with database(cfg.database) as conn:
                submission = inbox.submit_text(conn, cfg, "Synthetic fallback fixture.")
                job_id = submission["job"]["id"]
                source_id = submission["submission"]["source_id"]
                claim = queue_service.claim_job_by_id(conn, job_id, "worker")
                auth = WorkloadAuthorization(
                    provider="claude-cli",
                    model=model_for_provider(cfg, "claude-cli", operation="synthesis"),
                    operations=("synthesis",),
                    evidence_categories=("text",),
                    source_ids=(source_id,),
                    max_sources=1,
                    max_requests=2,
                    expires_at="2099-01-01T00:00:00+00:00",
                    acknowledgement_token="",
                )
                cancel_during_primary = False

                class UnavailableLocal(_FakeClient):
                    def chat(self, *args, **kwargs):
                        if len(args) > 2 and args[2] == INSIGHT_SCHEMA:
                            return dict(scripted.EMPTY_INSIGHT)
                        if cancel_during_primary:
                            with database(cfg.database) as second:
                                queue_service.cancel_job(second, job_id)
                        raise ProviderError(
                            "Unavailable", "provider_unavailable", provider="ollama"
                        )

                router = ProviderRouter(cfg)
                router._instances["ollama"] = UnavailableLocal([])
                fallback = _FakeClient([{"reply": "fallback"}])
                router._instances["claude-cli"] = fallback
                tracker = queue_worker._FencedTrackingClient(
                    router,
                    conn=conn,
                    config=cfg,
                    job_id=job_id,
                    attempt_id=claim["attempt_id"],
                    source_id=source_id,
                    fence=lambda: queue_service.verify_active_ownership(
                        conn, job_id, "worker", claim["lease_token"]
                    ),
                    workload_auth=auth,
                )
                with patch("akb.scheduler.provider_readiness", return_value={"available": True}):
                    self.assertEqual(tracker.chat("sys", {}, {}), {"reply": "fallback"})
                    cancel_during_primary = True
                    with self.assertRaises(RequestError) as caught:
                        tracker.chat("sys", {}, {})
                self.assertEqual(caught.exception.code, "cancellation_requested")
                self.assertEqual(fallback.calls, 1)
                self.assertEqual(tracker.budget.requests_used, 1)
                markers = queue_worker.list_checkpoints(conn, job_id)["dispatch_markers"]
                self.assertEqual(
                    [(m["provider_id"], m["status"]) for m in markers],
                    [("claude-cli", "response_received")],
                )


if __name__ == "__main__":
    unittest.main()
