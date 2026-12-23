"""A media failure must not touch the record of AI answers that were already saved."""

import json
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import scripted
from test_queue_worker import _cfg, _FakeClient, _synthesis_reply

from akb import connectivity, external_usage, inbox, queue_service, queue_worker, records, scheduler
from akb.config import Config
from akb.errors import ProcessingError, RequestError
from akb.intelligence.evidence import INSIGHT_SCHEMA, ROUTE_PROMPT, TOPIC_PROMPT
from akb.intelligence.providers import ProviderError
from akb.media import download, extract_path, media_command, media_tool
from akb.processing import MediaTools
from akb.storage import database

CAPTION = "Keep every menu animation under 300 milliseconds. The video shows the settings."
INSTAGRAM = "https://www.instagram.com/reel/CCCCCCCCCC{}/"
TIKTOK = "https://www.tiktok.com/@synthetic/video/730000000000000000{}"
PAST = "2020-01-01T00:00:00+00:00"
SAVED = ("external_relevance", "response_received", 0)
FAILED_MEDIA = ("media_acquisition", "failed", 0)


class Claude(_FakeClient):
    """Answer each kind of request. An exception in fail takes the place of that answer."""

    def __init__(self, **fail):
        super().__init__([])
        self.fail = fail
        self.asked = []

    def model_for(self, operation, *, vision=False):
        return "sonnet"

    def selected_for(self, operation="default"):
        return "claude-cli"

    def chat(self, prompt, payload, schema, **options):
        if schema == INSIGHT_SCHEMA:
            kind, answer = "insight", dict(scripted.EMPTY_INSIGHT)
        elif prompt == TOPIC_PROMPT:
            kind, answer = "topic", {"subject": "Menu animation timing", "topic": "UI design"}
        elif prompt == ROUTE_PROMPT:
            anchors = [{"evidence_id": "caption-1", "quote": CAPTION}]
            kind = "route"
            answer = {"decision": "insufficient", "visual_needed": False, "anchors": anchors}
        else:
            kind, answer = "synthesis", _synthesis_reply(CAPTION)
            answer["summary"][0]["evidence_id"] = "caption-1"
        self.asked.append(kind)
        if kind in self.fail:
            raise self.fail[kind]
        return answer


class Tools:
    """Stand in for yt-dlp, ffprobe and FFmpeg. Each can fail with its own message."""

    def __init__(self, **errors):
        self.errors = errors
        self.used = []

    def __call__(self, args, cwd=None, timeout=30):
        tool = args[0]
        self.used.append(tool)
        error = self.errors.get(tool.replace("-", ""))
        if isinstance(error, BaseException):
            raise error
        if error:
            return subprocess.CompletedProcess(args, 1, "", error)
        out = err = ""
        if tool == "yt-dlp":
            (cwd / "input.mp4").write_bytes(b"synthetic")
        elif tool == "ffprobe":
            out = '{"streams": [{"codec_type": "video"}]}'
        else:
            Path(args[-1].replace("%06d", "000000")).write_bytes(b"synthetic")
            err = "[Parsed_showinfo_2 @ 0] config in time_base: 1/1\n"
            err += "[Parsed_showinfo_2 @ 0] n:   0 pts:      0 pts_time:0\n"
        return subprocess.CompletedProcess(args, 0, out, err)


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        # A failed download may test the connection. Here every host answers unless a test differs.
        reach = patch.object(connectivity.Gate, "open", side_effect=lambda host: None)
        self.reach = reach.start()
        self.addCleanup(reach.stop)
        config = _cfg(Path(temp.name).resolve())
        self.config = replace(
            config,
            pace_seconds=0,
            visual_references=0,
            ocr=replace(config.ocr, enabled=False),
            intelligence=replace(config.intelligence, vision=False, scope=("UI design",)),
            providers=replace(
                config.providers,
                default="claude-cli",
                allow_external=True,
                allowed_external=("claude-cli",),
                allow_unattended_external=True,
                unattended_max_requests_per_day=100,
                unattended_max_failures_per_hour=3,
            ),
        )

    def video(self, url, priority=50):
        with database(self.config.database) as conn:
            job = inbox.submit_url(conn, self.config, url, priority=priority)["job"]
            with conn:
                row = conn.execute(
                    "SELECT payload FROM sources WHERE id = ?", (job["source_id"],)
                ).fetchone()
                post = {**json.loads(row[0]), "captions": [CAPTION], "captions_original": [CAPTION]}
                conn.execute(
                    "UPDATE sources SET payload = ? WHERE id = ?",
                    (json.dumps(post), job["source_id"]),
                )
        return job

    def run_queue(self, client, tools=None, *, job_id=None):
        """Run every ready job as the monitor does: one at a time, each with its own approval."""
        media = MediaTools("ffmpeg", "ffprobe", "yt-dlp", None, None)
        finished = []
        with (
            patch("akb.scheduler.provider_readiness", return_value={"available": True}),
            patch("akb.intelligence.pipeline.media_tools", return_value=media),
            patch("akb.intelligence.pipeline.release_models"),
            patch("akb.media.run", side_effect=tools or Tools()),
        ):
            while True:
                with database(self.config.database) as conn:
                    auth, _ = scheduler.build_unattended_workload_auth(conn, self.config)
                results = queue_worker.run_queue(
                    self.config,
                    limit=1,
                    job_id=job_id,
                    unattended=True,
                    workload_auth=auth,
                    client_factory=lambda *_: client,
                )["results"]
                finished += results
                if job_id or not results:
                    return finished

    def markers(self, job):
        with database(self.config.database, readonly=True) as conn:
            rows = conn.execute(
                "SELECT operation, status, quota_uncertain FROM job_dispatch_markers "
                "WHERE job_id = ? ORDER BY rowid",
                (job["id"],),
            )
            return [tuple(row) for row in rows]

    def job(self, job):
        with database(self.config.database, readonly=True) as conn:
            return queue_service.get_job(conn, job["id"])

    def health(self):
        with database(self.config.database, readonly=True) as conn:
            budget = scheduler.unattended_external_budget(conn, self.config)
            held = scheduler.active_cooldown_for(conn, "claude-cli", queue_worker.now())
            used = external_usage.allowance(conn, self.config)["used"]
        return used, budget["failures_last_hour"], bool(held)

    def due(self, job):
        with database(self.config.database) as conn, conn:
            conn.execute(
                "UPDATE processing_jobs SET eligible_at = ? WHERE id = ?", (PAST, job["id"])
            )


