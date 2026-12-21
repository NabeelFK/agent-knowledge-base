import io
import json
import os
import sqlite3
import subprocess
import tempfile
import time
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path, PureWindowsPath
from unittest.mock import Mock, patch

from akb.cli import main
from akb.config import Config
from akb.errors import AKBError, ProcessingError
from akb.importers.instagram import parse_export
from akb.media import (
    PUBLISHED,
    download,
    download_command,
    escape_filter_value,
    executable,
    published_metadata,
    run,
    whisper_filter,
)
from akb.processing import STAGING_MARKER, MediaTools, cleanup, run_batch
from akb.storage import candidates, database, processor_lock, save_import, write_json

FIXTURES = Path(__file__).parent / "fixtures"


class ProcessingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.config = Config(self.root / "workspace")
        self.post_file = FIXTURES / "instagram-posts.json"
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def seed(self):
        with database(self.config.database) as conn:
            return save_import(conn, parse_export(self.post_file))

    def test_persistent_state_and_deduplication(self):
        self.assertEqual(self.seed(), (2, 0))
        with database(self.config.database) as conn:
            [(key, result)] = run_batch(conn, self.config, 1, captions_only=True)
            self.assertEqual(result, "done")
        self.assertEqual(self.seed(), (0, 2))
        with database(self.config.database, readonly=True) as conn:
            row = conn.execute("SELECT * FROM sources WHERE id = ?", (key,)).fetchone()
            self.assertEqual(row["state"], "done")
            self.assertEqual(row["attempts"], 1)
            self.assertEqual(len(candidates(conn, 10, time.time())), 1)
        artifact = self.config.workspace / row["artifact"] / "source.json"
        data = json.loads(artifact.read_text(encoding="utf-8"))
        self.assertEqual(data["source"]["id"], key)
        self.assertEqual(data["extraction"]["mode"], "captions-only")

    def test_dry_run_with_and_without_database(self):
        with patch("akb.processing.media_tools") as tools, redirect_stdout(io.StringIO()) as output:
            cli = ["--workspace", str(self.config.workspace), "process", "--dry-run"]
            self.assertEqual(main(cli), 0)
            self.assertFalse(self.config.workspace.exists())
            self.seed()
            state = self.config.database.read_bytes()
            self.assertEqual(main([*cli, "--limit", "1"]), 0)
            self.assertIn("media-and-transcript", output.getvalue())
            self.assertEqual(self.config.database.read_bytes(), state)
            self.assertFalse((self.config.workspace / "artifacts").exists())
            tools.assert_not_called()

    def test_rate_limit_stops_batch_and_persists_cooldown(self):
        self.seed()
        tools = MediaTools("ffmpeg", "ffprobe", "yt-dlp", None, None)
        with (
            database(self.config.database) as conn,
            patch("akb.processing.media_tools", return_value=tools),
            patch(
                "akb.processing.download",
                side_effect=ProcessingError("rate_limited", retryable=True),
            ),
        ):
            [(key, outcome)] = run_batch(conn, self.config, 2, no_transcript=True)
            self.assertEqual(outcome, "rate_limited")
        with database(self.config.database, readonly=True) as conn:
            row = conn.execute("SELECT * FROM sources WHERE id = ?", (key,)).fetchone()
            self.assertEqual(row["state"], "retry")
            self.assertEqual(row["attempts"], 1)
            self.assertGreater(row["eligible_at"] - time.time(), 840)
            self.assertGreater(
                conn.execute("SELECT next_request FROM processor").fetchone()[0], time.time()
            )
            self.assertEqual(len(candidates(conn, 10, time.time())), 1)
        self.assertEqual(list((self.config.workspace / "staging").iterdir()), [])

    def test_resumes_running_and_finishes_published_artifact(self):
        self.seed()
        with database(self.config.database) as conn:
            key, _ = run_batch(conn, self.config, 1, captions_only=True)[0]
            with conn:
                conn.execute("UPDATE sources SET state = 'running' WHERE id = ?", (key,))
            with patch("akb.processing.media_tools") as tools:
                self.assertEqual(run_batch(conn, self.config, 1), [(key, "done")])
                tools.assert_not_called()
            self.assertEqual(
                conn.execute("SELECT attempts FROM sources WHERE id = ?", (key,)).fetchone()[0], 1
            )

    def test_does_not_adopt_partial_media_artifact(self):
        self.seed()
        with database(self.config.database) as conn:
            key = candidates(conn, 1, time.time())[0]["id"]
            partial = self.config.workspace / "artifacts" / key
            partial.mkdir(parents=True)
            write_json(
                partial / "source.json",
                {
                    "schema_version": 1,
                    "source": {"id": key},
                    "extraction": {"mode": "media-and-transcript", "frames": 1},
                },
            )
            with conn:
                conn.execute(
                    "UPDATE sources SET state = 'running', attempts = 1 WHERE id = ?", (key,)
                )
            with patch("akb.processing.media_tools") as tools:
                self.assertEqual(run_batch(conn, self.config, 1), [(key, "artifact_conflict")])
                tools.assert_not_called()
            self.assertTrue((partial / "source.json").is_file())

    def test_database_refuses_unrelated_sqlite_and_hard_links(self):
        path = self.config.database
        path.parent.mkdir()
        other = self.root / "unrelated.sqlite"
        with closing(sqlite3.connect(other)) as conn, conn:
            conn.execute("CREATE TABLE unrelated (value TEXT)")
        before = other.read_bytes()
        path.write_bytes(before)
        with self.assertRaisesRegex(AKBError, "supported AKB"), database(path):
            self.fail("opened an unrelated database")
        self.assertEqual(path.read_bytes(), before)
        path.unlink()
        path.hardlink_to(other)
        with self.assertRaisesRegex(AKBError, "regular files"), database(path):
            self.fail("opened a hard-linked database")
        self.assertEqual(other.read_bytes(), before)

    def test_media_cli_publishes_only_extracted_assets(self):
        self.seed()
        tools = MediaTools("ffmpeg", "ffprobe", "yt-dlp", None, None)

        def downloaded(_tool, _ffmpeg, _url, directory):
            media = directory / "input.mp4"
            media.write_bytes(b"downloaded fixture")
            return media

        def extracted(_ffmpeg, _ffprobe, media, assets, _config, _model):
            self.assertTrue(media.exists())
            (assets / "audio.wav").write_bytes(b"extracted fixture")
            return {"transcription": "disabled"}

        with (
            patch("akb.processing.media_tools", return_value=tools),
            patch("akb.processing.download", side_effect=downloaded),
            patch("akb.processing.extract_path", side_effect=extracted),
            redirect_stdout(io.StringIO()),
        ):
            result = main(
                [
                    "--workspace",
                    str(self.config.workspace),
                    "process",
                    "--limit",
                    "1",
                    "--no-transcript",
                ]
            )
        self.assertEqual(result, 0)
        self.assertFalse(list(self.config.workspace.rglob("*.mp4")))
        self.assertEqual(len(list(self.config.workspace.rglob("audio.wav"))), 1)

    def test_terminal_failure_after_bounded_retries(self):
        self.seed()
        tools = MediaTools("ffmpeg", "ffprobe", "yt-dlp", None, None)
        with (
            database(self.config.database) as conn,
            patch("akb.processing.media_tools", return_value=tools),
            patch(
                "akb.processing.download",
                side_effect=ProcessingError("download_timeout", retryable=True),
            ),
        ):
            key = candidates(conn, 1, time.time())[0]["id"]
            with conn:
                conn.execute(
                    "UPDATE sources SET state = 'retry', attempts = 2 WHERE id = ?", (key,)
                )
            self.assertEqual(
                run_batch(conn, self.config, 1, no_transcript=True), [(key, "download_timeout")]
            )
            row = conn.execute(
                "SELECT state, attempts FROM sources WHERE id = ?", (key,)
            ).fetchone()
            self.assertEqual(tuple(row), ("failed", 3))

    def test_lock_and_cleanup(self):
        with processor_lock(self.config.workspace):
            with self.assertRaises(AKBError), processor_lock(self.config.workspace):
                self.fail("second worker acquired the lock")
        stage = self.config.workspace / "staging"
        stage.mkdir()
        owned = stage / "item-12345678"
        owned.mkdir()
        (owned / STAGING_MARKER).write_bytes(owned.name.encode("ascii"))
        unrelated = stage / "item-87654321"
        unrelated.mkdir()
        (unrelated / "keep").write_bytes(b"not AKB staging")
        (stage / "unrelated").mkdir()
        self.assertEqual(cleanup(self.config.workspace), 1)
        self.assertFalse(owned.exists())
        self.assertTrue((unrelated / "keep").is_file())
        self.assertTrue((stage / "unrelated").is_dir())


