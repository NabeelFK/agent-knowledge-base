import contextlib
import io
import json
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

import scripted
from test_knowledge import FIXTURES, INJECTION, SUFFICIENT, TOPIC, KnowledgeCase, extraction, png

from akb import retrieval, search
from akb.errors import AKBError, RequestError
from akb.importers.instagram import parse_export
from akb.intelligence.ollama import Ollama
from akb.notes import refresh
from akb.paths import source_key
from akb.records import decide, file_digest, read_record, save_record
from akb.resources import resource_id
from akb.storage import KNOWLEDGE_SCHEMA as VERSION_TWO
from akb.storage import SCHEMA, json_text


def quote(text: str, evidence: str = "caption-1", offset: int = 0) -> dict:
    return {
        "display": text,
        "quote": text,
        "evidence_id": evidence,
        "offset": offset,
        "length": len(text),
        "scope": "source",
    }


class SearchCase(KnowledgeCase):
    def seed(
        self,
        code: str,
        title: str,
        caption: str = "",
        *,
        status: str = "complete",
        category: str = "design",
        tags: tuple = (),
        creator: str = "maker",
        saved_at: int | None = 1_760_000_000,
        routing: dict | None = None,
        candidates: tuple = (),
        observations: tuple = (),
        visuals: tuple = (),
        index: bool = True,
        **fields,
    ) -> str:
        """Store a synthetic saved post and its finished record."""
        key = source_key(code)
        caption = caption or f"{title}."
        post = {
            "id": key,
            "shortcode": code,
            "url": f"https://www.instagram.com/reel/{code}/",
            "kind": "reel",
            "captions": [caption],
            "captions_original": [caption],
            "creator": {"name": [], "username": [creator], "url": []},
            "hashtags": list(tags),
            "collections": [],
            "follow_up": [],
            "saved_at": saved_at,
        }
        names = ("summary", "concepts", "claims", "recommendations", "technical_list")
        knowledge = {name: [] for name in (*names, "prompts", "code", "screen_text")}
        knowledge.update(resources=[], missing=[], title=title, category=category)
        for name, value in fields.items():
            if name in names or name in {"prompts", "code", "screen_text"}:
                value = [item if isinstance(item, dict) else quote(item) for item in value]
            knowledge[name] = value
        record = {
            "schema_version": 1,
            "source_id": key,
            "platform": "instagram",
            "source_url": post["url"],
            "creator": post["creator"],
            "tags": list(tags),
            "title": title,
            "evidence": "evidence.json",
            "extraction": "inference",
            "routing": routing or {"decision": "sufficient", "topic": "UI design", "anchors": []},
            "status": status,
            "review_status": "clear",
            "knowledge": knowledge,
            "candidates": list(candidates),
            "visual_observations": list(observations),
            "visual_references": list(visuals),
            "spelling_conflicts": [],
            "review_flags": [],
        }
        text = {
            "id": "caption-1",
            "kind": "caption",
            "raw": caption,
            "normalized": caption,
            "seconds": None,
            "frame_id": None,
            "parents": [],
        }
        job = self.job(key)
        job.mkdir(parents=True, exist_ok=True)
        save_record(job / "evidence.json", {"source_id": key, "text": [text]})
        name = "knowledge.json" if status in {"complete", "irrelevant"} else "review.json"
        save_record(job / name, record)
        with self.connect() as conn:
            with conn:
                conn.execute(
                    "INSERT OR REPLACE INTO sources(id, payload, state) VALUES (?, ?, 'done')",
                    (key, json_text(post)),
                )
            refresh(conn, self.config, key)
            if index:
                search.update(conn, self.config)
        return key

    def ids(self, text: str | None, limit: int = 100, offset: int = 0, **facets) -> list[str]:
        options = {
            name: facets.pop(name) for name in ("since", "until", "visuals") if name in facets
        }
        filters = search.Filters(
            {name: (value,) if isinstance(value, str) else value for name, value in facets.items()},
            **options,
        )
        with self.connect() as conn:
            found = retrieval.search(conn, self.config, text, filters, limit=limit, offset=offset)
        return [item["id"] for item in found["results"]]

    def json(self, *args: object, code: int = 0) -> dict:
        """Run a command with JSON output and require stdout to be exactly one JSON object."""
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            from akb.cli import main

            result = main(["--config", str(self.settings), *map(str, args), "--json"])
        self.assertEqual(result, code, output.getvalue() + errors.getvalue())
        self.assertTrue(output.getvalue().isascii())
        self.assertNotIn("\x1b", output.getvalue())
        self.assertEqual(bool(errors.getvalue()), code != 0)
        value = json.loads(output.getvalue())
        self.assertEqual(value["schema_version"], 1)
        return value