class SavedAnswerTests(Case):
    def test_a_media_failure_keeps_saved_answers_and_a_retry_reuses_them(self):
        failures = {
            "download_failed": Tools(ytdlp="ERROR: [x] 1: something new"),
            "frame_extraction_failed": Tools(ffmpeg="moov atom not found"),
            "media_probe_failed": Tools(ffprobe="Invalid data found when processing input"),
        }
        used = 0
        for number, (code, tools) in enumerate(failures.items()):
            for address in (INSTAGRAM, TIKTOK):
                with self.subTest(failure=code, address=address):
                    job = self.video(address.format(number + 1))
                    client = Claude()
                    result = self.run_queue(client, tools)[0]
                    used += 2
                    self.assertEqual(client.asked, ["topic", "route"])
                    self.assertEqual(
                        (result["job"]["state"], result["job"]["last_error_code"]),
                        ("failed", code),
                    )
                    self.assertEqual(result["job"]["blocked_reason"], "")
                    self.assertIn("exit code 1", result["job"]["last_error_summary"])
                    self.assertEqual(self.markers(job), [SAVED, SAVED, FAILED_MEDIA])
                    self.assertEqual(self.health(), (used, 0, False))

                    # A failed job never runs again by itself. The owner's retry needs no
                    # reconciliation, and it asks only what is not answered yet.
                    self.assertEqual(self.run_queue(Claude()), [])
                    with database(self.config.database) as conn:
                        queue_service.retry_job(conn, job["id"])
                    client = Claude()
                    result = self.run_queue(client)[0]
                    used += len(client.asked)
                    self.assertEqual(client.asked, ["synthesis", "insight"])
                    self.assertEqual(result["job"]["state"], "completed")
                    self.assertEqual(self.health(), (used, 0, False))
                    record = records.current_record(records.job_path(self.config, job["source_id"]))
                    self.assertEqual(record["status"], "complete")
                    # The earlier failure stays in the history.
                    self.assertEqual(self.markers(job)[:3], [SAVED, SAVED, FAILED_MEDIA])

    def test_many_media_failures_do_not_stop_other_sources(self):
        jobs = [self.video(a.format(n), 90) for n in (1, 2) for a in (INSTAGRAM, TIKTOK)]
        with database(self.config.database) as conn:
            text = inbox.submit_text(conn, self.config, CAPTION, priority=10)["job"]
        tools = Tools(ytdlp="ERROR: [x] 1: something new")
        results = self.run_queue(Claude(), tools)
        self.assertEqual([r["job"]["state"] for r in results], ["failed"] * 4 + ["completed"])
        self.assertEqual(results[-1]["job"]["id"], text["id"])
        self.assertEqual(tools.used, ["yt-dlp"] * 4)
        for job in jobs:
            self.assertEqual(self.markers(job), [SAVED, SAVED, FAILED_MEDIA])
        self.assertEqual(self.health()[1:], (0, False))

    def test_unavailable_posts_finish_without_another_attempt(self):
        for number, (address, message, flag) in enumerate(
            (
                (INSTAGRAM, "ERROR: HTTP Error 404: Not Found", "access_unavailable"),
                (
                    TIKTOK,
                    "ERROR: You do not have permission to view this post. "
                    "Log into an account that has access",
                    "download_auth_required",
                ),
            ),
            1,
        ):
            with self.subTest(flag=flag):
                job = self.video(address.format(number))
                result = self.run_queue(Claude(), Tools(ytdlp=message))[0]
                self.assertEqual(result["job"]["state"], "completed")
                record = records.current_record(records.job_path(self.config, job["source_id"]))
                self.assertIn(flag, record["review_flags"])
                self.assertNotEqual(record["status"], "complete")
                self.assertIn(FAILED_MEDIA, self.markers(job))
                self.assertEqual(self.run_queue(Claude()), [])
                metrics = records.job_path(self.config, job["source_id"]) / "metrics.json"
                stages = json.loads(metrics.read_text("utf-8"))["attempts"][-1]["stages"]
                media = next(s for s in stages if s["stage"] == "media evidence")
                self.assertEqual(media["error"], flag)
                self.assertIn("exit code 1", media["detail"])
        self.assertEqual(self.health()[1:], (0, False))

    def test_a_temporary_failure_stops_after_its_attempts(self):
        job = self.video(TIKTOK.format(1))
        client = Claude()
        tools = Tools(ytdlp="ERROR: Connection reset by peer")
        states = []
        for _ in range(5):
            self.due(job)
            states += [r["job"]["state"] for r in self.run_queue(client, tools)]
        self.assertEqual(states, ["retry_wait", "retry_wait", "failed"])
        self.assertEqual(client.asked, ["topic", "route"])
        self.assertEqual(self.health(), (2, 0, False))

    def test_the_shared_pause_does_not_use_up_attempts(self):
        job, other = self.video(TIKTOK.format(1), 90), self.video(INSTAGRAM.format(1), 80)
        tools = Tools(ytdlp="ERROR: HTTP Error 429: Too Many Requests")
        self.run_queue(Claude(), tools)
        self.assertEqual(tools.used, ["yt-dlp"])
        self.assertEqual(self.job(job)["last_error_code"], "rate_limited")
        for _ in range(4):
            self.due(other)
            self.run_queue(Claude(), tools, job_id=other["id"])
            waiting = self.job(other)
            self.assertEqual(
                (waiting["state"], waiting["last_error_code"]), ("retry_wait", "request_cooldown")
            )
        self.assertEqual(tools.used, ["yt-dlp"])
        self.assertEqual(self.health(), (4, 0, False))


