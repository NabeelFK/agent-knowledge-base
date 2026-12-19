import base64
import io
import json
import os
import sqlite3
import tempfile
import tracemalloc
import unittest
from contextlib import closing, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from test_capture import PNG
from test_telegram import (
    BOT,
    NOW,
    OWNER,
    TOKEN,
    URL,
    EncryptedCase,
    MemoryStore,
    Response,
    document,
    message,
    workspace_id,
)

from akb import credentials, storage, telegram_cli, telegram_crypto, telegram_privacy
from akb import telegram_sync as sync
from akb.errors import RequestError

PASSPHRASE = "synthetic recovery passphrase"
MARKERS = (b"synthetic-marker-7f3a", URL.encode(), str(OWNER).encode())
# A link is released as an ordinary source with its URL in plain text. Everything else stays sealed.
HELD_MARKERS = (MARKERS[0], MARKERS[2])


def raw_files(folder):
    for path in Path(folder).rglob("*"):
        if path.is_file():
            yield path, path.read_bytes()


@unittest.skipUnless(telegram_crypto.available(), "needs agent-knowledge-base[telegram]")
class FormatTests(unittest.TestCase):
    def setUp(self):
        self.key = telegram_crypto.new_key()
        self.vault = telegram_crypto.Vault(self.key, "ab" * 16)

    def sealed_file(self, data, identity="sub-" + "1" * 24):
        handle = io.BytesIO()
        writer = self.vault.writer(handle, identity)
        writer.write(data)
        writer.finish()
        return handle.getvalue()

    def read(self, raw, identity="sub-" + "1" * 24):
        return b"".join(self.vault.read(io.BytesIO(raw), identity))

    def test_records_round_trip_and_reject_tampering_and_substitution(self):
        sealed = self.vault.seal({"parts": ["synthetic"]}, "capture|a")
        self.assertEqual(self.vault.open(sealed, "capture|a"), {"parts": ["synthetic"]})
        self.assertNotIn(b"synthetic", sealed)
        self.assertNotEqual(sealed, self.vault.seal({"parts": ["synthetic"]}, "capture|a"))
        for bad, context in (
            (sealed[:-1] + bytes([sealed[-1] ^ 1]), "capture|a"),
            (sealed, "capture|b"),
            (b"\x02" + sealed[1:], "capture|a"),
            (sealed[:10], "capture|a"),
        ):
            with self.assertRaises(RequestError) as error:
                self.vault.open(bad, context)
            self.assertEqual(error.exception.code, "telegram_ciphertext_invalid")
        other = telegram_crypto.Vault(telegram_crypto.new_key(), "ab" * 16)
        with self.assertRaises(RequestError):
            other.open(sealed, "capture|a")

    def test_chunked_files_authenticate_order_completeness_identity_and_length(self):
        chunk, overhead = telegram_crypto.CHUNK, telegram_crypto.TAG
        header = 11 + 60
        for size in (1, chunk, chunk + 1, 3 * chunk + 5):
            data = os.urandom(size)
            raw = self.sealed_file(data)
            self.assertEqual(self.read(raw), data)
            self.assertEqual(len(raw), header + size + overhead * -(-size // chunk))
            bad = [raw[:-1], raw[:-5] + bytes([raw[-5] ^ 1]) + raw[-4:], raw + b"x"]
            if size > chunk:
                block = chunk + overhead
                first, second = (
                    raw[header : header + block],
                    raw[header + block : header + 2 * block],
                )
                bad.append(raw[:header] + raw[header + block :])
                bad.append(raw[: header + block])
                if size > 2 * chunk:
                    bad.append(raw[:header] + second + first + raw[header + 2 * block :])
            for item in bad:
                with self.assertRaises(RequestError):
                    self.read(item)
            with self.assertRaises(RequestError):
                self.read(raw, "sub-" + "2" * 24)
        # Swapping the encrypted file of one part for another part fails.
        with self.assertRaises(RequestError):
            self.read(self.sealed_file(b"other part", "sub-" + "3" * 24))

    def test_every_write_uses_a_new_data_key(self):
        first, second = self.sealed_file(PNG), self.sealed_file(PNG)
        self.assertNotEqual(first[11:71], second[11:71])
        self.assertNotEqual(first[71:], second[71:])

    def test_identifiers_are_keyed(self):
        other = telegram_crypto.Vault(telegram_crypto.new_key(), "ab" * 16)
        self.assertEqual(self.vault.identifier("user", OWNER), self.vault.identifier("user", OWNER))
        self.assertNotEqual(self.vault.identifier("user", OWNER), other.identifier("user", OWNER))
        self.assertNotIn(str(OWNER), self.vault.identifier("user", OWNER))

    def test_damaged_keys_and_ids_are_refused(self):
        for key in ("akbtk1:short", "nope", "akbtk1:" + "!" * 44):
            with self.assertRaises(RequestError):
                telegram_crypto.Vault(credentials.Secret(key), "ab" * 16)
        with self.assertRaises(RequestError):
            telegram_crypto.Vault(self.key, "not-hex")
        self.assertNotIn(self.key.reveal(), repr(self.vault) + repr(self.key))

    def test_export_round_trip_wrong_passphrase_and_tampering(self):
        data = telegram_crypto.export_key(self.key, "ab" * 16, self.vault.check, PASSPHRASE)
        self.assertNotIn(self.key.reveal().encode(), data)
        key, workspace, check = telegram_crypto.import_key(data, PASSPHRASE)
        self.assertEqual(
            (key.reveal(), workspace, check), (self.key.reveal(), "ab" * 16, self.vault.check)
        )
        document_ = json.loads(data)
        tampered = []
        for field, value in (("workspace_id", "cd" * 16), ("check", "0" * 32)):
            tampered.append(json.dumps(document_ | {field: value}).encode())
        tampered.append(json.dumps(document_ | {"kdf": document_["kdf"] | {"n": 2**30}}).encode())
        tampered.append(b"not json")
        for item, passphrase in [(data, PASSPHRASE + "x"), *((t, PASSPHRASE) for t in tampered)]:
            with self.assertRaises(RequestError) as error:
                telegram_crypto.import_key(item, passphrase)
            self.assertEqual(error.exception.code, "telegram_export_invalid")
        with self.assertRaises(RequestError):
            telegram_crypto.export_key(self.key, "ab" * 16, self.vault.check, "short")


@unittest.skipUnless(telegram_crypto.available(), "needs agent-knowledge-base[telegram]")
class KeyLifecycleTests(EncryptedCase):
    def key_command(self, *argv, stdin=None):
        import argparse

        parser = argparse.ArgumentParser()
        telegram_cli.add_telegram_parser(parser.add_subparsers(dest="command"))
        out = io.StringIO()
        with redirect_stdout(out), patch("sys.stdin", io.StringIO(stdin or "")):
            telegram_cli.telegram_command(self.cfg, parser.parse_args(["telegram", "key", *argv]))
        return json.loads(out.getvalue()), out.getvalue()

    def stored_key(self):
        return self.store.values[credentials.key_account(workspace_id(self.cfg))]

    def test_init_is_idempotent_and_never_replaces_a_missing_or_wrong_key(self):
        key = self.stored_key()
        result, text = self.key_command("init")
        self.assertEqual(result, {"initialized": True, "created": False})
        self.assertNotIn(key, text)
        status, text = self.key_command("status")
        self.assertEqual((status["stored"], status["matches"]), (True, True))
        self.assertNotIn(key, text)
        account = credentials.key_account(workspace_id(self.cfg))
        del self.store.values[account]
        with self.assertRaises(RequestError) as error:
            self.key_command("init")
        self.assertEqual(error.exception.code, "telegram_key_missing")
        self.assertNotIn(account, self.store.values)
        with storage.database(self.cfg.database) as conn:
            with self.assertRaises(RequestError) as error:
                telegram_privacy.open_vault(conn)
            self.assertEqual(error.exception.code, "telegram_key_missing")
        self.store.values[account] = telegram_crypto.new_key().reveal()
        for action in ("init", "status"):
            if action == "init":
                with self.assertRaises(RequestError) as error:
                    self.key_command(action)
                self.assertEqual(error.exception.code, "telegram_key_mismatch")
            else:
                self.assertFalse(self.key_command(action)[0]["matches"])
        self.store.values[account] = "damaged"
        with storage.database(self.cfg.database) as conn:
            with self.assertRaises(RequestError) as error:
                telegram_privacy.open_vault(conn)
            self.assertEqual(error.exception.code, "telegram_key_invalid")

    def test_unavailable_store_fails_closed_without_writes(self):
        self.bot.updates = [message(1, 1, text="synthetic unavailable fixture")]
        with (
            patch.object(
                credentials,
                "load_telegram_key",
                side_effect=RequestError("locked", "credential_locked"),
            ),
            patch.object(self, "cfg", replace(self.cfg, telegram_enabled=True)),
        ):
            with self.assertRaises(RequestError) as error:
                telegram_cli.run_sync(self.cfg)
            self.assertEqual(error.exception.code, "credential_locked")
        self.assertEqual(self.rows("telegram_captures"), [])
        self.assertEqual(self.bot.calls, [])

    def test_interrupted_init_adopts_its_own_key_and_new_workspaces_are_isolated(self):
        other = replace(self.cfg, workspace=self.root / "other")
        other.workspace.mkdir()
        with storage.database(other.database) as conn:
            with patch.object(
                credentials, "load_telegram_key", side_effect=[None, KeyboardInterrupt]
            ):
                with self.assertRaises(KeyboardInterrupt):
                    telegram_privacy.init_key(conn, NOW)
            row = conn.execute("SELECT * FROM telegram_vault").fetchone()
            self.assertIsNone(row["key_check"])
            written = self.store.values[credentials.key_account(row["workspace_id"])]
            self.assertTrue(telegram_privacy.init_key(conn, NOW)["created"])
            self.assertEqual(
                self.store.values[credentials.key_account(row["workspace_id"])], written
            )
            vault = telegram_privacy.open_vault(conn)
        self.assertNotEqual(workspace_id(other), workspace_id(self.cfg))
        self.assertNotEqual(vault.check, self.vault.check)

    def test_export_import_recovers_a_relocated_workspace(self):
        self.bot.updates = [message(1, 1, document=document())]
        self.run_pass()
        target = self.root / "recovery.json"
        result, text = self.key_command(
            "export", "--file", str(target), "--passphrase-stdin", stdin=PASSPHRASE + "\n"
        )
        self.assertTrue(result["exported"])
        self.assertNotIn(self.stored_key(), text)
        self.assertNotIn(self.stored_key().encode(), target.read_bytes())
        with self.assertRaises(RequestError) as error:
            self.key_command(
                "export", "--file", str(target), "--passphrase-stdin", stdin=PASSPHRASE
            )
        self.assertEqual(error.exception.code, "telegram_export_exists")
        inside = self.cfg.workspace / "recovery.json"
        with self.assertRaises(RequestError) as error:
            self.key_command(
                "export", "--file", str(inside), "--passphrase-stdin", stdin=PASSPHRASE
            )
        self.assertEqual(error.exception.code, "telegram_export_location")
        # Device migration: a new credential store and a moved workspace.
        moved = self.root / "moved"
        self.cfg.workspace.rename(moved)
        self.cfg = replace(self.cfg, workspace=moved)
        self.store = MemoryStore()
        with storage.database(self.cfg.database) as conn:
            with self.assertRaises(RequestError):
                telegram_privacy.open_vault(conn)
        with self.assertRaises(RequestError) as error:
            self.key_command(
                "import", "--file", str(target), "--passphrase-stdin", stdin="wrong passphrase!!"
            )
        self.assertEqual(error.exception.code, "telegram_export_invalid")
        result, _ = self.key_command(
            "import", "--file", str(target), "--passphrase-stdin", stdin=PASSPHRASE
        )
        self.assertTrue(result["imported"])
        (row,) = self.rows("inbox_submissions")
        self.assertEqual(self.plain(row), PNG)
        result, _ = self.key_command(
            "import", "--file", str(target), "--passphrase-stdin", stdin=PASSPHRASE
        )
        self.assertTrue(result["already_present"])
        self.store.values[credentials.key_account(workspace_id(self.cfg))] = (
            telegram_crypto.new_key().reveal()
        )
        with self.assertRaises(RequestError) as error:
            self.key_command(
                "import", "--file", str(target), "--passphrase-stdin", stdin=PASSPHRASE
            )
        self.assertEqual(error.exception.code, "telegram_key_conflict")

    def test_export_from_another_workspace_or_an_erased_key_is_refused(self):
        foreign = telegram_crypto.new_key()
        vault = telegram_crypto.Vault(foreign, "cd" * 16)
        target = self.root / "foreign.json"
        target.write_bytes(telegram_crypto.export_key(foreign, "cd" * 16, vault.check, PASSPHRASE))
        with self.assertRaises(RequestError) as error:
            self.key_command(
                "import", "--file", str(target), "--passphrase-stdin", stdin=PASSPHRASE
            )
        self.assertEqual(error.exception.code, "telegram_key_mismatch")
        own = self.root / "own.json"
        self.key_command("export", "--file", str(own), "--passphrase-stdin", stdin=PASSPHRASE)
        with storage.database(self.cfg.database) as conn:
            telegram_privacy.maintain(conn, self.cfg, NOW, purge=True, erase=True)
        with self.assertRaises(RequestError) as error:
            self.key_command("import", "--file", str(own), "--passphrase-stdin", stdin=PASSPHRASE)
        self.assertEqual(error.exception.code, "telegram_key_not_initialized")

    def test_bot_token_and_encryption_key_are_separate_entries(self):
        token_account = credentials.account(self.cfg.workspace, provider="telegram")
        key_account = credentials.key_account(workspace_id(self.cfg))
        self.assertNotEqual(token_account, key_account)
        self.assertEqual(credentials.label(key_account), "AKB Telegram encryption key")
        self.store.values[token_account] = TOKEN
        telegram_cli._disconnect(self.cfg)
        self.assertNotIn(token_account, self.store.values)
        self.assertIn(key_account, self.store.values)
        with storage.database(self.cfg.database) as conn:
            telegram_privacy.open_vault(conn)


@unittest.skipUnless(telegram_crypto.available(), "needs agent-knowledge-base[telegram]")
class PlaintextScanTests(EncryptedCase):
    def test_no_plaintext_reaches_database_journal_or_held_files(self):
        marker = MARKERS[0].decode()
        self.bot.file = marker.encode() * 50
        self.bot.updates = [
            message(
                1,
                1,
                text=f"{marker} {URL}",
                entities=[{"type": "url", "offset": len(marker) + 1, "length": len(URL)}],
            ),
            message(2, 2, caption=marker, document=document("note.txt", len(self.bot.file))),
        ]
        self.bot.errors["file"] = Response(
            200, b"partial", {"Content-Length": str(len(self.bot.file))}
        )
        self.run_pass()
        with patch.object(sync, "_save", side_effect=KeyboardInterrupt):
            self.now += 31
            with self.assertRaises(KeyboardInterrupt):
                self.run_pass()
        self.now += 120
        self.run_pass()
        self.run_pass()
        self.assertEqual(len(self.rows("inbox_submissions")), 4)
        with storage.database(self.cfg.database) as conn:
            telegram_privacy.maintain(
                conn, self.cfg, NOW, key=self.rows("telegram_captures")[0]["message_key"]
            )
        for path, raw in raw_files(self.cfg.workspace):
            for item in HELD_MARKERS:
                self.assertNotIn(item, raw, f"{item!r} in {path.name}")
        self.assertEqual([URL in row["payload"] for row in self.rows("sources")], [True])
        # The rollback journal of an interrupted transaction holds only ciphertext pages.
        with closing(sqlite3.connect(self.cfg.database)) as conn:
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE telegram_captures SET state=state")
            conn.execute("DELETE FROM inbox_submissions")
            journal = Path(str(self.cfg.database) + "-journal")
            if journal.exists():
                raw = journal.read_bytes()
                for item in HELD_MARKERS:
                    self.assertNotIn(item, raw)
            conn.rollback()

    def test_status_list_and_errors_reveal_no_content(self):
        marker = MARKERS[0].decode()
        self.bot.updates = [message(1, 1, text=marker)]
        self.run_pass()
        with storage.database(self.cfg.database, readonly=True) as conn:
            text = json.dumps(
                [telegram_cli.status(self.cfg), telegram_privacy.list_captures(conn)], default=str
            )
        for item in (marker, str(OWNER), str(BOT), TOKEN):
            self.assertNotIn(item, text)


@unittest.skipUnless(telegram_crypto.available(), "needs agent-knowledge-base[telegram]")
class MemoryTests(EncryptedCase):
    def test_large_attachment_is_encrypted_with_bounded_memory(self):
        size = 20_000_000 - 64
        self.cfg = replace(self.cfg, inbox=replace(self.cfg.inbox, max_submission_bytes=25_000_000))
        self.bot.file = PNG + os.urandom(size - len(PNG))
        self.bot.updates = [message(1, 1, document=document(size=size))]
        tracemalloc.start()
        try:
            self.run_pass()
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        (row,) = self.rows("inbox_submissions")
        self.assertLess(peak, 4_000_000)
        path = self.cfg.workspace / row["staged_path"]
        self.assertEqual(path.stat().st_size, 71 + size + 16 * -(-size // telegram_crypto.CHUNK))
        with open(path, "rb") as handle:
            self.assertEqual(sum(len(chunk) for chunk in self.vault.read(handle, row["id"])), size)


def synthetic_key():
    return credentials.Secret(
        credentials.KEY_PREFIX + base64.urlsafe_b64encode(os.urandom(32)).decode()
    )


@unittest.skipUnless(telegram_crypto.available(), "needs agent-knowledge-base[telegram]")
class ReviewRegressionTests(EncryptedCase):
    def test_swapping_part_ids_between_captures_fails_authentication(self):
        updates = [message(1, 1, text="synthetic first"), message(2, 2, text="synthetic second")]
        with storage.database(self.cfg.database) as conn:
            sync.record_updates(conn, self.vault, sync.connection(conn), updates, TOKEN, OWNER, NOW)
            first, second = conn.execute(
                "SELECT seq, submissions FROM telegram_captures"
            ).fetchall()
            with conn:
                conn.execute(
                    "UPDATE telegram_captures SET submissions=? WHERE seq=?", (second[1], first[0])
                )
                conn.execute(
                    "UPDATE telegram_captures SET submissions=? WHERE seq=?", (first[1], second[0])
                )
        with self.assertRaises(RequestError) as error:
            self.run_pass()
        self.assertEqual(error.exception.code, "telegram_ciphertext_invalid")
        self.assertEqual(self.rows("inbox_submissions"), [])

    def test_unavailable_store_blocks_capture_but_not_logical_purge(self):
        def locked():
            raise credentials.unavailable("synthetic locked store")

        self.bot.updates = [message(1, 1, text="synthetic locked fixture")]
        self.run_pass()
        account = credentials.key_account(workspace_id(self.cfg))
        with patch.object(credentials, "system_store", side_effect=locked):
            with storage.database(self.cfg.database) as conn:
                with self.assertRaises(RequestError) as error:
                    telegram_privacy.open_vault(conn)
                self.assertEqual(error.exception.code, "credential_store_unavailable")
                result = telegram_privacy.maintain(conn, self.cfg, NOW, purge=True, erase=True)
        self.assertEqual((result["deleted_captures"], result["key_erased"]), (1, False))
        self.assertTrue(result["pending_key_erasure"])
        self.assertIn(account, self.store.values)
        self.assertFalse(self.rows("inbox_submissions"))
        # The next sync pass completes the interrupted erasure before refusing capture.
        with patch.object(self, "cfg", replace(self.cfg, telegram_enabled=True)):
            with self.assertRaises(RequestError) as error:
                telegram_cli.run_sync(self.cfg)
        self.assertEqual(error.exception.code, "telegram_consent_required")
        self.assertNotIn(account, self.store.values)
        self.assertEqual(self.rows("telegram_vault"), [])

    def purge_prompt(self, answer):
        import argparse

        parser = argparse.ArgumentParser()
        telegram_cli.add_telegram_parser(parser.add_subparsers(dest="command"))
        stdin = io.StringIO(answer)
        stdin.isatty = lambda: True
        err, out = io.StringIO(), io.StringIO()
        with patch("sys.stdin", stdin), redirect_stdout(out), patch("sys.stderr", err):
            try:
                telegram_cli.telegram_command(self.cfg, parser.parse_args(["telegram", "purge"]))
            finally:
                self.prompt = err.getvalue()
        return json.loads(out.getvalue())

    def test_purge_warns_before_interactive_confirmation(self):
        self.bot.updates = [message(1, 1, text="synthetic prompt fixture")]
        self.run_pass()
        account = credentials.key_account(workspace_id(self.cfg))
        with self.assertRaises(RequestError) as error:
            self.purge_prompt("no\n")
        self.assertEqual(error.exception.code, "telegram_purge_unconfirmed")
        for phrase in (
            "same workspace identity",
            "Recovery exports and external backups",
            "irreversible",
        ):
            self.assertIn(phrase, self.prompt)
        self.assertEqual(len(self.rows("inbox_submissions")), 1)
        self.assertIn(account, self.store.values)
        result = self.purge_prompt("purge\n")
        self.assertTrue(result["key_erased"])
        self.assertNotIn(account, self.store.values)
        self.assertFalse(self.rows("inbox_submissions"))


class CredentialSeparationTests(unittest.TestCase):
    """Runs without the optional package: entries are named and separated correctly."""

    def test_key_entries_are_per_workspace_and_separate_from_tokens(self):
        store = MemoryStore()
        first, second = os.urandom(16).hex(), os.urandom(16).hex()
        with patch.object(credentials, "system_store", return_value=store):
            keys = {first: synthetic_key(), second: synthetic_key()}
            for workspace, key in keys.items():
                credentials.save_telegram_key(workspace, key)
            token = credentials.parse_telegram_token(TOKEN)
            credentials.save_telegram(Path("synthetic-workspace").absolute(), token)
            credentials.remove_telegram_key(first)
            credentials.remove_telegram_key(first)
            self.assertIsNone(credentials.load_telegram_key(first))
            self.assertEqual(credentials.load_telegram_key(second).reveal(), keys[second].reveal())
            self.assertEqual(
                credentials.load_telegram(Path("synthetic-workspace").absolute()).reveal(), TOKEN
            )
            store.values[credentials.key_account(first)] = "not a key"
            with self.assertRaises(RequestError) as error:
                credentials.load_telegram_key(first)
            self.assertEqual(error.exception.code, "telegram_key_invalid")
        for bad in ("../" + "a" * 29, "A" * 32, "a" * 31):
            with self.assertRaises(RequestError):
                credentials.key_account(bad)


@unittest.skipUnless(
    (os.name == "nt" or credentials.MACOS) and os.environ.get("AKB_TEST_CREDENTIAL_STORE") == "1",
    "Opt-in: writes and removes disposable synthetic entries in the Windows or macOS store",
)
class RealCredentialStoreTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()

    def forget(self, workspace_id):
        self.addCleanup(credentials.remove_telegram_key, workspace_id)

    def test_synthetic_keys_and_token_are_isolated_entries(self):
        first, second = os.urandom(16).hex(), os.urandom(16).hex()
        for workspace in (first, second):
            self.forget(workspace)
            self.assertIsNone(credentials.load_telegram_key(workspace))
        workspace = self.root / "synthetic-workspace"
        self.addCleanup(credentials.remove_telegram, workspace)
        self.assertIsNone(credentials.load_telegram(workspace))
        keys = {first: synthetic_key(), second: synthetic_key()}
        for name, key in keys.items():
            credentials.save_telegram_key(name, key)
        credentials.save_telegram(workspace, credentials.parse_telegram_token(TOKEN))
        for name, key in keys.items():
            self.assertEqual(credentials.load_telegram_key(name).reveal(), key.reveal())
        self.assertEqual(credentials.load_telegram(workspace).reveal(), TOKEN)
        credentials.remove_telegram_key(first)
        credentials.remove_telegram_key(first)
        self.assertIsNone(credentials.load_telegram_key(first))
        self.assertEqual(credentials.load_telegram_key(second).reveal(), keys[second].reveal())
        self.assertEqual(credentials.load_telegram(workspace).reveal(), TOKEN)
        credentials.remove_telegram(workspace)
        self.assertIsNone(credentials.load_telegram(workspace))
        self.assertEqual(credentials.load_telegram_key(second).reveal(), keys[second].reveal())
        credentials.remove_telegram_key(second)
        self.assertIsNone(credentials.load_telegram_key(second))

    @unittest.skipUnless(telegram_crypto.available(), "needs agent-knowledge-base[telegram]")
    def test_workspace_key_lifecycle_in_the_real_store(self):
        from test_queue_worker import _cfg

        cfg = replace(_cfg(self.root), telegram_user_id=str(OWNER))
        with storage.database(cfg.database) as conn:
            telegram_privacy.accept(conn, OWNER, telegram_privacy.NOTICE, NOW)
            self.assertTrue(telegram_privacy.init_key(conn, NOW)["created"])
            workspace = workspace_id(cfg)
            self.forget(workspace)
            vault = telegram_privacy.open_vault(conn)
            self.assertTrue(telegram_privacy.key_status(conn)["matches"])
            self.assertFalse(telegram_privacy.init_key(conn, NOW)["created"])
            export = telegram_crypto.export_key(
                credentials.load_telegram_key(workspace), workspace, vault.check, PASSPHRASE
            )
            result = telegram_privacy.maintain(conn, cfg, NOW, purge=True, erase=True)
            self.assertTrue(result["key_erased"])
            self.assertIsNone(credentials.load_telegram_key(workspace))
            key, restored, _ = telegram_crypto.import_key(export, PASSPHRASE)
            self.assertEqual(restored, workspace)
