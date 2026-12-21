import unittest
from pathlib import Path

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
