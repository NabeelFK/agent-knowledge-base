"""Release checks, verified downloads and the installer handoff, without any real request."""

import hashlib
import io
import json
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from akb import queue_watch, tray, tray_state, updates
from akb.cli import main
from akb.config import load_config
from akb.paths import file_lock
from akb.storage import database, processor_lock

NOW = 1_800_000_000.0
PROGRAM = b"MZ" + b"synthetic installer " * 60_000
DIGEST = hashlib.sha256(PROGRAM).hexdigest()
NAME = "AKB-0.2.0-win-x64.exe"
FILES = "https://release-assets.githubusercontent.com/synthetic"


def asset(name, data, tag="v0.2.0", **fields):
    return {
        "name": name,
        "size": len(data),
        "digest": f"sha256:{hashlib.sha256(data).hexdigest()}",
        "state": "uploaded",
        "browser_download_url": f"{updates.PAGE}/download/{tag}/{name}",
        **fields,
    }


def release(tag="v0.2.0", *, assets=(), **fields):
    return {
        "tag_name": tag,
        "draft": False,
        "prerelease": False,
        "body": "Synthetic notes.",
        "published_at": "2026-12-01T00:00:00Z",
        "assets": list(assets),
        **fields,
    }


class Reply(io.BytesIO):
    def __init__(self, status=200, body=b"", **headers):
        super().__init__(body if isinstance(body, bytes) else json.dumps(body).encode())
        self.status = status
        self.headers = {key.replace("_", "-").lower(): value for key, value in headers.items()}

    def getheader(self, name, default=None):
        return self.headers.get(name.lower(), default)


class GitHub:
    """Answer by address. An exception takes the place of an answer."""

    def __init__(self, releases=None, **files):
        self.answers = {f"https://{updates.API_HOST}{updates.RELEASES}": releases}
        self.answers.update(files)
        self.asked = []

    def serve(self, url, answer):
        self.answers[url] = answer

    @contextmanager
    def __call__(self, url, headers):
        self.asked.append((url, headers))
        answer = self.answers[url]
        if callable(answer):
            answer = answer(headers)
        if isinstance(answer, Exception):
            raise answer
        yield answer if isinstance(answer, Reply) else Reply(body=answer)


class UpdateCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.file = self.root / "config.toml"
        self.file.write_text(
            f'[paths]\nworkspace = "{self.workspace.as_posix()}"\n', encoding="utf-8"
        )
        self.config = load_config(self.file)
        self.now = NOW
        live = patch.object(updates, "live_request", side_effect=AssertionError("network"))
        live.start()
        self.addCleanup(live.stop)

    def check(self, github, *, installed="0.1.2", **options):
        return updates.check(
            self.config, request=github, clock=lambda: self.now, installed=installed, **options
        )

    def published(self, *, sums=True, **fields):
        """Serve one release with an installer and, by default, the checksum file."""
        assets = [asset(NAME, PROGRAM, **fields)]
        table = f"{'0' * 64}  other.zip\n{DIGEST} *{NAME}\n".encode()
        if sums:
            assets.append(asset(updates.CHECKSUMS, table))
        github = GitHub([release(assets=assets)])
        base = f"{updates.PAGE}/download/v0.2.0/"
        github.serve(base + NAME, lambda _: Reply(302, Location=FILES))
        github.serve(FILES, lambda _: Reply(body=PROGRAM))
        github.serve(base + updates.CHECKSUMS, lambda _: Reply(body=table))
        self.now += 100
        self.check(github)
        return github

    def download(self, github, **options):
        settings = {"installed": "0.1.2", "kind": "windows-installer", **options}
        return updates.download(self.config, request=github, **settings)

    def refused(self, code, call, *args, **options):
        with self.assertRaises(updates.UpdateError) as found:
            call(*args, **options)
        self.assertEqual(found.exception.code, code)
        return found.exception

    def files(self):
        root = self.workspace / "updates"
        return sorted(path.name for path in root.iterdir() if path.suffix != ".json")