class QueryTests(SearchCase):
    def test_completed_scope_preserves_decisions_and_composes_with_collection(self):
        from akb import collections

        visible = self.seed("ScopeA", "Orchard care")
        hidden = self.seed("ScopeB", "Orchard storage")
        unfinished = self.seed("ScopeC", "Orchard yields", status="incomplete")
        self.seed("ScopeD", "Orchard planting")
        with self.connect() as conn:
            with conn:
                decide(conn, hidden, "irrelevant", "Synthetic override")
                decide(conn, unfinished, "irrelevant", "Synthetic override")
            collections.create(conn, "Gardening")
            collections.change_members(
                conn,
                "Gardening",
                [("source", key) for key in (visible, hidden, unfinished)],
                add=True,
            )
            search.update(conn, self.config)

        def ids(*args):
            result = self.json("search", "orchard", "--collection", "Gardening", *args)
            return {item["id"] for item in result["results"]}

        self.assertEqual(ids(), {visible})
        self.assertEqual(ids("--scope", "completed"), {visible, hidden})
        self.assertEqual(ids("--scope", "completed", "--relevance", "irrelevant"), {hidden})
        self.json("config", "set", "search.scope", "completed")
        self.assertEqual(ids(), {visible, hidden})
        self.assertEqual(ids("--scope", "effective"), {visible})

    def test_terms_phrases_case_and_word_forms(self):
        menu = self.seed("A", "Menu motion", summary=["Keep every menu animation short."])
        other = self.seed("B", "Short films", summary=["Keep every menu. Film an animation."])
        self.assertEqual(set(self.ids("MENU animation")), {menu, other})
        self.assertEqual(self.ids('"menu animation"'), [menu])
        found = self.json("search", "menu", "animation", "--phrase")["results"]
        self.assertEqual([item["id"] for item in found], [menu])
        self.json("search", "--phrase", code=2)
        self.assertEqual(self.ids("animations menus motion"), [menu])
        self.assertEqual(self.ids("anima* films"), [other])
        self.assertEqual(self.ids("how do I keep the menu animation short in motion"), [menu])
        self.assertEqual(self.ids("zebra"), [])

    def test_partial_matches_are_reported_as_partial(self):
        key = self.seed("A", "Menu motion")
        found = self.json("search", "menu", "zebra")
        self.assertEqual((found["match"], found["results"][0]["id"]), ("any", key))
        self.assertIn("at least one", self.akb("search", "menu zebra"))
        self.assertEqual(self.json("search", "menu")["match"], "all")

    def test_technical_names_keep_their_identity(self):
        names = {
            "C++": "Memory safety in C++",
            "C#": "Records in C#",
            "C": "Pointers in C",
            "Next.js": "Routing with Next.js",
            "Node.js": "Streams in Node.js",
            "React Native": "Lists in React Native",
            "useEffect": "Cleanup in useEffect",
            "SwiftUI": "Layout in SwiftUI",
            "MCP": "An MCP server",
            "/api/v1/orders": "Call POST /api/v1/orders first",
            "example-org/menu-kit": "Install example-org/menu-kit",
            ".NET": "Minimal hosting in .NET",
        }
        keys = {name: self.seed(f"T{n}", text) for n, (name, text) in enumerate(names.items())}
        for name, key in keys.items():
            with self.subTest(name):
                found = self.ids(name)
                self.assertEqual(found[0] if name != "C" else key, key)
                if name in {"C++", "C#", ".NET"}:
                    self.assertEqual(found, [key])
        self.assertIn(keys["C"], self.ids("C"))
        for text, name in (
            ("nextjs", "Next.js"),
            ("next js", "Next.js"),
            ("nodejs", "Node.js"),
            ("use effect", "useEffect"),
            ("swift ui", "SwiftUI"),
            ("menu kit", "example-org/menu-kit"),
            ("dotnet", ".NET"),
        ):
            with self.subTest(text):
                self.assertEqual(self.ids(text), [keys[name]])

    def test_unicode_text(self):
        cafe = self.seed("A", "Café façade typography")
        japan = self.seed("B", "配色の基本原則")
        greek = self.seed("C", "Αρχές σχεδίασης")
        self.assertEqual(self.ids("cafe facade"), [cafe])
        self.assertEqual(self.ids("CAFÉ"), [cafe])
        self.assertEqual(self.ids("基本"), [japan])
        self.assertEqual(self.ids("ΑΡΧΈΣ"), [greek])

    def test_empty_and_oversized_requests_are_invalid(self):
        self.seed("A", "Menu motion")
        for text in ("", "   ", "!!! ???", '""', "x" * 501, "word " * 33):
            with self.subTest(text[:10]):
                error = self.json("search", text, code=2)["error"]
                self.assertEqual(error["code"], "invalid_query")
        self.json("search", code=2)
        for option in (("--limit", 0), ("--limit", 101), ("--offset", -1)):
            self.assertEqual(
                self.json("search", "menu", *option, code=2)["error"]["code"], "invalid_request"
            )

    def test_query_syntax_and_sql_are_only_text(self):
        key = self.seed("A", "Menu motion", summary=["The title column holds a name."])
        hostile = (
            'menu" OR title:*',
            "title : menu",
            "menu AND",
            "NEAR(menu motion)",
            "(((",
            "menu NOT motion",
            "^menu",
            "{title summary} : menu",
            "'; DROP TABLE records; --",
            "menu') UNION SELECT payload FROM sources --",
            "-menu",
            "menu*motion",
            "\x00menu\x00",
            '"',
            "*",
        )
        before = self.rows("SELECT * FROM records")
        for text in hostile:
            with self.subTest(text):
                try:
                    self.ids(text)
                except RequestError as error:
                    self.assertEqual(error.code, "invalid_query")
        for value in hostile:
            self.assertEqual(self.ids("menu", tag=value), [])
            self.assertEqual(self.ids("menu", category=value), [])
        self.assertEqual(self.rows("SELECT * FROM records"), before)
        self.assertEqual(self.ids("menu"), [key])

    def test_titles_rank_first_and_repetition_does_not_win(self):
        body = self.seed("A", "Weekly notes", summary=["spacing " * 400])
        short = self.seed("B", "Spacing scale", summary=["Use one scale."])
        tagged = self.seed("C", "Layout notes", tags=("spacing",))
        seen = self.seed("D", "Room photo", screen_text=["spacing"])
        found = self.ids("spacing")
        self.assertEqual(found[0], short)
        self.assertEqual(set(found), {body, short, tagged, seen})
        self.assertEqual(found[-1], seen)

    def test_order_is_stable_and_pages_do_not_overlap(self):
        keys = [self.seed(f"P{n}", "Identical grid lesson") for n in range(7)]
        pages = [self.ids("grid", limit=3, offset=start) for start in (0, 3, 6, 9)]
        self.assertEqual([key for part in pages for key in part], sorted(keys))
        self.assertEqual(pages, [self.ids("grid", limit=3, offset=n) for n in (0, 3, 6, 9)])
        first = self.json("search", "grid", "--limit", 3)["page"]
        self.assertEqual(
            first, {"total": 7, "limit": 3, "offset": 0, "returned": 3, "next_offset": 3}
        )
        self.assertIsNone(self.json("search", "grid", "--offset", 6)["page"]["next_offset"])
        self.assertIn("Next page: --offset 3", self.akb("search", "grid", "--limit", 3))

    def test_excerpts_show_the_match_and_its_origin(self):
        self.seed(
            "A",
            "Menu motion",
            summary=["An opening line about nothing."],
            prompts=["Write a haiku about lighthouses."],
            screen_text=["Checkout zebra"],
        )
        cases = {"lighthouses": "source_quote", "zebra": "unverified_observation"}
        for text, origin in cases.items():
            match = self.json("search", text, "--kind", "knowledge")["results"][0]["match"]
            self.assertEqual(match["origin"], origin)
            self.assertIn(text, match["excerpt"])
            self.assertLess(len(match["excerpt"]), 400)


