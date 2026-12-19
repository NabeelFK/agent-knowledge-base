import contextlib
import io
import json
import math
import unittest
from array import array
from dataclasses import replace
from unittest.mock import patch

from test_authorization import AuthorizationCase
from test_search import SearchCase

from akb import queries, related, retrieval, search, semantic
from akb.errors import AKBError, LocalServiceError, RequestError
from akb.intelligence.ollama import Ollama
from akb.records import decide
from akb.resources import resource_id

MODEL = "synthetic-embed"
# Words with one meaning share a direction. This stands in for a real embedding model.
CONCEPTS = (
    {"animation", "motion", "easing", "spring", "transition"},
    {"portrait", "photo", "lighting", "face"},
    {"database", "query", "storage", "sql"},
    {"carousel", "swipe", "slides"},
)
SIZE = len(CONCEPTS) + 4


def direction(text: str) -> list[float]:
    words = search.WORD.findall(text.casefold())
    vector = [float(sum(word in concept for word in words)) for concept in CONCEPTS]
    # Other words point elsewhere, weakly and in a repeatable way.
    rest = [0.0] * (SIZE - len(CONCEPTS))
    for word in words:
        rest[sum(map(ord, word)) % len(rest)] += 0.05
    return [*vector, *rest]


class FakeOllama:
    """Answers the three requests that embedding needs."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.released = 0
        self.digest = "digest-1"
        self.capabilities: list | None = ["embedding"]
        self.error: Exception | None = None

    def __call__(self, client, route: str, payload: dict | None = None) -> dict:
        if self.error:
            raise self.error
        if route == "/api/tags":
            return {"models": [{"name": MODEL, "size": 1, "digest": self.digest}]}
        if route == "/api/show":
            return {"capabilities": self.capabilities}
        assert route == "/api/embed", route
        if not payload["input"]:
            self.released += 1
            return {}
        self.calls.append(payload)
        return {"embeddings": [direction(text) for text in payload["input"]]}

    @property
    def texts(self) -> list[str]:
        return [text for call in self.calls for text in call["input"]]


class SemanticCase(SearchCase):
    def setUp(self) -> None:
        super().setUp()
        self.ollama = FakeOllama()
        served = patch.object(
            Ollama, "request", lambda client, *args, **options: self.ollama(client, *args)
        )
        served.start()
        self.addCleanup(served.stop)
        self.set(semantic=True, embedding_model=MODEL, dimensions=0)

    def set(self, **values) -> None:
        self.config = replace(self.config, search=replace(self.config.search, **values))

    def embed(self, **options) -> int:
        with self.connect() as conn:
            self.assertEqual(semantic.prepare(conn, self.config), [])
            return semantic.embed(conn, self.config, **options)

    def look(self, text: str, mode: str | None = None, filters=None, **options) -> dict:
        with self.connect() as conn:
            return retrieval.search(conn, self.config, text, filters, mode=mode, **options)

    def found(self, *args, **options) -> list[str]:
        return [item["id"] for item in self.look(*args, **options)["results"]]

    def library(self) -> tuple[str, str, str]:
        spring = self.seed(
            "SPRING", "Spring easing", summary=["Use spring easing for a natural transition."]
        )
        light = self.seed("LIGHT", "Window light", summary=["A portrait needs soft lighting."])
        store = self.seed("STORE", "Saving rows", summary=["Keep each query next to its storage."])
        return spring, light, store


class SemanticIndexTests(SemanticCase):
    def test_passages_follow_the_index_and_unchanged_vectors_are_kept(self):
        self.library()
        self.assertGreater(self.embed(), 0)
        # Indexing frees the model's memory, and a run without work never loads it.
        self.assertEqual(self.ollama.released, 1)
        self.assertEqual(self.embed(), 0)
        self.assertEqual(self.ollama.released, 1)
        self.ollama.calls.clear()
        spring = self.seed(
            "SPRING",
            "Spring easing",
            summary=["Use spring easing for a natural transition."],
            concepts=["Motion shows where something went."],
        )
        with self.connect() as conn:
            self.assertEqual(semantic.state(conn, self.config)["state"], "waiting")
            self.assertEqual(semantic.embed(conn, self.config), 1)
            self.assertEqual(semantic.state(conn, self.config)["state"], "ready")
        self.assertEqual(self.ollama.texts, ["Spring easing\nMotion shows where something went."])
        # Relevance can hide completed text without throwing away its existing vectors.
        with self.connect() as conn:
            decide(conn, spring, "irrelevant", "")
            search.update(conn, self.config)
            left = conn.execute(
                "SELECT count(*) FROM semantic_passages WHERE entry_id = ?", (spring,)
            ).fetchone()[0]
        self.assertGreater(left, 0)
        self.assertNotIn(spring, self.found("motion"))
        self.assertIn(spring, self.found("motion", scope="completed"))
        self.akb("clean", "--source-id", spring, "--remove", "knowledge", "--yes")
        with self.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM semantic_passages WHERE entry_id = ?", (spring,)
                ).fetchone()[0],
                0,
            )

    def test_rebuilding_the_full_text_index_keeps_vectors(self):
        self.library()
        self.embed()
        with self.connect() as conn:
            before = [
                tuple(row)
                for row in conn.execute(
                    "SELECT id, hash, vector FROM semantic_passages ORDER BY id"
                )
            ]
            self.assertEqual(search.rebuild(conn, self.config), [])
            after = [
                tuple(row)
                for row in conn.execute(
                    "SELECT id, hash, vector FROM semantic_passages ORDER BY id"
                )
            ]
        self.assertTrue(before)
        self.assertEqual(before, after)

    def test_an_interrupted_run_keeps_finished_batches(self):
        for number in range(30):
            self.seed(f"ITEM{number}", f"Note {number}", summary=[f"Motion rule number {number}."])
        with self.connect() as conn:
            semantic.prepare(conn, self.config)

            def stop(done, left):
                raise KeyboardInterrupt

            with self.assertRaises(KeyboardInterrupt):
                semantic.embed(conn, self.config, progress=stop)
            total = semantic.state(conn, self.config)
            self.assertEqual(total["passages"] - total["waiting"], semantic.BATCH)
            self.assertEqual(semantic.embed(conn, self.config), total["passages"] - semantic.BATCH)

    def test_vectors_of_another_model_are_never_compared(self):
        self.library()
        count = self.embed()
        self.ollama.digest = "digest-2"
        found = self.look("motion")
        self.assertEqual(found["mode"], "keyword")
        self.assertIn("changed", found["notes"][0])
        with self.connect() as conn:
            # A routine update must not throw away every vector for a changed model.
            with self.assertRaises(semantic.Unavailable):
                semantic.embed(conn, self.config)
            self.assertEqual(semantic.waiting(conn), 0)
            self.assertEqual(semantic.embed(conn, self.config, renew=True), count)
        self.assertEqual(self.look("motion")["mode"], "hybrid")

    def test_model_checks(self):
        self.library()
        self.ollama.capabilities = ["completion"]
        with self.connect() as conn:
            semantic.prepare(conn, self.config)
            with self.assertRaisesRegex(semantic.Unavailable, "does not create embeddings"):
                semantic.embed(conn, self.config)
        self.ollama.capabilities = ["embedding"]
        self.set(embedding_model="missing-model")
        with self.connect() as conn, self.assertRaisesRegex(semantic.Unavailable, "missing"):
            semantic.embed(conn, self.config)
        self.set(embedding_model="some-model:cloud")
        with self.connect() as conn, self.assertRaisesRegex(semantic.Unavailable, "Cloud"):
            semantic.embed(conn, self.config)
        self.assertEqual(self.ollama.calls, [])

    def test_low_memory_stops_before_a_model_is_loaded(self):
        self.library()
        self.config = replace(self.config, watch=replace(self.config.watch, min_memory_mib=4096))
        with self.connect() as conn, patch.object(semantic, "available_memory_mib", lambda: 100):
            semantic.prepare(conn, self.config)
            with self.assertRaisesRegex(semantic.Unavailable, "100 MiB"):
                semantic.embed(conn, self.config)
        self.assertEqual(self.ollama.calls, [])

    def test_request_options_and_shorter_vectors(self):
        self.library()
        self.set(dimensions=6)
        self.embed()
        call = self.ollama.calls[0]
        self.assertEqual(call["dimensions"], 6)
        self.assertEqual(call["options"], {"num_gpu": 0})
        self.assertEqual(call["keep_alive"], "1m")
        with self.connect() as conn:
            # The synthetic server ignored the size, as an older one would.
            self.assertEqual(semantic.state(conn, self.config)["dimensions"], 6)
            row = conn.execute("SELECT vector FROM semantic_passages").fetchone()
        vector = semantic.unpack(row["vector"])
        self.assertEqual(len(vector), 6)
        self.assertAlmostEqual(math.sqrt(sum(value * value for value in vector)), 1, places=5)
        self.set(gpu=True, dimensions=0)
        with self.connect() as conn:
            semantic.embed(conn, self.config, renew=True)
        self.assertNotIn("options", self.ollama.calls[-1])
        self.assertNotIn("dimensions", self.ollama.calls[-1])

    def test_malformed_vectors_are_refused(self):
        client = Ollama(self.config.ollama)
        for reply in ([], [[]], [["1"]], [[1.0], [2.0]], [[True]], None):
            with (
                self.subTest(reply=reply),
                patch.object(Ollama, "check", lambda *args: {}),
                patch.object(
                    Ollama, "request", lambda *args, reply=reply, **options: {"embeddings": reply}
                ),
                self.assertRaises(AKBError),
            ):
                client.embed(MODEL, ["one"])
        with self.assertRaises(AKBError):
            semantic.unit([0.0, 0.0])

    def test_passages_are_bounded_and_put_the_best_text_first(self):
        entry = search.Entry("knowledge", True)
        entry.add("content", "Imported sentence. " * 200)
        entry.add("title", "Title")
        entry.add("summary", "Summary")
        entry.frames.append(("visual-1", "A carousel"))
        found = semantic.passages(entry, 4)
        self.assertEqual(
            [item.field for item in found], ["title", "summary", "unverified", "content"]
        )
        self.assertEqual(found[2].reference, "visual-1")
        long = "word " * 1000
        parts = list(semantic.chunks(long))
        self.assertEqual(" ".join(parts).split(), long.split())
        self.assertLessEqual(max(map(len, parts)), semantic.CHUNK)
        self.assertEqual(
            "".join(semantic.chunks("字" * 2000)), "字" * 2000, "Text without spaces is kept"
        )

    def test_both_products_agree(self):
        left, right = [0.5, -1.0, 2.0], array("f", [1.0, 2.0, 0.25])
        self.assertAlmostEqual(semantic.multiplied(left, right), semantic.product(left, right))


class HybridSearchTests(SemanticCase):
    def test_meaning_finds_what_words_miss(self):
        spring, light, _ = self.library()
        self.assertEqual(self.look("motion", "keyword")["results"], [])
        self.embed()
        found = self.look("motion")
        self.assertEqual((found["mode"], found["match"]), ("hybrid", "meaning"))
        self.assertEqual([item["id"] for item in found["results"]], [spring])
        match = found["results"][0]["match"]
        self.assertEqual(match["found_by"], ["meaning"])
        self.assertEqual(match["excerpt"], "Use spring easing for a natural transition.")
        self.assertEqual(match["origin"], "extracted")
        self.assertEqual(match["evidence"], [{"source_id": spring, "evidence_id": "caption-1"}])
        self.assertEqual(self.found("face photo"), [light])

    def test_word_matches_stay_and_agreement_ranks_first(self):
        spring, light, store = self.library()
        both = self.seed("BOTH", "Motion basics", summary=["Motion and easing explained."])
        only = self.seed("ONLY", "Motion sickness", summary=["Unrelated words here entirely."])
        self.set(min_similarity=0.95)
        self.embed()
        found = self.look("motion")
        order = [item["id"] for item in found["results"]]
        self.assertEqual(order[0], both)
        self.assertEqual(set(order), {both, only, spring})
        self.assertEqual(found["results"][0]["match"]["found_by"], ["words", "meaning"])
        self.assertEqual(found["match"], "all")
        # Every page is a part of the same order.
        pages = [self.found("motion", limit=1, offset=number) for number in range(4)]
        self.assertEqual([key for page in pages for key in page], order)

    def test_a_close_meaning_ranks_before_a_few_shared_words(self):
        spring, light, _ = self.library()
        shared = self.seed("SHARED", "Make something", summary=["Make things while you wait."])
        self.embed()
        found = self.look("make motion while waiting")
        self.assertEqual(found["match"], "any")
        self.assertEqual([item["id"] for item in found["results"]], [spring, shared])
        self.assertEqual(found["results"][1]["match"]["found_by"], ["words"])

    def test_filters_limits_and_hidden_entries_apply(self):
        spring, *_ = self.library()
        other = self.seed("OTHER", "Timing", summary=["Easing and spring."], category="code")
        hidden = self.seed("HIDDEN", "Easing", summary=["Easing."], status="irrelevant")
        self.embed()
        self.assertEqual(set(self.found("motion")), {spring, other})
        self.assertNotIn(hidden, self.found("motion"))
        code = search.Filters({"category": ("code",)})
        self.assertEqual(self.found("motion", filters=code), [other])
        self.set(candidates=1)
        self.assertEqual(len(self.found("motion")), 1)
        self.set(candidates=50, min_similarity=1.0)
        self.assertEqual(self.found("motion"), [])
        self.set(min_similarity=0.4, results=1)
        self.assertEqual(self.look("motion")["page"]["limit"], 1)
        self.assertEqual(self.look("motion", limit=2)["page"]["returned"], 2)

    def test_completed_scope_keeps_relevance_filters_with_semantic_matching(self):
        from akb import collections

        finished = self.seed("HiddenMotion", "Easing", summary=["Easing and spring."])
        incomplete = self.seed(
            "UnfinishedMotion", "Easing", summary=["Easing."], status="incomplete"
        )
        with self.connect() as conn:
            with conn:
                for key in (finished, incomplete):
                    decide(conn, key, "review")
            collections.create(conn, "Motion")
            collections.change_members(
                conn, "Motion", [("source", finished), ("source", incomplete)], add=True
            )
            search.update(conn, self.config)
        self.embed()
        filters = search.Filters({"relevance": ("review",)}, collection="Motion")
        for mode in ("semantic", "hybrid"):
            found = self.look("motion", mode, filters=filters, scope="completed")
            self.assertEqual([item["id"] for item in found["results"]], [finished])
        # An older semantic index would omit the hidden record. Explicit embedding fills the gap.
        with self.connect() as conn, conn:
            conn.execute("DELETE FROM semantic_passages WHERE entry_id = ?", (finished,))
        self.assertGreater(self.embed(), 0)
        self.assertEqual(
            self.found("motion", "semantic", filters=filters, scope="completed"), [finished]
        )

    def test_exact_requests_and_browsing_do_not_use_the_model(self):
        self.library()
        self.embed()
        self.ollama.calls.clear()
        for text in ('"spring easing"', "eas*"):
            self.assertEqual(self.look(text)["mode"], "keyword")
        browse = self.look(None, filters=search.Filters({"category": ("design",)}))
        self.assertEqual(browse["mode"], "browse")
        self.assertEqual(browse["results"][0]["match"]["found_by"], [])
        self.assertEqual(self.ollama.calls, [])
        self.assertEqual(self.look('"spring easing"', "semantic")["mode"], "semantic")

    def test_keyword_search_survives_every_semantic_problem(self):
        spring, *_ = self.library()
        self.assertIn("akb index embed", self.look("spring")["notes"][0])
        self.embed()
        self.ollama.error = LocalServiceError("Local Ollama did not respond.")
        found = self.look("spring")
        self.assertEqual([item["id"] for item in found["results"]], [spring])
        self.assertEqual(found["mode"], "keyword")
        self.assertIn("did not respond", found["notes"][0])
        with self.assertRaises(semantic.Unavailable) as raised:
            self.look("spring", "semantic")
        self.assertEqual(raised.exception.code, "semantic_unavailable")
        self.set(semantic=False)
        found = self.look("spring")
        self.assertEqual((found["mode"], found["notes"]), ("keyword", []))
        with self.assertRaises(semantic.Unavailable):
            self.look("spring", "hybrid")
        with self.assertRaises(RequestError):
            self.look("spring", "other")

    def test_the_first_pass_agrees_with_an_exact_comparison(self):
        for number in range(40):
            self.seed(
                f"N{number}",
                f"Note {number}",
                summary=[f"Motion {'easing ' * (number % 5)}and query {'sql ' * (number % 7)}"],
            )
        self.embed()
        exact = self.found("motion easing", "semantic", limit=10)
        with patch.object(semantic, "RESCORE", 60):
            self.assertEqual(self.found("motion easing", "semantic", limit=3), exact[:3])


class VisualTests(SemanticCase):
    def frames(self) -> tuple[str, list[str]]:
        key = self.seed(
            "FRAMES",
            "Interface tour",
            observations=(
                {"frame_id": "frame-1", "seconds": 1.0, "text": "A settings page with a switch."},
                {"frame_id": "frame-2", "seconds": 5.0, "text": "Slides that move sideways."},
            ),
            index=False,
        )
        names = [f"visual-{number:024x}" for number in (1, 2)]
        with self.connect() as conn:
            with conn:
                for number, name in enumerate(names, 1):
                    payload = {"frame_id": f"frame-{number}", "evidence_ids": ["caption-1"]}
                    conn.execute(
                        "INSERT INTO visuals(id, source_id, seconds, file, sha256, payload, "
                        "selected, review, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, '', ?, 1, 'automatic', '', '')",
                        (name, key, number * 4 - 3, f"visuals/{name}.jpg", json.dumps(payload)),
                    )
            search.update(conn, self.config)
        return key, names

    def test_frames_are_ranked_by_words_without_a_model(self):
        key, names = self.frames()
        self.seed("PLAIN", "Settings without frames")
        self.set(semantic=False)
        found = self.look("settings", filters=search.Filters(visuals=True))
        self.assertEqual([item["id"] for item in found["results"]], [key])
        frames = found["results"][0]["frames"]
        self.assertEqual([item["visual_id"] for item in frames], names)
        self.assertEqual(frames[0]["words"], ["settings"])
        self.assertEqual(frames[0]["origin"], "unverified_observation")
        self.assertEqual(frames[1]["found_by"], [])
        self.assertNotIn("frames", self.look("settings")["results"][0])
        # A short word never matches the start of a longer one.
        frames = self.look("set sideways", filters=search.Filters(visuals=True))
        self.assertEqual(frames["results"][0]["frames"][0]["words"], ["sideways"])

    def test_frames_are_found_by_meaning(self):
        key, names = self.frames()
        self.embed()
        found = self.look("carousel", filters=search.Filters(visuals=True))
        self.assertEqual([item["id"] for item in found["results"]], [key])
        frame = found["results"][0]["frames"][0]
        self.assertEqual((frame["visual_id"], frame["found_by"]), (names[1], ["meaning"]))
        from akb.intelligence.visuals import review_visual

        with self.connect() as conn:
            review_visual(conn, names[1], "rejected")
        self.assertNotIn(
            key, self.found("carousel", "semantic", filters=search.Filters(visuals=True))
        )


class RelatedTests(SemanticCase):
    def near(self, key: str, filters=None, **options) -> dict:
        with self.connect() as conn:
            return related.related(conn, self.config, key, filters, **options)

    def reasons(self, key: str, **options) -> dict:
        return {
            item["id"]: {reason["kind"]: reason["values"] for reason in item["reasons"]}
            for item in self.near(key, **options)["results"]
        }

    def test_reasons_without_a_model(self):
        self.set(semantic=False)
        resource = {
            "type": "repository",
            "name": "owner/kit",
            "availability": "visible-link",
            "url": "https://github.com/owner/kit",
            "access": "",
            "keyword": "",
            "evidence": [],
        }
        one = self.seed("ONE", "Animation toolkit", tags=("motion",), summary=["Spring timing."])
        two = self.seed("TWO", "Animation toolkit review", tags=("motion",))
        three = self.seed("THREE", "Something else")
        self.seed("FOUR", "Nothing in common")
        key = resource_id("repository", resource["url"])
        with self.connect() as conn:
            with conn:
                conn.execute(
                    "INSERT INTO resources(id, type, name, url, availability, created_at, "
                    "updated_at) VALUES (?, 'repository', 'owner/kit', ?, 'visible-link', '', '')",
                    (key, resource["url"]),
                )
                conn.executemany(
                    "INSERT INTO resource_references(resource_id, source_id, access, keyword, url, "
                    "evidence, created_at) VALUES (?, ?, '', '', ?, '[]', '')",
                    [(key, source, resource["url"]) for source in (one, three)],
                )
            search.update(conn, self.config)
        found = self.reasons(one)
        self.assertEqual(set(found), {two, three})
        self.assertEqual(found[three], {"resource": ["owner/kit"]})
        self.assertEqual(found[two]["tags"], ["motion"])
        self.assertEqual(found[two]["words"], ["animation", "toolkit"])
        self.assertEqual(self.ollama.calls, [])
        # A source that mentions a resource is already listed with it.
        self.assertNotIn(one, self.reasons(key))
        page = self.near(one, limit=1)["page"]
        self.assertEqual((page["total"], page["next_offset"]), (2, 1))

    def test_meaning_uses_stored_vectors_only(self):
        spring, light, _ = self.library()
        other = self.seed("OTHER", "Interface timing", summary=["Motion guides attention."])
        self.embed()
        self.ollama.calls.clear()
        self.ollama.error = LocalServiceError("stopped")
        found = self.reasons(spring)
        self.assertEqual(found[other], {"meaning": []})
        self.assertNotIn(light, found)
        self.assertEqual(self.ollama.calls, [])
        # Two notes need a closer meaning than a question and a note.
        self.set(min_similarity=0.85)
        self.assertNotIn(other, self.reasons(spring))
        self.set(min_similarity=0.4)
        only = search.Filters({"kind": ("resource",)})
        self.assertEqual(self.near(spring, only)["results"], [])

    def test_unknown_and_unfinished_entries(self):
        waiting = self.seed("WAIT", "Not finished", index=False)
        with self.connect() as conn, conn:
            conn.execute(search.CREATE)
        with self.assertRaisesRegex(RequestError, "no searchable knowledge"):
            self.near(waiting)
        for key in ("instagram-missing", "res-00000000000000000000", "'; DROP TABLE"):
            with self.subTest(key=key), self.assertRaises(RequestError) as raised:
                self.near(key)
            self.assertEqual(raised.exception.code, "not_found")


class CommandTests(SemanticCase):
    def run_command(self, handler, **values):
        args = {"json": False, "limit": None, "offset": 0, **values}
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = handler(self.config, type("Args", (), args))
        return code, output.getvalue(), errors.getvalue()

    def test_embed_status_related_and_remove(self):
        spring, *_ = self.library()
        other = self.seed("OTHER", "Interface timing", summary=["Motion guides attention."])
        index = queries.index_command
        code, text, progress = self.run_command(index, action="embed", remove=False)
        self.assertEqual(code, 0)
        self.assertIn("up to date", text)
        self.assertIn("0 waiting", progress)
        self.assertIn("Semantic index", self.run_command(index, action="status")[1])
        text = self.run_command(queries.related_command, id=spring, kind=None, collection=None)[1]
        self.assertIn(other, text)
        self.assertIn("Similar meaning", text)
        code, text, _ = self.run_command(index, action="embed", remove=True, json=True)
        self.assertEqual(json.loads(text)["semantic"]["state"], "not_created")
        with self.connect() as conn:
            self.assertFalse(semantic.created(conn))
        self.assertEqual(self.found("spring"), [spring])

    def test_embed_writes_nothing_without_a_usable_model(self):
        self.library()
        self.ollama.error = LocalServiceError("stopped")
        with self.assertRaises(semantic.Unavailable):
            self.run_command(queries.index_command, action="embed", remove=False)
        with self.connect() as conn:
            self.assertFalse(semantic.created(conn))

    def test_ordinary_updates_add_vectors_and_never_fail_because_of_them(self):
        self.library()
        self.embed()
        self.seed("NEW", "New note", summary=["Motion."], index=False)
        self.ollama.error = LocalServiceError("stopped")
        errors = io.StringIO()
        with self.connect() as conn, contextlib.redirect_stderr(errors):
            self.assertEqual(queries.update_index(conn, self.config), [])
            self.assertGreater(semantic.waiting(conn), 0)
            self.assertIn("stopped", errors.getvalue())
            self.ollama.error = None
            queries.update_index(conn, self.config)
            self.assertEqual(semantic.waiting(conn), 0)


class AgentTests(AuthorizationCase):
    def setUp(self) -> None:
        super().setUp()
        self.ollama = FakeOllama()
        served = patch.object(
            Ollama, "request", lambda client, *args, **options: self.ollama(client, *args)
        )
        served.start()
        self.addCleanup(served.stop)
        self.spring = self.seed("SPRING", "Spring easing", summary=["Use spring easing here."])
        self.other = self.seed("OTHER", "Interface timing", summary=["Motion guides attention."])
        for key, value in (
            ("search.embedding_model", MODEL),
            ("search.dimensions", "0"),
            ("search.semantic", "true"),
            ("search.results", "7"),
        ):
            self.json("config", "set", key, value)
        self.assertEqual(self.json("index", "embed")["semantic"]["state"], "ready")
        self.json("permissions", "profile", "read-only", "--yes")
        self.ollama.calls.clear()

    def test_an_agent_needs_a_grant_for_the_local_model(self):
        found = self.gateway.invoke("knowledge.search", {"query": "transition"})
        self.assertEqual((found["mode"], found["results"]), ("keyword", []))
        self.assertEqual(found["page"]["limit"], 7)
        self.assertIn("may not use", found["notes"][0])
        for mode in ("hybrid", "semantic"):
            self.assert_denied(
                "permission_denied", "knowledge.search", {"query": "motion", "mode": mode}
            )
        self.assert_denied("invalid_request", "knowledge.search", {"query": "x", "mode": "other"})
        self.assertEqual(self.ollama.calls, [])
        self.grant("intelligence.local")
        found = self.gateway.invoke("knowledge.search", {"query": "transition"})
        self.assertEqual(found["mode"], "hybrid")
        self.assertEqual({item["id"] for item in found["results"]}, {self.spring, self.other})
        self.json("permissions", "revoke", "visuals.read")
        self.assert_denied(
            "permission_denied", "knowledge.search", {"query": "motion", "visuals": True}
        )

    def test_related_knowledge_needs_no_model_and_respects_the_result_limit(self):
        found = self.gateway.invoke("knowledge.related", {"id": self.spring})
        self.assertEqual([item["id"] for item in found["results"]], [self.other])
        self.assertEqual(found["results"][0]["reasons"], [{"kind": "meaning", "values": []}])
        self.assertEqual(self.ollama.calls, [])
        self.assert_denied("invalid_request", "knowledge.related", {"id": "../state"})
        self.assert_denied(
            "operation_limit_exceeded", "knowledge.related", {"id": self.spring, "limit": 21}
        )

    def test_command_line(self):
        found = self.json("search", "transition", "--mode", "semantic")
        self.assertEqual(found["mode"], "semantic")
        found = self.json("related", self.spring)
        self.assertEqual(found["results"][0]["id"], self.other)
        self.assertEqual(self.json("index", "status")["semantic"]["state"], "ready")


if __name__ == "__main__":
    unittest.main()
