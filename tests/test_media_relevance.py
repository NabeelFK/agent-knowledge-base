"""Relevance and evidence rules for videos whose caption does not say enough."""

import json
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import scripted
from test_intelligence import TOPIC, synthesis_response

from akb import acquisition, cli, collections, ingestion, queue_service, records, scheduler
from akb.config import Config, IntelligenceConfig, ProvidersConfig
from akb.errors import AKBError
from akb.importers.instagram import parse_export
from akb.intelligence.evidence import (
    INSIGHT_SCHEMA,
    OFF_TOPIC,
    VISION_SCHEMA,
    Evidence,
    shares_subject,
    statement,
)
from akb.intelligence.ocr import Frame
from akb.intelligence.pipeline import numbered_screen_list, observation_source, run_source
from akb.intelligence.providers import ProviderRouter
from akb.intelligence.spans import narrated_list
from akb.paths import source_platform, supported_video
from akb.storage import database, save_import

FIXTURES = Path(__file__).parent / "fixtures"
SPEECH = "Keep every menu animation under 300 milliseconds so the interface feels responsive."
VAGUE = "You need to see this one, trust me on it."
UNCLEAR = {"subject": "Unclear", "topic": OFF_TOPIC}
GARDEN = {"subject": "Watering tomatoes", "topic": OFF_TOPIC}


def routed(decision, caption, *, visual=False):
    anchors = [{"evidence_id": "caption-1", "quote": caption}]
    return {"decision": decision, "visual_needed": visual, "anchors": anchors}


class LocalClient:
    """A local model that answers the topic, route, synthesis and vision requests from a list."""

    def __init__(self, answers, seen=("A menu slides open in the interface.",)):
        self.reply = scripted.replies(answers)
        self.seen = seen
        self.checked = {}
        self.requests = []

    def check(self, model, *, vision=False, operation="default"):
        self.checked[model] = {"name": model, "digest": "a" * 64}
        return self.checked[model]

    def chat(self, prompt, payload, schema, **options):
        if schema == VISION_SCHEMA:
            self.requests.append("vision")
            return {"observations": list(self.seen)}
        self.requests.append("insight" if schema == INSIGHT_SCHEMA else "text")
        return self.reply(prompt, payload, schema)