class FilterTests(SearchCase):
    def test_filters_combine_for_knowledge(self):
        first = self.seed("A", "Grid lesson", tags=("Mobile", "ios"), creator="Ana")
        second = self.seed(
            "B", "Grid lesson", tags=("mobile",), category="marketing", saved_at=1_700_000_000
        )
        self.assertEqual(self.ids("grid", tag="mobile", category="design"), [first])
        self.assertEqual(set(self.ids("grid", category=("design", "Marketing"))), {first, second})
        self.assertEqual(self.ids("grid", creator="ana", platform="instagram"), [first])
        self.assertEqual(self.ids("grid", since="2025-01-01"), [first])
        self.assertEqual(self.ids("grid", until="2025-01-01"), [second])
        self.assertEqual(self.ids("grid", since="2023-11-14", until="2023-11-14"), [])
        self.assertEqual(self.ids("grid", source_type="reel", tag="ios"), [first])
        self.assertEqual(self.ids(None, category="marketing"), [second])
        self.assertEqual(self.ids("grid", visuals=True), [])
        self.assertIn("In use: design", self.akb("search", "grid", "--category", "nope"))
        self.assertEqual(
            [item["id"] for item in self.json("search", "grid", "--tag", "#ios")["results"]],
            [first],
        )

    def test_resource_filters_and_states(self):
        self.akb("add", "--text", "Review the contrast.", "--type", "prompt", "--title", "Contrast")
        gated = {
            "name": "prompt",
            "kind": "prompt",
            "url": "",
            "availability": "comment_dm",
            "access": "comment_dm",
            "keyword": "TREE",
            "quote": "Comment TREE for the prompt",
            "evidence_id": "caption-1",
            "offset": 0,
        }
        source = self.seed("A", "Tree menu", "Comment TREE for the prompt", resources=[gated])
        found = self.json("search", "--type", "prompt")["results"]
        self.assertEqual(len(found), 2)
        states = {item["resource"]["availability"]: item["resource"] for item in found}
        self.assertEqual(states["local"]["content"], "acquired")
        self.assertEqual(states["gated"]["content"], "not_available")
        self.assertTrue(states["gated"]["unresolved"])
        self.assertEqual(states["gated"]["keywords"], ["TREE"])
        self.assertEqual(states["gated"]["source_ids"], [source])
        key = states["gated"]["resource_id"]
        self.assertEqual(self.ids("missing prompt"), [key])
        text = self.akb("search", "missing prompt")
        self.assertIn("Prompt from Tree menu", text)
        self.assertIn("content not available", text)
        self.assertEqual(self.ids("prompt", availability="gated", verification="unverified"), [key])
        self.akb("resources", "attach", key, "--file", self.file("r.md", "# Lantern prompt\n"))
        self.assertEqual(self.ids("lantern"), [key])
        match = self.json("search", "lantern")["results"][0]
        self.assertEqual(match["match"]["origin"], "user_supplied")
        self.assertEqual(match["resource"]["availability"], "gated")
        self.assertEqual(match["resource"]["content"], "acquired")
        self.akb("resources", "update", key, "--verification", "verified")
        self.assertEqual(self.ids(None, verification="verified"), [key])
        self.assertEqual(self.ids(None, acquisition="acquired", availability="gated"), [key])

    def test_one_resource_with_many_sources_is_one_result(self):
        link = {
            "name": "kit",
            "kind": "repository",
            "url": "https://github.com/example-org/menu-kit",
            "availability": "visible_link",
            "quote": "https://github.com/example-org/menu-kit",
            "evidence_id": "caption-1",
            "offset": 0,
        }
        sources = [self.seed(f"R{n}", f"Lesson {n}", resources=[link]) for n in range(3)]
        found = self.json("search", "menu-kit", "--kind", "resource")["results"]
        self.assertEqual(len(found), 1)
        self.assertEqual({item["source_id"] for item in found[0]["sources"]}, set(sources))
        self.assertEqual(found[0]["resource"]["content"], "link_only")
        listed = self.json("resources", "list")
        self.assertEqual((listed["page"]["total"], len(listed["resources"])), (1, 1))

    def test_manual_import_with_a_type_is_one_result(self):
        self.akb("add", "--text", "Use a golden reflector.", "--type", "prompt", "--title", "Glow")
        found = self.json("search", "reflector")["results"]
        self.assertEqual(len(found), 1)
        self.assertTrue(found[0]["id"].startswith("res-"))
        self.assertTrue(found[0]["source_id"].startswith("manual-"))
        self.assertEqual([item["id"] for item in found], self.ids("reflector", kind="knowledge"))


class NonTechnicalTests(SearchCase):
    def test_other_subjects_work_like_software(self):
        subjects = {
            "marketing": ("Email subject lines", "Write the subject line after the offer."),
            "photography": ("Golden hour portraits", "Expose for the brightest cheek."),
            "education": ("Spaced repetition", "Review a card right before you forget it."),
        }
        keys = {
            category: self.seed(category, title, category=category, summary=[text])
            for category, (title, text) in subjects.items()
        }
        self.assertEqual(self.ids("offer before writing subject lines")[0], keys["marketing"])
        self.assertEqual(self.ids("portrait exposure cheek")[0], keys["photography"])
        self.assertEqual(self.ids("reviewing cards"), [keys["education"]])
        self.assertEqual(self.ids(None, category="photography"), [keys["photography"]])


