"""The retired Discord capture: legacy maintenance commands, old settings and historical redaction."""

import ast
import importlib.util
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from test_credentials import MemoryStore

from akb import credentials, discord_cli, inbox, queue_watch, storage
from akb.authorization import open_agent
from akb.cli import main
from akb.config import load_config
from akb.errors import AKBError
from akb.operations import OPERATIONS
from akb.queue_service import sanitize_error, sanitize_metadata
from akb.storage import database

# Synthetic values in the shape of a Discord bot token and a Telegram bot token.
DISCORD_TOKEN = "SYNTHETICxTOKENxVALUExxxx.MARKER.notxaxrealxsecretxnotxaxrealxsecret"
TELEGRAM_TOKEN = "123456789:SYNTHETIC_SECOND_not_a_real_secret_0000"
OLD_SETTINGS = (
    '[discord]\nchannel_id = "900"\nsender_ids = ["501", "502"]\ncredential_source = "system"\n'
)


def no_network(*args, **kwargs):
    raise AssertionError("A network connection was attempted")


class LegacyCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.settings = self.root / "config.toml"
        self.settings.write_text(
            f'[paths]\nworkspace = "{self.workspace.as_posix()}"\n' + OLD_SETTINGS,
            encoding="utf-8",
        )
        self.cfg = load_config(self.settings, environ={})
        self.store = MemoryStore()
        self.output = ""
        for patcher in (
            patch.object(credentials, "system_store", lambda: self.store),
            patch("socket.socket", side_effect=no_network),
            patch("socket.getaddrinfo", side_effect=no_network),
            patch("socket.create_connection", side_effect=no_network),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["--config", str(self.settings), *args])
        self.output += out.getvalue() + err.getvalue()
        return code, out.getvalue(), err.getvalue()

    def akb(self, *args, code=0):
        result, out, err = self.run_main("discord", *args)
        self.assertEqual(result, code, out + err)
        return json.loads(out) if "--json" in args else out + err

    def entries(self):
        return {
            "discord": credentials.account(self.workspace, provider="discord"),
            "telegram": credentials.account(self.workspace, provider="telegram"),
            "key": credentials.key_account("a" * 32),
            "other": credentials.account(self.root / "other", provider="discord"),
        }

    def historical_workspace(self):
        """Discord rows and a captured source, as a development build could have left them."""
        with database(self.cfg.database) as conn:
            inbox.submit_text(conn, self.cfg, "Synthetic local note", title="Local")
            conn.execute(
                "INSERT INTO remote_channels(channel_id, setup_id, start_id, cursor_id, senders, "
                "created_at) VALUES (900, 1000, 1000, 1003, '[\"501\"]', 'then')"
            )
            conn.executemany(
                "INSERT INTO remote_messages(channel_id, message_id, state, payload, recorded_at) "
                "VALUES (900, ?, ?, ?, 'then')",
                [
                    (1001, "submitted", None),
                    (1002, "failed", None),
                    (1003, "waiting", '{"content": "Synthetic undelivered"}'),
                ],
            )
            payload = {
                "id": "manual-synthetic",
                "platform": "manual",
                "provenance": [{"origin": "capture", "discord_message_id": "1001"}],
            }
            conn.execute(
                "INSERT INTO sources(id, payload) VALUES (?, ?)",
                ("manual-synthetic", json.dumps(payload)),
            )
            conn.commit()

    def snapshot(self):
        conn = sqlite3.connect(self.cfg.database)
        try:
            names = [
                r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")
            ]
            return {name: conn.execute(f'SELECT * FROM "{name}"').fetchall() for name in names}
        finally:
            conn.close()

    def assert_no_secret(self):
        for marker in ("MARKER", "SECOND"):
            self.assertNotIn(marker, self.output)