class Case(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.config = Config(
            self.root / "workspace",
            intelligence=IntelligenceConfig(
                scope=("software development", "UI design"), vision=False
            ),
        )
        imported = parse_export(FIXTURES / "instagram-posts.json")
        self.post = next(post for post in imported.posts if post["kind"] == "reel")
        with database(self.config.database) as conn:
            save_import(conn, imported)
        self.speech = SPEECH
        self.frames = []

    def captioned(self, *captions):
        return {**self.post, "captions_original": list(captions), "captions": list(captions)}

    def media_evidence(self, config, client, timings, folder, evidence, flags, stored=None):
        if self.speech:
            evidence.append(Evidence("speech-group-1", "speech_group", self.speech))
        index = [{"id": frame.id, "seconds": frame.seconds} for frame in self.frames]
        return None, self.frames, index, None

    def run_post(self, post, client, *, offline=False, config=None):
        def obtain(*args, **options):
            if options["offline"]:
                return None
            folder = records.job_path(config or self.config, post["id"]) / "media"
            folder.mkdir(parents=True, exist_ok=True)
            return folder

        with (
            database(self.config.database) as conn,
            patch("akb.intelligence.pipeline.obtain_media", side_effect=obtain) as self.obtain,
            patch("akb.intelligence.pipeline.media_evidence", side_effect=self.media_evidence),
            patch("akb.intelligence.pipeline.picture_changes", return_value=None),
            patch("akb.intelligence.pipeline.keep_visuals", return_value=[]),
        ):
            return run_source(
                conn, config or self.config, post, client, offline=offline, progress=lambda _: None
            )

    def quote(self, evidence="speech-group-1", text=SPEECH):
        return synthesis_response(recommendations=[{"evidence_id": evidence, "quote": text}])


class UncertainCaptionTests(Case):
    def test_the_video_decides_when_the_caption_cannot(self):
        for name, captions, first in (
            ("vague", (VAGUE,), [UNCLEAR]),
            ("missing", (), []),
        ):
            with self.subTest(caption=name):
                config = replace(self.config, workspace=self.root / name)
                client = LocalClient([*first, TOPIC, self.quote()])
                record = self.run_post(self.captioned(*captions), client, config=config)
                self.obtain.assert_called_once()
                self.assertEqual(record["status"], "complete")
                self.assertEqual(record["routing"]["topic"], "UI design")
                self.assertNotIn("relevance_override", record)

    def test_an_interrupted_run_repeats_no_question(self):
        post = self.captioned(VAGUE)
        self.run_post(post, LocalClient([UNCLEAR, TOPIC, self.quote()]))
        (records.job_path(self.config, post["id"]) / "knowledge.json").unlink()
        idle = LocalClient([])
        self.assertEqual(self.run_post(post, idle)["status"], "complete")
        self.assertEqual(idle.requests, [])

    def test_an_irrelevant_video_keeps_its_assessment_and_yields_no_knowledge(self):
        self.speech = "Water the tomatoes every morning and prune the lower leaves once a week."
        client = LocalClient([UNCLEAR, GARDEN])
        record = self.run_post(self.captioned(VAGUE), client)
        self.assertEqual(record["status"], "irrelevant")
        self.assertEqual(record["source_id"], self.post["id"])
        self.assertIn("relevance_assessment", record)
        self.assertFalse(record["knowledge"].get("synthesis"))
        self.assertFalse(record["knowledge"]["recommendations"])
        self.assertEqual(client.requests, ["text", "text"])

    def test_a_video_that_settles_nothing_waits_for_the_reader(self):
        record = self.run_post(self.captioned(VAGUE), LocalClient([UNCLEAR, UNCLEAR]))
        self.assertEqual(record["status"], "needs_review")
        self.assertIn("media_relevance_unconfirmed", record["review_flags"])

    def test_frames_are_described_only_when_the_text_stays_unclear(self):
        picture = self.root / "frame.png"
        picture.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 32)
        self.frames = [Frame("frame-000001", 1.0, picture)]
        self.speech = ""
        config = replace(self.config, intelligence=replace(self.config.intelligence, vision=True))
        client = LocalClient([TOPIC, synthesis_response()])
        with patch("akb.intelligence.pipeline.technical_frames", return_value=self.frames):
            record = self.run_post(self.captioned(), client, config=config)
        self.assertEqual(client.requests.count("vision"), 1)
        self.assertEqual(record["routing"]["topic"], "UI design")
        self.assertEqual(len(record["visual_observations"]), 1)
        # A description of a picture is no quote, so it cannot complete the record.
        self.assertEqual(record["status"], "incomplete")

    def test_without_permission_the_source_waits_and_can_be_recovered(self):
        post = self.captioned(VAGUE)
        record = self.run_post(post, LocalClient([UNCLEAR]), offline=True)
        self.assertEqual(record["status"], "needs_review")
        self.assertIn("media_download_not_permitted", record["review_flags"])
        self.assertTrue(acquisition.recoverable(self.config, post, record))

    def test_an_irrelevant_caption_or_an_outage_never_downloads(self):
        gardening = "Water the tomatoes every morning and prune the lower leaves once a week."
        for name, answer, status in (
            ("irrelevant", GARDEN, "irrelevant"),
            ("outage", AKBError("synthetic timeout"), "incomplete"),
        ):
            with self.subTest(case=name):
                config = replace(self.config, workspace=self.root / name)
                record = self.run_post(
                    self.captioned(gardening), LocalClient([answer]), config=config
                )
                self.obtain.assert_not_called()
                self.assertEqual(record["status"], status)


