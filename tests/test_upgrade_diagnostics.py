import base64
import csv
import hashlib
import tempfile
import unittest
from pathlib import Path

from installers.windows.build import repoint_launchers
from installers.windows.lock_owners import owners


class UpgradeDiagnosticsTests(unittest.TestCase):
    def test_host_chain_is_scoped_to_installed_runtime_and_rejects_reused_pids(self):
        root = Path("installed/payload")
        rows = {
            1: (0, Path("Codex.exe"), 1),
            2: (1, Path("agent.exe"), 2),
            3: (2, root / "runtime/python.exe", 3),
            4: (1, Path("other/python.exe"), 4),
        }
        self.assertEqual(list(owners(root, rows)), ["Codex (check AKB MCP sessions), PID 3"])
        rows[1] = (0, Path("Codex.exe"), 5)
        self.assertEqual(list(owners(root, rows)), ["AKB runtime, PID 3"])


class LauncherTests(unittest.TestCase):
    """The payload must not depend on the Python that built it."""

    def site(self, launcher):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        site = Path(temporary.name)
        (site / "bin").mkdir()
        (site / "akb-1.dist-info").mkdir()
        (site / "bin/akb.exe").write_bytes(launcher)
        (site / "akb-1.dist-info/RECORD").write_text(
            "../../bin/akb.exe,sha256=old,1\nakb/cli.py,sha256=kept,2\n", encoding="utf-8"
        )
        return site

    def test_launchers_use_the_bundled_python_and_match_their_record(self):
        archive = b"PK\x03\x04 archive #! text"
        site = self.site(b"MZ stub #! text\0#!C:\\Build\\python.exe\n" + archive)
        repoint_launchers(site)
        data = (site / "bin/akb.exe").read_bytes()
        line = rb"#!<launcher_dir>\..\..\..\python.exe" + b"\n"
        self.assertEqual(data, b"MZ stub #! text\0" + line + archive)
        with (site / "akb-1.dist-info/RECORD").open(encoding="utf-8", newline="") as stream:
            rows = {row[0]: row[1:] for row in csv.reader(stream)}
        value = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        self.assertEqual(rows["../../bin/akb.exe"], [f"sha256={value}", str(len(data))])
        self.assertEqual(rows["akb/cli.py"], ["sha256=kept", "2"])

    def test_an_unknown_launcher_format_stops_the_build(self):
        with self.assertRaises(ValueError):
            repoint_launchers(self.site(b"MZ no script line"))