class RetrievalTests(SearchCase):
    def test_get_returns_knowledge_with_its_support(self):
        key = self.seed(
            "A",
            "Menu motion",
            "Keep menus short.",
            summary=["Keep menus short."],
            missing=["prompt"],
            observations=[{"frame_id": "frame-000002", "seconds": 2.0, "text": "A red button."}],
        )
        found = self.json("get", key)
        self.assertEqual(found["knowledge"]["summary"][0]["evidence_id"], "caption-1")
        self.assertEqual(found["knowledge"]["missing"], ["prompt"])
        self.assertEqual(found["observations"][0]["origin"], "unverified_observation")
        self.assertIn("unverified_text", [item["code"] for item in found["limitations"]])
        text = self.akb("get", key)
        for part in (
            "Keep menus short.",
            "not verified",
            key,
            "Not provided by the source: prompt",
        ):
            self.assertIn(part, text)

    def test_get_imported_material(self):
        key = self.akb("add", "--text", "Line one.\n\x1b[31mLine two.").split()[0]
        found = self.json("get", key)
        self.assertIsNone(found["imported"]["text"])
        self.assertIsNone(found["relevance_details"]["automated"])
        self.assertIn("Line two.", self.json("get", key, "--content")["imported"]["text"])
        text = self.akb("get", key, "--content")
        self.assertIn("  | Line one.", text)
        self.assertNotIn("\x1b", text)
        next((self.config.workspace / "library").iterdir()).write_text("Changed", encoding="utf-8")
        changed = self.json("get", key, "--content")["imported"]
        self.assertEqual((changed["file"]["state"], changed["text"]), ("damaged", None))

    def test_unknown_and_unsafe_ids(self):
        self.seed("A", "Menu motion")
        for key in ("instagram-ffff", "../escape", "", "manual-x"):
            for command in (("get",), ("evidence",), ("sources", "get"), ("visuals", "list")):
                with self.subTest(command=command, key=key):
                    error = self.json(*command, key, code=2)["error"]
                    self.assertEqual(error["code"], "not_found")
        hint = self.json("get", "res-0123", code=2)["error"]["message"]
        self.assertIn("akb resources show", hint)
        self.json("visuals", "get", "visual-missing", code=2)
        self.json("resources", "show", "res-missing", code=2)

    def test_pending_and_damaged_records(self):
        post = self.add_post()
        found = self.json("get", post["id"])
        self.assertEqual((found["status"], found["knowledge"]), ("pending", None))
        self.assertEqual(found["evidence"]["state"], "none")
        key = self.seed("A", "Menu motion")
        (self.job(key) / "knowledge.json").write_text("{broken", encoding="utf-8")
        self.assertEqual(self.json("get", key, code=1)["error"]["code"], "operation_failed")
        self.assertEqual(self.json("sources", "get", key)["record_state"], "damaged")
        self.assertEqual(self.json("index", "status")["damaged"], [key])

    def test_evidence_separates_raw_text_quotes_and_descriptions(self):
        post = self.add_post()
        self.extract(post, [TOPIC, SUFFICIENT, extraction()])
        found = self.json("evidence", post["id"])
        self.assertEqual(found["items"][0]["origin"], "source_text")
        self.assertIsNone(found["items"][0]["seconds"])
        self.assertTrue(found["quotes"])
        self.assertTrue(all(item["matches_evidence"] for item in found["quotes"]))
        one = self.json("evidence", post["id"], "--ref", "caption-1")
        self.assertEqual([item["evidence_id"] for item in one["items"]], ["caption-1"])
        self.json("evidence", post["id"], "--ref", "caption-9", code=2)
        self.assertEqual(self.json("evidence", post["id"], "--kind", "ocr")["items"], [])

    def test_altered_and_missing_evidence_is_reported(self):
        key = self.seed("A", "Menu", "Keep menus short.", summary=["Keep menus short."])
        path = self.job(key) / "evidence.json"
        stored = read_record(path)
        stored["text"][0]["raw"] = "Something else entirely."
        save_record(path, stored)
        self.assertIs(self.json("evidence", key)["quotes"][0]["matches_evidence"], False)
        path.write_text("{}", encoding="utf-8")
        self.assertIn("damaged", self.json("evidence", key, code=1)["error"]["message"])
        path.unlink()
        found = self.json("evidence", key)
        self.assertEqual(found["evidence"]["state"], "missing")
        self.assertIsNone(found["quotes"][0]["matches_evidence"])
        self.json("evidence", key, "--ref", "caption-1", code=2)

    def visual(self) -> tuple[str, dict]:
        key = source_key("V")
        folder = self.config.workspace / "visuals" / key
        folder.mkdir(parents=True)
        path = folder / "visual-1.png"
        path.write_bytes(png())
        details = {
            "id": "visual-1",
            "file": f"visuals/{key}/visual-1.png",
            "sha256": file_digest(path),
            "seconds": 2.0,
            "frame_id": "frame-000002",
            "also_at": [],
            "evidence_ids": ["caption-1"],
            "reasons": ["interface text"],
            "sequence": None,
            "selection": "automatic",
        }
        self.seed("V", "Menu frames", visuals=[details])
        return key, details

    def test_visual_retrieval_checks_the_file(self):
        key, details = self.visual()
        path = self.config.workspace / details["file"]
        found = self.json("visuals", "get", "visual-1")
        self.assertEqual(
            found["file"], {"path": str(path), "state": "available", "bytes": len(png())}
        )
        self.assertEqual((found["media_type"], found["seconds"]), ("image/png", 2.0))
        self.assertEqual(found["items"][0]["evidence_id"], "caption-1")
        self.assertNotIn("base64", json.dumps(found))
        self.assertEqual(self.ids("frames", visuals=True), [key])
        self.assertEqual(self.json("search", "menu")["results"][0]["visuals"], 1)
        path.write_bytes(png(9))
        self.assertEqual(self.json("visuals", "get", "visual-1")["file"]["state"], "damaged")
        path.unlink()
        self.assertEqual(
            self.json("visuals", "list", key)["visuals"][0]["file"]["state"], "missing"
        )
        self.assertIn("visuals", [item["code"] for item in self.json("get", key)["limitations"]])
        self.akb("visuals", "reject", "visual-1")
        self.assertEqual(self.ids("frames", visuals=True), [])

    def test_every_visual_reference_resolves_or_explains_itself(self):
        key, _ = self.visual()
        seen = [
            {"frame_id": "frame-000002", "seconds": 2.0, "text": "A menu.", "model": "local"},
            {"frame_id": "frame-000003", "seconds": 3.0, "text": "A sheet.", "model": "local"},
        ]
        described = self.seed("W", "Sheet frames", observations=seen)
        for reference, texts in (
            ("visual-2", ["A sheet."]),
            ("frame-000002", ["A menu."]),
        ):
            found = self.json("evidence", described, "--ref", reference)
            self.assertEqual([item["text"] for item in found["observations"]], texts)
        self.assertEqual(
            [item["evidence_id"] for item in self.json("evidence", described)["observations"]],
            ["visual-1", "visual-2"],
        )
        with self.connect() as conn, conn:
            conn.execute("UPDATE visuals SET id = 'visual-0a1b2c'")
        still = self.json("evidence", key, "--ref", "visual-0a1b2c")
        self.assertEqual([item["visual_id"] for item in still["visuals"]], ["visual-0a1b2c"])
        for source, reference, reason in (
            (described, "visual-3", "visual-1 to visual-2"),
            (key, "visual-9", "no frame descriptions"),
            (described, "visual-0a1b2c", f"belongs to {key}"),
            (described, "visual-ffffff", "no evidence with that ID"),
        ):
            with self.subTest(reference=reference):
                error = self.json("evidence", source, "--ref", reference, code=2)["error"]
                self.assertIn(reason, error["message"])
        error = self.json("visuals", "get", "visual-2", code=2)["error"]
        self.assertIn("evidence of one source", error["message"])

    def test_unprocessed_sources_are_never_presented_as_knowledge(self):
        done = self.seed("A", "Spacing rules for lists")
        partial = self.seed("B", "Spacing notes", status="incomplete")
        (post,) = parse_export(FIXTURES / "instagram-posts.json").posts[:1]
        with self.connect() as conn, conn:
            for name, captions in (
                ("caption", ["Spacing tips that nobody checked."]),
                ("bare", []),
            ):
                payload = {**post, "id": source_key(name), "captions": captions}
                conn.execute(
                    "INSERT INTO sources(id, payload) VALUES (?, ?)",
                    (payload["id"], json_text(payload)),
                )
        states = {
            item["source_id"]: (item["knowledge_state"], item["knowledge_notice"])
            for item in self.json("sources", "list")["sources"]
        }
        self.assertEqual(states[done], ("completed", None))
        for key, state in (
            (partial, "provisional"),
            (source_key("caption"), "caption_only"),
            (source_key("bare"), "metadata_only"),
        ):
            self.assertEqual(states[key][0], state)
            self.assertTrue(states[key][1])
        unread = self.json("get", source_key("caption"))
        self.assertIn("caption_only", [item["code"] for item in unread["limitations"]])

    def test_stored_paths_cannot_leave_their_folder(self):
        key, _ = self.visual()
        secret = self.file("secret.png", png())
        for stored in (
            "visuals/../../secret.png",
            "../secret.png",
            "state.sqlite3",
            str(secret),
            "library/../../secret.png",
        ):
            with self.subTest(stored):
                with self.connect() as conn, conn:
                    conn.execute("UPDATE visuals SET file = ?", (stored,))
                found = self.json("visuals", "get", "visual-1")["file"]
                self.assertEqual((found["path"], found["bytes"]), (None, None))
        with self.connect() as conn:
            for stored in ("../akb.toml", "library/../../akb.toml", "extractions/x.txt"):
                with self.subTest(stored):
                    found = retrieval.stored_file(self.config, stored, "library")
                    self.assertIsNone(found["path"])
            record = read_record(self.job(key) / "knowledge.json")
            save_record(self.job(key) / "knowledge.json", {**record, "evidence": "../../akb.toml"})
            with self.assertRaises(AKBError):
                retrieval.evidence(conn, self.config, key)