class SufficiencyTests(Case):
    TEASER = "This menu animation guide changes how your interface design feels. Save it."
    CLAIM = scripted.insight(
        title="Menu animation timing",
        takeaways=[{"text": "Menu animation changes interface design.", "evidence": ["caption-1"]}],
    )

    def test_takeaways_alone_never_complete_a_record(self):
        client = LocalClient(
            [TOPIC, routed("sufficient", self.TEASER), synthesis_response(), self.CLAIM]
        )
        record = self.run_post(self.captioned(self.TEASER), client, offline=True)
        self.assertEqual(record["status"], "incomplete")
        self.assertIn("no_sufficient_grounded_knowledge", record["review_flags"])
        self.assertIn("media_download_not_permitted", record["review_flags"])
        self.assertNotIn("synthesis", record["knowledge"])

    def test_the_video_supplies_what_the_caption_only_announces(self):
        post = self.captioned(self.TEASER)
        client = LocalClient(
            [TOPIC, routed("sufficient", self.TEASER), synthesis_response(), self.quote()]
        )
        record = self.run_post(post, client)
        self.obtain.assert_called_once()
        self.assertEqual(record["status"], "complete")
        self.assertEqual(record["routing"]["rule"], "caption_without_grounded_detail")
        # Both answers were kept, so another run asks nothing.
        (records.job_path(self.config, post["id"]) / "knowledge.json").unlink()
        idle = LocalClient([])
        self.assertEqual(self.run_post(post, idle)["status"], "complete")
        self.assertEqual(idle.requests, [])

    def test_a_video_without_quotable_content_stays_incomplete(self):
        client = LocalClient(
            [
                TOPIC,
                routed("sufficient", self.TEASER),
                synthesis_response(),
                synthesis_response(),
                self.CLAIM,
            ]
        )
        record = self.run_post(self.captioned(self.TEASER), client)
        self.assertEqual(record["status"], "incomplete")
        self.assertIn("no_sufficient_grounded_knowledge", record["review_flags"])

    def test_a_statement_foreign_to_its_citation_becomes_a_suggestion(self):
        written = scripted.insight(
            title="Menu animation timing",
            takeaways=[
                {
                    "text": "Menu animations stay under 300 milliseconds.",
                    "evidence": ["speech-group-1"],
                },
                {
                    "text": "Choose generous vertical rhythm, larger headings and neutral palettes.",
                    "evidence": ["speech-group-1"],
                },
            ],
        )
        client = LocalClient([UNCLEAR, TOPIC, self.quote(), written])
        found = self.run_post(self.captioned(VAGUE), client)["knowledge"]["synthesis"]
        self.assertEqual([item["basis"] for item in found["takeaways"]], ["source"])
        self.assertIn("vertical rhythm", found["suggestions"][0]["text"])
        self.assertEqual(found["suggestions"][0]["basis"], "inferred")

    def test_the_comparison_skips_evidence_in_another_language(self):
        claim = "Choose generous vertical rhythm, larger headings and neutral palettes."
        self.assertFalse(shares_subject(claim, SPEECH))
        self.assertTrue(shares_subject(claim, "Синтетический текст об отступах и заголовках."))


