import contextlib
import hashlib
import io
import json
import os
import sqlite3
import stat
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from akb.cli import main
from akb.config import Config, load_config
from akb.config_file import LOCK_NAME
from akb.config_schema import SETTINGS
from akb.config_service import SCOPE, ConfigurationService, describe, relevance_scope_fingerprint
from akb.errors import AKBError, RequestError
from akb.paths import file_lock


class ConfigurationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="akb-configuration-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.file = self.root / "settings.toml"
        self.service = ConfigurationService(self.file, environ={})
        environment = patch.dict(os.environ, {}, clear=False)
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("AKB_WORKSPACE", "AKB_VAULT", "AKB_MODEL"):
            os.environ.pop(name, None)

    def write(self, text):
        self.file.write_bytes(text.encode("utf-8"))

    def cli(self, *args, default_file=False, code=0):
        stdout, stderr = io.StringIO(), io.StringIO()
        prefix = [] if default_file else ["--config", str(self.file)]
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            found = main([*prefix, *args, "--json"])
        self.assertEqual(found, code, (stdout.getvalue(), stderr.getvalue()))
        return json.loads(stdout.getvalue())

    def test_default_discovery_and_explicit_location(self):
        with contextlib.chdir(self.root):
            discovered = ConfigurationService(environ={})
            self.assertFalse(discovered.inspect()["file_exists"])
            self.assertEqual(load_config(environ={}), Config(self.root / ".akb"))
            self.assertFalse(discovered.validate()["errors"])
            self.assertFalse((self.root / ".akb").exists())
            self.write("[media]\nframe_rate = 0.5")
            self.file.rename(self.root / "config.toml")
            self.assertEqual(load_config(environ={}).frame_rate, 0.5)
            with self.assertRaisesRegex(AKBError, "does not exist"):
                load_config(self.file)

    def test_example_is_valid_and_schema_has_no_inert_keys(self):
        example = Path(__file__).resolve().parents[1] / "config.example.toml"
        document = tomllib.loads(example.read_text(encoding="utf-8"))
        output = ConfigurationService(example, environ={}).inspect()
        self.assertEqual({entry["key"] for entry in output["settings"]}, SETTINGS.keys())
        for section, values in document.items():
            for key, value in values.items():
                self.assertEqual(describe(f"{section}.{key}")["default"], value)
        self.assertEqual(describe("ollama.temperature")["constraints"]["maximum"], 2)
        self.assertTrue(describe("paths.vault")["requires_authorization"])
        self.assertTrue(describe("retention.evidence")["sensitive"])
        self.assertTrue(describe("ollama.endpoint")["external_access"])
        self.assertTrue(describe(SCOPE)["affects_relevance"])
        self.assertFalse(describe(SCOPE)["sensitive"])

    def test_precedence_preserves_file_and_relative_bases(self):
        nested = self.root / "nested"
        nested.mkdir()
        self.file = nested / "config.toml"
        self.write(
            "[paths]\nworkspace = 'persisted'\nvault = 'vault'\n[whisper]\nmodel = 'old.bin'"
        )
        with (
            contextlib.chdir(self.root),
            patch.dict(os.environ, {"AKB_WORKSPACE": "environment", "AKB_MODEL": "new.bin"}),
        ):
            inspection = self.cli("--workspace", "runtime", "config", "get", "paths.workspace")[
                "setting"
            ]
            self.assertEqual(inspection["configured"], "persisted")
            self.assertEqual(inspection["effective"], str(self.root / "runtime"))
            self.assertEqual(inspection["origin"], "runtime")
            model = self.cli("config", "get", "whisper.model")["setting"]
            self.assertEqual(model["effective"], str(self.root / "new.bin"))
            self.assertEqual(model["origin"], "environment")
            loaded = load_config(self.file, overrides={"ocr.device": "gpu:2"})
            self.assertEqual(loaded.ocr.device, "gpu:2")
            self.assertEqual(loaded.workspace, self.root / "environment")
            self.assertEqual(loaded.vault, nested / "vault")
            result = self.cli("config", "set", "paths.workspace", "new-file-value")
            self.assertTrue(result["changes"][0]["overridden"])
            self.assertEqual(os.environ["AKB_WORKSPACE"], "environment")
            self.assertEqual(
                tomllib.loads(self.file.read_text())["paths"]["workspace"], "new-file-value"
            )

    def test_invalid_values_and_cross_field_combinations(self):
        cases = [
            ("media.frame_rate", "1.2"),
            ("media.frame_rate", True),
            ("media.pace_seconds", float("nan")),
            ("media.pace_seconds", 1),
            ("whisper.gpu", "false"),
            ("whisper.language", "auto"),
            ("whisper.sha256", "not-a-digest"),
            ("ollama.context", 2048),
            ("ollama.endpoint", "https://example.invalid"),
            ("ollama.model", "demo:cloud"),
            ("ollama.vision_model", "../../elsewhere"),
            ("ocr.device", "CUDA"),
            ("ocr.detection_model", "../weights"),
            ("ocr.python", 19),
            ("retention.evidence", "discard"),
            ("retention.audio", "10000d"),
            (SCOPE, []),
            (SCOPE, [" "]),
            (SCOPE, [100]),
            (SCOPE, ["x\0y"]),
            (SCOPE, ["x" * 101]),
            (SCOPE, ["\ud800"]),
            (SCOPE, ["x"] * 51),
            ("intelligence.categories", ["x" * 101]),
            ("intelligence.categories", [f"Category {i}" for i in range(51)]),
            ("paths.vault", "https://example.invalid/path"),
            ("whisper.model", self.root.as_posix()),
            ("retrieval.limit", 50),
        ]
        for key, value in cases:
            with self.subTest(key=key), self.assertRaises(RequestError):
                self.service.prepare(updates={key: value})
            self.assertFalse(self.file.exists())
        if os.name == "nt":
            for unsafe in ("C:/work/settings.toml:stream", r"\\host\share", "NUL"):
                with self.subTest(path=unsafe), self.assertRaises(RequestError):
                    self.service.prepare(updates={"paths.workspace": unsafe})
        change = self.service.prepare(
            updates={
                "ollama.context": 2048,
                "ollama.output_tokens": 1024,
                "whisper.language": "auto",
                "whisper.multilingual": True,
            }
        )
        self.service.apply(change)
        self.assertEqual(load_config(self.file, environ={}).language, "auto")

    def test_validation_does_not_execute_or_contact_optional_tools(self):
        self.write(
            "[ocr]\nenabled = true\npython = 'existing-later'\n"
            "[tools]\nffmpeg = 'missing-optional-tool'\n"
            "[whisper]\nmodel = 'custom.bin'\n"
            "[retention]\nevidence = '0d'\n"
        )
        before = set(self.root.iterdir())
        with (
            patch("subprocess.Popen", side_effect=AssertionError),
            patch("socket.socket.connect", side_effect=AssertionError),
        ):
            report = self.cli("config", "validate")
        self.assertTrue(report["valid"])
        self.assertTrue(
            {
                "optional_dependency_unavailable",
                "optional_model_missing",
                "setup_required",
                "destructive_retention",
                "unverified",
            }
            <= {item["code"] for item in report["warnings"]}
        )
        self.assertEqual(set(self.root.iterdir()), before)

    def test_valid_toml_reports_multiple_known_errors(self):
        self.write("[media]\nframe_rate = 'one'\npace_seconds = 1\n[ocr]\ndevice = 'cuda'\n")
        result = self.cli("config", "validate", code=2)
        self.assertFalse(result["valid"])
        self.assertEqual(
            {issue["key"] for issue in result["errors"]},
            {"media.frame_rate", "media.pace_seconds", "ocr.device"},
        )

    def test_topic_add_remove_replace_reset_and_fingerprint(self):
        self.write("[intelligence]\nscope = ['Education']\n")
        base = relevance_scope_fingerprint(load_config(self.file))
        self.cli("config", "topics", "add", "日本語", "Photography", " photography ")
        self.assertEqual(
            self.cli("config", "topics", "list")["setting"]["effective"],
            ["Education", "日本語", "Photography"],
        )
        self.assertNotEqual(relevance_scope_fingerprint(load_config(self.file)), base)
        self.assertFalse(self.cli("config", "topics", "add", "PHOTOGRAPHY")["applied"])
        self.cli("config", "topics", "remove", "photoGRAPHY", "日本語")
        self.assertEqual(relevance_scope_fingerprint(load_config(self.file)), base)
        self.cli("config", "topics", "replace", "Art history", "Marketing")
        self.cli("config", "set", SCOPE, '["Blender", "SEO"]')
        self.assertEqual(load_config(self.file).intelligence.scope, ("Blender", "SEO"))
        self.cli("config", "topics", "reset")
        self.assertEqual(self.cli("config", "get", SCOPE)["setting"]["origin"], "default")

    def test_topic_change_never_touches_old_database_evidence_or_vault(self):
        workspace = self.root / ".akb"
        workspace.mkdir()
        database = workspace / "state.sqlite3"
        with contextlib.closing(sqlite3.connect(database)) as connection, connection:
            connection.executescript(
                "PRAGMA user_version = 1; CREATE TABLE evidence (id INTEGER, content TEXT);"
                "INSERT INTO evidence VALUES (1, 'Synthetic record');"
            )
        evidence = workspace / "evidence.json"
        evidence.write_bytes(b'{"source":"existing synthetic source"}')
        vault = self.root / "vault"
        vault.mkdir()
        note = vault / "note.md"
        note.write_bytes(b"User-edited synthetic note")
        self.write("[paths]\nvault = 'vault'\n")
        items = (database, evidence, note)
        hashes = [hashlib.sha256(item.read_bytes()).digest() for item in items]
        with (
            patch("sqlite3.connect", side_effect=AssertionError),
            patch("socket.socket.connect", side_effect=AssertionError),
        ):
            result = self.cli("config", "topics", "replace", "Architecture", "Marketing")
        self.assertTrue(result["changes"][0]["affects_relevance"])
        self.assertEqual([hashlib.sha256(item.read_bytes()).digest() for item in items], hashes)

    def test_preview_create_reset_and_noop(self):
        change = self.service.prepare(updates={"media.frame_rate": 0.5})
        self.assertTrue(change.report["would_write"])
        self.assertEqual(change.report["changes"][0]["before"]["effective"], 1.0)
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertTrue(self.service.apply(change)["applied"])
        self.assertEqual(load_config(self.file).frame_rate, 0.5)
        stamp = self.file.stat().st_mtime_ns
        self.assertFalse(
            self.service.apply(self.service.prepare(updates={"media.frame_rate": 0.5}))["applied"]
        )
        self.assertEqual(self.file.stat().st_mtime_ns, stamp)
        self.cli("config", "reset", "media.frame_rate", "--dry-run")
        self.assertEqual(load_config(self.file).frame_rate, 0.5)
        self.cli("config", "reset", "media.frame_rate")
        self.assertEqual(load_config(self.file).frame_rate, 1.0)

    def test_preserves_comments_unrelated_types_and_crlf(self):
        before = (
            "# top comment\r\n[future]\r\nclient_secret = 'synthetic-secret-value'\r\n"
            "sample = { weight = nan, when = 2024-01-02, rows = [1, 2] }\r\n"
            "[intelligence] # heading\r\nscope = [\r\n  'Existing',\r\n] # scope comment\r\n"
            "[media]\r\nframe_rate = 1 # user comment\r\n"
        )
        self.write(before)
        change = self.service.prepare(updates={SCOPE: ["Éducation"], "media.frame_rate": 2.0})
        self.assertNotIn("synthetic-secret-value", repr(change))
        self.service.apply(change)
        after = self.file.read_bytes().decode("utf-8")
        self.assertEqual(
            after,
            before.replace("[\r\n  'Existing',\r\n]", '["Éducation"]').replace(
                "rate = 1 #", "rate = 2.0 #"
            ),
        )
        self.service.apply(self.service.prepare(resets=[SCOPE]))
        self.assertIn("\r\n# scope comment\r\n", self.file.read_bytes().decode("utf-8"))
        stdout = json.dumps(self.cli("config", "show"))
        self.assertNotIn("synthetic-secret-value", stdout)
        self.assertNotIn("client_secret", stdout)
        self.assertIn("unsupported_keys", stdout)

    def test_direct_toml_layouts_are_preserved_or_refused(self):
        self.write("media . 'frame_rate' = 2 # fps\n")
        self.service.apply(self.service.prepare(updates={"media.pace_seconds": 7}))
        self.assertEqual(load_config(self.file).pace_seconds, 7)
        self.service.apply(self.service.prepare(resets=["media.frame_rate", "media.pace_seconds"]))
        self.assertEqual(self.file.read_text(), "# fps\n")
        text = "media = { frame_rate = 2 }\n"
        self.write(text)
        with self.assertRaisesRegex(RequestError, "cannot be edited safely"):
            self.service.prepare(updates={"media.frame_rate": 3})
        self.assertEqual(self.file.read_text(), text)

    def test_malformed_is_never_overwritten_and_json_is_sanitized(self):
        text = "[unknown]\nvalue = 'synthetic-secret-value\n"
        self.write(text)
        for args in (("validate",), ("set", "media.frame_rate", "2"), ("show",)):
            output = self.cli("config", *args, code=2)
            self.assertNotIn("synthetic-secret-value", json.dumps(output))
        self.assertEqual(self.file.read_text(), text)
        self.write('[ollama]\nendpoint = "http://private:synthetic-secret-value@localhost"\n')
        report = self.cli("config", "validate", code=2)
        self.assertNotIn("synthetic-secret-value", json.dumps(report))
        result = self.cli("config", "describe", "unrecognized.synthetic-secret-value", code=2)
        self.assertEqual(result["error"]["code"], "unknown_setting")
        self.assertNotIn("synthetic-secret-value", json.dumps(result))

    def test_cli_parsing_keeps_shell_syntax_as_data(self):
        before = set(self.root.iterdir())
        command_text = '$(touch unexpected) ; & "data"'
        report = self.cli("config", "set", SCOPE, json.dumps([command_text]), "--dry-run")
        self.assertEqual(report["changes"][0]["after"]["effective"], [command_text])
        self.assertEqual(set(self.root.iterdir()), before)
        self.cli("config", "set", "media.frame_rate", "__import__('os')", code=2)
        self.cli("config", "set", SCOPE, '{"not":"a list"}', code=2)
        self.assertEqual(set(self.root.iterdir()), before)

    def test_stale_file_missing_target_and_held_lock(self):
        change = self.service.prepare(updates={"media.frame_rate": 2})
        self.write("# editor created this\n")
        with self.assertRaisesRegex(RequestError, "changed"):
            self.service.apply(change)
        change = self.service.prepare(updates={"media.frame_rate": 2})
        with file_lock(self.root / LOCK_NAME, "busy"), self.assertRaisesRegex(AKBError, "active"):
            self.service.apply(change)
        self.assertTrue(self.service.apply(change)["applied"])
        with self.assertRaisesRegex(RequestError, "changed"):
            self.service.apply(change)

    def test_runtime_override_change_invalidates_preview(self):
        environment = {"AKB_WORKSPACE": str(self.root / "old")}
        service = ConfigurationService(self.file, environ=environment)
        change = service.prepare(updates={"paths.workspace": "saved"})
        environment["AKB_WORKSPACE"] = str(self.root / "new")
        with self.assertRaisesRegex(RequestError, "Runtime configuration changed"):
            service.apply(change)
        self.assertFalse(self.file.exists())

    def test_interrupted_and_conflicting_publish_preserve_last_complete_file(self):
        self.write("[media]\nframe_rate = 1\n")
        change = self.service.prepare(updates={"media.frame_rate": 2})
        with patch("akb.config_file.os.replace", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.service.apply(change)
        self.assertEqual(load_config(self.file).frame_rate, 1.0)
        self.assertEqual(list(self.root.glob(".akb-config-*.tmp")), [])
        with patch("akb.config_file.os.fsync", side_effect=lambda _: self.write("# direct edit\n")):
            with self.assertRaisesRegex(RequestError, "changed"):
                self.service.apply(change)
        self.assertEqual(self.file.read_text(), "# direct edit\n")
        self.assertEqual(list(self.root.glob(".akb-config-*.tmp")), [])

    def test_readonly_and_missing_parent(self):
        self.write("")
        self.file.chmod(stat.S_IREAD)
        try:
            change = self.service.prepare(updates={"media.frame_rate": 2})
            with self.assertRaisesRegex(AKBError, "read-only"):
                self.service.apply(change)
        finally:
            self.file.chmod(stat.S_IREAD | stat.S_IWRITE)
        self.assertEqual(self.file.read_bytes(), b"")
        target = self.root / "absent" / "settings.toml"
        with self.assertRaisesRegex(RequestError, "must already exist"):
            ConfigurationService(target).prepare(updates={"media.frame_rate": 2})
        self.assertFalse(target.parent.exists())

    def test_hardlinks_and_symlinks_are_refused_for_writes(self):
        self.write("[media]\nframe_rate = 1\n")
        alias = self.root / "alias.toml"
        os.link(self.file, alias)
        with self.assertRaisesRegex(RequestError, "without links"):
            self.service.prepare(updates={"media.frame_rate": 2})
        alias.unlink()
        try:
            alias.symlink_to(self.file)
        except OSError:
            self.skipTest("Symlink creation is unavailable")
        self.assertEqual(load_config(alias).frame_rate, 1.0)
        with self.assertRaisesRegex(RequestError, "without links"):
            ConfigurationService(alias).prepare(updates={"media.frame_rate": 2})
        self.assertEqual(load_config(self.file).frame_rate, 1.0)

    @unittest.skipUnless(os.name == "nt", "Windows junction")
    def test_junction_parent_is_refused_even_for_preview(self):
        folder = self.root / "actual"
        folder.mkdir()
        junction = self.root / "junction"
        process = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(folder)],
            capture_output=True,
        )
        if process.returncode:
            self.skipTest("Junction creation is unavailable")
        try:
            with self.assertRaisesRegex(RequestError, "without links"):
                ConfigurationService(junction / "config.toml").prepare(
                    updates={"media.frame_rate": 2}
                )
            self.assertEqual(list(folder.iterdir()), [])
        finally:
            junction.rmdir()

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_posix_mode_survives_replacement(self):
        self.write("")
        self.file.chmod(0o640)
        self.service.apply(self.service.prepare(updates={"media.frame_rate": 2}))
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o640)
