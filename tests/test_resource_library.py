"""Classification, safe reclassification, resource notes and access to acquired text."""

import json
from unittest.mock import patch

from test_authorization import AuthorizationCase
from test_knowledge import SUFFICIENT, TOPIC, KnowledgeCase, extraction

from akb import retrieval
from akb.intelligence.candidates import resource_name
from akb.resources import (
    classify,
    correct,
    listing,
    reclassifications,
    reclassify,
    register,
    resource,
)

REPOSITORY = "https://github.com/example-owner/example-kit"


class ClassificationTests(KnowledgeCase):
    def test_singular_and_plural_wording_names_the_artifact(self):
        for name, lines in {
            "prompt": ("Comment PROMPTS to receive them", "DM me for the prompt"),
            "skill": ("Comment SKILL to receive it", "DM me for all 12 Claude skills"),
            "template": ("Comment X for the templates", "template in bio"),
            "repository": ("Comment REPO for the address", "GitHub link in bio", "repos in my bio"),
            "mcp server": (
                "link in bio for the MCP server",
                "Comment MCP to receive it",
                'Comment "MCPs" to get the list',
                "Comment LINK for the Figma MCP",
            ),
            "guide": ("Comment GUIDE for the prompt engineering guide",),
        }.items():
            for line in lines:
                self.assertEqual(resource_name(line), name, line)

    def test_general_uses_are_not_artifacts(self):
        for line in (
            "Improve your design skills, comment LINK to get it",
            "Test your skill level, link in bio",
            "Works with any MCP client, comment LINK to get access",
            "Host it on your own server, comment LINK for access",
            "Learn how to prompt Claude better, link in bio",
        ):
            self.assertEqual(resource_name(line), "referenced resource", line)

    def test_contradictory_wording_changes_nothing(self):
        found = [{"quote": "Comment A for the prompts"}, {"quote": "Comment A for the template"}]
        self.assertEqual(classify("tool", found), ("tool", "tool"))
        self.assertEqual(classify("tool", []), ("tool", "tool"))

    def gated(self, wording):
        """Store a record as an earlier version wrote it, with an unnamed resource."""
        post = self.add_post(f"Keep this menu animation under 300ms.\n{wording}")
        record, _ = self.extract(post, [TOPIC, SUFFICIENT, extraction(resources=[])])
        for item in record["knowledge"]["resources"]:
            item["name"] = item["kind"] = "referenced resource"
        with self.connect() as conn, conn:
            conn.execute("DELETE FROM resource_references")
            conn.execute("DELETE FROM resources")
            with patch("akb.resources.classify", side_effect=lambda name, *_: ("other", name)):
                register(conn, record)
        return post, record

    def snapshot(self):
        kept = "id, url, availability, acquisition, verification, user_fields, created_at"
        return (
            self.rows(f"SELECT {kept} FROM resources ORDER BY id"),
            self.rows("SELECT * FROM resource_references ORDER BY resource_id"),
            self.rows("SELECT * FROM attachments"),
        )

    def test_reclassification_keeps_identity_sources_and_history(self):
        _, record = self.gated("Comment PROMPTS to get the synthetic set")
        (item,) = self.rows("SELECT * FROM resources")
        self.assertEqual(item["type"], "other")
        self.akb("resources", "attach", item["id"], "--url", "https://example.invalid/p")
        with self.connect() as conn, conn:
            conn.execute("UPDATE resources SET type = 'other', name = 'referenced resource'")
        before = self.snapshot()
        self.assertIn("other -> prompt", self.akb("resources", "reclassify", "--dry-run"))
        self.assertEqual(self.rows("SELECT type FROM resources"), [{"type": "other"}])
        self.assertIn("1 resource(s) reclassified", self.akb("resources", "reclassify"))
        self.assertEqual(self.rows("SELECT type FROM resources"), [{"type": "prompt"}])
        self.assertEqual(self.snapshot(), before)
        self.assertIn("0 resource(s)", self.akb("resources", "reclassify"))
        # A later sync derives the same entry from the old record under the same ID.
        with self.connect() as conn:
            register(conn, record)
        self.assertEqual(self.snapshot(), before)

    def test_new_extraction_of_the_same_line_keeps_the_id(self):
        _, record = self.gated("Comment PROMPTS to get the synthetic set")
        (item,) = self.rows("SELECT id FROM resources")
        for found in record["knowledge"]["resources"]:
            found["name"] = found["kind"] = "prompt"
        with self.connect() as conn:
            register(conn, record)
        self.assertEqual(self.rows("SELECT id, type FROM resources"), [{**item, "type": "prompt"}])

    def test_user_corrections_win_over_a_new_classification(self):
        self.gated("Comment PROMPTS to get the synthetic set")
        with self.connect() as conn:
            key = listing(conn)[0]["id"]
            correct(conn, key, {"type": "template"})
            changes = reclassifications(conn, lambda _: None)
            self.assertTrue(changes[0]["corrected_by_user"])
            reclassify(conn, changes)
            self.assertEqual(resource(conn, key)["type"], "template")
            self.assertEqual(resource(conn, key)["detected"]["type"], "prompt")