class LegacyCommandTests(LegacyCase):
    def test_status_on_a_fresh_workspace_creates_nothing(self):
        result = self.akb("status", "--json")
        self.assertEqual((result["retired"], result["available"]), (True, False))
        self.assertEqual(result["credential"], {"state": "missing"})
        self.assertEqual(result["channels"], 0)
        self.assertEqual(set(result["messages"].values()), {0})
        self.assertFalse(self.cfg.database.exists())
        self.assertEqual(list(self.workspace.iterdir()), [])
        self.assertIn("Discord capture is retired", self.akb("status"))

    def test_status_reports_historical_records_without_changing_them(self):
        self.historical_workspace()
        self.store.values[self.entries()["discord"]] = DISCORD_TOKEN
        before = self.snapshot()
        result = self.akb("status", "--json")
        self.assertEqual(result["credential"]["state"], "present")
        self.assertEqual(result["channels"], 1)
        self.assertEqual(
            result["messages"],
            {"waiting": 1, "submitted": 1, "unsupported": 0, "failed": 1, "ignored": 0},
        )
        self.assertEqual(result["undelivered_payloads"], 1)
        self.assertEqual(result["sources_from_discord"], 1)
        text = self.akb("status")
        self.assertIn("still hold content", text)
        self.assertIn("akb discord disconnect", text)
        self.assertEqual(self.snapshot(), before)
        self.assert_no_secret()

    def test_status_reads_an_older_database_without_upgrading_it(self):
        conn = sqlite3.connect(self.cfg.database)
        conn.executescript(storage.SCHEMA)
        conn.close()
        original = self.cfg.database.read_bytes()
        self.assertEqual(self.akb("status", "--json")["channels"], 0)
        self.assertEqual(self.cfg.database.read_bytes(), original)

    def test_disconnect_removes_only_the_legacy_discord_entry(self):
        self.historical_workspace()
        entries = self.entries()
        self.store.values = {
            entries["discord"]: DISCORD_TOKEN,
            entries["telegram"]: TELEGRAM_TOKEN,
            entries["key"]: "akbtk1:synthetic",
            entries["other"]: "other workspace",
        }
        before = self.snapshot()
        result = self.akb("disconnect", "--json")
        self.assertEqual(
            result,
            {
                "schema_version": 1,
                "token_found": True,
                "token_removed": True,
                "records_kept": True,
            },
        )
        self.assertNotIn(entries["discord"], self.store.values)
        self.assertEqual(
            self.store.values,
            {
                entries["telegram"]: TELEGRAM_TOKEN,
                entries["key"]: "akbtk1:synthetic",
                entries["other"]: "other workspace",
            },
        )
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.akb("disconnect", "--json")["token_found"])
        self.assertIn("No legacy Discord bot token", self.akb("disconnect"))
        self.assert_no_secret()

    def test_unavailable_store_is_reported_and_nothing_changes(self):
        self.historical_workspace()
        before = self.snapshot()
        failure = credentials.unavailable("No store")
        with patch.object(credentials, "system_store", side_effect=failure):
            status = self.akb("status", "--json")
            self.assertEqual(status["credential"]["state"], "unavailable")
            self.assertEqual(status["credential"]["reason_code"], "credential_store_unavailable")
            refused = self.akb("disconnect", "--json", code=2)
            self.assertEqual(refused["error"]["code"], "credential_store_unavailable")
        self.assertEqual(self.snapshot(), before)

    def test_setup_and_sync_no_longer_exist(self):
        for action in ("setup", "sync"):
            error = io.StringIO()
            with redirect_stderr(error), self.assertRaises(SystemExit) as caught:
                main(["--config", str(self.settings), "discord", action])
            self.assertEqual(caught.exception.code, 2)
        self.assertEqual(self.store.values, {})

    def test_agents_cannot_reach_legacy_operations(self):
        self.assertEqual(
            sorted(n for n in OPERATIONS if n.startswith("discord.")),
            ["discord.disconnect", "discord.status"],
        )
        for name in ("discord.status", "discord.disconnect"):
            self.assertFalse(OPERATIONS[name].agent)
            self.assertNotIn("external_network", OPERATIONS[name].permissions)
        self.assertEqual(self.run_main("permissions", "profile", "read-only", "--yes")[0], 0)
        gateway, _ = open_agent(self.settings, environ={})
        for name in ("status", "disconnect", "setup", "sync"):
            with self.assertRaises(AKBError):
                gateway.invoke(f"discord.{name}", {})
        self.assertFalse([i for i in gateway.discover() if "discord" in i["operation"]])