class ClaudeVisionTests(Case):
    """Drive the real router and Claude provider. Only the client process is replaced."""

    CAPTION = "Menu animation timing for interface design."

    def setUp(self):
        super().setUp()
        picture = self.root / "frame.png"
        picture.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 32)
        self.frames = [Frame("frame-000001", 1.0, picture)]
        self.config = replace(
            self.config,
            intelligence=replace(self.config.intelligence, vision=True),
            providers=ProvidersConfig(
                default="claude-cli",
                allow_external=True,
                allowed_external=("claude-cli",),
                allow_external_images=True,
            ),
        )
        self.asked = []

    def process(self, command, **options):
        sent = " ".join(map(str, command)) + str(options.get("stdin_text", ""))
        if "observations" in sent and "base64" in sent:
            kind, answer = "vision", {"observations": ["A menu slides open."]}
        elif "takeaways" in sent:
            kind, answer = "insight", scripted.insight()
        elif '"anchors"' in sent or '\\"anchors\\"' in sent:
            kind, answer = "route", routed("insufficient", self.CAPTION, visual=True)
        elif "recommendations" in sent:
            kind, answer = "synthesis", self.quote()
        else:
            kind, answer = "topic", TOPIC
        self.asked.append(kind)
        result = {"type": "result", "structured_output": answer, "usage": {}}
        return 0, json.dumps(result), ""

    def extract(self):
        with (
            patch("shutil.which", return_value="claude"),
            patch(
                "akb.intelligence.providers.detect_installed_version",
                return_value="2.1.347 (Claude Code)",
            ),
            patch("akb.intelligence.providers._run_bounded_subprocess", side_effect=self.process),
            patch("akb.intelligence.pipeline.technical_frames", return_value=self.frames),
        ):
            return self.run_post(
                self.captioned(self.CAPTION),
                ProviderRouter(self.config),
            )

    def interrupted(self):
        """Leave the saved answers of a run that ended before it stored its result."""
        (records.job_path(self.config, self.post["id"]) / "knowledge.json").unlink()
        self.asked.clear()

    def test_an_answer_without_a_model_digest_completes_and_is_reused(self):
        record = self.extract()
        self.assertEqual(record["status"], "complete")
        observation = record["visual_observations"][0]
        self.assertEqual(observation["text"], "A menu slides open.")
        self.assertIsNone(observation["model_digest"])
        origin = next(item for item in record["providers"] if item["operation"] == "vision")
        self.assertEqual(observation["provider"], "claude-cli")
        self.assertEqual(observation["model"], origin["model"])
        self.assertNotEqual(observation["model"], self.config.ollama.model)
        self.assertEqual(record["ollama_models"], [])
        self.assertEqual(self.asked.count("vision"), 1)
        self.interrupted()
        self.assertEqual(self.extract()["status"], "complete")
        self.assertEqual(self.asked, [])

    def test_a_changed_or_foreign_saved_answer_is_not_reused(self):
        self.extract()
        path = next(records.job_path(self.config, self.post["id"]).glob("vision-*.json"))
        saved = json.loads(path.read_text(encoding="utf-8"))
        foreign = [{"provider": "gemini-api", "model": "synthetic"}]
        for change in ({"data": {"observations": "not a list"}}, {"provenance": foreign}):
            with self.subTest(change=list(change)):
                path.write_text(json.dumps({**saved, **change}), encoding="utf-8")
                self.interrupted()
                self.extract()
                self.assertEqual(self.asked, ["vision"])

    def test_a_local_answer_keeps_its_model_digest(self):
        client = LocalClient(
            [TOPIC, routed("insufficient", self.CAPTION, visual=True), self.quote()]
        )
        config = replace(self.config, providers=ProvidersConfig())
        with patch("akb.intelligence.pipeline.technical_frames", return_value=self.frames):
            record = self.run_post(self.captioned(self.CAPTION), client, config=config)
        observation = record["visual_observations"][0]
        self.assertEqual(observation["model_digest"], "a" * 64)
        self.assertEqual(observation["provider"], "ollama")
        self.assertEqual(observation["model"], config.ollama.model)
        self.assertTrue(record["ollama_models"])

    def test_the_model_that_answered_is_named_after_a_fallback(self):
        local = {"name": "local", "digest": "b" * 64}
        external = {"name": "local", "provider": "claude-cli", "locality": "external"}
        claude = {"provider": "claude-cli", "model": "sonnet-x"}
        ollama = {"provider": "ollama", "model": "local", "fallback_from": "claude-cli"}
        for origins, info, expected in (
            ([claude], external, ("claude-cli", "sonnet-x", None)),
            ([ollama], external, ("ollama", "local", None)),
            ([], external, ("claude-cli", None, None)),
            ([], local, ("ollama", "local", "b" * 64)),
        ):
            with self.subTest(origins=origins):
                found = observation_source(origins, info, "local")
                self.assertEqual(tuple(found.values()), expected)

    def test_an_earlier_record_is_corrected_on_reading_only(self):
        wrong = {"text": "A menu.", "frame_id": "f", "model": "local", "model_digest": None}
        claude = {"operation": "vision", "provider": "claude-cli", "model": "sonnet-x"}
        ollama = {"operation": "vision", "provider": "ollama", "model": "local"}
        for origins, expected in (
            ([claude], ("claude-cli", "sonnet-x")),
            ([ollama], ("ollama", "local")),
            ([claude, ollama], (None, None)),
        ):
            with self.subTest(origins=origins):
                record = {"visual_observations": [dict(wrong)], "providers": origins}
                (found,) = records.attributed(record)
                self.assertEqual((found["provider"], found["model"]), expected)
                self.assertEqual(record["visual_observations"], [wrong])
        # A record from before provenance was stored keeps what it says.
        self.assertEqual(records.attributed({"visual_observations": [wrong]}), [wrong])