class UncertainOutcomeTests(Case):
    def blocked(self, job, reason="external_outcome_uncertain"):
        found = self.job(job)
        self.assertEqual((found["state"], found["blocked_reason"]), ("blocked", reason))
        with database(self.config.database) as conn, self.assertRaises(RequestError) as caught:
            queue_service.retry_job(conn, job["id"])
        self.assertEqual(caught.exception.code, "reconciliation_required")

    def test_only_the_request_without_an_answer_needs_reconciliation(self):
        job = self.video(INSTAGRAM.format(1))
        self.run_queue(Claude(route=ProviderError("No answer.", "timeout", provider="claude-cli")))
        self.blocked(job)
        self.assertEqual(self.markers(job), [SAVED, ("external_relevance", "uncertain", 1)])
        self.assertEqual(self.health()[:2], (2, 1))
        with database(self.config.database) as conn:
            queue_service.reconcile_job(conn, job["id"], confirm_stopped=True)
            self.assertFalse(queue_service.has_unresolved_dispatch(conn, job["id"]))
        self.assertEqual(self.markers(job)[1], ("external_relevance", "uncertain", 0))

    def test_an_answer_that_was_not_saved_stays_uncertain(self):
        job = self.video(TIKTOK.format(1))

        def save(path, value):
            if path.name == "topic.json":
                raise OSError("The answer could not be written.")
            records.save_record(path, value)

        with patch("akb.intelligence.pipeline.save_record", side_effect=save):
            self.run_queue(Claude())
        self.blocked(job)
        self.assertEqual(self.markers(job), [("external_relevance", "uncertain", 1)])

    def test_an_unfinished_download_is_held_without_blaming_the_provider(self):
        job = self.video(TIKTOK.format(1))
        self.run_queue(Claude(), Tools(ytdlp=subprocess.TimeoutExpired("yt-dlp", 300)))
        self.blocked(job)
        self.assertEqual(self.markers(job), [SAVED, SAVED, ("media_acquisition", "uncertain", 1)])
        self.assertEqual(self.health(), (2, 0, False))

    def test_provider_failures_still_hold_the_provider(self):
        first, second = self.video(TIKTOK.format(1), 90), self.video(INSTAGRAM.format(1), 80)
        limited = ProviderError("Limit.", "rate_limited", provider="claude-cli")
        self.run_queue(Claude(topic=limited))
        self.assertEqual(self.markers(first), [("external_relevance", "failed", 0)])
        self.assertEqual(self.markers(second), [])
        self.assertEqual(self.health(), (1, 1, True))

    def test_an_unanswered_request_holds_the_provider_for_every_source(self):
        jobs = [self.video(TIKTOK.format(n)) for n in range(1, 4)]
        client = Claude(topic=ProviderError("No answer.", "timeout", provider="claude-cli"))
        for _ in range(3):
            self.run_queue(client)
        self.assertEqual(client.asked, ["topic"])
        self.assertEqual(self.health(), (1, 1, True))
        states = [self.job(job)["state"] for job in jobs]
        self.assertEqual(sorted(states), ["blocked", "queued", "queued"])