class VersionTests(UpdateCase):
    def test_versions_compare_as_numbers_and_never_go_back(self):
        for candidate, installed, expected in (
            ("0.1.10", "0.1.9", True),
            ("v1.0.0", "0.99.99", True),
            ("0.1.2", "0.1.2", False),
            ("0.1.2", "0.1.3", False),
            ("0.1.3", "0.1.3.dev4", True),
            ("0.1.3", "0.1.3rc1", True),
            ("0.1.3", "0.1.3-beta.2", True),
            ("0.1.3", "0.1.3.post1", False),
            ("0.1.3", "0.1.3+local", False),
            ("0.1.2", "0.1.3.dev1", False),
            ("0.2.0-rc1", "0.1.0", False),
            ("0.2", "0.1.0", False),
            ("0.2.0", "", False),
            ("0.2.0", "unknown", False),
        ):
            self.assertEqual(updates.newer(candidate, installed), expected, (candidate, installed))

    def test_only_the_highest_stable_release_counts(self):
        found = self.check(
            GitHub(
                [
                    release("v0.9.0", draft=True),
                    release("v0.8.0", prerelease=True),
                    release("v0.7.0-rc1"),
                    release("nightly"),
                    release("v0.1.9"),
                    release("v0.1.10"),
                    {"tag_name": "v0.6.0"},
                    None,
                ]
            )
        )
        self.assertEqual((found["latest"], found["update_available"]), ("0.1.10", True))
        self.assertEqual(found["notes"], "Synthetic notes.")
        self.assertEqual(found["release_url"], f"{updates.PAGE}/tag/v0.1.10")

    def test_no_downgrade_is_offered(self):
        found = self.check(GitHub([release("v0.1.2")]), installed="0.1.3")
        self.assertEqual((found["update_available"], found["instructions"]), (False, ""))
        self.assertFalse(self.check(GitHub([]), installed="0.1.3")["update_available"])

    def test_a_checkout_reports_its_own_version(self):
        with patch.object(updates.metadata, "version", return_value="0.0.1"):
            with patch.object(updates, "checkout_version", return_value="0.1.2"):
                self.assertEqual(updates.installed_version(), "0.1.2")
                self.assertEqual(updates.install_kind(), "source")
            with patch.object(updates, "checkout_version", return_value=None):
                self.assertEqual(updates.installed_version(), "0.0.1")

    def test_the_way_of_installation_selects_the_instructions(self):
        runtime = self.root / "payload" / "runtime"
        runtime.mkdir(parents=True)
        with (
            patch("akb.updates.sys.platform", "win32"),
            patch("akb.updates.sys.executable", str(runtime / "python.exe")),
        ):
            self.assertNotEqual(updates.install_kind(), "windows-installer")
            (runtime.parent / "akb-install.marker").write_text("", encoding="utf-8")
            self.assertEqual(updates.install_kind(), "windows-installer")
        self.assertIn("akb update download", updates.instructions("windows-installer", "0.2.0"))
        self.assertIn("pip install --upgrade", updates.instructions("python-package", "0.2.0"))
        self.assertIn("source folder", updates.instructions("source", "0.2.0"))
        github = self.published()
        self.refused("update_not_installer", self.download, github, kind="python-package")


