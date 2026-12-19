"""Contract and capture-bridge tests for the optional Phase 12.1 HiveMind integration."""

from __future__ import annotations

import hashlib
import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from akb import cli, inbox
from akb.config import load_config
from akb.storage import database

REPO_ROOT = Path(__file__).resolve().parents[1]
HIVEMIND_DIR = REPO_ROOT / "integrations" / "hivemind"
APP_DIR = HIVEMIND_DIR / "AKB"
MANIFEST_PATH = APP_DIR / "app.json"
CSPROJ_PATH = APP_DIR / "HiveMind.AKB.csproj"

PREFERRED_CATEGORIES = {
    "Productivity",
    "Creation",
    "Capture",
    "Knowledge",
    "Developer",
    "System",
}


class HiveMindAbiContractTests(unittest.TestCase):
    def test_manifest_conforms_strictly_to_hivemind_abi_v1(self):
        self.assertTrue(MANIFEST_PATH.is_file(), "Missing integrations/hivemind/AKB/app.json")
        raw = MANIFEST_PATH.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "app.json must be UTF-8 without BOM")
        manifest = json.loads(raw.decode("utf-8"))

        # Required ABI v1 identity fields
        self.assertEqual(manifest["schema"], 1)
        self.assertEqual(manifest["abi"], 1)
        self.assertEqual(manifest["id"], "a-k-b")
        self.assertEqual(manifest["moduleName"], "AKB")
        self.assertEqual(APP_DIR.name, manifest["moduleName"])
        self.assertRegex(manifest["id"], r"^[A-Za-z0-9._-]{1,64}$")
        self.assertRegex(manifest["moduleName"], r"^[A-Za-z0-9._-]{1,64}$")
        self.assertRegex(manifest["version"], r"^\d+\.\d+\.\d+(\.\d+)?$")

        # Field limits & branding rules from APP_SPEC.md
        self.assertLessEqual(len(manifest["name"]), 60)
        self.assertLessEqual(len(manifest["publisher"]), 60)
        self.assertNotEqual(manifest["publisher"].strip().lower(), "hivemind")
        self.assertFalse(manifest["name"].strip().lower().startswith("hivemind "))
        self.assertLessEqual(len(manifest["summary"]), 200)
        self.assertLessEqual(len(manifest["description"]), 4000)
        self.assertIn(manifest["category"], PREFERRED_CATEGORIES)
        self.assertTrue(manifest["icon"].strip().startswith("M"))

        # Lifecycle & opt-in flags
        self.assertIs(manifest["initializeAtStartup"], False)
        self.assertIs(manifest["settings"], True)
        self.assertIs(manifest["widget"], True)

        # Storage safety: declares ONLY app-owned bridge file, never AKB workspace/DB/vault
        storage = manifest["storage"]
        self.assertEqual(len(storage), 1)
        entry = storage[0]
        self.assertEqual(entry["ownership"], "owned")
        self.assertEqual(entry["action"], "removeData")
        self.assertEqual(entry["paths"], ["%APPDATA%/HiveMind/a-k-b.json"])

        # Project file matches exact net10.0-windows WPF + EnableDynamicLoading contract
        csproj = CSPROJ_PATH.read_text(encoding="utf-8")
        self.assertIn("<TargetFramework>net10.0-windows</TargetFramework>", csproj)
        self.assertIn("<UseWPF>true</UseWPF>", csproj)
        self.assertIn("<EnableDynamicLoading>true</EnableDynamicLoading>", csproj)
        self.assertIn("<AssemblyName>HiveMind.AKB</AssemblyName>", csproj)
        self.assertIn("<RootNamespace>HiveMind.AKB</RootNamespace>", csproj)

    def test_csharp_sources_follow_ui_and_security_boundaries(self):
        module_cs = (APP_DIR / "ModuleEntry.cs").read_text(encoding="utf-8")
        for required_member in (
            "public static class ModuleEntry",
            "public static UIElement CreatePanel()",
            "public static UIElement CreateDashboardWidget()",
            "DashboardOpenRequested",
            "public static void ShowSettings(UIElement panel)",
            "public static string GetDashboardRunState()",
            "public static async Task<string> SetDashboardRunning(bool running)",
            "DashboardRunStateChanged",
            "public static void Shutdown()",
            "public static Task ShutdownAsync()",
            "public static string[] GetDataPaths()",
            "public static void Uninstall(bool removeData)",
            "public static void Uninstall(bool removeData, bool productRemoval)",
        ):
            self.assertIn(required_member, module_cs)

        # UI files must never hardcode hex colors (DynamicResource shell brushes only)
        hex_color = re.compile(r"#[0-9A-Fa-f]{6}\b")
        for ui_file in ("AkbTheme.cs", "AkbPanel.cs", "AkbDashboardWidget.cs", "ModuleEntry.cs"):
            content = (APP_DIR / ui_file).read_text(encoding="utf-8")
            self.assertIsNone(hex_color.search(content), f"Hardcoded hex color found in {ui_file}")

        # CLI bridge must use ArgumentList and never shell-execute or open SQLite directly
        cli_cs = (APP_DIR / "AkbCliClient.cs").read_text(encoding="utf-8")
        self.assertIn("UseShellExecute = false", cli_cs)
        self.assertIn("ArgumentList.Add", cli_cs)
        self.assertNotIn("UseShellExecute = true", cli_cs)
        self.assertNotIn("SqliteConnection", cli_cs)

    def test_core_package_remains_standalone_without_hivemind_dependencies(self):
        pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertNotIn("hivemind", pyproject.lower())

    def test_akb_cli_json_and_capture_contracts_match_hivemind_bridge(self):
        """Verify every CLI JSON surface and akb_capture:1 file shape consumed by HiveMind.AKB."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws = root / "workspace"
            cap_dir = root / "capture"
            ws.mkdir()
            cap_dir.mkdir()
            cfg_file = root / "config.toml"
            cfg_file.write_text(
                f'[paths]\nworkspace = "{ws.as_posix()}"\n'
                f'[capture]\ndirectory = "{cap_dir.as_posix()}"\n',
                encoding="utf-8",
            )

            def run_json(*argv: str) -> tuple[int, dict]:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    code = cli.main(["--config", str(cfg_file), *argv])
                return code, json.loads(buf.getvalue())

            # 1. Explicit URL submission matching AkbCliClient.SubmitInboxUrlAsync
            rc, sub = run_json(
                "inbox",
                "add",
                "https://example.com/hivemind-bridge-test",
                "--origin",
                "hivemind",
                "--title",
                "Bridge Test",
                "--collection",
                "HiveMind Captures",
                "--json",
            )
            self.assertEqual(rc, 0)
            self.assertIn("job", sub)
            self.assertEqual(sub["submission"]["origin"], "hivemind")

            # 2. Verify all read-only JSON contracts parsed by AkbJsonParsers
            for argv, required_keys in (
                (
                    ("tray", "status", "--json"),
                    {"monitor", "telegram", "unattended_external", "queue", "startup"},
                ),
                (
                    ("stats", "--json"),
                    {"sources", "knowledge", "resources", "visuals", "index"},
                ),
                (("queue", "list", "--limit", "50", "--json"), {"jobs"}),
                (("collections", "list", "--json"), {"collections"}),
                (("resources", "list", "--json"), {"resources"}),
                (
                    ("providers", "status", "--json"),
                    {"intelligence_mode", "models", "external_authorization"},
                ),
                (("providers", "runtime", "--json"), {"states"}),
                (("permissions", "show", "--json"), {"policy", "enabled", "valid"}),
                (("agents", "detect", "--json"), {"clients"}),
                (
                    ("capture", "status", "--json"),
                    {"configured", "directory", "available", "monitor_active"},
                ),
            ):
                code, payload = run_json(*argv)
                self.assertEqual(code, 0, f"Failed: {argv}")
                self.assertTrue(
                    required_keys.issubset(payload.keys()),
                    f"Missing keys for {argv}: {required_keys - set(payload.keys())}",
                )

            # 3. Verify capture file format written by AkbCaptureWriter passes akb capture validate + scan
            url_id = "11111111-2222-3333-4444-555555555555"
            url_file = cap_dir / f"{url_id}.akb.json"
            url_file.write_text(
                json.dumps(
                    {
                        "akb_capture": 1,
                        "id": url_id,
                        "created_at": "2026-12-19T12:00:00+00:00",
                        "url": "https://example.com/captured-from-hivemind",
                        "title": "Captured Link",
                        "collection": "HiveMind Captures",
                        "client": "hivemind-akb",
                        "source_app": "hivemind",
                    }
                ),
                encoding="utf-8",
            )

            att_id = "66666666-7777-8888-9999-aaaaaaaaaaaa"
            att_bytes = b"# Synthetic note\nCaptured via HiveMind bridge.\n"
            (cap_dir / f"{att_id}.md").write_bytes(att_bytes)
            att_file = cap_dir / f"{att_id}.akb.json"
            att_file.write_text(
                json.dumps(
                    {
                        "akb_capture": 1,
                        "id": att_id,
                        "created_at": "2026-12-19T12:00:01+00:00",
                        "attachment": {
                            "file": f"{att_id}.md",
                            "sha256": hashlib.sha256(att_bytes).hexdigest(),
                        },
                        "title": "Captured Markdown",
                        "client": "hivemind-akb",
                        "source_app": "hivemind",
                    }
                ),
                encoding="utf-8",
            )

            rc_u, v_url = run_json("capture", "validate", str(url_file), "--json")
            self.assertEqual(rc_u, 0, v_url)
            self.assertEqual(v_url["state"], "accepted", v_url)
            rc_a, v_att = run_json("capture", "validate", str(att_file), "--json")
            self.assertEqual(rc_a, 0, v_att)
            self.assertEqual(v_att["state"], "accepted", v_att)

            rc_s, scanned = run_json("capture", "scan", "--json")
            self.assertEqual(rc_s, 0, scanned)
            self.assertEqual(scanned["accepted"], 2, scanned)
            self.assertEqual(scanned["rejected"], 0, scanned)

            cfg = load_config(cfg_file)
            with database(cfg.database, readonly=True) as conn:
                listed = inbox.list_submissions(conn, limit=10)
            self.assertEqual(listed["total"], 3)

            # 4. Verify queryless knowledge browse mode (newest first, pagination, collection filter)
            with redirect_stdout(io.StringIO()):
                cli.main(
                    [
                        "--config",
                        str(cfg_file),
                        "add",
                        "--text",
                        "First synthetic browse note.",
                        "--title",
                        "Browse Note 1",
                        "--category",
                        "design",
                    ]
                )
                cli.main(
                    [
                        "--config",
                        str(cfg_file),
                        "add",
                        "--text",
                        "Second synthetic browse note.",
                        "--title",
                        "Browse Note 2",
                        "--category",
                        "dev",
                    ]
                )
            rc_b1, page1 = run_json(
                "search", "--kind", "knowledge", "--limit", "1", "--offset", "0", "--json"
            )
            self.assertEqual(rc_b1, 0, page1)
            self.assertEqual(page1["mode"], "browse")
            self.assertEqual(page1["page"]["total"], 2)
            self.assertEqual(page1["page"]["next_offset"], 1)
            rc_b2, page2 = run_json(
                "search", "--kind", "knowledge", "--limit", "1", "--offset", "1", "--json"
            )
            self.assertEqual(rc_b2, 0, page2)
            self.assertIsNone(page2["page"]["next_offset"])
            self.assertEqual(
                {page1["results"][0]["title"], page2["results"][0]["title"]},
                {"Browse Note 1", "Browse Note 2"},
            )

            # 5. Verify akb get --content --json and akb evidence --json for manual note
            note_id = page1["results"][0]["source_id"]
            rc_get, got = run_json("get", note_id, "--content", "--json")
            self.assertEqual(rc_get, 0, got)
            self.assertIsNotNone(got["imported"])
            self.assertIn("synthetic browse note", got["imported"]["text"])
            rc_ev, ev = run_json("evidence", note_id, "--json")
            self.assertEqual(rc_ev, 0, ev)
            self.assertGreaterEqual(len(ev["items"]), 1)
            self.assertIn("raw", ev["items"][0])

            # 6. Verify akb get --content --json for a processed knowledge record with synthesis,
            # recommendations, resources, and visual observations
            from akb.records import job_path, save_record
            from akb.search import update as update_search_index

            rc_reg, reg = run_json(
                "sources", "add", "https://www.instagram.com/reel/C0demo123/", "--json"
            )
            self.assertEqual(rc_reg, 0, reg)
            proc_id = reg["source_id"]
            pdir = job_path(cfg, proc_id)
            pdir.mkdir(parents=True, exist_ok=True)
            save_record(
                pdir / "evidence.json",
                {
                    "schema_version": 2,
                    "source_id": proc_id,
                    "text": [
                        {
                            "id": "caption-1",
                            "kind": "caption",
                            "raw": "Use CSS Subgrid to align card headers and footers.",
                            "normalized": "Use CSS Subgrid to align card headers and footers.",
                        }
                    ],
                },
            )
            save_record(
                pdir / "knowledge.json",
                {
                    "schema_version": 2,
                    "source_id": proc_id,
                    "platform": "instagram",
                    "status": "complete",
                    "review_status": "clear",
                    "title": "CSS Subgrid Alignment",
                    "source_url": "https://instagram.com/reel/demo",
                    "creator": {"handle": "cssdev"},
                    "tags": ["css"],
                    "evidence": "evidence.json",
                    "knowledge": {
                        "category": "development",
                        "summary": [
                            {
                                "quote": "Use CSS Subgrid to align card headers and footers.",
                                "display": "Use CSS Subgrid to align card headers and footers.",
                                "evidence_id": "caption-1",
                            }
                        ],
                        "recommendations": [
                            {
                                "quote": "Use CSS Subgrid to align card headers and footers.",
                                "display": "Apply subgrid on nested card rows.",
                                "evidence_id": "caption-1",
                            }
                        ],
                        "concepts": [],
                        "claims": [],
                        "technical_list": [],
                        "prompts": [],
                        "code": [],
                        "screen_text": [],
                        "synthesis": {
                            "overview": {
                                "text": "Shows how CSS Subgrid keeps card rows aligned.",
                                "evidence": ["caption-1"],
                            },
                            "takeaways": [
                                {
                                    "text": "Subgrid inherits parent track sizing.",
                                    "evidence": ["caption-1"],
                                }
                            ],
                            "applications": [
                                {
                                    "text": "Set grid-template-rows: subgrid on card children.",
                                    "evidence": ["caption-1"],
                                }
                            ],
                            "suggestions": [{"text": "Verify narrow layouts."}],
                        },
                    },
                    "visual_observations": [
                        {
                            "frame_id": "frame-1",
                            "seconds": 2.0,
                            "text": "Card grid aligned across three columns.",
                        }
                    ],
                    "review_flags": [],
                },
            )
            with database(cfg.database) as conn:
                update_search_index(conn, cfg)
            rc_pg, pgot = run_json("get", proc_id, "--content", "--json")
            self.assertEqual(rc_pg, 0, pgot)
            self.assertEqual(
                pgot["knowledge"]["synthesis"]["overview"]["text"],
                "Shows how CSS Subgrid keeps card rows aligned.",
            )
            self.assertEqual(len(pgot["knowledge"]["synthesis"]["takeaways"]), 1)
            self.assertEqual(len(pgot["knowledge"]["synthesis"]["applications"]), 1)
            self.assertEqual(len(pgot["knowledge"]["recommendations"]), 1)
            self.assertEqual(len(pgot["observations"]), 1)

    def test_setup_scripts_recover_from_incomplete_venv_without_pip(self):
        ps1 = (REPO_ROOT / "scripts" / "setup.ps1").read_text(encoding="utf-8")
        sh = (REPO_ROOT / "scripts" / "setup.sh").read_text(encoding="utf-8")
        for script in (ps1, sh):
            self.assertIn("ensurepip", script)
            self.assertIn("venv --clear", script)
            self.assertIn("-m pip --version", script)


if __name__ == "__main__":
    unittest.main()