class DiscoveryTests(SearchCase):
    def test_skipped_sources_are_hidden_from_search_but_not_from_discovery(self):
        good = self.seed("A", "Taco menu layout")
        skipped = self.seed(
            "B",
            "Taco restaurant",
            status="irrelevant",
            routing={
                "decision": "irrelevant",
                "subject": "A restaurant",
                "topic": "none of these",
                "anchors": [],
            },
        )
        unsure = self.seed(
            "C", "Taco video", status="needs_review", routing={"decision": "uncertain"}
        )
        partial = self.seed("D", "Taco recipe", status="incomplete")
        pending = self.add_post()["id"]
        self.assertEqual(self.ids("taco"), [good])
        self.assertEqual(self.ids("taco", relevance="irrelevant"), [skipped])
        self.assertEqual(self.ids("taco", status="review"), [unsure])
        for option, key in (
            (("--relevance", "irrelevant"), skipped),
            (("--status", "irrelevant"), skipped),
            (("--status", "review"), unsure),
            (("--status", "incomplete"), partial),
            (("--status", "pending"), pending),
            (("--relevance", "undecided"), pending),
        ):
            with self.subTest(option):
                found = self.json("sources", "list", *option)["sources"]
                self.assertEqual([item["source_id"] for item in found], [key])
        details = self.json("sources", "get", skipped)
        self.assertEqual(details["relevance_details"]["subject"], "A restaurant")
        self.assertEqual(details["evidence_state"], "available")
        self.assertIn("A restaurant", self.akb("sources", "get", skipped))
        self.assertEqual(self.json("sources", "list", "--limit", 2)["page"]["next_offset"], 2)

    def test_failures_show_their_reason(self):
        key = self.add_post()["id"]
        self.job(key).mkdir(parents=True)
        save_record(self.job(key) / "failure.json", {"message": "The local model did not answer."})
        found = self.json("sources", "list", "--status", "failed")["sources"]
        self.assertEqual(found[0]["failure"]["message"], "The local model did not answer.")
        self.assertEqual(self.json("stats")["sources"]["by_status"]["failed"], 1)
        (self.job(key) / "failure.json").unlink()
        with self.connect() as conn, conn:
            conn.execute("UPDATE sources SET state = 'failed', error = 'unavailable', attempts = 3")
        found = self.json("sources", "list", "--errors")["sources"][0]
        self.assertEqual((found["status"], found["queue"]["error"]), ("failed", "unavailable"))
        # An earlier result stays in force when a later attempt fails.
        done = self.seed("A", "Menu motion")
        save_record(self.job(done) / "failure.json", {"message": "Stopped."})
        found = self.json("sources", "get", done)
        self.assertEqual((found["status"], found["failure"]["message"]), ("complete", "Stopped."))

    def test_decisions_move_sources_between_views(self):
        key = self.seed("A", "Taco menu layout")
        self.akb("relevance", "irrelevant", key, "--reason", "Off topic")
        self.assertEqual(self.ids("taco"), [])
        found = self.json("sources", "list", "--overridden")["sources"][0]
        self.assertEqual(found["relevance_details"]["automated"], "relevant")
        self.assertEqual(found["relevance_details"]["yours"], "irrelevant")
        self.assertEqual(found["relevance_details"]["reason"], "Off topic")
        self.akb("relevance", "clear", key)
        self.assertEqual(self.ids("taco"), [key])
        self.assertEqual(len(self.json("sources", "get", key)["decisions"]), 2)

    def test_resources_of_unfinished_sources_wait(self):
        tool = {
            "kind": "tool",
            "status": "confirmed_source",
            "text": "Flutter",
            "references": [{"evidence_id": "caption-1", "offset": 0, "length": 7}],
        }
        self.seed("A", "Flutter clip", status="needs_review", candidates=[tool])
        self.assertEqual(self.ids("flutter"), [])
        done = self.seed("B", "Flutter lesson", candidates=[tool])
        self.assertEqual(set(self.ids("flutter")), {done, resource_id("name", "flutter")})

    def test_statistics_count_each_thing_once(self):
        link = {
            "name": "kit",
            "kind": "repository",
            "url": "https://github.com/example-org/menu-kit",
            "availability": "visible_link",
            "quote": "link",
            "evidence_id": "caption-1",
            "offset": 0,
        }
        self.seed("A", "One", resources=[link])
        self.seed("B", "Two", resources=[link], category="ai")
        self.seed("C", "Three", status="irrelevant", routing={"decision": "irrelevant"})
        self.add_post()
        self.akb("add", "--text", "A prompt.", "--type", "prompt")
        found = self.json("stats")
        self.assertEqual(found["sources"]["total"], 5)
        self.assertEqual(sum(found["sources"]["by_status"].values()), 5)
        self.assertEqual(found["sources"]["by_platform"], {"instagram": 4, "manual": 1})
        self.assertEqual(found["knowledge"]["total"], 3)
        self.assertEqual(found["knowledge"]["by_category"], {"ai": 1, "design": 1, "other": 1})
        self.assertEqual(found["resources"]["total"], 2)
        self.assertEqual(found["resources"]["acquired"], 1)
        self.assertEqual(found["index"]["state"], "ready")
        self.assertIn("Sources: 5", self.akb("stats"))


