import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from akb.import_window import run
from akb.onboarding import SetupSession


class ImportWindowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = self.root / "config.toml"
        self.config.write_text('[paths]\nworkspace = "workspace"\n', encoding="utf8")

    def test_preview_and_repeat(self):
        for platform, data in [
            (
                "Instagram",
                {
                    "saved_saved_media": [
                        {
                            "title": "example",
                            "string_list_data": [
                                {
                                    "href": "https://www.instagram.com/reel/SyNTh01/",
                                    "timestamp": 1700000000,
                                }
                            ],
                        }
                    ]
                },
            ),
            (
                "TikTok",
                {
                    "Activity": {
                        "Favorite Videos": {
                            "FavoriteVideoList": [
                                {
                                    "Date": "2026-05-14 15:30:22",
                                    "Link": "https://www.tiktok.com/@dev/video/7000000000000000001",
                                }
                            ]
                        }
                    }
                },
            ),
        ]:
            with self.subTest(platform=platform):
                source = self.root / f"{platform}.json"
                source.write_text(json.dumps(data), encoding="utf8")
                request = dict(action="preview", platform=platform, file=str(source))
                before = {f: f.stat().st_mtime_ns for f in self.root.rglob("*")}
                self.assertEqual(run(self.config, request)["parsed"], 1)
                self.assertEqual(before, {f: f.stat().st_mtime_ns for f in self.root.rglob("*")})
                request["action"] = "import"
                self.assertEqual(run(self.config, request)["inserted"], 1)
                again = run(self.config, request)
                self.assertEqual((again["inserted"], again["merged"]), (0, 1))

    def test_processing_is_explicit_and_bounded(self):
        with patch("akb.cli.extract_knowledge", return_value=0) as extract:
            for limit in (0, -1, True, 11):
                self.assertIn("error", run(self.config, dict(action="process", limit=limit)))
            extract.assert_not_called()
            run(self.config, dict(action="process", limit=5))
            args = extract.call_args.args[1]
            self.assertEqual(args.limit, 5)
            self.assertTrue(args.no_download)
            self.assertFalse(args.reprocess or args.retry_errors or args.write_note)

    def test_invalid_model_does_not_prevent_provider_change(self):
        session = SetupSession(self.config)
        key = "providers.anthropic_model"
        draft = {"mode": "fully_external", "external": "openai-api", key: "opus5 .5"}
        self.assertIn("spaces", session.validate_sections(draft)[key])
        routes = session.route_preview(draft)
        self.assertEqual(routes[0]["provider"], "openai-api")
        self.assertTrue(routes[0]["model"].startswith("gpt-"))
        self.assertEqual(draft[key], "opus5 .5")
        self.assertIn(key, session.validate_sections(draft))