class CheckTests(UpdateCase):
    def test_a_request_carries_no_private_detail(self):
        github = GitHub([release()])
        self.check(github)
        ((url, headers),) = github.asked
        self.assertEqual(url, f"https://api.github.com{updates.RELEASES}")
        self.assertEqual(set(headers), {"Accept", "X-GitHub-Api-Version"})
        self.assertNotIn("0.1.2", url + json.dumps(headers))

    def test_automatic_checks_follow_the_interval_and_the_setting(self):
        github = GitHub([release()])
        self.check(github, automatic=True)
        self.now += 23 * 3600
        self.assertTrue(self.check(github, automatic=True)["update_available"])
        self.assertEqual(len(github.asked), 1)
        self.now += 3600
        self.check(github, automatic=True)
        self.assertEqual(len(github.asked), 2)
        self.now += 48 * 3600
        off = replace(self.config, updates=replace(self.config.updates, automatic=False))
        updates.check(off, automatic=True, request=github, clock=lambda: self.now)
        self.assertEqual(len(github.asked), 2)
        self.check(github)
        self.check(github)
        self.assertEqual(len(github.asked), 3)

    def test_an_unchanged_answer_is_confirmed_by_its_etag(self):
        github = GitHub(lambda _: Reply(body=[release()], ETag='"abc"'))
        self.check(github)
        self.now += 100
        github.serve(f"https://{updates.API_HOST}{updates.RELEASES}", lambda _: Reply(304))
        found = self.check(github)
        self.assertEqual(github.asked[-1][1]["If-None-Match"], '"abc"')
        self.assertEqual((found["latest"], found["error"]), ("0.2.0", ""))

    def test_offline_checks_keep_the_last_answer_and_back_off(self):
        self.check(GitHub([release()]))
        self.now += 25 * 3600
        github = GitHub(OSError("synthetic"))
        found = self.check(github, automatic=True)
        self.assertEqual((found["error"], found["latest"]), ("update_offline", "0.2.0"))
        self.now += updates.RETRY_SECONDS[0] - 1
        self.check(github, automatic=True)
        self.assertEqual(len(github.asked), 1)
        self.now += 1
        self.check(github, automatic=True)
        self.assertEqual(len(github.asked), 2)

    def test_rate_limits_hold_even_a_manual_check(self):
        for reply, wait in (
            (Reply(403, X_RateLimit_Remaining="0", X_RateLimit_Reset=str(int(NOW) + 1800)), 1800),
            (Reply(429, Retry_After="600"), 600),
            (Reply(429), 60),
        ):
            with self.subTest(wait=wait):
                (self.workspace / "updates" / "check.json").unlink(missing_ok=True)
                self.now = NOW
                github = GitHub(lambda _, reply=reply: reply)
                self.assertEqual(self.check(github)["error"], "update_rate_limited")
                self.now += wait - 1
                self.check(github)
                self.assertEqual(len(github.asked), 1)
                self.now += 62
                github.serve(f"https://{updates.API_HOST}{updates.RELEASES}", [release()])
                self.assertEqual(self.check(github)["error"], "")

    def test_malformed_answers_disturb_nothing(self):
        for body in (b"", b"{", b"{}", b"\xff", b"[" * 200_000, b'"text"'):
            self.now += 7200
            found = self.check(GitHub(Reply(body=body)))
            self.assertEqual(found["error"], "update_invalid_metadata", body[:10])
        self.now += 7200
        self.assertEqual(self.check(GitHub(Reply(500)))["error"], "update_unavailable")
        for text in ("{", "[]", '{"latest": {"version": 3}, "checked_at": "x"}'):
            (self.workspace / "updates" / "check.json").write_text(text, encoding="utf-8")
            self.assertFalse(updates.status(self.config)["update_available"])

    def test_commands_report_failures_and_escape_notes(self):
        notes = "Line\n\x1b[31mred\u202e"
        self.check(GitHub([release(body=notes)]))
        output = io.StringIO()
        with redirect_stdout(output), patch.object(updates, "installed_version", lambda: "0.1.2"):
            self.assertEqual(main(["--config", str(self.file), "update", "status"]), 0)
        self.assertIn("AKB 0.2.0 is available", output.getvalue())
        self.assertNotIn("\x1b", output.getvalue())
        self.assertNotIn("\u202e", output.getvalue())


