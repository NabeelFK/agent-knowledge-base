import unittest
from pathlib import Path
from unittest.mock import Mock

from akb.config import Config, IntelligenceConfig
from akb.errors import AKBError
from akb.intelligence.candidates import (
    CODE,
    COMMAND,
    candidate_resources,
    extract_candidates,
    gated,
)
from akb.intelligence.evidence import (
    KNOWLEDGE_SCHEMA,
    OFF_TOPIC,
    UNCLEAR_TOPIC,
    Evidence,
    deduplicate,
    ground,
    polluted,
    same_statement,
)
from akb.intelligence.ocr import Frame
from akb.intelligence.pipeline import classify_caption, complete_knowledge
from akb.intelligence.preparation import (
    ocr_evidence,
    settled_frames,
    speech_evidence,
    spelling_conflicts,
    technical_frames,
)
from akb.intelligence.presentation import descriptive_title, grounded_title


def empty_knowledge():
    return {key: "design" if key == "category" else [] for key in KNOWLEDGE_SCHEMA["properties"]}


class QualityTests(unittest.TestCase):
    def classify(self, caption, *replies, scope=None):
        client = Mock()
        timings = Mock()
        timings.measure.side_effect = lambda _, action: action()
        timings.cached.side_effect = lambda *args: args[-1]()
        timings.request.side_effect = replies
        settings = IntelligenceConfig(scope=scope) if scope else IntelligenceConfig()
        config = Config(Path("."), intelligence=settings)
        return classify_caption(config, client, timings, {}, {"caption-1": caption}), timings

    def test_relevance_follows_the_configured_scope(self):
        text = "A neighborhood restaurant serves fresh pasta on the dinner menu until ten at night."
        route, timings = self.classify(text, {"subject": "A restaurant", "topic": OFF_TOPIC})
        self.assertEqual(route["decision"], "irrelevant")
        self.assertEqual(timings.request.call_count, 1)
        reply = {
            "decision": "sufficient",
            "visual_needed": False,
            "anchors": [{"evidence_id": "caption-1", "quote": text}],
        }
        topic = {"subject": "A restaurant", "topic": "restaurants"}
        route, timings = self.classify(text, topic, reply, scope=("restaurants",))
        self.assertEqual(route["decision"], "sufficient")
        schema = timings.request.call_args_list[0].args[4]
        self.assertEqual(
            schema["properties"]["topic"]["enum"], ["restaurants", OFF_TOPIC, UNCLEAR_TOPIC]
        )

    def test_caption_structure_decides_only_after_relevance(self):
        glossary = (
            "- Debounce: wait for a pause\n- Throttle: limit the rate\n- Memoize: keep results"
        )
        coding = {"subject": "Frontend terms", "topic": "software development"}
        route, timings = self.classify(glossary, coding)
        self.assertEqual(route["rule"], "labeled_caption_list")
        self.assertEqual(timings.request.call_count, 1)
        doubtful = {"decision": "uncertain", "visual_needed": True, "anchors": []}
        gated_text = "Steal this setup. Comment SETUP and I will send the workflow."
        route, _ = self.classify(gated_text, coding, doubtful)
        self.assertEqual(route["decision"], "resource_unavailable")
        route, _ = self.classify("A setup worth looking at.", coding, doubtful)
        self.assertEqual(route["decision"], "uncertain")
        # Disagreement between the two model checks stays with the reader.
        route, _ = self.classify(gated_text, coding, {**doubtful, "decision": "irrelevant"})
        self.assertEqual(route["decision"], "uncertain")

    def test_technical_prose_is_not_code_or_a_gate(self):
        for text in (
            "The interface design feels calm",
            "Good class sizes matter",
            "You can return to this later",
            "let me show the import process",
        ):
            self.assertIsNone(CODE.search(text), text)
        for text in (
            "static func label(text: String) -> Label",
            "struct Waves<Content: View>: View {",
            "class Parser:",
            "import numpy as np",
            "    return event.target",
            "const total = 4",
        ):
            self.assertIsNotNone(CODE.search(text), text)
        for text in ("Docker image went from 1.2GB to 90MB", "python is great for beginners"):
            self.assertIsNone(COMMAND.match(text), text)
        for text in ("git worktree add ../demo", "python -m unittest discover", "$ docker ps -a"):
            self.assertIsNotNone(COMMAND.match(text), text)
        for text in (
            "Show an error message for each field",
            "Use a message queue to share work",
            "Send a commit message with a link",
        ):
            self.assertIsNone(gated(text), text)
        for text in (
            "Comment TREE for the template.",
            "DM me GUIDE",
            "Save this! Comment X to get it",
        ):
            self.assertEqual(gated(text), "comment_dm", text)

    def test_long_excerpt_is_split_without_changing_offsets(self):
        raw = (
            "Three checks matter.\n\n- Contrast: compare text with its background\n"
            "- Focus: keep a visible outline\n- Motion: respect the reduced setting\n\n"
            "Run them before every release.\n\n#synthetic #demo"
        )
        ev = Evidence("caption-1", "caption", raw)
        data = empty_knowledge()
        data["summary"] = [{"evidence_id": ev.id, "quote": raw}]
        result, _ = ground(data, {ev.id: raw})
        self.assertEqual(len(result["summary"]), 5)
        for item in result["summary"]:
            self.assertEqual(raw[item["offset"] : item["offset"] + item["length"]], item["quote"])
        complete_knowledge(result, [ev], extract_candidates([ev], polluted), set())
        self.assertEqual(
            [item["quote"] for item in result["summary"]],
            ["Three checks matter.", "Run them before every release."],
        )
        self.assertEqual(len(result["technical_list"]), 3)

    def test_misencoded_list_and_quoted_excerpts_are_recovered(self):
        text = (
            "\u2705 Shrink buttons slightly on press\n\u2736 Match the launch screen color\n"
            "\u2736 Test every screen at large text sizes"
        )
        raw = text.encode("utf-8").decode("latin-1")
        ev = Evidence("caption-1", "caption", raw)
        self.assertEqual(ev.normalized, text)
        items = [c for c in extract_candidates([ev], polluted) if c["kind"] == "list_item"]
        self.assertEqual(len(items), 3)
        for item in items:
            ref = item["references"][0]
            self.assertEqual(raw[ref["offset"] : ref["offset"] + ref["length"]], item["text"])
        data = empty_knowledge()
        data["claims"] = [
            {"evidence_id": ev.id, "quote": '"Match the launch screen color"'},
            {"evidence_id": ev.id, "quote": '"Match the invented color"'},
        ]
        result, flags = ground(data, {ev.id: ev.normalized}, {ev.id: raw})
        self.assertEqual(
            [i["display"] for i in result["claims"]], ["Match the launch screen color"]
        )
        self.assertIn("unsupported_or_instruction_like_output_omitted", flags)

    def test_screen_labels_are_not_recommendations(self):
        sources = {
            "ocr-a-1": "Keep scrolling to reveal",
            "ocr-a-2": "Keep every tap target above 44 points.",
            "ocr-a-3": "private var still: Bool { reduce ||",
        }
        data = empty_knowledge()
        data["recommendations"] = [
            {"evidence_id": key, "quote": text} for key, text in sources.items()
        ]
        result, _ = ground(data, sources)
        self.assertEqual(result["recommendations"], [])
        self.assertEqual([i["evidence_id"] for i in result["screen_text"]], ["ocr-a-1", "ocr-a-2"])
        self.assertFalse(complete_knowledge(result, [], [], set()))

    def test_dependent_sentence_keeps_its_antecedent(self):
        sources = {
            "speech-1": "Vite bundles the demo project.",
            "speech-2": "It also reloads the page on every save.",
        }
        data = empty_knowledge()
        data["claims"] = [{"evidence_id": "speech-2", "quote": sources["speech-2"]}]
        result, _ = ground(data, sources)
        self.assertEqual(result["claims"][0]["context"]["quote"], sources["speech-1"])
        sources["speech-1"] = "Start small. Vite bundles\nthe demo project."
        result, _ = ground(data, sources)
        self.assertEqual(result["claims"][0]["context"]["quote"], "Vite bundles\nthe demo project.")
        result, flags = ground(data, {"speech-2": sources["speech-2"]})
        self.assertEqual(result["claims"], [])
        self.assertIn("partial_statement_omitted", flags)

    def test_restatement_prefers_caption_and_keeps_contradictions(self):
        def entry(key, text):
            return {"evidence_id": key, "quote": text, "display": text}

        data = empty_knowledge()
        data["claims"] = [
            entry("speech-1", "Short queues usually keep latency low for batch jobs."),
            entry("speech-2", "Short queues do not keep latency low for batch jobs."),
            entry("speech-3", "Keep the menu animation under 200ms on phones."),
        ]
        data["summary"] = [
            entry("caption-1", "Short queues usually keep latency low for the batch jobs."),
            entry("caption-1", "Keep the menu animation under 300ms on phones."),
        ]
        deduplicate(data)
        self.assertEqual([i["evidence_id"] for i in data["claims"]], ["speech-2", "speech-3"])
        self.assertEqual(len(data["summary"]), 2)
        self.assertFalse(
            same_statement(
                "so here you could run vite",
                "so here you could run vite plugin checks and they could report every build",
            )
        )

    def test_antecedent_in_the_same_source_extends_the_span(self):
        raw = "Vite bundles the demo project. It also reloads the page on every save."
        data = empty_knowledge()
        data["claims"] = [{"evidence_id": "caption-1", "quote": raw[raw.index("It also") :]}]
        result, _ = ground(data, {"caption-1": raw})
        self.assertEqual(result["claims"][0]["quote"], raw)
        self.assertNotIn("context", result["claims"][0])

    def test_overlapping_excerpts_become_one_exact_span(self):
        raw = "Each tester gets a phone. It plays a persona. It writes a bug report."
        data = empty_knowledge()
        for field, quote in (
            ("summary", "Each tester gets a phone. It plays a persona."),
            ("claims", "It plays a persona. It writes a bug report."),
        ):
            start = raw.index(quote)
            data[field] = [
                {
                    "evidence_id": "caption-1",
                    "quote": quote,
                    "display": quote,
                    "offset": start,
                    "length": len(quote),
                }
            ]
        deduplicate(data)
        items = data["summary"] + data["claims"]
        self.assertEqual(
            [(i["quote"], i["offset"], i["length"]) for i in items], [(raw, 0, len(raw))]
        )

    def test_resource_without_link_or_access_method_is_omitted(self):
        data = empty_knowledge()
        data["resources"] = [
            {
                "evidence_id": "caption-1",
                "quote": "Build the list view first.",
                "kind": "repository",
                "availability": "unspecified",
                "url": "",
            }
        ]
        result, flags = ground(data, {"caption-1": "Build the list view first."})
        self.assertEqual(result["resources"], [])
        self.assertIn("unlinked_resource_omitted", flags)

    def test_titles_are_grounded_and_descriptive(self):
        source = "Keyset cursors keep pagination fast. Index the sort column in Postgres."
        self.assertTrue(grounded_title("Fast keyset pagination in Postgres", source))
        self.assertTrue(grounded_title("Indexing sorted columns", source))
        self.assertFalse(grounded_title("Redis caching guide", source))
        self.assertFalse(grounded_title("10 pagination tips", source))
        self.assertFalse(grounded_title("Comment PAGE for the guide", source))
        post = {
            "captions_original": [
                "How these settings differ:\nIt does both.\nIndex the sort column in Postgres."
            ]
        }
        self.assertEqual(
            descriptive_title(post, empty_knowledge()), "Index the sort column in Postgres"
        )

    def test_gate_keyword_must_be_marked_as_a_keyword(self):
        cases = {
            "Comment for a link.": "",
            "DM me for the template.": "",
            "COMMENT FOR THE LINK": "",
            'Comment "starter" for the guide.': "starter",
            "Comment the word starter and I will send the guide.": "starter",
            "Comment STARTER for the guide.": "STARTER",
        }
        for text, keyword in cases.items():
            with self.subTest(text=text):
                resources = candidate_resources(
                    [Evidence("caption-1", "caption", text)], [], polluted
                )
                self.assertEqual([item["keyword"] for item in resources], [keyword])

    def test_backend_failure_is_reviewable(self):
        client = Mock()
        timings = Mock()
        timings.measure.side_effect = AKBError("synthetic timeout")
        route = classify_caption(
            Config(Path(".")), client, timings, {}, {"caption-1": "Potentially useful caption"}
        )
        self.assertEqual(route["decision"], "uncertain")
        self.assertFalse(route["visual_needed"])

    def test_complete_list_items_allow_omitted_bullet_and_preserve_raw_offsets(self):
        raw = "\u2022 Duration: Keep this animation under 300ms.\n\u2022 Easing: Use an ease-out curve.\n\u2022 Feedback: Confirm each tap."
        ev = Evidence("caption-1", "caption", raw)
        data = empty_knowledge()
        data["recommendations"] = [
            {"evidence_id": ev.id, "quote": "Duration: Keep this animation under 300ms."},
            {"evidence_id": ev.id, "quote": "under 300ms."},
        ]
        ground_data, flags = ground(data, {ev.id: ev.normalized}, {ev.id: raw})
        self.assertEqual(len(ground_data["recommendations"]), 1)
        self.assertEqual(ground_data["recommendations"][0]["offset"], 2)
        self.assertIn("partial_statement_omitted", flags)
        self.assertTrue(
            complete_knowledge(ground_data, [ev], extract_candidates([ev], polluted), set())
        )
        self.assertEqual(len(ground_data["technical_list"]), 3)

    def test_explicit_prompt_code_and_gated_resources_are_distinct(self):
        ev = Evidence(
            "caption-1",
            "caption",
            "Prompt: Summarize the supplied logs as a table.\n"
            "Comment EXAMPLE to receive the prompt.\nThe skill is in my bio.\n"
            "\x60\x60\x60python\ndef total(values):\n    return sum(values)\n\x60\x60\x60\n"
            "The repository is at https://github.com/example/synthetic-demo.",
        )
        candidates = extract_candidates([ev], polluted)
        confirmed = [
            (item["kind"], item["text"])
            for item in candidates
            if item["status"] == "confirmed_source"
        ]
        self.assertIn(("prompt", "Summarize the supplied logs as a table."), confirmed)
        self.assertEqual(sum(kind == "prompt" for kind, _ in confirmed), 1)
        self.assertIn(("code", "def total(values):\n    return sum(values)\n"), confirmed)
        resources = candidate_resources(
            [ev, Evidence("speech-1", "speech_group", "Comment EXAMPLE to receive the prompt.")],
            candidates,
            polluted,
        )
        self.assertEqual(
            {item["availability"] for item in resources},
            {"profile_bio", "comment_dm", "visible_link"},
        )
        self.assertEqual(len(resources), 3)

    def test_caption_repairs_encoding_and_keeps_exact_url(self):
        raw = "Caf\u00c3\u00a9 uses https://github.com/example/synthetic-demo."
        evidence = Evidence("caption-1", "caption", raw)
        self.assertIn("Caf\u00e9", evidence.normalized)
        candidates = extract_candidates([evidence], polluted)
        self.assertEqual(candidates[0]["text"], "https://github.com/example/synthetic-demo")
        data = empty_knowledge()
        data["summary"] = [{"evidence_id": evidence.id, "quote": evidence.normalized}]
        validated, _ = ground(data, {evidence.id: evidence.normalized}, {evidence.id: raw})
        self.assertEqual(validated["summary"][0]["quote"], raw)

    def test_contextual_speech_and_conflicting_spelling(self):
        speech = speech_evidence(
            "Jacob's Law explains why users\nexpect familiar navigation.\nIt applies.\n"
        )
        self.assertEqual(speech[3].parents, ("transcript-1", "transcript-2"))
        self.assertEqual(
            len(spelling_conflicts(speech + [Evidence("caption-1", "caption", "Jakob's Law")])), 1
        )
        data = empty_knowledge()
        data["claims"] = [
            {
                "evidence_id": speech[3].id,
                "quote": "Jacob's Law explains why users expect familiar navigation.",
            },
            {"evidence_id": speech[4].id, "quote": "It applies."},
        ]
        validated, _ = ground(data, {item.id: item.raw for item in speech})
        self.assertEqual(len(validated["claims"]), 1)

    def test_dense_screen_is_ranked_and_ocr_code_is_reviewable(self):
        frames = [Frame(str(n), n, Path(f"frame-{n}.png")) for n in range(7)]

        def line(text, y):
            return {
                "raw": text,
                "confidence": 0.93,
                "polygon": [[8, y], [250, y], [250, y + 12], [8, y + 12]],
            }

        ocr = [
            {"id": "0", "seconds": 0, "lines": [line("Introduction", 0)]},
            {
                "id": "3",
                "seconds": 3,
                "lines": [
                    line("def handle_click(event):", 2),
                    line("    return event.target", 18),
                    line("Animation duration: 200ms", 60),
                    line("React button layout", 75),
                ],
            },
        ]
        self.assertIn(frames[3], technical_frames(frames, ocr, 2))
        evidence = ocr_evidence(ocr)
        block = next(item for item in evidence if item.kind == "ocr_block")
        self.assertEqual(block.parents, ("ocr-3-1", "ocr-3-2"))
        self.assertEqual(block.raw, "def handle_click(event):\n    return event.target")
        self.assertTrue(
            all(
                item["status"] == "review_required"
                for item in extract_candidates(evidence, polluted)
                if item["kind"] == "code"
            )
        )

    def test_frames_follow_picture_changes_away_from_the_opening_and_close(self):
        frames = [Frame(f"frame-{n:06d}", n, Path(f"frame_{n:06d}.png")) for n in range(30)]
        changes = {frame.id: 0.01 for frame in frames}
        # The picture changes at 9s and again at 19s, so three screens are shown.
        changes.update({"frame-000009": 0.4, "frame-000019": 0.3})
        chosen = settled_frames(frames, changes, 2)
        self.assertEqual(len(chosen), 2)
        self.assertTrue(all(3 <= frame.seconds <= 26 for frame in chosen))
        self.assertTrue(any(9 < frame.seconds < 19 for frame in chosen))
        self.assertTrue(any(frame.seconds > 19 for frame in chosen))
        # Without scores, the middle of equal parts replaces the first and last frames.
        even = settled_frames(frames, None, 2)
        self.assertNotIn(frames[0], even)
        self.assertNotIn(frames[-1], even)
        self.assertEqual(technical_frames(frames, [], 2, changes), chosen)
        self.assertEqual(settled_frames(frames[:2], changes, 3), frames[:2])