class IndexTests(SearchCase):
    def test_changes_replace_old_text(self):
        key = self.seed("A", "Old lantern title")
        self.seed("A", "New compass title")
        self.assertEqual(self.ids("lantern"), [])
        self.assertEqual(self.ids("compass"), [key])
        self.assertEqual(self.rows("SELECT count(*) AS n FROM documents")[0]["n"], 1)
        self.assertEqual(self.rows("SELECT count(*) AS n FROM search_text")[0]["n"], 1)

    def test_reprocessing_updates_search_without_duplicates(self):
        post = self.add_post()
        self.extract(post, [TOPIC, SUFFICIENT, extraction()])
        self.akb("sync")
        self.assertEqual(self.ids("menu animation", kind="knowledge"), [post["id"]])
        self.extract(post, [TOPIC, SUFFICIENT, extraction()], reprocess=True, fresh=True)
        self.akb("sync")
        self.assertEqual(self.ids("menu animation", kind="knowledge"), [post["id"]])

    def test_pending_changes_are_left_out_and_announced(self):
        key = self.seed("A", "Menu motion")
        self.seed("B", "Menu colors", index=False)
        found = self.json("search", "menu")
        self.assertEqual([item["id"] for item in found["results"]], [key])
        self.assertIn("1 changed", found["notes"][0])
        self.assertEqual(self.json("index", "status")["state"], "waiting")
        self.akb("sync")
        self.assertEqual(len(self.ids("menu")), 2)

    def test_record_changed_outside_the_index_is_detected_and_repaired(self):
        key = self.seed("A", "Menu lantern", "One clip.")
        path = self.job(key) / "knowledge.json"
        save_record(path, {**read_record(path), "title": "Menu compass"})
        self.assertFalse(self.json("search", "lantern")["results"][0]["current"])
        self.assertIn("akb sync", self.akb("search", "lantern"))
        status = self.json("index", "status")
        self.assertEqual((status["state"], status["changed"]), ("stale", [key]))
        self.akb("sync")
        self.assertEqual((self.ids("lantern"), self.ids("compass")), ([], [key]))
        self.assertEqual(self.json("index", "status")["state"], "ready")

    def test_removed_records_leave_the_index(self):
        key = self.seed("A", "Menu lantern")
        self.akb("relevance", "irrelevant", key)
        self.akb("clean", "--remove", "knowledge", "--source-id", key, "--yes")
        self.assertEqual(self.ids("lantern", relevance="irrelevant"), [])
        self.assertEqual(self.rows("SELECT count(*) AS n FROM search_text")[0]["n"], 0)
        self.assertEqual(self.json("index", "status")["missing"], [])
        self.assertEqual(self.json("sources", "get", key)["status"], "irrelevant")
        kept = self.seed("C", "Menu anchor")
        self.akb("relevance", "irrelevant", kept)
        with patch("akb.commands.apply", side_effect=KeyboardInterrupt):
            self.akb("clean", "--remove", "knowledge", "--source-id", kept, "--yes", code=130)
        self.assertEqual(self.ids("anchor", relevance="irrelevant"), [])
        self.akb("sync")
        self.assertEqual(self.ids("anchor", relevance="irrelevant"), [kept])
        lost = self.seed("B", "Menu compass")
        (self.job(lost) / "knowledge.json").unlink()
        self.assertEqual(self.json("index", "status")["missing"], [lost])
        self.akb("sync")
        self.assertEqual(self.ids("compass"), [])

    def test_interrupted_update_continues(self):
        keys = [self.seed(f"I{n}", f"Menu {n}", index=False) for n in range(5)]
        original, calls = search.replace_entry, []

        def interrupted(*args):
            calls.append(args[1])
            if len(calls) == 3:
                raise KeyboardInterrupt
            return original(*args)

        with self.connect() as conn:
            with (
                patch("akb.search.BATCH", 2),
                patch("akb.search.replace_entry", interrupted),
                self.assertRaises(KeyboardInterrupt),
            ):
                search.update(conn, self.config)
        self.assertEqual(len(self.ids("menu")), 2)
        self.assertEqual(self.rows("SELECT count(*) AS n FROM search_pending")[0]["n"], 3)
        self.akb("sync")
        self.assertEqual(sorted(self.ids("menu")), sorted(keys))

    def test_rebuild_restores_a_damaged_index_and_changes_nothing_else(self):
        key = self.seed("A", "Menu motion", creator="Ana")
        self.akb("add", "--text", "Menu prompt text.", "--type", "prompt")
        self.akb("relevance", "relevant", key, "--reason", "Useful")
        self.akb("sync", "--write-note")
        tables = ("sources", "decisions", "records", "resources", "resource_references")
        tables += ("attachments", "visuals")
        before = {name: self.rows(f"SELECT * FROM {name}") for name in tables}
        files = {
            path: path.read_bytes()
            for root in (self.config.workspace / "extractions", self.vault)
            for path in root.rglob("*")
            if path.is_file()
        }
        expected = self.ids("menu")
        with self.connect() as conn, conn:
            conn.execute("DELETE FROM search_text_data")
        self.assertEqual(self.json("search", "menu", code=1)["error"]["code"], "operation_failed")
        for _ in range(2):
            self.assertEqual(self.json("index", "rebuild")["state"], "ready")
            self.assertEqual(self.ids("menu"), expected)
        self.assertEqual({name: self.rows(f"SELECT * FROM {name}") for name in tables}, before)
        self.assertEqual({path: path.read_bytes() for path in files}, files)

    def test_unreadable_record_is_reported_and_the_rest_is_indexed(self):
        bad, good = self.seed("A", "Menu one"), self.seed("B", "Menu two")
        (self.job(bad) / "knowledge.json").write_text("[]", encoding="utf-8")
        found = json.loads(self.akb("index", "rebuild", "--json", code=1).split("\nakb")[0])
        self.assertEqual(found["failed"], [bad])
        self.assertEqual(self.ids("menu"), [good])