class OldSettingsTests(LegacyCase):
    def test_old_discord_settings_load_and_are_preserved(self):
        for command in ("show", "validate"):
            code, out, err = self.run_main("config", command, "--json")
            self.assertEqual(code, 0, out + err)
            text = json.dumps(json.loads(out))
            self.assertNotIn("discord.channel_id", text)
            self.assertIn("unsupported_keys", text)
        self.assertEqual(self.run_main("config", "set", "telegram.user_id", "42")[0], 0)
        saved = self.settings.read_text(encoding="utf-8")
        self.assertIn(OLD_SETTINGS.strip(), saved)
        self.assertEqual(load_config(self.settings, environ={}).telegram_user_id, "42")
        code, _, _ = self.run_main("config", "set", "discord.channel_id", "900")
        self.assertNotEqual(code, 0)


class RetirementTests(unittest.TestCase):
    def test_no_discord_transport_remains(self):
        for name in ("discord_api", "discord_sync", "discord_attachment", "discord_delivery"):
            self.assertIsNone(importlib.util.find_spec(f"akb.{name}"), name)
        tree = ast.parse(Path(discord_cli.__file__).read_text(encoding="utf-8"))
        imported = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)} | {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        self.assertEqual(
            imported,
            {"argparse", "akb", "akb.config", "akb.errors", "akb.queries", "akb.storage"},
        )
        self.assertNotIn("discord", Path(queue_watch.__file__).read_text(encoding="utf-8").lower())
        source = Path(storage.__file__).parent
        users = {
            path.name
            for path in source.rglob("*.py")
            if "discord_cli" in path.read_text(encoding="utf-8")
        }
        self.assertEqual(users, {"cli.py"})

    def test_version_eight_stays_in_the_upgrade_chain(self):
        self.assertIn("remote_messages", storage.REMOTE_SCHEMA)
        self.assertEqual(storage.REMOTE_TABLES, {"remote_channels", "remote_messages"})


class HistoricalRedactionTests(unittest.TestCase):
    def test_redaction_covers_discord_tokens_and_webhook_addresses(self):
        for text in (
            DISCORD_TOKEN,
            f"Authorization: Bot {DISCORD_TOKEN}",
            f"https://discord.com/api/webhooks/123/{DISCORD_TOKEN}?wait=true",
            "https://ptb.discordapp.com/api/v10/webhooks/123/MARKER_short",
        ):
            cleaned = sanitize_error(f"failed for {text} again")
            self.assertNotIn("MARKER", cleaned)
            self.assertNotIn("SYNTHETIC", cleaned)
            self.assertTrue(cleaned.startswith("failed for ") and cleaned.endswith(" again"))
        for text in ("Bot answered quickly", "akb.intelligence.providers failed", "v1.2.3"):
            self.assertEqual(sanitize_error(text), text)

    def test_submitted_content_is_not_mistaken_for_a_token(self):
        for text in (
            "https://example.com/a-long-synthetic-folder.release.a-long-synthetic-file-name-here.html",
            "Bot internationalization-and-localization-for-synthetic-apps",
            "https://discord.com/api/webhooks/reference",
            DISCORD_TOKEN,
        ):
            self.assertEqual(sanitize_metadata(text, max_len=512), text)
        self.assertEqual(sanitize_metadata("key sk-synthetic0001"), "key [redacted]")
        with tempfile.TemporaryDirectory() as folder:
            workspace = Path(folder).resolve() / "workspace"
            workspace.mkdir()
            cfg = load_config(None, overrides={"paths.workspace": str(workspace)}, environ={})
            url = "https://example.com/a-long-synthetic-folder.release.a-long-synthetic-file-name-here"
            with database(cfg.database) as conn:
                inbox.submit_url(conn, cfg, url, title="Bot " + "synthetic-" * 5)
                row = conn.execute("SELECT * FROM inbox_submissions").fetchone()
            self.assertEqual((row["original_ref"], row["title"]), (url, "Bot " + "synthetic-" * 5))


if __name__ == "__main__":
    sys.exit(unittest.main())