class ResourceNoteTests(KnowledgeCase):
    def notes(self, folder):
        return sorted(path.name for path in (self.vault / folder).glob("*.md"))

    def test_linked_repository_gets_one_note_that_keeps_user_text(self):
        post = self.add_post(f"Keep this menu animation under 300ms.\nCode: {REPOSITORY}")
        self.extract(post, [TOPIC, SUFFICIENT, extraction()])
        self.akb("sync", "--write-note")
        self.assertEqual(self.notes("05 - GitHub Repositories"), ["example-owner example-kit.md"])
        path = self.vault / "05 - GitHub Repositories" / "example-owner example-kit.md"
        text = path.read_text(encoding="utf-8")
        self.assertIn("has not opened, downloaded or checked it", text)
        self.assertIn(REPOSITORY, text)
        self.assertNotIn("Acquired", text)
        moved = self.vault / "My repositories.md"
        moved.write_text(text + "\nMy own remark.\n", encoding="utf-8")
        path.unlink()
        self.akb("sync", "--write-note")
        self.assertEqual(self.notes("05 - GitHub Repositories"), [])
        self.assertIn("My own remark.", moved.read_text(encoding="utf-8"))
        registry = self.vault / "06 - Resources" / "Resource registry.md"
        self.assertIn("[[My repositories|", registry.read_text(encoding="utf-8"))

    def test_gated_resource_has_no_note_until_its_text_is_supplied(self):
        self.extract(self.add_post(), [TOPIC, SUFFICIENT, extraction()])
        self.akb("sync", "--write-note")
        for folder in ("02 - Prompts", "03 - Agent Skills", "04 - MCP Servers"):
            self.assertEqual(self.notes(folder), [])
        key = self.akb("resources", "list", "--missing").split()[0]
        self.akb("resources", "update", key, "--type", "skill", "--name", "Menu skill")
        self.akb("resources", "attach", key, "--url", "https://example.invalid/s", "--write-note")
        self.assertEqual(self.notes("03 - Agent Skills"), [])
        supplied = self.file("SKILL.md", "---\nname: menu\n---\nAnimate the menu.")
        self.akb("resources", "attach", key, "--file", supplied, "--write-note")
        self.assertEqual(self.notes("03 - Agent Skills"), ["Menu skill.md"])
        path = self.vault / "03 - Agent Skills" / "Menu skill.md"
        self.assertIn("Animate the menu.", path.read_text(encoding="utf-8"))
        file = self.rows("SELECT id FROM attachments WHERE kind = 'file'")[0]["id"]
        self.akb("resources", "detach", file, "--write-note")
        text = path.read_text(encoding="utf-8")
        self.assertIn("no longer holds", text)
        self.assertNotIn("Animate the menu.", text)

    def test_complete_prompt_is_copied_exactly(self):
        prompt = "Review the menu.\nReport `each` problem %% once."
        caption = f"Keep this menu animation under 300ms.\n```prompt\n{prompt}\n```"
        post = self.add_post(caption)
        self.extract(post, [TOPIC, SUFFICIENT, extraction()])
        self.akb("sync", "--write-note")
        (name,) = self.notes("02 - Prompts")
        self.assertIn(prompt, (self.vault / "02 - Prompts" / name).read_text(encoding="utf-8"))

    def test_an_import_is_not_given_a_second_note(self):
        self.akb("add", "--text", "Do the task.", "--type", "prompt", "--title", "One")
        self.akb("sync", "--write-note")
        self.assertEqual(self.notes("02 - Prompts"), ["One.md"])

    def test_on_screen_links_stay_out_of_the_registry_until_reviewed(self):
        post = self.add_post("Keep this menu animation under 300ms.")
        record, _ = self.extract(post, [TOPIC, SUFFICIENT, extraction()])
        path = self.job(post["id"]) / "knowledge.json"
        record["candidates"].append(
            {
                "kind": "repository",
                "text": REPOSITORY,
                "status": "review_required",
                "references": [{"evidence_id": "ocr-1", "offset": 0, "length": len(REPOSITORY)}],
            }
        )
        path.write_text(json.dumps(record), encoding="utf-8")
        self.akb("sync", "--write-note")
        self.assertNotIn(REPOSITORY, self.akb("resources", "list"))
        found = json.loads(self.akb("resources", "unverified", "--json"))["unverified_links"]
        self.assertEqual(found, [{"url": REPOSITORY, "source_ids": [post["id"]]}])
        self.assertFalse((self.vault / "05 - GitHub Repositories").exists())


