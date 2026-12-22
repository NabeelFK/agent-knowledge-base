"""Upgrades of earlier workspace databases, including the retired Discord capture's version 8."""

import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

from akb import inbox, storage
from akb.config import load_config
from akb.errors import AKBError
from akb.storage import database


class MigrationTests(unittest.TestCase):
    def test_every_earlier_version_is_upgraded_without_touching_rows(self):
        parts = [
            storage.SCHEMA,
            storage.KNOWLEDGE_SCHEMA,
            storage.SEARCH_SCHEMA,
            storage.ORGANIZATION_SCHEMA,
            storage.QUEUE_SCHEMA,
            storage.CHECKPOINT_SCHEMA,
            storage.SCHEDULER_SCHEMA,
        ]
        for version in range(1, 8):
            with self.subTest(version), tempfile.TemporaryDirectory() as folder:
                path = Path(folder).resolve() / "state.sqlite3"
                conn = sqlite3.connect(path)
                conn.executescript("".join(parts[:version]))
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], version)
                conn.execute("INSERT INTO sources(id, payload) VALUES ('instagram-41', '{}')")
                conn.commit()
                names = [
                    row[0]
                    for row in conn.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")
                ]
                before = {n: conn.execute(f'SELECT * FROM "{n}"').fetchall() for n in names}
                conn.close()
                original = path.read_bytes()
                with database(path, readonly=True) as conn:
                    self.assertFalse(storage.remote(conn))
                self.assertEqual(path.read_bytes(), original)
                broken = "BEGIN IMMEDIATE; CREATE TABLE remote_channels(id); SELECT bad; COMMIT;"
                with patch("akb.storage.REMOTE_SCHEMA", broken):
                    with self.assertRaises(sqlite3.Error), database(path):
                        self.fail("The upgrade must not succeed")
                with database(path, readonly=True) as conn:
                    # The whole upgrade is complete or absent, so the file stays usable.
                    found = conn.execute("PRAGMA user_version").fetchone()[0]
                    self.assertEqual(found, version)
                    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema")}
                    self.assertTrue(storage.REMOTE_TABLES.isdisjoint(tables))
                with database(path) as conn:
                    self.assertTrue(storage.remote(conn))
                    self.assertEqual(
                        conn.execute("PRAGMA user_version").fetchone()[0], storage.VERSION
                    )
                    self.assertEqual(
                        conn.execute("SELECT * FROM telegram_connection").fetchall(), []
                    )
                    self.assertEqual(conn.execute("SELECT * FROM telegram_messages").fetchall(), [])
                    self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
                    for name in names:
                        rows = conn.execute(f'SELECT * FROM "{name}"').fetchall()
                        self.assertEqual(list(map(tuple, rows)), before[name], name)

    def version_seven(self, root):
        """A workspace with real inbox, queue and index rows, as the previous version left it."""
        workspace = root / "workspace"
        workspace.mkdir()
        cfg = load_config(None, overrides={"paths.workspace": str(workspace)}, environ={})
        with database(cfg.database) as conn:
            inbox.submit_text(conn, cfg, "Use a 280ms synthetic transition.", title="One")
            inbox.submit_url(conn, cfg, "https://github.com/example/synthetic")
            conn.execute("DROP TRIGGER keep_external_requests")
            for table in (
                "remote_messages",
                "remote_channels",
                "telegram_messages",
                "telegram_connection",
                *storage.TELEGRAM_LIFECYCLE_TABLES,
                *storage.TELEGRAM_ENCRYPTED_TABLES,
                "agent_execution_grants",
                "external_requests",
            ):
                conn.execute(f"DROP TABLE {table}")
            conn.execute("PRAGMA user_version = 7")
            conn.commit()
        return cfg.database

    @staticmethod
    def rows(path):
        conn = sqlite3.connect(path)
        try:
            names = [
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")
                if row[0]
                not in storage.REMOTE_TABLES
                | storage.TELEGRAM_TABLES
                | storage.TELEGRAM_LIFECYCLE_TABLES
                | storage.TELEGRAM_ENCRYPTED_TABLES
                | {"agent_execution_grants", "external_requests"}
            ]
            return {name: conn.execute(f'SELECT * FROM "{name}"').fetchall() for name in names}
        finally:
            conn.close()

    def test_process_end_during_the_upgrade_keeps_version_seven(self):
        script = textwrap.dedent(
            """
            import os, sqlite3, sys
            sys.path.insert(0, sys.argv[1])
            from pathlib import Path
            from akb import storage
            stop, seen, connect = int(sys.argv[3]), [], sqlite3.connect
            def trace(statement):
                if statement.split()[0].rstrip(";") in {"BEGIN", "CREATE", "COMMIT"} or "= 8" in statement:
                    seen.append(statement)
                    if len(seen) == stop:
                        os._exit(9)
            def opened(*args, **kwargs):
                conn = connect(*args, **kwargs)
                conn.set_trace_callback(trace)
                return conn
            storage.sqlite3.connect = opened
            storage.TELEGRAM_SCHEMA = ""
            storage.TELEGRAM_LIFECYCLE_SCHEMA = ""
            storage.TELEGRAM_ENCRYPTED_SCHEMA = ""
            storage.AGENT_EXECUTION_SCHEMA = ""
            storage.REQUEST_LEDGER_SCHEMA = ""
            with storage.database(Path(sys.argv[2])):
                print(len(seen))
            """
        )
        source = str(Path(storage.__file__).parents[1])

        def run(path, stop):
            return subprocess.run(
                [sys.executable, "-B", "-c", script, source, str(path), str(stop)],
                capture_output=True,
                text=True,
                timeout=60,
            )

        with tempfile.TemporaryDirectory() as folder:
            path = self.version_seven(Path(folder).resolve())
            before, original = self.rows(path), path.read_bytes()
            self.assertEqual(len(before["inbox_submissions"]), 2)
            done = run(path, 0)
            self.assertEqual(done.returncode, 0, done.stderr)
            total = int(done.stdout)
            self.assertEqual(total, 6)
            self.assertEqual(self.rows(path), before)
            for stop in range(1, total + 1):
                with self.subTest(stop):
                    path.write_bytes(original)
                    self.assertEqual(run(path, stop).returncode, 9)
                    conn = sqlite3.connect(path)
                    version = conn.execute("PRAGMA user_version").fetchone()[0]
                    names = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema")}
                    conn.close()
                    self.assertEqual(version, 7)
                    self.assertTrue(storage.REMOTE_TABLES.isdisjoint(names))
                    self.assertEqual(self.rows(path), before)
                    with database(path) as conn:
                        self.assertTrue(storage.remote(conn))
                    self.assertEqual(self.rows(path), before)

    def test_several_processes_can_upgrade_at_once(self):
        script = (
            "import sys; sys.path.insert(0, sys.argv[1]); from pathlib import Path\n"
            "from akb.storage import database\n"
            "with database(Path(sys.argv[2]), timeout=30): pass"
        )
        with tempfile.TemporaryDirectory() as folder:
            path = self.version_seven(Path(folder).resolve())
            before = self.rows(path)
            command = [sys.executable, "-B", "-c", script, str(Path(storage.__file__).parents[1])]
            running = [
                subprocess.Popen([*command, str(path)], stderr=subprocess.PIPE) for _ in range(4)
            ]
            for process in running:
                self.assertEqual(process.communicate()[1], b"")
                self.assertEqual(process.returncode, 0)
            self.assertEqual(self.rows(path), before)

    def test_incomplete_version_eight_file_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder).resolve() / "state.sqlite3"
            with database(path) as conn:
                conn.execute("DROP TABLE remote_messages")
            with self.assertRaises(AKBError), database(path):
                self.fail("An incomplete database must not open")

    def test_version_eight_discord_records_survive_the_upgrade(self):
        """Discord capture is retired, but a workspace that recorded Discord state keeps it."""
        with tempfile.TemporaryDirectory() as folder:
            workspace = Path(folder).resolve() / "workspace"
            workspace.mkdir()
            cfg = load_config(None, overrides={"paths.workspace": str(workspace)}, environ={})
            with database(cfg.database) as conn:
                conn.execute(
                    "INSERT INTO remote_channels(channel_id, setup_id, start_id, cursor_id, "
                    "senders, created_at) VALUES (900, 1000, 1000, 1002, '[\"501\"]', 'then')"
                )
                conn.executemany(
                    "INSERT INTO remote_messages(channel_id, message_id, state, payload, "
                    "recorded_at) VALUES (900, ?, ?, ?, 'then')",
                    [(1001, "submitted", None), (1002, "waiting", '{"content": "Synthetic"}')],
                )
                for table in (
                    "telegram_messages",
                    "telegram_connection",
                    *storage.TELEGRAM_LIFECYCLE_TABLES,
                    *storage.TELEGRAM_ENCRYPTED_TABLES,
                ):
                    conn.execute(f"DROP TABLE {table}")
                conn.execute("PRAGMA user_version = 8")
                conn.commit()
            raw = sqlite3.connect(cfg.database)
            try:
                before = {
                    name: raw.execute(f"SELECT * FROM {name}").fetchall()
                    for name in sorted(storage.REMOTE_TABLES)
                }
            finally:
                raw.close()
            with database(cfg.database) as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], storage.VERSION)
                for name, rows in before.items():
                    found = conn.execute(f"SELECT * FROM {name}").fetchall()
                    self.assertEqual(list(map(tuple, found)), rows, name)
                self.assertEqual(len(before["remote_messages"]), 2)


if __name__ == "__main__":
    unittest.main()