class DiagnosticTests(unittest.TestCase):
    def failure(self, message, code=1):
        done = subprocess.CompletedProcess([], code, "", message)
        with (
            patch("akb.media.run", return_value=done),
            self.assertRaises(ProcessingError) as caught,
        ):
            download(
                "yt-dlp", "ffmpeg", "https://www.tiktok.com/@a/video/7300000000000000001", Path()
            )
        return caught.exception

    def test_known_reasons_are_told_apart(self):
        for message, code, said in (
            ("ERROR: You do not have permission to view this post. Log into an account that has "
             "access", "download_auth_required", "not public"),
            ("ERROR: This content is only available for registered users who follow this account",
             "download_auth_required", "only followers"),
            ("ERROR: TikTok is requiring login for access to this content",
             "download_auth_required", "asked for sign-in"),
            ("ERROR: Video not available, status code 10231", "access_unavailable",
             "site status 10231"),
            ("ERROR: This post isn't available", "access_unavailable", "no recognized reason"),
            ("ERROR: HTTP Error 404: Not Found", "access_unavailable", "HTTP 404"),
            ("ERROR: HTTP Error 429: Too Many Requests", "rate_limited", "HTTP 429"),
            ("ERROR: There is no video in this post", "video_missing", "no video"),
            ("ERROR: Requested format is not available", "download_failed", "no usable video"),
            # yt-dlp does not say why these happen, so AKB does not either.
            ("ERROR: Instagram sent an empty media response. Check if this post is accessible",
             "download_failed", "empty media response"),
            ("ERROR: Your IP address is blocked from accessing this post", "download_failed",
             "network address"),
            ("ERROR: Something new", "download_failed", "no recognized reason"),
        ):  # fmt: skip
            with self.subTest(message=message):
                error = self.failure(message)
                self.assertEqual(error.code, code)
                self.assertIn(said, str(error))

    def test_a_diagnostic_never_repeats_tool_output(self):
        secret = "sessionid=abc123 https://cdn.example/v?token=t0k3n C:\\Users\\Ada @ada.designs"
        for message in (secret, f"WARNING: private\nERROR: {secret}: HTTP Error 403: {secret}"):
            text = str(self.failure(message))
            for part in ("abc123", "cdn.example", "t0k3n", "Ada", "ada.designs", "private"):
                self.assertNotIn(part, text)

    def test_ffmpeg_failures_are_told_apart(self):
        for result, said in (
            (subprocess.CompletedProcess([], 183, "", "x: moov atom not found"), "incomplete"),
            (subprocess.CompletedProcess([], 8, "", "/home/ada: odd"), "no recognized reason"),
            (subprocess.CompletedProcess([], 1, "", "No space left on device"), "disk is full"),
            (subprocess.TimeoutExpired("ffmpeg", 300), "within 300 seconds"),
            (OSError("C:\\Users\\Ada"), "could not be started"),
        ):
            with (
                self.subTest(said=said),
                patch("akb.media.run", side_effect=[result]),
                self.assertRaises(ProcessingError) as caught,
            ):
                media_command(["ffmpeg"], Path(), "frame_extraction_failed")
            self.assertEqual(caught.exception.code, "frame_extraction_failed")
            self.assertIn(said, str(caught.exception))
            self.assertNotIn("ada", str(caught.exception).lower())

    def frames(self, *results):
        """Run the extraction with scripted answers and return its result and FFmpeg filters."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name)
        (folder / "input.mp4").write_bytes(b"original")
        (folder / "assets").mkdir()
        filters, answers = [], list(results)

        def tool(args, cwd=None, timeout=30):
            if args[0] == "ffprobe":
                streams = json.dumps({"streams": [{"codec_type": "video"}]})
                return subprocess.CompletedProcess([], 0, streams, "")
            filters.append(args[args.index("-vf") + 1])
            left = list((folder / "assets/frames").iterdir())
            self.assertEqual(left, [], "a second try starts without partial frames")
            (folder / "assets/frames/frame_000000.png").write_bytes(b"png")
            code, text = answers.pop(0)
            return subprocess.CompletedProcess([], code, "", text)

        with patch("akb.media.run", side_effect=tool):
            try:
                outcome = extract_path(
                    "ffmpeg",
                    "ffprobe",
                    folder / "input.mp4",
                    folder / "assets",
                    Config(folder),
                    None,
                )
            except ProcessingError as error:
                outcome = error
        self.assertEqual((folder / "input.mp4").read_bytes(), b"original")
        return outcome, filters

    def test_a_reserved_color_value_is_replaced_once_and_recorded(self):
        good = (
            0,
            "[Parsed_showinfo_2 @ 0] config in time_base: 1/1, frame_rate: 1/1\n"
            "[Parsed_showinfo_2 @ 0] n:   0 pts:      0 pts_time:0 \n",
        )

        def refused(primaries, transfer):
            return (
                4294967167,
                "[swscaler @ 0] Unsupported input (Error number -129 occurred): fmt:yuv420p "
                f"csp:bt709 prim:{primaries} trc:{transfer} -> fmt:rgb24 csp:gbr "
                f"prim:{primaries} trc:{transfer}\n",
            )

        outcome, filters = self.frames(good)
        self.assertNotIn("reserved_color_replaced", outcome)
        self.assertEqual(len(filters), 1)
        self.assertNotIn("setparams", filters[0])
        for primaries, transfer, names in (
            ("reserved", "bt709", ["color_primaries"]),
            ("bt709", "reserved", ["color_trc"]),
            ("reserved", "reserved", ["color_primaries", "color_trc"]),
        ):
            with self.subTest(names=names):
                outcome, filters = self.frames(refused(primaries, transfer), good)
                self.assertEqual(outcome["reserved_color_replaced"], names)
                options = ":".join(f"{name}=unknown" for name in names)
                self.assertEqual(filters[1], f"setparams={options},{filters[0]}")
        # A second refusal ends the attempt, and other reasons never lead to a second try.
        outcome, filters = self.frames(refused("reserved", "bt709"), refused("reserved", "bt709"))
        self.assertEqual((outcome.code, outcome.retryable), ("frame_extraction_failed", False))
        self.assertIn("reserved color value", str(outcome))
        self.assertEqual(len(filters), 2)
        for other in (refused("bt2020", "smpte2084"), (1, "moov atom not found")):
            outcome, filters = self.frames(other)
            self.assertEqual((outcome.code, len(filters)), ("frame_extraction_failed", 1))

    def test_a_missing_decoder_is_named(self):
        done = subprocess.CompletedProcess([], 1, "", "Decoder av1 (codec av1) not found")
        with patch("akb.media.run", return_value=done), self.assertRaises(ProcessingError) as c:
            media_tool("ffprobe", ["ffprobe"], Path(), "media_probe_failed", 30)
        self.assertIn("no decoder for this format", str(c.exception))


if __name__ == "__main__":
    unittest.main()