class DownloadTests(UpdateCase):
    def test_a_verified_installer_is_kept(self):
        found = self.download(self.published())
        self.assertEqual(found["sha256"], DIGEST)
        self.assertEqual(found["verified_by"], ["GitHub release metadata", updates.CHECKSUMS])
        self.assertIn("not a code signature", found["signature"])
        self.assertEqual(Path(found["path"]).read_bytes(), PROGRAM)
        self.assertEqual(self.files(), [NAME])

    def test_bad_checksums_and_files_leave_nothing_behind(self):
        base = f"{updates.PAGE}/download/v0.2.0/"
        for code, fields, served in (
            ("update_checksum_missing", {"digest": None, "sums": False}, {}),
            ("update_checksum_invalid", {"digest": "sha256:xyz"}, {}),
            ("update_checksum_invalid", {"digest": f"md5:{DIGEST}"}, {}),
            ("update_checksum_mismatch", {"digest": f"sha256:{'1' * 64}"}, {}),
            ("update_checksum_mismatch", {}, {FILES: PROGRAM[:-1] + b"!"}),
            ("update_checksum_mismatch", {}, {FILES: PROGRAM + b"more"}),
            ("update_checksum_mismatch", {}, {FILES: PROGRAM[:-50]}),
            ("update_asset_refused", {}, {FILES: b"<html>" + PROGRAM}),
            ("update_checksum_invalid", {}, {base + updates.CHECKSUMS: b"no table"}),
            ("update_checksum_invalid", {}, {base + updates.CHECKSUMS: b"0" * 64 + b"  x\n"}),
            ("update_asset_missing", {"name": "AKB-0.2.0-win-arm64.exe"}, {}),
            ("update_asset_refused", {"size": 10}, {}),
            ("update_asset_refused", {"state": "starter"}, {}),
            ("update_asset_refused", {"browser_download_url": "https://example.com/a.exe"}, {}),
        ):
            with self.subTest(code=code, fields=fields):
                name = fields.pop("name", None)
                github = self.published(**fields)
                if name:
                    self.now += 100
                    self.check(GitHub([release(assets=[asset(name, PROGRAM)])]))
                for url, body in served.items():
                    github.serve(url, lambda _, body=body: Reply(body=body))
                self.refused(code, self.download, github)
                self.assertEqual(self.files(), [])
                self.assertFalse((self.workspace / "updates" / "download.json").exists())

    def test_redirects_stay_with_github(self):
        for target in (
            "http://release-assets.githubusercontent.com/a",
            "https://example.com/a",
            "https://githubusercontent.com.example.com/a",
            "https://user@github.com/a",
            "https://github.com:8443/a",
            "",
        ):
            github = self.published()
            url = f"{updates.PAGE}/download/v0.2.0/{NAME}"
            github.serve(url, lambda _, target=target: Reply(302, Location=target))
            self.refused("update_asset_refused", self.download, github)
        github.serve(url, lambda _: Reply(302, Location=url))
        self.refused("update_asset_refused", self.download, github)

    def test_an_interrupted_download_is_reported(self):
        github = self.published()
        github.serve(FILES, OSError("synthetic"))
        self.refused("update_offline", self.download, github)
        self.assertEqual(self.files(), [])


