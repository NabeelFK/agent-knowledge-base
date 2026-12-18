"""OS credential stores shared by Telegram capture and legacy Discord maintenance."""

import ctypes
import os
import pickle
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from akb import credentials
from akb.credentials import Secret
from akb.errors import RequestError

# Synthetic values in the shape of a Telegram bot token.
TOKEN = "123456789:SYNTHETIC_MARKER_not_a_real_secret_0000"
OTHER_TOKEN = TOKEN.replace("MARKER", "SECOND")


class FakeFrameworks:
    """The used part of two macOS libraries. References are numbers, and their release is counted."""

    def __init__(self):
        self.objects, self.released, self.items, self.status = {}, [], {}, 0
        self.names = {}
        functions = {
            "CFRelease": self.released.append,
            "CFStringCreateWithCString": lambda _, text, encoding: self.new(text.decode()),
            "CFDataCreate": lambda _, data, size: self.new(data[:size]),
            "CFDataGetLength": lambda ref: len(self.objects[ref]),
            "CFDataGetBytePtr": self.pointer,
            "CFDictionaryCreate": self.dictionary,
            "SecItemAdd": self.add,
            "SecItemCopyMatching": self.copy,
            "SecItemUpdate": self.update,
            "SecItemDelete": self.delete,
        }

        class Library:
            pass

        for name, function in functions.items():
            # Plain functions accept the ctypes attributes that the store sets.
            setattr(Library, name, staticmethod(lambda *args, call=function: call(*args)))
        self.library = Library

    def new(self, value):
        reference = 1000 + len(self.objects)
        self.objects[reference] = value
        return reference

    def constant(self, library, name):
        return self.names.setdefault(name, 1 + len(self.names))

    def pointer(self, reference):
        self.buffer = ctypes.create_string_buffer(self.objects[reference])
        return ctypes.addressof(self.buffer)

    def dictionary(self, _, keys, values, count, key_calls, value_calls):
        names = {number: name for name, number in self.names.items()}
        return self.new(
            {names[keys[i]]: self.objects.get(values[i], values[i]) for i in range(count)}
        )

    def key(self, query):
        found = self.objects[query]
        assert found["kSecClass"] == self.names["kSecClassGenericPassword"]
        return found["kSecAttrService"], found["kSecAttrAccount"]

    def add(self, attributes, result):
        self.items[self.key(attributes)] = self.objects[attributes]["kSecValueData"]
        return self.status

    def copy(self, query, result):
        if self.status or self.key(query) not in self.items:
            return self.status or -25300
        result._obj.value = self.new(self.items[self.key(query)])
        return 0

    def update(self, query, change):
        if self.status or self.key(query) not in self.items:
            return self.status or -25300
        self.items[self.key(query)] = self.objects[change]["kSecValueData"]
        return 0

    def delete(self, query):
        return self.status or (0 if self.items.pop(self.key(query), None) else -25300)


class MemoryStore:
    def __init__(self):
        self.values = {}

    def read(self, account):
        return self.values.get(account)

    def write(self, account, value):
        self.values[account] = value

    def delete(self, account):
        self.values.pop(account, None)


class CredentialTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()

    def assert_code(self, code, call, *args, **kwargs):
        with self.assertRaises(RequestError) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        self.assertNotIn("MARKER", str(caught.exception))
        return caught.exception

    def test_secret_never_shows_itself(self):
        secret = credentials.parse_telegram_token(f"  {TOKEN}\r\n")
        self.assertEqual(secret.reveal(), TOKEN)
        for text in (repr(secret), str(secret), f"{secret}", repr([secret])):
            self.assertNotIn("MARKER", text)
        with self.assertRaises(TypeError):
            pickle.dumps(secret)

    def test_invalid_input_is_refused_without_repeating_it(self):
        for text in ("", "MARKER", TOKEN + "\nMARKER", "bot" + TOKEN, "MARKER" * 100):
            self.assert_code("invalid_credential", credentials.parse_telegram_token, text)

    def test_failed_keyring_program_does_not_carry_its_output(self):
        error = subprocess.TimeoutExpired(["secret-tool"], 1, output=TOKEN.encode())
        with (
            patch.object(credentials.shutil, "which", return_value=str(self.root / "secret-tool")),
            patch.object(credentials.subprocess, "run", side_effect=error),
        ):
            found = self.assert_code(
                "credential_store_locked", credentials.SecretServiceStore().read, "one"
            )
        self.assertIsNone(found.__context__)
        self.assertIsNone(found.__cause__)

    def test_unavailable_store_is_reported_and_nothing_is_written(self):
        failure = credentials.unavailable("No store")
        with patch.object(credentials, "system_store", side_effect=failure):
            for call in (
                lambda: credentials.load_telegram(self.workspace),
                lambda: credentials.save_telegram(self.workspace, Secret(TOKEN)),
                lambda: credentials.discord_token_present(self.workspace),
                lambda: credentials.remove_discord(self.workspace),
            ):
                self.assert_code("credential_store_unavailable", call)
        self.assertEqual(list(self.workspace.iterdir()), [])

    def test_legacy_discord_token_is_scrubbed_from_child_processes(self):
        with patch.dict(os.environ, {credentials.ENVIRONMENT: TOKEN}):
            credentials.claim_environment()
            self.assertNotIn(credentials.ENVIRONMENT, os.environ)
            child = subprocess.run(
                [sys.executable, "-c", "import os; print(sorted(os.environ))"],
                capture_output=True,
                text=True,
            )
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertNotIn(credentials.ENVIRONMENT, child.stdout)
        self.assertNotIn("MARKER", child.stdout)

    def test_macos_keychain_with_simulated_libraries(self):
        fake = FakeFrameworks()
        for name, value in (
            ("frameworks", lambda: (fake.library, fake.library)),
            ("constant", fake.constant),
            ("address", fake.constant),
        ):
            patcher = patch.object(credentials, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        store = credentials.KeychainStore()
        self.assertIsNone(store.read("one"))
        for value in (TOKEN, OTHER_TOKEN):
            store.write("one", value)
            self.assertEqual(store.read("one"), value)
        self.assertIsNone(store.read("two"))
        self.assertEqual(list(fake.items), [(credentials.SERVICE, "one")])
        for status, code in (
            (-25308, "credential_store_locked"),
            (-25293, "credential_store_locked"),
            (-25291, "credential_store_unavailable"),
        ):
            fake.status = status
            for call in (
                lambda: store.read("one"),
                lambda: store.write("one", TOKEN),
                lambda: store.delete("one"),
            ):
                self.assert_code(code, call)
        fake.status = 0
        store.delete("one")
        store.delete("one")
        self.assertIsNone(store.read("one"))
        # Every created object is released exactly once.
        self.assertEqual(sorted(fake.released), sorted(fake.objects))

    def test_missing_macos_libraries_are_reported(self):
        with patch.object(credentials.ctypes, "CDLL", side_effect=OSError("no such library")):
            self.assert_code("credential_store_unavailable", credentials.KeychainStore)

    def test_other_operating_systems_are_refused(self):
        with patch.object(credentials, "SUPPORTED", False):
            for call in (
                lambda: credentials.load_telegram(self.workspace),
                lambda: credentials.discord_token_present(self.workspace),
                lambda: credentials.remove_discord(self.workspace),
            ):
                self.assert_code("credential_store_unsupported", call)

    def test_workspaces_and_providers_have_separate_entries(self):
        names = {
            credentials.account(self.root / folder, provider=provider)
            for folder in ("one", "two")
            for provider in ("telegram", "discord")
        }
        self.assertEqual(len(names), 4)
        self.assertEqual(
            credentials.label(credentials.account(self.root, provider="discord")),
            "AKB Discord bot",
        )
        with self.assertRaises(TypeError):
            credentials.account(self.root)

    def test_legacy_discord_helpers_touch_only_their_own_entry(self):
        store = MemoryStore()
        discord = credentials.account(self.workspace, provider="discord")
        telegram = credentials.account(self.workspace, provider="telegram")
        other = credentials.account(self.root / "other", provider="discord")
        key = credentials.key_account("0" * 32)
        store.values = {discord: "legacy", telegram: TOKEN, other: "keep", key: "akbtk1:keep"}
        with patch.object(credentials, "system_store", lambda: store):
            self.assertTrue(credentials.discord_token_present(self.workspace))
            credentials.remove_discord(self.workspace)
            self.assertFalse(credentials.discord_token_present(self.workspace))
            credentials.remove_discord(self.workspace)
        self.assertEqual(store.values, {telegram: TOKEN, other: "keep", key: "akbtk1:keep"})

    @unittest.skipUnless(credentials.LINUX, "secret-tool is a Linux program")
    def test_secret_tool_receives_the_token_only_through_stdin(self):
        tool, kept, log = (self.root / name for name in ("secret-tool", "kept", "log"))
        tool.write_text(
            textwrap.dedent(
                f"""\
                #!/bin/sh
                echo "$@" >> '{log}'
                if [ -e '{self.root}/locked' ]; then echo "is locked" >&2; exit 1; fi
                case "$1" in
                  store) cat > '{kept}' ;;
                  lookup) [ -e '{kept}' ] && cat '{kept}' ;;
                  clear) rm -f '{kept}' ;;
                esac
                """
            )
        )
        tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
        workspace = self.workspace
        with patch.dict(os.environ, {"PATH": f"{self.root}:{os.environ['PATH']}"}):
            self.assertIsNone(credentials.load_telegram(workspace))
            credentials.save_telegram(workspace, Secret(TOKEN))
            self.assertEqual(credentials.load_telegram(workspace).reveal(), TOKEN)
            credentials.remove_telegram(workspace)
            self.assertIsNone(credentials.load_telegram(workspace))
            (self.root / "locked").touch()
            for call in (
                lambda: credentials.load_telegram(workspace),
                lambda: credentials.save_telegram(workspace, Secret(TOKEN)),
                lambda: credentials.remove_telegram(workspace),
            ):
                self.assert_code("credential_store_unavailable", call)
            tool.write_text("#!/bin/sh\nexec sleep 5\n")
            with patch.object(credentials, "TOOL_SECONDS", 0.2):
                self.assert_code("credential_store_locked", credentials.load_telegram, workspace)
        self.assertNotIn("MARKER", log.read_text())
        with patch.dict(os.environ, {"PATH": str(self.root / "empty")}):
            self.assert_code("credential_store_unavailable", credentials.load_telegram, workspace)

    @unittest.skipUnless(
        (os.name == "nt" or credentials.MACOS)
        and os.environ.get("AKB_TEST_CREDENTIAL_STORE") == "1",
        "Opt-in: writes and removes one synthetic entry in the Windows or macOS store",
    )
    def test_real_store_of_this_computer(self):
        store, name = credentials.system_store(), f"test-{uuid.uuid4()}"
        self.addCleanup(store.delete, name)
        self.assertIsNone(store.read(name))
        for value in (TOKEN, OTHER_TOKEN):
            store.write(name, value)
            self.assertEqual(store.read(name), value)
        store.delete(name)
        self.assertIsNone(store.read(name))


if __name__ == "__main__":
    unittest.main()