class MediaCommandTests(unittest.TestCase):
    def test_executable_ignores_implicit_current_directory(self):
        with patch("akb.media.os.get_exec_path", return_value=["", ".", "relative-tools"]):
            with patch("akb.media.shutil.which") as search, self.assertRaises(AKBError):
                executable("synthetic")
            search.assert_not_called()
        with tempfile.TemporaryDirectory() as temporary:
            filename = "synthetic.exe" if os.name == "nt" else "synthetic"
            tool = Path(temporary).resolve() / filename
            tool.touch()
            tool.chmod(0o755)
            with patch("akb.media.os.get_exec_path", return_value=[str(tool.parent)]):
                self.assertEqual(Path(executable("synthetic")), tool)

    def test_uses_canonical_url_and_disables_configuration(self):
        args = download_command("yt-dlp", "ffmpeg", "https://instagram.com/reel/Ab2/?track=1")
        self.assertEqual(args[-2:], ["--", "https://www.instagram.com/reel/Ab2/"])
        self.assertIn("--ignore-config", args)
        self.assertIn("--no-plugin-dirs", args)
        self.assertNotIn("--cookies-from-browser", args)
        self.assertIn("--no-cookies-from-browser", args)
        with self.assertRaises(ProcessingError):
            download_command("yt-dlp", "ffmpeg", "https://instagram.com/p/Ab2/")
        with patch("akb.media.subprocess.run") as mocked:
            run(args)
        self.assertEqual(mocked.call_args.args[0], args)
        self.assertIs(mocked.call_args.kwargs["shell"], False)

    def test_publisher_metadata_comes_from_the_same_request(self):
        args = download_command("yt-dlp", "ffmpeg", "https://instagram.com/reel/Ab2/")
        at = args.index("--print-to-file")
        self.assertEqual(args[at + 2], PUBLISHED)
        self.assertIn("--no-simulate", args)
        self.assertNotIn("--skip-download", args)
        only = download_command(
            "yt-dlp", "ffmpeg", "https://instagram.com/reel/Ab2/", metadata_only=True
        )
        self.assertIn("--skip-download", only)
        self.assertEqual(only[-2:], args[-2:])

    def test_publisher_metadata_keeps_only_known_text(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / PUBLISHED
            path.write_text(
                json.dumps(
                    {
                        "uploader": "Ada Designer",
                        "channel": "ada.designs",
                        "uploader_id": "12345",
                        "description": "Pop-up timing tips #UX #design\nComment LINK",
                        "tags": ["motion", 7],
                        "url": "https://cdn.example/secret.mp4",
                    }
                ),
                encoding="utf-8",
            )
            found = published_metadata(path)
            self.assertEqual(
                found,
                {
                    "creator": {"display_name": ["Ada Designer"], "username": ["ada.designs"]},
                    "caption": "Pop-up timing tips #UX #design\nComment LINK",
                    "hashtags": ["motion", "UX", "design"],
                },
            )
            # The stored form reads back unchanged.
            path.write_text(json.dumps(found), encoding="utf-8")
            self.assertEqual(published_metadata(path), found)
            for content in ("", "[]", "not json", json.dumps({"tags": "x"})):
                path.write_text(content, encoding="utf-8")
                self.assertIsNone(published_metadata(path))
            self.assertIsNone(published_metadata(Path(folder) / "absent.json"))

    def test_download_failure_classification(self):
        for message, expected in [
            ("HTTP Error 429: Too Many Requests", "rate_limited"),
            ("This account is private", "access_unavailable"),
            ("Connection timed out", "download_read_timeout"),
            ("curl: (6) c-ares timeout", "download_dns"),
            ("[WinError 10051] private_url", "download_network"),
            ("Login required", "download_auth_required"),
            ("HTTP Error 404", "access_unavailable"),
            ("unknown secret_url", "download_failed"),
        ]:
            with (
                self.subTest(message=message),
                patch(
                    "akb.media.run", return_value=subprocess.CompletedProcess([], 1, "", message)
                ),
                self.assertRaises(ProcessingError) as caught,
            ):
                download("yt-dlp", "ffmpeg", "https://instagram.com/reel/Ab2/", Path("."))
            self.assertEqual(caught.exception.code, expected)

    def test_filter_escaping_both_path_styles(self):
        windows = PureWindowsPath("C:/A B/f'o.bin")
        config = Config(Path("."))
        expression = whisper_filter(windows, config, Path("out.txt"))
        self.assertIn(r"C\\:/A\ B/f\\\'o.bin", expression)
        self.assertIn(":use_gpu=false:", expression)
        self.assertEqual(escape_filter_value("/a,b;[c]"), r"/a\,b\;\[c\]")


class MockNetworkModelTests(unittest.TestCase):
    def test_opt_in_download_verifies_then_publishes(self):
        import hashlib

        from akb.models import Model, download_model

        payload = b"lmggsynthetic bytes"
        expected = hashlib.sha256(payload).hexdigest()
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "model.bin"
            pinned = Model("test.bin", "fixture-revision", expected, len(payload))
            opener = Mock()
            opener.open.return_value = io.BytesIO(payload)
            with (
                patch("akb.models.SMALL_EN", pinned),
                patch("akb.models.build_opener", return_value=opener),
            ):
                download_model(target)
                download_model(target)
            self.assertEqual(target.read_bytes(), payload)
            self.assertEqual(opener.open.call_count, 1)
            self.assertEqual(opener.open.call_args.args[0].full_url, pinned.url)

    def test_checksum_mismatch_keeps_destination_absent(self):
        from akb.models import Model, download_model

        payload = b"lmggsynthetic bytes"
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "model.bin"
            pinned = Model("test.bin", "fixture-revision", "0" * 64, len(payload))
            opener = Mock()
            opener.open.return_value = io.BytesIO(payload)
            with (
                patch("akb.models.SMALL_EN", pinned),
                patch("akb.models.build_opener", return_value=opener),
                self.assertRaises(AKBError),
            ):
                download_model(target)
            self.assertFalse(target.exists())