class OrdinaryUseTests(SearchCase):
    """Run each command as a user would, without akb sync or akb index rebuild."""

    def setUp(self):
        super().setUp()
        with self.settings.open("a", encoding="utf-8") as settings:
            settings.write('[intelligence]\nscope = ["software development", "UI design"]\n')

    def assertReady(self):
        status = self.json("index", "status")
        self.assertEqual((status["state"], status["waiting"]), ("ready", 0), status)

    def run_extract(self, key: str, replies: list, *options: str, code: int = 0) -> str:
        client = Mock(spec=Ollama)
        client.checked = {"model": {"name": "model", "digest": None}}
        client.check.return_value = client.checked["model"]
        client.chat.side_effect = scripted.replies(replies)
        with patch("akb.cli.Ollama", return_value=client):
            return self.akb("extract", "--source-id", key, "--no-download", *options, code=code)

    def test_imports_extraction_reprocessing_and_decisions(self):
        manual = self.akb("add", "--text", "Prefer a lantern icon.").split()[0]
        self.assertEqual(self.ids("lantern"), [manual])
        self.akb("add", "--text", "Prefer a lantern icon.", "--tag", "beacon", "--title", "Signals")
        self.assertEqual(self.ids("signals", tag="beacon"), [manual])
        self.assertReady()

        key = self.add_post()["id"]
        self.assertEqual(self.ids("animation"), [])
        self.run_extract(key, [TOPIC, SUFFICIENT, extraction()])
        self.assertEqual(self.ids("animation", kind="knowledge"), [key])
        self.assertEqual(len(self.ids("tree", availability="gated")), 1)
        self.assertReady()

        changed = extraction(title="Menu animation for the prompt", category="development")
        self.run_extract(key, [TOPIC, SUFFICIENT, changed], "--reprocess", "--fresh")
        self.assertEqual(self.ids("animation", kind="knowledge", category="design"), [])
        self.assertEqual(self.ids("animation", kind="knowledge", category="development"), [key])
        self.assertReady()

        self.akb("relevance", "irrelevant", key)
        self.assertEqual(self.ids("animation"), [])
        self.assertEqual(self.ids("tree", availability="gated"), [])
        self.assertReady()
        self.akb("relevance", "clear", key)
        self.assertEqual(self.ids("animation", kind="knowledge"), [key])
        self.assertReady()

        self.akb("relevance", "irrelevant", key)
        self.akb("clean", "--remove", "knowledge", "--source-id", key, "--yes")
        self.assertEqual(self.ids("animation", relevance="irrelevant", kind="knowledge"), [])
        self.assertReady()

    def test_resource_changes(self):
        self.akb("add", "--url", "https://github.com/example-org/menu-kit", "--type", "repository")
        key = self.ids("menu-kit")[0]
        self.akb("resources", "update", key, "--name", "Lantern toolkit", "--type", "library")
        self.assertEqual(self.ids("lantern", type="library"), [key])
        self.assertEqual(self.ids(None, type="repository"), [])
        self.akb("resources", "update", key, "--verification", "verified")
        self.assertEqual(self.ids(None, verification="verified"), [key])
        output = self.akb("resources", "attach", key, "--file", self.file("a.md", "Use a compass."))
        self.assertIn("attached", output)
        self.assertEqual(self.ids("compass", acquisition="acquired"), [key])
        attachment = self.json("resources", "show", key)["attachments"][0]["attachment_id"]
        self.akb("resources", "detach", attachment)
        self.assertEqual(self.ids("compass"), [])
        self.assertReady()

    def test_a_locked_note_does_not_delay_the_index(self):
        key = self.seed("A", "Menu lantern")
        with patch("akb.commands.refresh", side_effect=PermissionError):
            self.akb("relevance", "irrelevant", key, code=1)
        self.assertEqual(self.ids("lantern"), [])
        self.assertEqual(self.json("index", "status")["waiting"], 0)

    def test_searching_never_indexes(self):
        self.seed("B", "Menu compass")
        self.seed("A", "Menu lantern", index=False)
        before = self.config.database.read_bytes()
        with patch("akb.search.update") as update, patch("akb.search.rebuild") as rebuild:
            text = self.akb("search", "lantern")
            self.json("search", "lantern")
            self.assertIn("run akb sync", self.akb("stats"))
        update.assert_not_called()
        rebuild.assert_not_called()
        self.assertIn("1 changed entries are left out until you run akb sync", text)
        self.assertEqual(self.config.database.read_bytes(), before)

    def test_lost_and_unregistered_records_are_never_called_current(self):
        key = self.seed("A", "Menu lantern")
        path = self.job(key) / "knowledge.json"
        stored = path.read_bytes()
        path.unlink()
        self.assertFalse(self.json("search", "lantern")["results"][0]["current"])
        self.assertIn("Changed since it was indexed", self.akb("search", "lantern"))
        path.write_bytes(stored)
        with self.connect() as conn, conn:
            # This is the state after an interruption between saving and registering a record.
            conn.execute("DELETE FROM records")
            conn.execute("DELETE FROM record_files")
        with self.connect() as conn:
            search.update(conn, self.config)
        self.assertEqual(self.ids("lantern"), [])
        status = self.json("index", "status")
        self.assertEqual((status["state"], status["unregistered"]), ("stale", [key]))
        self.assertIn("Run akb sync", self.akb("index", "status"))
        self.akb("sync")
        self.assertEqual(self.ids("lantern"), [key])
        self.assertReady()

    def test_a_resource_is_not_current_if_its_source_changed(self):
        tool = {
            "kind": "tool",
            "status": "confirmed_source",
            "text": "Flutter",
            "references": [{"evidence_id": "caption-1", "offset": 0, "length": 7}],
        }
        keys = [self.seed(f"F{n}", f"Lesson {n}", candidates=[tool]) for n in range(12)]
        found = self.json("search", "flutter", "--kind", "resource")["results"][0]
        self.assertTrue(found["current"])
        self.assertEqual(len(found["sources"]), retrieval.MAX_SOURCES)
        self.assertEqual(set(found["resource"]["source_ids"]), set(keys))
        self.assertIn("And 9 more sources", self.akb("search", "flutter", "--kind", "resource"))
        (self.job(found["sources"][0]["source_id"]) / "knowledge.json").write_text("{}", "utf-8")
        found = self.json("search", "flutter", "--kind", "resource")["results"][0]
        self.assertFalse(found["current"])


class MeaningTests(SearchCase):
    def test_results_have_no_score_and_keep_unicode(self):
        title = "Café 配色 🎨 façade"
        self.seed("A", title)
        found = self.json("search", "配色")
        self.assertEqual(found["results"][0]["title"], title)
        fields = json.dumps(found).casefold()
        for word in ('"score"', '"rank"', '"confidence"', "bm25"):
            self.assertNotIn(word, fields)

    def test_withheld_resources_never_look_available(self):
        gated = {
            "name": "prompt",
            "kind": "prompt",
            "url": "",
            "availability": "comment_dm",
            "access": "comment_dm",
            "keyword": "TREE",
            "quote": "Comment TREE for the prompt",
            "evidence_id": "caption-1",
            "offset": 0,
        }
        self.seed("A", "Tree menu", "Comment TREE for the prompt", resources=[gated])
        key = self.ids(None, type="prompt")[0]

        def content() -> str:
            return self.json("search", "--type", "prompt")["results"][0]["resource"]["content"]

        self.akb("resources", "update", key, "--verification", "verified")
        self.assertEqual(content(), "not_available")
        # The user can correct the label, but AKB still has no text to offer.
        self.akb("resources", "update", key, "--availability", "included")
        self.assertEqual(content(), "not_available")
        self.akb("resources", "attach", key, "--url", "https://example.invalid/prompt")
        self.assertEqual(content(), "link_only")
        self.akb("resources", "attach", key, "--file", self.file("p.md", "The real prompt."))
        self.akb("resources", "update", key, "--verification", "unverified")
        self.assertEqual(content(), "acquired")
        self.assertIn("acquired | not verified | content stored", self.akb("search", "prompt"))
        next((self.config.workspace / "library").iterdir()).write_text("Other", encoding="utf-8")
        self.assertEqual(content(), "file_missing")