class ListEvidenceTests(Case):
    """Lists count when the source holds them, and only then."""

    SPOKEN = (
        "Navigation bars, tab bars, safe areas, touch targets, dark mode, haptic feedback, "
        "dynamic type, empty states,"
    )

    def test_a_narrated_list_completes_a_record(self):
        self.speech = self.SPOKEN
        client = LocalClient([UNCLEAR, TOPIC, self.quote(text=self.SPOKEN)])
        record = self.run_post(self.captioned(VAGUE), client)
        self.assertEqual(record["status"], "complete")
        self.assertEqual(record["knowledge"]["recommendations"][0]["quote"], self.SPOKEN)

    def test_an_altered_or_generated_list_does_not(self):
        self.speech = self.SPOKEN
        invented = self.SPOKEN.replace("dark mode", "widget gallery")
        client = LocalClient([UNCLEAR, TOPIC, *[self.quote(text=invented)] * 3])
        record = self.run_post(self.captioned(VAGUE), client)
        self.assertEqual(record["status"], "incomplete")

    def test_what_counts_as_a_narrated_list(self):
        for text, expected in (
            (self.SPOKEN, True),
            ("Spacing, contrast, hierarchy, alignment, and rhythm.", True),
            ("Spacing, contrast, hierarchy,", False),
            ("Spacing, spacing, spacing, contrast, contrast, spacing,", False),
            ("Okay, so, this is it, you know, it works, really,", False),
            ("First I open the menu, then we tap it, and so on, it moves, that is all,", False),
        ):
            with self.subTest(text=text):
                self.assertEqual(narrated_list(text, 0, len(text)), expected)
        self.assertFalse(narrated_list(self.SPOKEN, 4, len(self.SPOKEN)))

    def test_a_caption_of_keywords_is_not_a_narrated_list(self):
        for key, accepted in (("speech-group-1", True), ("caption-1", False)):
            found, problem = statement(
                "recommendations", key, 0, len(self.SPOKEN), {key: self.SPOKEN}
            )
            self.assertEqual(found is not None, accepted)
            self.assertEqual(problem, None if accepted else "partial_statement_omitted")

    def screen(self, lines, frames=("f1", "f2")):
        rows = [(frame, line) for frame in frames for line in lines]
        return numbered_screen_list(
            [
                Evidence(f"ocr-{n}", "ocr", line, frame_id=frame, seconds=1.0)
                for n, (frame, line) in enumerate(rows, 1)
            ]
        )

    def test_a_numbered_screen_list_needs_an_unbroken_repeated_run(self):
        names = ("Safe areas", "Touch targets", "Dark mode", "Haptic feedback", "Empty states")
        lines = [f"{number}. {name}" for number, name in enumerate(names, 1)]
        self.assertEqual([item["quote"] for item in self.screen(lines)], lines)
        self.assertEqual(self.screen(lines, frames=("f1",)), [])
        self.assertEqual(self.screen(lines[1:]), [])
        self.assertEqual(self.screen([*lines[:2], *lines[3:]]), [])
        self.assertEqual(self.screen(list(names)), [])
        self.assertEqual(self.screen([f"{number}. Safe areas" for number in range(1, 7)]), [])


class PlatformTests(Case):
    def test_a_new_import_names_its_platform_and_an_old_one_is_recognized(self):
        self.assertEqual(self.post["platform"], "instagram")
        old = {key: value for key, value in self.post.items() if key != "platform"}
        self.assertEqual(source_platform(old), "instagram")
        self.assertTrue(supported_video(old))

    def test_nothing_else_is_taken_for_instagram(self):
        old = {key: value for key, value in self.post.items() if key != "platform"}
        for change in (
            {"id": "web-0123456789abcdef"},
            {"id": "instagram-00"},
            {"shortcode": None},
            {"shortcode": "Another01"},
        ):
            with self.subTest(change=change):
                self.assertIsNone(source_platform({**old, **change}))
                self.assertFalse(supported_video({**old, **change}))

    def test_old_captionless_imports_reach_media_acquisition(self):
        old = {key: value for key, value in self.captioned().items() if key != "platform"}
        with database(self.config.database) as conn, conn:
            conn.execute(
                "UPDATE sources SET payload = ? WHERE id = ?", (json.dumps(old), old["id"])
            )
        with database(self.config.database) as conn:
            tiktok = ingestion.register_url(
                conn, "https://www.tiktok.com/@synthetic/video/7300000000000000001"
            )["source_id"]
            for key in (old["id"], tiktok):
                with self.subTest(source=key.split("-")[0]):
                    job = queue_service.enqueue_job(conn, self.config, key)["job"]
                    found = scheduler.evaluate_job_schedule(conn, self.config, job)
                    self.assertIn("media_acquisition", json.dumps(found))
            stored = conn.execute(
                "SELECT payload FROM sources WHERE id = ?", (old["id"],)
            ).fetchone()[0]
        self.assertEqual(json.loads(stored), old)
        client = LocalClient([TOPIC, self.quote()])
        record = self.run_post(old, client)
        self.assertEqual((record["status"], record["platform"]), ("complete", "instagram"))


