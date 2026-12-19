import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from akb.config import load_config
from akb.errors import AKBError
from akb.importers.instagram import normalize_text, normalize_url, parse_export
from akb.paths import source_key
from akb.vault import initialize

FIXTURES = Path(__file__).parent / "fixtures"


class InstagramTests(unittest.TestCase):
    def test_export_memberships_and_preservation(self):
        result = parse_export(
            FIXTURES / "instagram-posts.json", FIXTURES / "instagram-collections.json"
        )
        self.assertEqual(len(result.posts), 3)
        self.assertEqual(result.counts["duplicate_posts"], 1)
        self.assertEqual(result.counts["skipped_entries"], 2)
        post = result.posts[0]
        self.assertEqual(post["kind"], "reel")
        self.assertEqual(post["creator"]["username"], ["synthetic_creator"])
        self.assertEqual(post["hashtags"], ["OtherTag", "Example"])
        self.assertEqual(post["collections"][0]["name"], "Synthetic collection")
        self.assertEqual(result.posts[2]["collections"], post["collections"])
        self.assertEqual(len(post["original_entries"]), 3)
        self.assertIn("tracking=fixture", post["original_urls"][0])
        self.assertIn("CafÃ©", post["captions_original"][0])
        self.assertIn("Café", post["captions"][0])
        self.assertIn("Another caption 雪", post["captions"])
        self.assertEqual(post["follow_up"], ["possible_dm_gate"])

    def test_utc_date_filter(self):
        result = parse_export(
            FIXTURES / "instagram-posts.json",
            FIXTURES / "instagram-collections.json",
            date(2024, 1, 1),
            date(2024, 1, 2),
        )
        self.assertEqual(len(result.posts), 1)
        self.assertEqual(result.counts["filtered_posts"], 2)

    def test_url_normalization_and_rejection(self):
        url = normalize_url("http://M.INSTAGRAM.COM/reels/Ab_2?tracking=abc#fragment")
        self.assertEqual(url.canonical, "https://www.instagram.com/reel/Ab_2/")
        for bad in [
            "https://instagram.com.evil.invalid/p/a/",
            "https://x@instagram.com/p/a/",
            "https://instagram.com:443/p/a/",
            "https://instagram.com/p/%2e%2e/",
            "https://instagram.com/p/a\n/",
            "file://instagram.com/p/a",
        ]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                normalize_url(bad)

    def test_mojibake_and_utf8(self):
        self.assertEqual(normalize_text("CafÃ©"), "Café")
        self.assertEqual(normalize_text("itâ€™s"), "it’s")
        self.assertEqual(normalize_text("Cafe\u0301 雪"), "Café 雪")
        self.assertEqual(normalize_text("Ã is a real letter"), "Ã is a real letter")
        self.assertEqual(normalize_text("café 雪"), "café 雪")

    def test_safe_names_are_case_distinct(self):
        self.assertNotEqual(source_key("Ab").lower(), source_key("ab").lower())
        self.assertEqual(source_key("CON"), "instagram-434f4e")
        with self.assertRaises(AKBError):
            source_key("../../unsafe")

    def test_corrupt_file_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            posts = Path(root) / "posts.json"
            for invalid in (b"\xff", b"[1e999]", b"[NaN]"):
                with self.subTest(invalid=invalid), self.assertRaises(AKBError):
                    posts.write_bytes(invalid)
                    parse_export(posts)


class ConfigVaultTests(unittest.TestCase):
    def test_relative_config_and_env(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {}, clear=True):
            config = Path(root).resolve() / "project.toml"
            config.write_text(
                '[paths]\nworkspace = "data"\nvault = "notes"\n[whisper]\n'
                'language = "auto"\nmultilingual = true\n[media]\nframe_rate = 0.5\n',
                encoding="utf-8",
            )
            loaded = load_config(config)
            self.assertEqual(loaded.workspace, config.parent / "data")
            self.assertEqual(loaded.vault, config.parent / "notes")
            self.assertEqual(loaded.frame_rate, 0.5)
            self.assertEqual(loaded.language, "auto")
            with patch.dict(os.environ, {"AKB_WORKSPACE": str(config.parent / "elsewhere")}):
                self.assertEqual(load_config(config).workspace, config.parent / "elsewhere")
            config.write_text('[media]\nframe_rate = "invalid"\n', encoding="utf-8")
            with self.assertRaises(AKBError):
                load_config(config)
            config.write_text('[paths]\nvault = ""\n', encoding="utf-8")
            with self.assertRaises(AKBError):
                load_config(config)

    def test_existing_vault_and_non_destructive_repeat(self):
        with tempfile.TemporaryDirectory() as root:
            vault = Path(root)
            settings = vault / ".obsidian"
            settings.mkdir()
            settings_file = settings / "app.json"
            settings_file.write_bytes(b'{"keep":true}')
            self.assertEqual(initialize(vault), 2)
            note = vault / "99 - System" / "Templates" / "Source.md"
            note.write_text("Existing user text", encoding="utf-8")
            self.assertEqual(initialize(vault), 0)
            self.assertEqual(note.read_text(encoding="utf-8"), "Existing user text")
            self.assertEqual(settings_file.read_bytes(), b'{"keep":true}')
            self.assertTrue((vault / "06 - Resources").is_dir())
            # Folders that nothing writes yet appear only when a note needs them.
            self.assertFalse((vault / "07 - Pending DM Requests").exists())
            self.assertFalse((vault / "00 - Inbox").exists())
            self.assertTrue((vault / "99 - System" / "Imports" / "Instagram").is_dir())
