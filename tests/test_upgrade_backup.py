"""The verified copy that AKB saves before it upgrades an older database."""

import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from akb import storage, upgrade_backup
from akb.errors import AKBError
from akb.storage import database

SOURCE = str(Path(storage.__file__).parents[1])


class UpgradeBackupTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name).resolve() / "state.sqlite3"
        self.backups = self.path.parent / "backups"

    def previous(self, *, wal=False):
        """A version 12 database, the one that v0.1.0 and v0.1.1 use."""
        with database(self.path) as conn, conn:
            conn.execute("DROP TRIGGER keep_external_requests")
            conn.execute("DROP TABLE external_requests")
            conn.execute("INSERT INTO sources(id, payload) VALUES ('instagram-41', '{}')")
            conn.execute("PRAGMA user_version = 12")
        if wal:
            with closing(sqlite3.connect(self.path)) as conn:
                conn.execute("PRAGMA journal_mode = WAL").fetchone()

    def saved(self):
        return sorted(self.backups.iterdir()) if self.backups.exists() else []

    def state(self, path=None):
        with closing(sqlite3.connect(path or self.path)) as conn:
            return (
                conn.execute("PRAGMA user_version").fetchone()[0],
                [row[0] for row in conn.execute("SELECT id FROM sources ORDER BY id")],
            )

    def test_an_upgrade_saves_the_previous_database_once(self):
        self.previous()
        with database(self.path, readonly=True):
            self.assertEqual(self.saved(), [])
        for _ in range(3):
            with database(self.path) as conn, conn:
                conn.execute("INSERT OR IGNORE INTO sources(id, payload) VALUES ('later', '{}')")
        (backup,) = self.saved()
        self.assertRegex(backup.name, r"^state-schema-12-[0-9a-f]{16}\.sqlite3$")
        self.assertEqual(self.state(backup), (12, ["instagram-41"]))
        self.assertEqual(self.state(), (storage.VERSION, ["instagram-41", "later"]))
        if os.name != "nt":
            self.assertEqual(backup.stat().st_mode & 0o077, 0)
            self.assertEqual(self.backups.stat().st_mode & 0o077, 0)

    def test_a_new_workspace_needs_no_backup(self):
        for _ in range(2):
            with database(self.path):
                pass
        self.assertFalse(self.backups.exists())

    def test_the_backup_includes_changes_that_are_only_in_the_wal(self):
        self.previous(wal=True)
        with closing(sqlite3.connect(self.path)) as writer:
            writer.execute("PRAGMA wal_autocheckpoint = 0")
            writer.execute("INSERT INTO sources(id, payload) VALUES ('wal-only', '{}')")
            writer.commit()
            self.assertGreater(Path(f"{self.path}-wal").stat().st_size, 0)
            self.assertNotIn(b"wal-only", self.path.read_bytes())
            with database(self.path):
                pass
        (backup,) = self.saved()
        self.assertEqual(self.state(backup), (12, ["instagram-41", "wal-only"]))
        self.assertEqual(self.saved(), [backup])

    def test_a_restored_backup_works_and_can_be_upgraded_again(self):
        self.previous()
        with database(self.path):
            pass
        (backup,) = self.saved()
        self.path.write_bytes(backup.read_bytes())
        self.assertEqual(self.state(), (12, ["instagram-41"]))
        with database(self.path) as conn:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(self.state(), (storage.VERSION, ["instagram-41"]))
        self.assertEqual(self.saved(), [backup])

    def test_repeated_failures_keep_one_backup_and_the_old_database(self):
        self.previous()
        broken = storage.REQUEST_LEDGER_SCHEMA.replace(
            "PRAGMA user_version = 13;", "SELECT nonexistent();"
        )
        with patch.object(storage, "REQUEST_LEDGER_SCHEMA", broken):
            for _ in range(3):
                with self.assertRaises(sqlite3.Error), database(self.path):
                    self.fail("The upgrade should not succeed.")
        self.assertEqual(self.state(), (12, ["instagram-41"]))
        self.assertEqual(len(self.saved()), 1)

    def test_existing_files_are_never_replaced(self):
        self.previous()
        with database(self.path):
            pass
        (first,) = self.saved()
        self.path.write_bytes(first.read_bytes())
        first.write_bytes(b"changed by the owner")
        other = self.backups / "my copy.sqlite3"
        other.write_bytes(b"mine")
        with database(self.path):
            pass
        self.assertEqual(first.read_bytes(), b"changed by the owner")
        self.assertEqual(other.read_bytes(), b"mine")
        (new,) = set(self.saved()) - {first, other}
        self.assertEqual(self.state(new), (12, ["instagram-41"]))

    def test_no_verified_backup_means_no_upgrade(self):
        self.previous()
        original = self.path.read_bytes()

        def damaged(source, target, version):
            real(source, target, version + 1)

        real = upgrade_backup.copy
        full = sqlite3.OperationalError("database or disk is full")
        for name, change in (
            ("disk full", patch.object(upgrade_backup, "copy", side_effect=full)),
            ("wrong version", patch.object(upgrade_backup, "copy", damaged)),
            (
                "missing rows",
                patch.object(upgrade_backup, "row_counts", side_effect=[{}, {"a": 1}]),
            ),
            ("no access", patch.object(upgrade_backup.os, "open", side_effect=PermissionError)),
        ):
            with self.subTest(name), change:
                with self.assertRaisesRegex(AKBError, "Your database is unchanged"):
                    with database(self.path):
                        self.fail("The upgrade needs a backup.")
                self.assertEqual(self.path.read_bytes(), original)
                self.assertEqual(self.saved(), [])
        self.backups.rmdir()
        self.backups.write_text("not a folder", encoding="utf-8")
        with self.assertRaisesRegex(AKBError, "free disk space"), database(self.path):
            self.fail("The upgrade needs a backup.")
        self.assertEqual(self.path.read_bytes(), original)
        self.backups.unlink()
        with database(self.path):
            pass
        self.assertEqual(len(self.saved()), 1)

    def test_a_process_that_ends_during_the_copy_leaves_nothing_in_the_way(self):
        self.previous()
        script = (
            "import os, sys; sys.path.insert(0, sys.argv[1]); from pathlib import Path\n"
            "from akb import storage, upgrade_backup\n"
            "upgrade_backup.checksum = lambda path: os._exit(9)\n"
            "with storage.database(Path(sys.argv[2])): pass"
        )
        done = subprocess.run([sys.executable, "-B", "-c", script, SOURCE, str(self.path)])
        self.assertEqual(done.returncode, 9)
        self.assertEqual([file.name for file in self.saved()], ["upgrade.partial"])
        self.assertEqual(self.state(), (12, ["instagram-41"]))
        (self.backups / "upgrade.partial-journal").write_bytes(b"stale")
        with database(self.path):
            pass
        (backup,) = self.saved()
        self.assertEqual(self.state(backup), (12, ["instagram-41"]))

    def test_processes_that_start_together_agree(self):
        script = (
            "import sys; sys.path.insert(0, sys.argv[1]); from pathlib import Path\n"
            "from akb.storage import database\n"
            "with database(Path(sys.argv[2])) as conn:\n"
            "    print(conn.execute('PRAGMA user_version').fetchone()[0])"
        )
        for previous in (False, True):
            with self.subTest(previous=previous):
                self.path.unlink(missing_ok=True)
                if previous:
                    self.previous()
                running = [
                    subprocess.Popen(
                        [sys.executable, "-B", "-c", script, SOURCE, str(self.path)],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    for _ in range(6)
                ]
                for process in running:
                    self.assertEqual(process.communicate(), (f"{storage.VERSION}\n", ""))
                self.assertEqual(len(self.saved()), int(previous))

    def test_a_newer_database_is_refused_without_a_change(self):
        with database(self.path) as conn:
            conn.execute(f"PRAGMA user_version = {storage.VERSION + 1}")
        original = self.path.read_bytes()
        for readonly in (True, False):
            with self.assertRaises(AKBError), database(self.path, readonly=readonly):
                self.fail("A newer database must not open.")
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.saved(), [])


if __name__ == "__main__":
    unittest.main()