class BatchTests(Case):
    def setUp(self):
        super().setUp()
        with database(self.config.database) as conn:
            self.keys = [
                ingestion.register_url(conn, f"https://www.instagram.com/reel/SYNTHETIC0{number}/")[
                    "source_id"
                ]
                for number in range(5)
            ]
            group = collections.create(conn, "Coding")["id"]
            collections.change_members(
                conn, group, [("source", key) for key in self.keys[:4]], add=True
            )

    def queue(self, conn, **options):
        options.setdefault("collection", "Coding")
        options.setdefault("relevance", "undecided")
        return acquisition.queue_batch(conn, self.config, **options)

    def test_a_collection_is_queued_in_bounded_parts_without_decisions(self):
        with database(self.config.database) as conn:
            preview = self.queue(conn, limit=3, dry_run=True)
            self.assertEqual((len(preview["sources"]), preview["remaining"]), (3, 1))
            count = "SELECT COUNT(*) FROM processing_jobs"
            self.assertEqual(conn.execute(count).fetchone()[0], 0)
            first = self.queue(conn, limit=3)
            second = self.queue(conn, limit=3)
            self.assertEqual((first["queued"], second["queued"]), (3, 1))
            self.assertEqual(second["skipped"], {"already_queued": 3})
            self.assertEqual({*first["sources"], *second["sources"]}, set(self.keys[:4]))
            self.assertEqual(records.decisions(conn), {})

    def test_owner_decisions_and_uncertain_outcomes_are_left_alone(self):
        with database(self.config.database) as conn:
            records.decide(conn, self.keys[0], "irrelevant")
            records.decide(conn, self.keys[1], "review")
            job = queue_service.enqueue_job(conn, self.config, self.keys[2])["job"]["id"]
            with conn:
                conn.execute(
                    "UPDATE processing_jobs SET state = 'blocked', "
                    "blocked_reason = 'external_outcome_uncertain' WHERE id = ?",
                    (job,),
                )
            result = self.queue(conn)
        self.assertEqual(result["sources"], [self.keys[3]])
        self.assertEqual(result["skipped"], {"needs_reconciliation": 1, "owner_decision": 2})

    def test_the_command_queues_only_uncertain_sources_by_default(self):
        record = self.run_post(self.captioned(VAGUE), LocalClient([UNCLEAR]), offline=True)
        self.assertEqual(record["status"], "needs_review")
        with database(self.config.database) as conn:
            records.index_record(conn, self.config, record)
        output = StringIO()
        with redirect_stdout(output):
            code = cli.main(["--workspace", str(self.config.workspace), "queue", "add", "--json"])
        found = json.loads(output.getvalue())
        self.assertEqual((code, found["sources"]), (0, [self.post["id"]]), found)

    def test_an_earlier_unclear_caption_is_not_asked_about_again(self):
        scope = "akb.intelligence.pipeline.relevance_scope_fingerprint"
        earlier = {"reassessed": "review", "assessment_scope": "same", "reassessment_run": "run"}
        client = LocalClient([TOPIC, self.quote()])
        with (
            patch(scope, return_value="same"),
            patch("akb.intelligence.pipeline.assessment", return_value=earlier),
        ):
            record = self.run_post(self.captioned(VAGUE), client)
        self.assertEqual(record["status"], "complete")
        self.assertEqual(client.requests.count("text"), 2)


if __name__ == "__main__":
    unittest.main()
