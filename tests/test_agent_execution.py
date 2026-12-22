"""Exercise scoped execution through the real gateway and worker with synthetic backends."""

import sqlite3
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

from test_agent_queue import TEXT, AgentQueueCase
from test_queue_worker import _FakeClient, _synthesis_reply

from akb import inbox, queue_service, queue_worker, storage
from akb.authorization import open_agent
from akb.errors import ProcessingError
from akb.intelligence import pipeline
from akb.mcp_tools import dispatch_tool
from akb.records import job_path
from akb.storage import database


class AgentExecutionTests(AgentQueueCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(self.gateway.close)
        self.allow("processing.execute", "intelligence.local", "queue.read", "inbox.submit")

    def finished(self, key, gateway=None):
        gateway = gateway or self.gateway
        deadline = monotonic() + 10
        while monotonic() < deadline:
            job = gateway.invoke("queue.get", {"job_id": key})
            if job.get("agent_execution", {}).get("state") == "finished":
                return job
            sleep(0.02)
        self.fail(f"Scoped job did not finish: {job}")

    def fake_client(self):
        original = queue_worker.run_queue
        client = _FakeClient([_synthesis_reply(TEXT)])

        def run(config, **options):
            return original(config, client_factory=lambda _cfg, _auth: client, **options)

        return patch("akb.agent_execution.queue_worker.run_queue", side_effect=run)

    def video(self, shortcode="SCOPEDVIDEO"):
        with self.connect() as db:
            return inbox.submit_url(
                db, self.config, f"https://www.instagram.com/reel/{shortcode}/"
            )["job"]

    def test_agent_starts_one_local_job_without_owner_monitor(self):
        job = self.submit()["job"]
        other = self.submit("Unrelated synthetic material")["job"]
        with self.fake_client():
            response, _, failed = dispatch_tool(
                self.gateway, "akb_start_processing", {"job_id": job["id"]}
            )
            self.assertFalse(failed, response)
            self.assertEqual(response["data"]["execution"]["state"], "pending")
            done = self.finished(job["id"])
        self.assertEqual(done["state"], "completed")
        self.assertFalse(done["agent_execution"]["download_used"])
        self.assertTrue((job_path(self.config, job["source_id"]) / "knowledge.json").is_file())
        self.assertEqual(self.stored(other["id"])["state"], "queued")

    def test_pending_request_survives_restart_and_ordinary_claim_leaves_it_reserved(self):
        key = self.submit()["job"]["id"]
        other = self.submit("A distinct synthetic job")["job"]["id"]
        with patch.object(self.gateway, "resume_execution"):
            first = self.call("queue.start", job_id=key)
            self.assertEqual(first, self.call("queue.start", job_id=key))
            self.assert_denied("agent_execution_busy", "queue.start", {"job_id": other})
        with self.connect() as db:
            self.assertEqual(queue_service.claim_next_job(db, "owner-monitor")["job"]["id"], other)
        reopened, _ = open_agent(self.settings, environ={})
        self.addCleanup(reopened.close)
        with self.fake_client():
            reopened.resume_execution()
            self.assertEqual(self.finished(key, reopened)["state"], "completed")

    def test_revocation_before_claim_prevents_reuse_by_owner_monitor(self):
        key = self.submit()["job"]["id"]
        with patch.object(self.gateway, "resume_execution"):
            self.call("queue.start", job_id=key)
        self.json("permissions", "revoke", "processing.execute")
        self.gateway.resume_execution()
        done = self.finished(key)
        self.assertEqual(done["agent_execution"]["outcome"], "agent_grant_revoked")
        self.assertEqual(done["state"], "queued")
        with self.connect() as db:
            self.assertIsNone(queue_service.claim_next_job(db, "owner-monitor"))
            self.assertEqual(
                queue_service.claim_job_by_id(db, key, "owner", owner_takeover=True)["job"][
                    "state"
                ],
                "running",
            )

    def test_download_requires_its_own_permission_and_has_one_dispatch(self):
        job = self.video()
        key = job["id"]
        self.assert_denied("external_access_denied", "queue.acquire", {"job_id": key})
        self.grant("external.fetch")
        self.assert_denied("permission_denied", "queue.acquire", {"job_id": key})
        self.grant("queue.download")
        calls = []

        def pipeline(_db, _config, post, _client, *, acquiring, offline, scoped_download, **_):
            self.assertFalse(offline)
            self.assertTrue(scoped_download)
            for _ in range(2):
                with acquiring():
                    calls.append(post["url"])

        with patch("akb.queue_worker.pipeline.run_source", side_effect=pipeline):
            self.call("queue.acquire", job_id=key)
            done = self.finished(key)
        self.assertEqual(len(calls), 1)
        self.assertTrue(done["agent_execution"]["download_used"])
        self.assertEqual(done["agent_execution"]["outcome"], "authorization_budget_exhausted")

    def test_cancel_and_revoke_are_seen_inside_an_attempt_without_holding_policy_lock(self):
        self.grant("queue.cancel", "queue.download", "external.fetch")
        for event, shortcode in (("cancel", "SCOPECANCEL"), ("revoke", "SCOPEREVOKE")):
            with self.subTest(event):
                key = self.video(shortcode)["id"]
                entered, release = Event(), Event()
                dispatched = []

                def pipeline(_db, _config, _post, _client, *, acquiring, fence, **_):
                    if event == "cancel":
                        with acquiring():
                            dispatched.append(True)
                            entered.set()
                            self.assertTrue(release.wait(5))
                            fence()
                    else:
                        entered.set()
                        self.assertTrue(release.wait(5))
                        with acquiring():
                            dispatched.append(True)

                with patch("akb.queue_worker.pipeline.run_source", side_effect=pipeline):
                    self.call("queue.acquire", job_id=key)
                    try:
                        self.assertTrue(entered.wait(5))
                        if event == "cancel":
                            self.call("queue.cancel", job_id=key)
                        else:
                            self.json("permissions", "revoke", "queue.download")
                    finally:
                        release.set()
                    done = self.finished(key)
                self.assertEqual(len(dispatched), int(event == "cancel"))
                self.assertEqual(done["reconciliation_required"], event == "cancel")
                self.assertEqual(done["agent_execution"]["download_used"], event == "cancel")

    def test_media_pipeline_consumes_grant_before_external_dispatch(self):
        key = self.video()["id"]
        self.grant("queue.download", "external.fetch")
        with (
            patch("akb.intelligence.pipeline.media_tools", return_value=object()),
            patch(
                "akb.intelligence.pipeline.process_one",
                side_effect=ProcessingError("access_unavailable"),
            ) as download,
            patch("akb.intelligence.pipeline.refresh_published", side_effect=AssertionError),
        ):
            self.call("queue.acquire", job_id=key)
            done = self.finished(key)
        self.assertTrue(done["agent_execution"]["download_used"])
        download.assert_called_once()
        with database(self.config.database, readonly=True) as db:
            self.assertEqual(
                db.execute("SELECT status FROM job_dispatch_markers").fetchone()[0], "failed"
            )

    def test_expired_request_does_not_claim_a_job(self):
        key = self.submit()["job"]["id"]
        with patch("akb.agent_execution.REQUEST_SECONDS", 0):
            self.call("queue.start", job_id=key)
            done = self.finished(key)
        self.assertEqual(done["agent_execution"]["outcome"], "agent_grant_expired")
        self.assertEqual(self.stored(key)["attempts"], 0)

    def test_existing_version_eleven_job_can_receive_a_grant_after_migration(self):
        key = self.submit()["job"]["id"]
        with self.connect() as db, db:
            db.execute("DROP TABLE agent_execution_grants")
            db.execute("PRAGMA user_version = 11")
        broken = storage.AGENT_EXECUTION_SCHEMA.replace(
            "PRAGMA user_version = 12;", "SELECT nonexistent();"
        )
        with patch.object(storage, "AGENT_EXECUTION_SCHEMA", broken):
            with self.assertRaises(sqlite3.Error), database(self.config.database):
                self.fail("Unexpected upgrade success")
        with database(self.config.database, readonly=True) as db:
            self.assertIsNone(queue_service.execution_grant(db, key))
            self.assertEqual(queue_service.get_job(db, key)["state"], "queued")
            self.assertFalse(
                db.execute(
                    "SELECT 1 FROM sqlite_schema WHERE name = 'agent_execution_grants'"
                ).fetchone()
            )
        with self.fake_client():
            self.call("queue.start", job_id=key)
            self.assertEqual(self.finished(key)["state"], "completed")
        with database(self.config.database, readonly=True) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], storage.VERSION)

    def test_media_grant_rejects_a_different_dispatch_url_and_never_refreshes_cached_metadata(self):
        job = self.video()
        key = job["id"]
        self.grant("queue.download", "external.fetch")

        def changed_target(_db, _config, post, _client, *, acquiring, **_):
            post["url"] = "https://www.instagram.com/reel/DIFFERENT/"
            with acquiring():
                self.fail("A different video was authorized")

        with patch("akb.queue_worker.pipeline.run_source", side_effect=changed_target):
            self.call("queue.acquire", job_id=key)
            done = self.finished(key)
        self.assertEqual(done["agent_execution"]["outcome"], "external_access_denied")
        self.assertFalse(done["agent_execution"]["download_used"])
        folder = job_path(self.config, job["source_id"])
        (folder / "media").mkdir(parents=True)
        with (
            patch.object(pipeline, "completed_artifact", return_value=True),
            patch.object(pipeline, "read_record", return_value={"extraction": {"mode": "media"}}),
            patch.object(pipeline, "refresh_published", side_effect=AssertionError),
            self.connect() as db,
        ):
            cached = pipeline.obtain_media(
                self.config,
                {"id": job["source_id"]},
                folder,
                db,
                offline=False,
                refresh_metadata=False,
            )
        self.assertEqual(cached, folder / "media")
