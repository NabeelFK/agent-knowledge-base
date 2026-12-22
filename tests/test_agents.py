import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

import test_organization

from akb.agents import (
    CLIENTS,
    MANIFEST_NAME,
    MAX_CONFIG_BYTES,
    MAX_LOOKUP_BYTES,
    install_integration,
    plan_integration,
    registration_status,
    sync_integrations,
    uninstall_integration,
)
from akb.errors import RequestError
from akb.skill_assets import skill_files

HAS_MCP = importlib.util.find_spec("mcp") is not None


class AgentIntegrationTests(test_organization.OrganizationCase):
    def setUp(self):
        super().setUp()
        self.config.workspace.mkdir()
        self.project = self.root / "Project With Spaces 日本語"
        self.project.mkdir()
        self.fake_mcp = self.root / "bin" / "akb-mcp.exe"
        self.fake_mcp.parent.mkdir()
        self.fake_mcp.write_bytes(b"")

    def test_cli_list_detect_plan_install_idempotent_and_uninstall_all_clients(self):
        listed = self.json("agents", "list")
        self.assertEqual({item["client"] for item in listed["clients"]}, set(CLIENTS))
        detected = self.json("agents", "detect")
        self.assertEqual(len(detected["clients"]), 4)

        # Project scope requires explicit --target.
        self.json("agents", "plan", "claude-code", code=2)
        self.json("agents", "plan", "unknown-client", "--target", str(self.project), code=2)

        for client_id in CLIENTS:
            target = self.project / client_id
            target.mkdir()
            plan = self.json(
                "agents",
                "plan",
                client_id,
                "--scope",
                "project",
                "--target",
                str(target),
                "--executable",
                str(self.fake_mcp),
            )
            self.assertEqual(plan["client"], client_id)
            self.assertTrue(plan["approval_required"])
            self.assertEqual(plan["conflicts"], [])
            # Dry-run plan must not write anything.
            self.assertEqual(list(target.iterdir()), [])

            installed = self.json(
                "agents",
                "install",
                client_id,
                "--scope",
                "project",
                "--target",
                str(target),
                "--executable",
                str(self.fake_mcp),
                "--yes",
            )
            self.assertTrue(installed["installed"])
            status = self.json(
                "agents", "status", client_id, "--scope", "project", "--target", str(target)
            )
            self.assertTrue(status["installed"])
            self.assertTrue(status["managed"])
            self.assertEqual(status["conflicts"], [])

            # Check client-specific materialization without mutating canonical SKILL.md.
            skill_md = (Path(installed["skill_dir"]) / "SKILL.md").read_text(encoding="utf-8")
            canonical_md = skill_files()["SKILL.md"].read_text(encoding="utf-8")
            self.assertNotIn("disable-model-invocation", canonical_md)
            if client_id == "claude-code":
                self.assertIn("disable-model-invocation: true", skill_md)
            else:
                self.assertNotIn("disable-model-invocation", skill_md)
            if client_id == "codex":
                openai_yaml = (Path(installed["skill_dir"]) / "agents" / "openai.yaml").read_text(
                    encoding="utf-8"
                )
                self.assertIn("allow_implicit_invocation: false", openai_yaml)

            # Reinstall is idempotent.
            reinstalled = self.json(
                "agents",
                "install",
                client_id,
                "--scope",
                "project",
                "--target",
                str(target),
                "--executable",
                str(self.fake_mcp),
                "--yes",
            )
            self.assertTrue(reinstalled["installed"])

            # Uninstall cleanly removes AKB-managed files and MCP entry.
            removed = self.json(
                "agents",
                "uninstall",
                client_id,
                "--scope",
                "project",
                "--target",
                str(target),
                "--yes",
            )
            self.assertTrue(removed["uninstalled"])
            self.assertFalse(Path(installed["skill_dir"]).exists())
            after = self.json(
                "agents", "status", client_id, "--scope", "project", "--target", str(target)
            )
            self.assertFalse(after["installed"])
            self.assertFalse(after["mcp_entry_exists"])

    def test_preserves_unrelated_json_and_toml_settings_and_detects_conflicts(self):
        # 1. JSON preservation (Claude Code .mcp.json).
        claude_dir = self.project / "claude-preserve"
        claude_dir.mkdir()
        mcp_json = claude_dir / ".mcp.json"
        mcp_json.write_text(
            json.dumps(
                {
                    "customKey": True,
                    "mcpServers": {"other": {"command": "other-mcp", "args": ["--flag"]}},
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        res = install_integration(
            "claude-code",
            self.settings,
            scope="project",
            target=claude_dir,
            executable=self.fake_mcp,
        )
        self.assertIsNotNone(res["backup"])
        self.assertTrue(Path(res["backup"]).is_file())
        parsed = json.loads(mcp_json.read_text(encoding="utf-8"))
        self.assertTrue(parsed["customKey"])
        self.assertIn("other", parsed["mcpServers"])
        self.assertIn("akb", parsed["mcpServers"])
        self.assertEqual(parsed["mcpServers"]["akb"]["command"], str(self.fake_mcp))

        # Local edit to a managed skill file blocks silent deletion on uninstall.
        skill_file = Path(res["skill_dir"]) / "SKILL.md"
        original_skill = skill_file.read_bytes()
        skill_file.write_bytes(original_skill + b"\n<!-- owner edit -->\n")
        with self.assertRaises(RequestError) as err:
            uninstall_integration("claude-code", scope="project", target=claude_dir)
        self.assertEqual(err.exception.code, "integration_conflict")
        # Restore original bytes, then uninstall preserves unrelated MCP server and customKey.
        skill_file.write_bytes(original_skill)
        uninstall_integration("claude-code", scope="project", target=claude_dir)
        restored = json.loads(mcp_json.read_text(encoding="utf-8"))
        self.assertTrue(restored["customKey"])
        self.assertIn("other", restored["mcpServers"])
        self.assertNotIn("akb", restored["mcpServers"])

        # 2. TOML preservation (Codex .codex/config.toml with comments and other servers).
        codex_dir = self.project / "codex-preserve"
        (codex_dir / ".codex").mkdir(parents=True)
        codex_toml = codex_dir / ".codex" / "config.toml"
        original_toml = (
            '# Owner comment preserved\nmodel = "example-model"\n\n'
            '[mcp_servers.other]\ncommand = "other-bin"\nargs = ["run"]\n'
        )
        codex_toml.write_text(original_toml, encoding="utf-8")
        install_integration(
            "codex", self.settings, scope="project", target=codex_dir, executable=self.fake_mcp
        )
        updated_toml = codex_toml.read_text(encoding="utf-8")
        self.assertIn("# Owner comment preserved", updated_toml)
        doc = tomllib.loads(updated_toml)
        self.assertEqual(doc["model"], "example-model")
        self.assertIn("other", doc["mcp_servers"])
        self.assertIn("akb", doc["mcp_servers"])
        uninstall_integration("codex", scope="project", target=codex_dir)
        after_toml = codex_toml.read_text(encoding="utf-8")
        self.assertIn("# Owner comment preserved", after_toml)
        doc_after = tomllib.loads(after_toml)
        self.assertIn("other", doc_after["mcp_servers"])
        self.assertNotIn("akb", doc_after["mcp_servers"])

        # 3. Unmanaged conflict detection.
        conflict_dir = self.project / "conflict"
        (conflict_dir / ".claude" / "skills" / "akb").mkdir(parents=True)
        with self.assertRaises(RequestError) as err:
            install_integration(
                "claude-code",
                self.settings,
                scope="project",
                target=conflict_dir,
                executable=self.fake_mcp,
            )
        self.assertEqual(err.exception.code, "integration_conflict")

    def test_user_scope_unmanaged_mcp_conflict_manifest_validation_and_bad_toml(self):
        # 1. Synthetic isolated user-scope install and clean uninstall for all 4 clients.
        for client_id in CLIENTS:
            fake_home = self.project / f"home-{client_id}"
            fake_home.mkdir()
            res = install_integration(
                client_id, self.settings, scope="user", target=fake_home, executable=self.fake_mcp
            )
            self.assertTrue(res["installed"])
            self.assertEqual(res["scope"], "user")
            self.assertTrue(Path(res["skill_dir"]).is_dir())
            self.assertTrue(Path(res["mcp_config"]).is_file())
            removed = uninstall_integration(client_id, scope="user", target=fake_home)
            self.assertTrue(removed["uninstalled"])
            self.assertFalse(Path(res["skill_dir"]).exists())

        # 2. Existing unmanaged 'akb' MCP entry without manifest triggers integration_conflict.
        unmanaged_mcp = self.project / "unmanaged-mcp"
        unmanaged_mcp.mkdir()
        (unmanaged_mcp / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"akb": {"command": "custom-akb"}}}), encoding="utf-8"
        )
        with self.assertRaises(RequestError) as err:
            install_integration(
                "claude-code",
                self.settings,
                scope="project",
                target=unmanaged_mcp,
                executable=self.fake_mcp,
            )
        self.assertEqual(err.exception.code, "integration_conflict")

        # 3. Malformed or unsupported-version ownership manifest triggers integration_conflict.
        bad_manifest_dir = self.project / "bad-manifest"
        skill_dir = bad_manifest_dir / ".claude" / "skills" / "akb"
        skill_dir.mkdir(parents=True)
        (skill_dir / MANIFEST_NAME).write_text("{not-json", encoding="utf-8")
        with self.assertRaises(RequestError) as err:
            plan_integration("claude-code", self.settings, scope="project", target=bad_manifest_dir)
        self.assertEqual(err.exception.code, "integration_conflict")
        (skill_dir / MANIFEST_NAME).write_text(json.dumps({"version": 99}), encoding="utf-8")
        with self.assertRaises(RequestError) as err:
            plan_integration("claude-code", self.settings, scope="project", target=bad_manifest_dir)
        self.assertEqual(err.exception.code, "integration_conflict")

        # 4. Malformed Codex TOML rejected cleanly without overwriting.
        bad_toml_dir = self.project / "bad-toml"
        (bad_toml_dir / ".codex").mkdir(parents=True)
        (bad_toml_dir / ".codex" / "config.toml").write_text(
            "[mcp_servers.akb\nbroken", encoding="utf-8"
        )
        with self.assertRaises(RequestError) as err:
            plan_integration("codex", self.settings, scope="project", target=bad_toml_dir)
        self.assertEqual(err.exception.code, "unsupported_config_format")

    def test_safety_checks_jsonc_oversized_traversal_rollback_and_links(self):
        # JSONC comments rejected rather than silently stripped.
        jsonc_dir = self.project / "jsonc"
        jsonc_dir.mkdir()
        (jsonc_dir / ".mcp.json").write_text(
            '{\n  // comment\n  "mcpServers": {}\n}\n', encoding="utf-8"
        )
        with self.assertRaises(RequestError) as err:
            plan_integration("claude-code", self.settings, scope="project", target=jsonc_dir)
        self.assertEqual(err.exception.code, "unsupported_config_format")

        # Oversized config rejected.
        big_dir = self.project / "oversized"
        big_dir.mkdir()
        (big_dir / ".mcp.json").write_bytes(b" " * (MAX_CONFIG_BYTES + 10))
        with self.assertRaises(RequestError) as err:
            plan_integration("claude-code", self.settings, scope="project", target=big_dir)
        self.assertEqual(err.exception.code, "operation_limit_exceeded")

        # Looking up a registration only reads, so a long project history is no obstacle.
        home = self.project / "home"
        home.mkdir()
        install_integration(
            "claude-code", self.settings, scope="user", target=home, executable=self.fake_mcp
        )
        history = home / ".claude.json"
        document = json.loads(history.read_text(encoding="utf-8"))
        document["projects"] = {"/synthetic": {"history": ["x" * (MAX_CONFIG_BYTES + 10)]}}
        history.write_text(json.dumps(document), encoding="utf-8")
        before = history.read_bytes()
        state = registration_status(
            "claude-code", self.settings, scope="user", project=home, user_root=home
        )
        self.assertEqual(state, "configured")
        synced = sync_integrations(
            self.settings, target=home, clients=["claude-code"], consultation_policy="always"
        )
        self.assertEqual([item["client"] for item in synced["updated"]], ["claude-code"])
        for change in (
            lambda: plan_integration("claude-code", self.settings, scope="user", target=home),
            lambda: uninstall_integration("claude-code", scope="user", target=home),
        ):
            with self.assertRaises(RequestError) as err:
                change()
            self.assertEqual(err.exception.code, "operation_limit_exceeded")
        self.assertEqual(history.read_bytes(), before)
        for content, code in (
            (b" " * (MAX_LOOKUP_BYTES + 10), "operation_limit_exceeded"),
            (b"[" * 200_000, "unsupported_config_format"),
        ):
            history.write_bytes(content)
            with self.assertRaises(RequestError) as err:
                registration_status("claude-code", self.settings, scope="user", user_root=home)
            self.assertEqual(err.exception.code, code)

        # Path traversal and relative paths rejected.
        with self.assertRaises(RequestError):
            plan_integration(
                "claude-code", self.settings, scope="project", target=Path("relative/dir")
            )
        with self.assertRaises(RequestError):
            plan_integration(
                "claude-code",
                self.settings,
                scope="project",
                target=self.project / ".." / self.project.name,
            )

        # Simulated failure rolls back partial write and restores original config.
        rb_dir = self.project / "rollback"
        rb_dir.mkdir()
        rb_mcp = rb_dir / ".mcp.json"
        original_bytes = b'{"mcpServers": {"keep": {"command": "x"}}}\n'
        rb_mcp.write_bytes(original_bytes)
        real_write = __import__("akb.agents", fromlist=["_atomic_write"])._atomic_write

        def fail_on_manifest(path: Path, data: bytes):
            if path.name == MANIFEST_NAME:
                raise OSError("Simulated write error")
            return real_write(path, data)

        with patch("akb.agents._atomic_write", side_effect=fail_on_manifest):
            with self.assertRaises(OSError):
                install_integration(
                    "claude-code",
                    self.settings,
                    scope="project",
                    target=rb_dir,
                    executable=self.fake_mcp,
                )
        self.assertEqual(rb_mcp.read_bytes(), original_bytes)

        # Windows junction rejected.
        if os.name == "nt":
            target_real = self.project / "real-target"
            target_real.mkdir()
            link = self.project / "junction-target"
            created = subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target_real)],
                capture_output=True,
            )
            if created.returncode == 0:
                try:
                    with self.assertRaises(RequestError) as err:
                        plan_integration("claude-code", self.settings, scope="project", target=link)
                    self.assertEqual(err.exception.code, "unsafe_path")
                finally:
                    link.rmdir()


