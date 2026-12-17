"""Exercise Discord delivery with synthetic API and CDN responses."""

import hashlib
import io
import json
import subprocess
import sys
import textwrap
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Event
from unittest.mock import patch

from test_discord import CHANNEL, OWNER, STRANGER, TOKEN, Case, Response
from test_queue_watch import Clock

from akb import (
    capture,
    discord_api,
    discord_attachment,
    discord_cli,
    discord_delivery,
    discord_sync,
    inbox,
    queue_watch,
)
from akb.agent_queue import _submission
from akb.paths import LockBusy
from akb.storage import database

IMAGE = b"\x89PNG\r\n\x1a\n" + b"synthetic image"
TEXT = b"# Synthetic attachment\n"
REF = "https://example.com/capture"
SIGNATURE = "abc123abc123abc123abc123abc123"


class Answer(io.BytesIO):
    def __init__(self, data=b"", *, status=200, headers=None):
        super().__init__(data)
        self.status = status
        self.headers = headers or {}


class DeliveryTests(Case):
    def setUp(self):
        super().setUp()
        self.prepare()
        self.downloads = []
        self.answers = {}

    def put(self, identity, text="", files=(), **kwargs):
        self.fake.put(identity, text=text, files=[name for name, _ in files], **kwargs)
        for meta, (_, data) in zip(self.fake.messages[identity]["attachments"], files):
            url = (
                f"https://cdn.discordapp.com/attachments/{CHANNEL}/{meta['id']}/file-{identity}"
                f"?ex=123&is=456&hm={SIGNATURE}"
            )
            meta.update(size=len(data), url=url)
            self.answers[url] = data
        return self.fake.messages[identity]["attachments"]

    @contextmanager
    def cdn(self, url):
        self.downloads.append(url)
        data = self.answers[url]
        with data if isinstance(data, Answer) else Answer(data) as answer:
            yield answer

    def deliver(self, **kwargs):
        with discord_cli.lock(self.cfg), database(self.cfg.database) as conn:
            return discord_delivery.deliver(
                conn, self.cfg, self.client(), self.cdn, clock=lambda: self.now, **kwargs
            )

    def inbox_rows(self):
        with database(self.cfg.database, readonly=True) as conn:
            return inbox.list_submissions(conn, limit=100)["submissions"]

    def status(self):
        with database(self.cfg.database, readonly=True) as conn:
            return discord_sync.status(conn, self.cfg)

    def test_text_links_attachments_and_repeated_messages(self):
        original_text = "    Synthetic ordinary text\n"
        self.put(1001, original_text, sender=OWNER)
        self.put(1002, REF)
        wording = "Synthetic note " * 75 + f" <{REF}> and https://example.org/second."
        self.put(1003, wording)
        self.put(1004, "File notes", (("picture.png", IMAGE), ("guide.md", TEXT)))
        self.put(1005, "Ignored stranger", sender=STRANGER)
        self.sync()
        self.assertEqual(self.inbox_rows(), [])
        self.assertEqual(self.deliver()["submitted"], 4)
        self.sync()
        self.assertEqual(self.deliver()["submitted"], 0)
        rows = self.inbox_rows()
        self.assertEqual(
            sorted(row["submission_type"] for row in rows), ["file"] * 2 + ["text"] + ["url"] * 3
        )
        self.assertEqual(
            {row["content_sha256"] for row in rows if row["submission_type"] == "file"},
            {hashlib.sha256(IMAGE).hexdigest(), hashlib.sha256(TEXT).hexdigest()},
        )
        self.assertEqual(len(self.downloads), 2)
        self.assertEqual(self.rows("submitted"), [1001, 1002, 1003, 1004])
        with database(self.cfg.database, readonly=True) as conn:
            self.assertIsNone(
                conn.execute(
                    "SELECT payload FROM remote_messages WHERE payload IS NOT NULL"
                ).fetchone()
            )
            origins = [
                item
                for row in conn.execute("SELECT payload FROM sources")
                for item in json.loads(row[0])["provenance"]
                if "discord_message_id" in item
            ]
        self.assertEqual({o["discord_sender_type"] for o in origins}, {"user", "webhook"})
        self.assertEqual({o["discord_channel_id"] for o in origins}, {str(CHANNEL)})
        self.assertIn(wording, [o.get("discord_content") for o in origins])
        self.assertIn(original_text, [o.get("discord_content") for o in origins])
        self.assertNotIn(SIGNATURE, json.dumps(origins))

    def test_bad_attachments_do_not_block_links_and_later_messages(self):
        raw = self.put(
            1001, REF, (("paper.pdf", b"pdf"), ("large.txt", b"x"), ("wrong.png", b"bad"))
        )
        raw[1]["size"] = self.cfg.inbox.max_submission_bytes + 1
        raw.append({"filename": "broken.png"})
        self.put(1002, "Later synthetic capture")
        self.sync()
        result = self.deliver()
        self.assertEqual((result["failed"], result["submitted"]), (1, 1))
        self.assertEqual(len(self.downloads), 1)
        self.assertEqual(len(self.inbox_rows()), 2)
        (issue,) = self.status()["delivery_problems"]
        self.assertEqual(issue["accepted_parts"], 1)
        self.assertEqual(
            set(issue["reason_codes"]),
            {
                "attachment_too_large",
                "invalid_attachment",
                "invalid_submission",
                "unsupported_source_type",
            },
        )

    def test_interrupted_stream_resumes_without_repeating_other_parts(self):
        first, second = self.put(1001, REF, (("guide.md", TEXT), ("image.png", IMAGE)))

        class Broken(Answer):
            def read1(self, size):
                if self.tell():
                    raise ConnectionError("synthetic interruption")
                return self.read(3)

        broken = Broken(TEXT)
        self.answers[first["url"]] = broken
        self.sync()
        baseline = set(self.cfg.workspace.iterdir())
        self.assertEqual(self.deliver()["waiting"], 1)
        self.assertTrue(broken.closed)
        self.assertEqual(
            set(self.cfg.workspace.iterdir()) - baseline,
            {
                self.cfg.workspace / "inbox",
                self.cfg.workspace / "discord.lock",
            },
        )
        self.assertEqual(len(self.inbox_rows()), 2)
        self.assertEqual(self.deliver()["submitted"], 0)
        self.now += 60
        self.answers[first["url"]] = TEXT
        self.assertEqual(self.deliver()["submitted"], 1)
        self.assertEqual(self.downloads, [first["url"], second["url"], first["url"]])
        self.assertEqual(len(self.inbox_rows()), 3)

    def test_expired_attachment_exhausts_retries_and_manual_retry_recovers(self):
        (meta,) = self.put(1001, "", (("guide.md", TEXT),))
        self.sync()
        for _ in range(discord_delivery.MAX_ATTEMPTS):
            self.answers[meta["url"]] = Answer(status=403)
            self.deliver()
            self.now += 600
        self.assertEqual(self.rows("failed"), [1001])
        self.assertEqual(
            self.status()["delivery_problems"][0]["reason_codes"],
            ["attachment_expired_or_unavailable"],
        )
        self.deliver()
        self.assertEqual(len(self.downloads), discord_delivery.MAX_ATTEMPTS)
        with discord_cli.lock(self.cfg), database(self.cfg.database) as conn:
            discord_delivery.retry(conn, CHANNEL, 1001)
        self.answers[meta["url"]] = TEXT
        self.assertEqual(self.deliver()["submitted"], 1)

    def test_cdn_cooldown_is_durable_and_text_continues(self):
        first, _ = self.put(1001, "", (("guide.md", TEXT), ("image.png", IMAGE)))
        self.put(1002, "", (("later.md", TEXT),))
        self.put(1003, "Later plain text")
        self.answers[first["url"]] = Answer(status=429, headers={"retry-after": "120"})
        self.sync()
        self.assertEqual(self.deliver()["submitted"], 1)
        self.assertEqual(self.downloads, [first["url"]])
        self.now += 60
        self.deliver()
        self.assertEqual(len(self.downloads), 1)
        self.now += 61
        self.answers[first["url"]] = TEXT
        self.assertEqual(self.deliver()["submitted"], 2)
        self.assertEqual(len(self.inbox_rows()), 4)

    def test_redirect_size_and_destination_policy(self):
        (first,) = self.put(1001, "", (("guide.md", TEXT),))
        (second,) = self.put(1002, "", (("over.md", TEXT),))
        (third,) = self.put(1003, "", (("traverse.md", TEXT),))
        self.answers[first["url"]] = Answer(status=302, headers={"Location": "https://example.net"})
        self.answers[second["url"]] = b"x" * (len(TEXT) + 1)
        third["url"] = f"https://cdn.discordapp.com/attachments/{CHANNEL}/1/%2e%2e"
        self.sync()
        self.deliver()
        self.assertEqual(self.inbox_rows(), [])
        self.assertEqual(len(self.downloads), 2)
        self.assertEqual(
            {item["reason_codes"][0] for item in self.status()["delivery_problems"]},
            {"attachment_redirect", "attachment_incomplete", "attachment_unsafe_url"},
        )
        target = f"cdn.discordapp.com/attachments/{CHANNEL}/1/synthetic.txt"
        for url in (
            f"http://{target}",
            f"https://owner@{target}",
            f"https://{target}#x",
            f"https://{target}?untrusted=x",
            f"https://cdn.discordapp.com:443/attachments/{CHANNEL}/1/x",
            f"https://cdn.discordapp.com.evil.invalid/attachments/{CHANNEL}/1/x",
            f"https://cdn.discordapp.com/attachments/{CHANNEL}/2/x",
            f"https://{target}%252f",
            f"https://{target}%00",
            f"https://{target}%FF",
            f"https://{target}\r\n",
        ):
            with self.subTest(url=url):
                self.assert_code(
                    "attachment_unsafe_url", discord_attachment.validate, url, CHANNEL, "1"
                )

    def test_inbox_acceptance_survives_process_death_before_ledger_ack(self):
        script = textwrap.dedent("""
            import os, sys
            sys.path[:0] = sys.argv[1:3]
            from test_discord_delivery import DeliveryTests, TEXT
            from akb import capture, inbox
            from pathlib import Path
            from dataclasses import replace
            case = DeliveryTests()
            case.setUp()
            case.cfg = replace(case.cfg, workspace=Path(sys.argv[3]))
            case.put(1001, "", (("resume.txt", TEXT),))
            submit = capture.submit
            if sys.argv[4] == "stream":
                from test_discord_delivery import Answer
                class Stop(Answer):
                    def read1(self, size):
                        if self.tell():
                            os._exit(23)
                        return self.read(2)
                case.answers[next(iter(case.answers))] = Stop(TEXT)
            def stop(*a, **kw):
                if sys.argv[4] == "after-inbox":
                    submit(*a, **kw)
                os._exit(23)
            if sys.argv[4] == "partial-stage":
                def truncate(temp, target):
                    Path(temp).write_bytes(TEXT[:2])
                    os._exit(23)
                inbox.os.replace = truncate
            elif sys.argv[4] == "staging":
                inbox.os.replace = stop
            elif sys.argv[4] == "before-commit":
                inbox._record_submission_in_tx = stop
            else:
                capture.submit = stop
            case.deliver()
        """)
        for phase in (
            "stream",
            "before-inbox",
            "partial-stage",
            "staging",
            "before-commit",
            "after-inbox",
        ):
            with self.subTest(phase=phase):
                self.setUp()
                self.put(1001, "", (("resume.txt", TEXT),))
                self.sync()
                fired = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        "-c",
                        script,
                        str(Path(__file__).parent),
                        str(Path(capture.__file__).parents[1]),
                        str(self.cfg.workspace),
                        phase,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(fired.returncode, 23, fired.stderr)
                self.assertEqual(self.rows(), [1001])
                local_bytes = phase in {"staging", "before-commit", "after-inbox"}
                if local_bytes:
                    self.fake.messages.pop(1001)
                self.assertEqual(len(self.inbox_rows()), int(phase == "after-inbox"))
                staged = self.cfg.workspace / "inbox" / "staged"
                if phase in {"partial-stage", "staging"}:
                    self.assertEqual(len(list(staged.glob(".*.tmp"))), 1)
                self.assertEqual(self.deliver()["submitted"], 1)
                self.assertEqual(len(self.inbox_rows()), 1)
                self.assertEqual(len(self.downloads), int(not local_bytes))
                self.assertEqual(len(list(staged.iterdir())), 1)

    def test_owner_can_page_through_delivery_problems(self):
        for identity in range(1001, 1022):
            self.put(identity, files=(("unsupported.pdf", b"pdf"),))
        self.sync()
        self.deliver(limit=25)
        first = self.status()
        self.assertEqual(len(first["delivery_problems"]), 20)
        self.assertEqual(first["next_problem_before_message"], "1002")
        with database(self.cfg.database, readonly=True) as conn:
            last = discord_sync.status(conn, self.cfg, before_message=1002)
        self.assertEqual(last["delivery_problems"][0]["message_id"], "1001")
        self.assertIsNone(last["next_problem_before_message"])

    def test_cooperative_shutdown_during_stream(self):
        stop = queue_watch.StopRequest()
        (meta,) = self.put(1001, "", (("resume.txt", TEXT),))

        class StopAfterRead(Answer):
            def read1(self, size):
                stop.request()
                return self.read(2)

        self.answers[meta["url"]] = StopAfterRead(TEXT)
        self.sync()
        self.deliver(stopping=stop.stop.is_set)
        self.assertEqual(self.rows(), [1001])
        self.assertEqual(self.inbox_rows(), [])
        self.answers[meta["url"]] = TEXT
        self.assertEqual(self.deliver()["submitted"], 1)

    def test_monitor_gate_cooldown_lock_and_local_capture(self):
        directory = self.root / "captures"
        directory.mkdir()
        self.cfg = replace(self.cfg, capture=replace(self.cfg.capture, directory=directory))
        self.put(1001, REF)
        capture.create(self.cfg, directory, url="https://example.org/local")
        stop, clock, events = queue_watch.StopRequest(), Clock(), []
        with (
            patch.object(discord_api, "RELEASED", False),
            patch.object(
                discord_cli.credentials, "load", side_effect=AssertionError("credential read")
            ),
        ):
            queue_watch.watch(self.cfg, stop=stop, utcnow=clock.now, wait=lambda _: stop.request())
        self.assertEqual(len(self.inbox_rows()), 1)
        self.assertFalse(list(directory.iterdir()))

        stop = queue_watch.StopRequest()

        def report(event):
            events.append(event)
            if len([item for item in events if item["state"] == "discord_checked"]) == 3:
                stop.request()

        self.fake.before = lambda number, url: Response(503, {}, b"")
        capture.create(self.cfg, directory, url="https://example.org/local-while-offline")
        real_requests = len(self.fake.requests)
        with (
            patch.object(discord_api, "RELEASED", True),
            patch.object(discord_cli.credentials, "load", return_value=discord_api.Secret(TOKEN)),
            patch.object(discord_cli, "connect", side_effect=lambda token: self.client()),
            patch.object(discord_sync.random, "uniform", return_value=1.0),
        ):
            with discord_cli.lock(self.cfg):
                with self.assertRaises(LockBusy):
                    discord_cli.run_sync(self.cfg, 1)
                queue_watch.watch(self.cfg, exit_when_idle=True, on_event=events.append)
            result = queue_watch.watch(
                self.cfg,
                stop=stop,
                monotonic=clock.monotonic,
                utcnow=clock.now,
                wait=lambda seconds: (time.sleep(0.01), clock.wait(seconds)),
                on_event=report,
                max_runtime_seconds=100,
            )
            self.assertEqual(result["stop_reason"], "stop_requested")
            checks = [
                evt["discord"]["reason_code"] for evt in events if evt["state"] == "discord_checked"
            ]
            self.assertEqual(checks, ["discord_busy", "service_unavailable", "service_unavailable"])
            self.assertGreaterEqual(clock.monotonic(), queue_watch.DISCORD_POLL_SECONDS)
            self.fake.before = lambda number, url: None
            discord_cli.run_sync(self.cfg, 1)
        self.assertLessEqual(len(self.fake.requests) - real_requests, 3)
        self.assertEqual(self.rows("submitted"), [1001])
        self.assertEqual(len(self.inbox_rows()), 3)
        self.assertFalse(queue_watch.monitor_status(self.cfg.workspace)["active"])

    def test_monitor_delivers_simulated_attachments_across_bounded_passes(self):
        self.put(1001, "", (("guide.md", TEXT), ("image.png", IMAGE)))
        clock = Clock()
        with (
            patch.object(discord_api, "RELEASED", True),
            patch.object(discord_cli.credentials, "load", return_value=discord_api.Secret(TOKEN)),
            patch.object(discord_cli, "connect", side_effect=lambda token: self.client()),
            patch.object(discord_attachment, "disabled", self.cdn),
        ):
            for count in (1, 2):
                stop = queue_watch.StopRequest()

                def report(event):
                    if event["state"] == "discord_checked":
                        stop.request()

                result = queue_watch.watch(
                    self.cfg,
                    stop=stop,
                    utcnow=clock.now,
                    monotonic=clock.monotonic,
                    wait=lambda seconds: (time.sleep(0.01), clock.wait(seconds)),
                    on_event=report,
                    max_runtime_seconds=100,
                )
                self.assertEqual(result["stop_reason"], "stop_requested")
                self.assertEqual(len(self.downloads), count)
                self.assertEqual(len(self.inbox_rows()), count)
                clock.wait(queue_watch.DISCORD_POLL_SECONDS + 1)
        self.assertEqual(self.rows("submitted"), [1001])

    def test_slow_discord_pass_leaves_local_capture_responsive(self):
        directory = self.root / "captures"
        directory.mkdir()
        self.cfg = replace(self.cfg, capture=replace(self.cfg.capture, directory=directory))
        entered, release = Event(), Event()
        stop = queue_watch.StopRequest()

        def slow_response(number, url):
            entered.set()
            if not release.wait(5):
                return AssertionError("local capture waited for Discord")

        self.fake.before = slow_response
        self.put(1001, REF)
        submitted = False

        def wait(_seconds):
            nonlocal submitted
            if not submitted:
                self.assertTrue(entered.wait(5))
                capture.create(self.cfg, directory, url="https://example.org/local")
                submitted = True
            elif not list(directory.iterdir()):
                self.assertFalse(release.is_set())
                stop.request()
                release.set()

        with (
            patch.object(discord_api, "RELEASED", True),
            patch.object(discord_cli.credentials, "load", return_value=discord_api.Secret(TOKEN)),
            patch.object(discord_cli, "connect", side_effect=lambda token: self.client()),
        ):
            try:
                result = queue_watch.watch(self.cfg, stop=stop, wait=wait, max_runtime_seconds=10)
            finally:
                release.set()
        self.assertEqual(result["stop_reason"], "stop_requested")
        self.assertFalse(list(directory.iterdir()))
        self.assertFalse(queue_watch.monitor_status(self.cfg.workspace)["active"])

    def test_automatic_passes_drain_backlog_and_retry_a_file_amid_new_arrivals(self):
        (meta,) = self.put(1001, "", (("retry.md", TEXT),))
        old_url = meta["url"]
        self.answers[old_url] = Answer(status=403)
        with (
            patch.object(discord_api, "RELEASED", True),
            patch.object(discord_cli.credentials, "load", return_value=discord_api.Secret(TOKEN)),
            patch.object(discord_cli, "connect", side_effect=lambda token: self.client()),
            patch.object(discord_attachment, "disabled", self.cdn),
        ):
            first = discord_cli.run_sync(self.cfg, 1, automatic=True, clock=lambda: self.now)
            self.assertEqual((first["pages"], first["delivery"]["waiting"]), (1, 1))
            self.assertIn(1001, self.rows())
            # The next message read has a new signed URL and an optional header has disappeared.
            meta["url"] = old_url.replace("ex=123", "ex=789")
            del meta["content_type"]
            self.answers[meta["url"]] = TEXT
            self.fake.fill(139, first=1002)
            for _ in range(15):
                self.now += 30
                result = discord_cli.run_sync(self.cfg, 1, automatic=True, clock=lambda: self.now)
                self.assertLessEqual(sum(result["delivery"].values()), 10)
        self.assertIn(1001, self.rows("submitted"))
        self.assertEqual(len(self.rows("submitted")), 140)
        self.assertEqual(self.downloads, [old_url, meta["url"]])

    def test_api_bucket_cooldown_survives_a_failed_response(self):
        self.put(1001, REF)
        headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset-after": "120"}
        self.fake.before = lambda number, url: Response(503, headers, b"")
        with (
            patch.object(discord_api, "RELEASED", True),
            patch.object(discord_cli.credentials, "load", return_value=discord_api.Secret(TOKEN)),
            patch.object(discord_cli, "connect", side_effect=lambda token: self.client()),
        ):
            first = discord_cli.run_sync(self.cfg, 1, automatic=True, clock=lambda: self.now)
            self.assertEqual(first["reason_code"], "service_unavailable")
            requests = len(self.fake.requests)
            self.now += 30
            waiting = discord_cli.run_sync(self.cfg, 1, automatic=True, clock=lambda: self.now)
            self.assertEqual(waiting["reason_code"], "rate_limited")
            self.assertEqual(len(self.fake.requests), requests)
            self.now += 91
            self.fake.before = lambda number, url: None
            self.assertTrue(
                discord_cli.run_sync(self.cfg, 1, automatic=True, clock=lambda: self.now)[
                    "complete"
                ]
            )
        self.assertEqual(self.rows("submitted"), [1001])

    def test_exhausted_api_bucket_does_not_charge_unattempted_attachments(self):
        (meta,) = self.put(1001, "", (("retry.md", TEXT),))
        headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset-after": "120"}
        self.fake.before = lambda number, url: self.fake.answer(
            [self.fake.messages[1001], self.fake.messages[1000]], headers=headers
        )
        with (
            patch.object(discord_api, "RELEASED", True),
            patch.object(discord_cli.credentials, "load", return_value=discord_api.Secret(TOKEN)),
            patch.object(discord_cli, "connect", side_effect=lambda token: self.client()),
            patch.object(discord_attachment, "disabled", self.cdn),
        ):
            for _ in range(discord_delivery.MAX_ATTEMPTS + 1):
                result = discord_cli.run_sync(self.cfg, 1, automatic=True, clock=lambda: self.now)
                self.assertEqual(result["delivery"]["waiting"], 1)
                self.now += 121
            self.assertFalse(self.downloads)
            self.fake.before = lambda number, url: None
            discord_cli.run_sync(self.cfg, 1, automatic=True, clock=lambda: self.now)
        self.assertEqual(self.rows("submitted"), [1001])
        self.assertEqual(self.downloads, [meta["url"]])

    def test_credentials_and_signed_urls_stay_out_of_workspace_and_agent_view(self):
        webhook = "https://discord.com/api/webhooks/1000/synthetic-webhook-marker"
        self.put(1001, f"Synthetic {TOKEN} {webhook}", (("guide.md", TEXT),))
        self.put(1002, "", (("secret.txt", TOKEN.encode()),))
        self.sync()
        self.assertEqual(self.deliver()["failed"], 1)
        self.assertEqual(
            self.status()["delivery_problems"][0]["reason_codes"], ["attachment_credential"]
        )
        for path in self.cfg.workspace.rglob("*"):
            if path.is_file():
                raw = path.read_bytes()
                for value in (TOKEN, webhook, SIGNATURE):
                    self.assertNotIn(value.encode(), raw)
        (row,) = self.inbox_rows()
        with database(self.cfg.database, readonly=True) as conn:
            view = json.dumps(_submission(conn, row))
            source = json.loads(conn.execute("SELECT payload FROM sources").fetchone()[0])
        self.assertEqual(source["staged_file"]["name"], row["id"] + ".md")
        for value in (
            "discord_channel_id",
            "discord_message_id",
            "discord_attachment",
            "guide.md",
            "note",
        ):
            self.assertNotIn(value, view)