class HandoffTests(UpdateCase):
    def setUp(self):
        super().setUp()
        with database(self.config.database):
            pass
        self.path = Path(self.download(self.published())["path"])
        self.launched, self.started = [], []

    def install(self, **options):
        ticks = iter(range(100_000))
        settings = {
            "approved": True,
            "launch": self.launched.append,
            "spawn": lambda *args: self.started.append(args),
            "installed": "0.1.2",
            "sleep": lambda _: None,
            "monotonic": lambda: next(ticks),
        }
        return updates.install(self.config, self.file, **(settings | options))

    def resume(self, installed):
        return updates.resume(
            self.config,
            self.file,
            spawn=lambda *args: self.started.append(args),
            installed=installed,
        )

    def test_nothing_starts_without_approval(self):
        self.refused("update_not_approved", self.install, approved=False)
        with (
            patch.object(updates, "installed_version", return_value="0.1.2"),
            patch.object(updates, "start_installer", side_effect=AssertionError),
            patch("sys.stdin", io.StringIO("install\n")),
            redirect_stderr(io.StringIO()) as shown,
        ):
            self.assertEqual(main(["--config", str(self.file), "update", "install"]), 2)
        self.assertIn("not a code signature", shown.getvalue())
        self.assertEqual(self.launched, [])

    def test_a_changed_file_is_refused_at_the_last_moment(self):
        self.path.write_bytes(PROGRAM[:-1] + b"?")
        self.refused("update_checksum_mismatch", self.install)
        self.assertEqual(self.launched, [])

    def test_an_older_download_is_refused(self):
        self.refused("update_not_available", self.install, installed="0.2.0")

    def test_a_running_job_is_never_interrupted(self):
        with file_lock(self.workspace / "watch.lock", "busy"):
            self.refused("update_waiting_for_job", self.install, wait_seconds=20)
            # The monitor forgets the request and carries on.
            self.assertFalse((self.workspace / "watch.stop").exists())
        with processor_lock(self.workspace):
            self.refused("update_waiting_for_job", self.install)
        self.assertEqual((self.launched, self.started), ([], []))
        self.assertFalse((self.workspace / "updates" / "pending.json").exists())

    def test_an_open_tray_that_does_not_close_stops_the_update(self):
        with file_lock(self.workspace / "tray.lock", "busy"):
            self.refused("update_tray_open", self.install)
        self.assertFalse((self.workspace / "tray.stop").exists())
        self.assertEqual(self.launched, [])

    def test_the_monitor_ends_before_the_installer_and_returns_after_it(self):
        active = [True]

        def stop(workspace):
            active[0] = False

        def status(workspace):
            return {"active": active[0]}

        before = self.file.read_bytes()
        with (
            patch.object(queue_watch, "monitor_status", side_effect=status),
            patch.object(queue_watch, "request_monitor_stop", side_effect=stop),
        ):
            done = self.install()
            self.assertEqual((done["monitor_stopped"], self.launched), (True, [self.path]))
            self.assertTrue(done["backup"])
            self.assertTrue(list(self.root.rglob(done["backup"])))
            found = self.resume("0.2.0")
            self.assertEqual((found["updated"], found["monitor_started"]), (True, True))
            self.assertFalse(self.resume("0.2.0")["resumed"])
        self.assertEqual(self.started, [(self.file, self.workspace)])
        self.assertEqual(self.file.read_bytes(), before)

    def test_a_monitor_that_ends_during_the_cancellation_returns(self):
        polls = iter([True] * 6 + [False] * 100)
        (self.workspace / "watch.status.json").write_text('{"state": "stopping"}', "utf-8")
        with (
            patch.object(
                queue_watch, "monitor_status", side_effect=lambda _: {"active": next(polls)}
            ),
            patch.object(updates, "STOP_SECONDS", 2),
        ):
            self.refused("update_waiting_for_job", self.install)
        self.assertEqual(len(self.started), 1)
        self.assertFalse((self.workspace / "watch.stop").exists())

    def test_an_old_or_overridden_restart_request_does_nothing(self):
        def pending(age):
            data = {"monitor": True, "to": "0.2.0", "at": updates.time.time() - age}
            updates.write_file(self.config, "pending.json", data)

        pending(updates.RESUME_SECONDS + 10)
        self.assertFalse(self.resume("0.1.2")["monitor_started"])
        pending(10)
        queue_watch.request_monitor_stop(self.workspace)
        self.assertFalse(self.resume("0.1.2")["resumed"])
        self.assertEqual(self.started, [])
        pending(10)
        found = self.resume("0.1.2")
        self.assertEqual((found["updated"], found["monitor_started"]), (False, True))

    def test_a_monitor_that_was_stopped_stays_stopped(self):
        self.install()
        self.assertFalse(self.resume("0.2.0")["monitor_started"])
        self.assertEqual(self.started, [])

    def test_a_failed_start_restores_the_monitor(self):
        active = [True]
        with (
            patch.object(
                queue_watch, "monitor_status", side_effect=lambda _: {"active": active[0]}
            ),
            patch.object(
                queue_watch,
                "request_monitor_stop",
                side_effect=lambda _: active.__setitem__(0, False),
            ),
        ):

            def fail(path):
                raise OSError

            self.refused("update_launch_failed", self.install, launch=fail)
        self.assertEqual(len(self.started), 1)


class TrayUpdateTests(UpdateCase):
    def test_the_menu_follows_the_known_release(self):
        with patch.object(updates, "installed_version", return_value="0.1.2"):
            status = tray_state.collect_status(self.config, self.file)
            self.assertEqual(tray_state.update_item(status["update"])["id"], "check_updates")
            self.check(GitHub([release()]))
            later = tray_state.collect_status(self.config, self.file)
        item = tray_state.update_item(later["update"])
        self.assertEqual((item["id"], item["label"]), ("open_update", "AKB 0.2.0 is available..."))
        status["notifications_enabled"] = later["notifications_enabled"] = True
        self.assertEqual(
            [title for title, _ in tray_state.detect_notifications(status, later)],
            [tray_state.UPDATE_TITLE],
        )
        self.assertEqual(tray_state.detect_notifications(later, later), [])

    def test_a_stop_request_is_honoured_once(self):
        updates.request_tray_stop(self.workspace)
        self.assertTrue(tray._stop_requested(self.workspace))
        self.assertFalse(tray._stop_requested(self.workspace))


if __name__ == "__main__":
    unittest.main()