@unittest.skipUnless(HAS_MCP, "Optional mcp SDK is not installed")
class SharedWorkspaceConcurrentMCPTests(test_organization.OrganizationCase):
    def setUp(self):
        super().setUp()
        self.config.workspace.mkdir()
        self.repo_src = str(Path(__file__).resolve().parents[1] / "src")

    def _params(self):
        from mcp import StdioServerParameters

        env = {
            key: value
            for key, value in os.environ.items()
            if key not in {"AKB_WORKSPACE", "AKB_VAULT", "AKB_MODEL"}
        }
        env["PYTHONPATH"] = self.repo_src
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        return StdioServerParameters(
            command=sys.executable,
            args=["-B", "-m", "akb.mcp_server", "--config", str(self.settings)],
            env=env,
            cwd=str(self.root),
        )

    def test_two_independent_mcp_subprocesses_share_workspace_and_revocation(self):
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client

        self.json("permissions", "profile", "knowledge-editor", "--yes")

        async def scenario():
            params = self._params()
            async with stdio_client(params) as (r1, w1), stdio_client(params) as (r2, w2):
                async with ClientSession(r1, w1) as client_a, ClientSession(r2, w2) as client_b:
                    await asyncio.gather(client_a.initialize(), client_b.initialize())

                    # Client A adds synthetic knowledge; Client B retrieves it from shared workspace.
                    added = await client_a.call_tool(
                        "akb_add_knowledge",
                        {
                            "text": "Shared spring animation technique for cross-agent verification.",
                            "title": "Cross-Agent Spring Technique",
                        },
                    )
                    self.assertFalse(added.is_error, str(added.structured_content))
                    source_id = added.structured_content["data"]["source_id"]

                    found_b = await client_b.call_tool(
                        "akb_search", {"query": "Cross-Agent Spring"}
                    )
                    self.assertFalse(found_b.is_error, str(found_b.structured_content))
                    self.assertEqual(
                        found_b.structured_content["data"]["results"][0]["source_id"], source_id
                    )

                    # Client B creates a collection and links the source; Client A inspects it.
                    col = await client_b.call_tool(
                        "akb_create_collection", {"name": "Shared Motion"}
                    )
                    self.assertFalse(col.is_error, str(col.structured_content))
                    col_id = col.structured_content["data"]["id"]
                    linked = await client_b.call_tool(
                        "akb_update_collection_membership",
                        {"collection": col_id, "sources": [source_id]},
                    )
                    self.assertFalse(linked.is_error, str(linked.structured_content))
                    inspected_a = await client_a.call_tool(
                        "akb_get_collection", {"collection": col_id}
                    )
                    self.assertFalse(inspected_a.is_error, str(inspected_a.structured_content))
                    self.assertEqual(inspected_a.structured_content["data"]["page"]["total"], 1)

                    # Controlled concurrent writes from both sessions preserve DB integrity.
                    res_a, res_b = await asyncio.gather(
                        client_a.call_tool("akb_create_collection", {"name": "Concurrent Alpha"}),
                        client_b.call_tool("akb_create_collection", {"name": "Concurrent Beta"}),
                    )
                    # At least one succeeds cleanly; if one hits workspace/policy lock, it fails cleanly with structured error.
                    succeeded = [r for r in (res_a, res_b) if not r.is_error]
                    self.assertGreaterEqual(len(succeeded), 1)
                    for r in (res_a, res_b):
                        if r.is_error:
                            self.assertIn(
                                r.structured_content["error"]["code"],
                                {"policy_busy", "operation_failed"},
                            )

                    # Revoke knowledge.write -> both running sessions immediately deny writes.
                    self.json("permissions", "revoke", "knowledge.write")
                    deny_a, deny_b = await asyncio.gather(
                        client_a.call_tool("akb_add_knowledge", {"text": "Denied A"}),
                        client_b.call_tool("akb_add_knowledge", {"text": "Denied B"}),
                    )
                    self.assertTrue(deny_a.is_error)
                    self.assertTrue(deny_b.is_error)
                    self.assertEqual(
                        deny_a.structured_content["error"]["code"], "permission_denied"
                    )
                    self.assertEqual(
                        deny_b.structured_content["error"]["code"], "permission_denied"
                    )

        asyncio.run(scenario())