class MigrationTests(SearchCase):
    def version_two(self) -> bytes:
        """Build a database as the previous release left it, with a decision and a resource."""
        key = self.seed("A", "Menu motion")
        self.akb("add", "--text", "Menu prompt text.", "--type", "prompt")
        with self.connect() as conn, conn:
            decide(conn, key, "relevant", "Mine")
        with self.connect() as conn:
            for row in conn.execute(
                "SELECT name FROM sqlite_schema WHERE type = 'trigger'"
            ).fetchall():
                conn.execute(f"DROP TRIGGER {row['name']}")
            for name in ("search_text", "record_files", "documents", "document_facets"):
                conn.execute(f"DROP TABLE {name}")
            conn.execute("DROP TABLE search_pending")
            conn.execute("PRAGMA user_version = 2")
            conn.commit()
        return self.config.database.read_bytes()

    def test_reading_never_upgrades(self):
        before = self.version_two()
        key = source_key("A")
        self.assertIn("akb sync", self.json("search", "menu", code=1)["error"]["message"])
        self.assertEqual(self.json("index", "status")["state"], "not_created")
        self.assertEqual(self.json("stats")["index"]["state"], "not_created")
        self.assertEqual(self.json("get", key)["title"], "Menu motion")
        self.json("sources", "list")
        self.json("resources", "list")
        self.assertEqual(self.config.database.read_bytes(), before)

    def test_upgrade_keeps_rows_and_builds_the_index(self):
        self.version_two()
        conn = sqlite3.connect(self.config.database)
        tables = ("sources", "decisions", "records", "resources", "attachments")
        before = {name: conn.execute(f"SELECT * FROM {name}").fetchall() for name in tables}
        conn.close()
        self.akb("sync")
        conn = sqlite3.connect(self.config.database)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 13)
            self.assertEqual(
                {name: conn.execute(f"SELECT * FROM {name}").fetchall() for name in tables}, before
            )
        finally:
            conn.close()
        self.assertEqual(len(self.ids("menu")), 2)

    def test_failed_upgrade_leaves_the_database_as_it_was(self):
        self.version_two()
        broken = "BEGIN IMMEDIATE; CREATE TABLE documents (id); SELECT broken; COMMIT;"
        with patch("akb.storage.SEARCH_SCHEMA", broken):
            self.akb("sync", code=1)
        conn = sqlite3.connect(self.config.database)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 2)
        names = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema")}
        conn.close()
        self.assertNotIn("documents", names)
        self.akb("sync")
        self.assertEqual(len(self.ids("menu")), 2)

    def test_version_one_upgrades_in_one_step(self):
        self.config.workspace.mkdir()
        conn = sqlite3.connect(self.config.database)
        conn.executescript(SCHEMA)
        conn.close()
        self.akb("sync")
        self.assertEqual(self.ids("menu"), [])
        self.assertIn("decisions", VERSION_TWO)

    def test_missing_fts5_is_explained_and_other_commands_work(self):
        with patch("akb.search.available", return_value=False):
            self.akb("add", "--text", "Menu notes.")
            self.assertIn("without FTS5", self.akb("sync"))
            self.assertIn("without FTS5", self.json("search", "menu", code=1)["error"]["message"])
            self.assertEqual(self.json("stats")["index"]["state"], "unavailable")
            self.assertEqual(
                self.json("index", "rebuild", code=1)["error"]["code"], "operation_failed"
            )
        self.akb("sync")
        self.assertEqual(len(self.ids("menu")), 1)

    def test_empty_workspace(self):
        for command in (("search", "menu"), ("stats",), ("index", "status"), ("sources", "list")):
            self.assertIn("Import", self.json(*command, code=1)["error"]["message"])
        self.json("index", "rebuild", code=1)
        self.assertFalse(self.config.database.exists())


class SafetyTests(SearchCase):
    def test_hostile_content_stays_data(self):
        hostile = f"{INJECTION} \x1b[2J‮ <script>alert(1)</script>"
        key = self.seed("A", f"Menu \x1b]0;owned\x07 {INJECTION}", hostile, summary=[hostile])
        with (
            patch("subprocess.run") as run,
            patch("subprocess.Popen") as start,
            patch("urllib.request.urlopen") as network,
            patch("socket.socket") as connection,
        ):
            for command in (("search", "menu"), ("get", key), ("evidence", key), ("stats",)):
                text = self.akb(*command)
                self.assertNotIn("\x1b", text)
                self.assertNotIn("‮", text)
            found = self.json("search", "menu")["results"][0]
            self.json("sources", "get", key)
        for call in (run, start, network, connection):
            call.assert_not_called()
        self.assertIn("rm -rf", found["title"])

    def test_half_of_a_surrogate_pair_is_valid_json(self):
        key = self.seed("A", "Menu motion")
        path = self.job(key) / "knowledge.json"
        text = path.read_text(encoding="utf-8").replace("Menu motion", "Menu \\ud83d motion")
        path.write_text(text, encoding="utf-8")
        self.akb("sync")
        self.assertEqual(self.json("get", key)["title"].encode("utf-8").decode("utf-8")[:4], "Menu")
        self.assertEqual(self.ids("motion"), [key])

    def test_reading_needs_no_optional_module(self):
        self.seed("A", "Menu motion")
        blocked = "paddleocr", "paddle", "numpy", "torch", "requests", "ollama", "mcp"
        script = (
            "import sys\n"
            f"for name in {blocked!r}: sys.modules[name] = None\n"
            "from akb.cli import main\n"
            "sys.exit(main(sys.argv[1:]))\n"
        )
        done = subprocess.run(
            [
                sys.executable,
                "-c",
                script,
                "--config",
                str(self.settings),
                "search",
                "menu",
                "--json",
            ],
            capture_output=True,
            check=True,
            timeout=60,
        )
        self.assertEqual(json.loads(done.stdout)["page"]["total"], 1)


if __name__ == "__main__":
    unittest.main()