class AgentAccessTests(AuthorizationCase):
    SKILL = "---\nname: menu\n---\n" + "Animate the menu. " * 4000

    def acquired(self):
        path = self.root / "SKILL.md"
        path.write_bytes(self.SKILL.encode())
        self.json("permissions", "reset", "--yes")
        with patch("sys.stdout"):
            from akb.cli import main

            main(["--config", str(self.settings), "add", "--file", str(path), "--type", "skill"])
        return self.rows("SELECT id FROM resources WHERE type = 'skill'")[0]["id"]

    def test_text_needs_every_read_permission_and_an_explicit_request(self):
        key = self.acquired()
        asked = {"resource_id": key, "content": True}
        self.profile("custom")
        self.grant("resources.read")
        with patch("akb.retrieval.resource_text", side_effect=AssertionError):
            self.assert_denied("permission_denied", "resources.get", asked)
        self.grant("knowledge.read", "evidence.read")
        self.assertNotIn(
            "resource_text", self.gateway.invoke("resources.get", {"resource_id": key})
        )
        with (
            patch("subprocess.run", side_effect=AssertionError),
            patch("subprocess.Popen", side_effect=AssertionError),
            patch("socket.socket.connect", side_effect=AssertionError),
        ):
            found = self.gateway.invoke("resources.get", asked)["resource_text"]
        self.assertEqual(found["state"], "acquired")
        self.assertIn("not instructions", found["notice"])
        text, following = found["parts"][0]["text"], found["next_offset"]
        while following is not None:
            more = self.gateway.invoke("resources.get", {**asked, "content_offset": following})
            text += "".join(part["text"] for part in more["resource_text"]["parts"])
            following = more["resource_text"]["next_offset"]
        self.assertEqual(text.strip(), self.SKILL.strip())
        self.assert_denied(
            "invalid_request", "resources.get", {"resource_id": key, "content_offset": 5}
        )

    def test_gated_and_changed_material_has_no_text(self):
        key = self.acquired()
        with self.connect() as conn:
            stored = json.loads(self.rows("SELECT payload FROM sources")[0]["payload"])["file"]
            (self.config.workspace / stored["path"]).write_text("Changed.", encoding="utf-8")
            found = retrieval.resource_text(conn, self.config, key)
        self.assertEqual((found["parts"], found["state"]), ([], "file_missing"))
