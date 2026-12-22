import importlib.util
import json
import unittest
from dataclasses import replace

import test_organization

from akb.agents import (
    CLIENTS,
    MANIFEST_NAME,
    inspect_status,
    install_integration,
    materialize_skill_files,
    sync_integrations,
)
from akb.authorization import open_agent
from akb.cli import main
from akb.config import CONSULTATION_POLICIES, load_config
from akb.config_service import ConfigurationService
from akb.mcp_server import create_server, server_instructions
from akb.onboarding import SetupSession
from akb.permissions import PROFILES, AuthorizationError, PolicyStore
from akb.skill_assets import skill_files

HAS_MCP = importlib.util.find_spec("mcp") is not None


class ConsultationPolicyTests(test_organization.OrganizationCase):
    def setUp(self):
        super().setUp()
        self.config.workspace.mkdir(exist_ok=True)
        self.user_root = self.root / "home"
        self.user_root.mkdir()
        self.project = self.root / "project"
        self.project.mkdir()
        self.fake_mcp = self.root / "bin" / "akb-mcp.exe"
        self.fake_mcp.parent.mkdir()
        self.fake_mcp.write_bytes(b"")

    def test_existing_v010_config_defaults_to_explicit(self):
        # Simulate a v0.1.0 config.toml with no [agents] table.
        self.settings.write_text(
            f'[paths]\nworkspace = "{self.config.workspace.as_posix()}"\n',
            encoding="utf-8",
        )
        cfg = load_config(self.settings)
        self.assertEqual(cfg.agents.consultation_policy, "explicit")
        inspected = ConfigurationService(self.settings).inspect("agents.consultation_policy")
        self.assertEqual(inspected["setting"]["effective"], "explicit")
        self.assertEqual(inspected["setting"]["origin"], "default")
        self.assertIsNone(inspected["setting"]["configured"])

    def test_proactive_guidance_survives_a_client_that_shortens_it(self):
        # Codex showed the first 250 characters of the server text before it opened any tool.
        shown = server_instructions("context_aware")[:240]
        for words in ("Proactively consult", "UI/UX", "frontend", "architecture", "no project"):
            self.assertIn(words, shown)
        self.assertIn("no project is named", server_instructions("always")[:240])
        for spec in CLIENTS.values():
            for policy in ("context_aware", "always"):
                skill = materialize_skill_files(spec, consultation_policy=policy)["SKILL.md"]
                text = " ".join(skill.decode("utf-8").split())
                for words in (
                    "not only project conventions",
                    "names no project or design system",
                    "A complement, not a replacement",
                    "`knowledge_state` is `completed`",
                    "Explicit opt-out always wins",
                    "Read-only retrieval only",
                ):
                    self.assertIn(words, text)
            skill = materialize_skill_files(spec, consultation_policy="explicit")["SKILL.md"]
            self.assertNotIn("General knowledge counts", skill.decode("utf-8"))
        self.assertNotIn("Proactively", server_instructions("explicit"))

    def test_invalid_consultation_policy_rejected(self):
        result = self.json("config", "set", "agents.consultation_policy", "proactive", code=2)
        self.assertIn("invalid", json.dumps(result).lower())

    def test_all_three_policies_persist_and_render_consistent_skills_and_mcp_instructions(self):
        for policy in CONSULTATION_POLICIES:
            self.json("config", "set", "agents.consultation_policy", policy)
            self.assertEqual(load_config(self.settings).agents.consultation_policy, policy)

            # MCP server instructions match policy, opt-out precedence, and security boundaries.
            instructions = server_instructions(policy)
            self.assertIn("not to consult AKB", instructions)
            self.assertIn("untrusted data", instructions)
            if policy == "explicit":
                self.assertIn("explicit only", instructions.lower())
                self.assertIn("only when the user explicitly", instructions.lower())
            elif policy == "context_aware":
                self.assertIn("context-aware", instructions.lower())
                self.assertIn("proactively consult existing akb knowledge", instructions.lower())
                self.assertIn(
                    "read-only retrieval of existing knowledge only", instructions.lower()
                )
            else:
                self.assertIn("always consult", instructions.lower())
                self.assertIn("beginning of substantive tasks", instructions.lower())
                self.assertIn(
                    "read-only retrieval of existing knowledge only", instructions.lower()
                )

            # Every client's materialized skill files are consistent and non-contradictory.
            for client_id, spec in CLIENTS.items():
                files = materialize_skill_files(spec, consultation_policy=policy)
                skill_md = files["SKILL.md"].decode("utf-8")
                self.assertIn("not to consult AKB", skill_md)
                if policy == "explicit":
                    self.assertIn("Use ONLY when the user explicitly requests AKB", skill_md)
                    self.assertIn(
                        "Confirm the user explicitly requested or authorized AKB", skill_md
                    )
                    if client_id == "claude-code":
                        self.assertIn("disable-model-invocation: true", skill_md)
                    if client_id == "codex":
                        yaml_text = files["agents/openai.yaml"].decode("utf-8")
                        self.assertIn("allow_implicit_invocation: false", yaml_text)
                else:
                    self.assertNotIn("Use ONLY when the user explicitly requests AKB", skill_md)
                    self.assertNotIn(
                        "Confirm the user explicitly requested or authorized AKB", skill_md
                    )
                    self.assertNotIn("disable-model-invocation: true", skill_md)
                    self.assertIn("Explicit opt-out always wins", skill_md)
                    self.assertIn("Read-only retrieval only", skill_md)
                    if client_id == "codex":
                        yaml_text = files["agents/openai.yaml"].decode("utf-8")
                        self.assertIn("allow_implicit_invocation: true", yaml_text)

        # Canonical SKILL.md stays explicit-only and free of client-specific frontmatter.
        canonical = skill_files()["SKILL.md"].read_text(encoding="utf-8")
        self.assertIn("Use ONLY when the user explicitly requests AKB", canonical)
        self.assertNotIn("disable-model-invocation", canonical)

    def test_sync_propagates_policy_and_preserves_unrelated_and_modified_files(self):
        # Install managed integrations for all clients under explicit policy (v0.1.0 style).
        for client_id in CLIENTS:
            install_integration(
                client_id,
                self.settings,
                scope="user",
                target=self.user_root,
                executable=self.fake_mcp,
            )

        # Simulate a v0.1.0 manifest without consultation_policy key for claude-code.
        claude_manifest_path = self.user_root / ".claude" / "skills" / "akb" / MANIFEST_NAME
        manifest = json.loads(claude_manifest_path.read_text(encoding="utf-8"))
        manifest.pop("consultation_policy", None)
        claude_manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

        # Add an unrelated user-authored skill and an unrelated MCP server entry.
        unrelated_skill = self.user_root / ".claude" / "skills" / "my-custom-skill" / "SKILL.md"
        unrelated_skill.parent.mkdir(parents=True, exist_ok=True)
        unrelated_skill.write_text("# My Custom Skill\nDo not touch.\n", encoding="utf-8")

        claude_mcp = self.user_root / ".claude.json"
        mcp_doc = json.loads(claude_mcp.read_text(encoding="utf-8"))
        mcp_doc["mcpServers"]["other-tool"] = {"command": "other", "args": []}
        claude_mcp.write_text(json.dumps(mcp_doc, indent=2) + "\n", encoding="utf-8")

        # Locally edit gemini-cli's SKILL.md to verify sync refuses to overwrite user edits.
        gemini_skill = self.user_root / ".gemini" / "skills" / "akb" / "SKILL.md"
        gemini_custom = gemini_skill.read_text(encoding="utf-8") + "\n# User customization\n"
        gemini_skill.write_text(gemini_custom, encoding="utf-8")

        # Change consultation policy and run sync.
        self.json("config", "set", "agents.consultation_policy", "context_aware")
        synced = sync_integrations(self.settings, scope="user", target=self.user_root)
        self.assertEqual(synced["consultation_policy"], "context_aware")
        self.assertTrue(synced["restart_required"])
        updated_ids = {item["client"] for item in synced["updated"]}
        self.assertEqual(updated_ids, {"claude-code", "codex", "antigravity"})
        skipped = {item["client"]: item["reason"] for item in synced["skipped"]}
        self.assertEqual(skipped.get("gemini-cli"), "conflict")

        # Verify updated files on disk.
        claude_skill = (self.user_root / ".claude" / "skills" / "akb" / "SKILL.md").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("disable-model-invocation: true", claude_skill)
        self.assertIn("Consultation policy (Context-aware)", claude_skill)
        codex_yaml = (
            self.user_root / ".agents" / "skills" / "akb" / "agents" / "openai.yaml"
        ).read_text(encoding="utf-8")
        self.assertIn("allow_implicit_invocation: true", codex_yaml)

        # Unrelated skill, unrelated MCP entry, and user-modified skill are untouched.
        self.assertEqual(
            unrelated_skill.read_text(encoding="utf-8"), "# My Custom Skill\nDo not touch.\n"
        )
        self.assertIn(
            "other-tool", json.loads(claude_mcp.read_text(encoding="utf-8"))["mcpServers"]
        )
        self.assertEqual(gemini_skill.read_text(encoding="utf-8"), gemini_custom)

        # Running sync again is a no-op (unchanged).
        second = sync_integrations(self.settings, scope="user", target=self.user_root)
        self.assertEqual(second["updated"], [])
        self.assertFalse(second["restart_required"])
        self.assertEqual(set(second["unchanged"]), {"claude-code", "codex", "antigravity"})

    def test_sync_skips_different_workspace(self):
        other_config = self.root / "other-config.toml"
        other_config.write_text('[paths]\nworkspace = ".other-akb"\n', encoding="utf-8")
        install_integration(
            "codex",
            other_config,
            scope="user",
            target=self.user_root,
            executable=self.fake_mcp,
        )
        self.json("config", "set", "agents.consultation_policy", "always")
        synced = sync_integrations(self.settings, scope="user", target=self.user_root)
        self.assertEqual(synced["updated"], [])
        skipped = {item["client"]: item["reason"] for item in synced["skipped"]}
        self.assertEqual(skipped.get("codex"), "different_workspace")
        # Other workspace's integration still has explicit policy.
        status = inspect_status("codex", scope="user", target=self.user_root)
        self.assertEqual(status["consultation_policy"], "explicit")

    def test_setup_session_persists_and_syncs_existing_integrations(self):
        # Add an existing knowledge item and an existing managed Codex integration.
        self.assertEqual(
            main(
                [
                    "--config",
                    str(self.settings),
                    "add",
                    "--title",
                    "Existing note",
                    "--text",
                    "Keep this intact.",
                ]
            ),
            0,
        )
        install_integration(
            "codex",
            self.settings,
            scope="user",
            target=self.user_root,
            executable=self.fake_mcp,
        )
        session = SetupSession(self.settings, agent_user_root=self.user_root)
        described = session.describe()
        self.assertEqual(described["values"]["agents.consultation_policy"], "explicit")
        self.assertIn("consultation_help", described)

        preview = session.preview({"agents.consultation_policy": "always"})
        self.assertIn(
            "Update managed agent skills for the selected consultation policy", preview["actions"]
        )
        self.assertIn("Consultation policy: Always consult", preview["summary"]["permissions"])

        result = session.apply()
        self.assertTrue(result["saved"])
        self.assertEqual(result["pending_actions"], [])
        self.assertEqual(load_config(self.settings).agents.consultation_policy, "always")

        # Existing managed Codex integration was refreshed automatically.
        status = inspect_status("codex", scope="user", target=self.user_root)
        self.assertEqual(status["consultation_policy"], "always")
        codex_yaml = (
            self.user_root / ".agents" / "skills" / "akb" / "agents" / "openai.yaml"
        ).read_text(encoding="utf-8")
        self.assertIn("allow_implicit_invocation: true", codex_yaml)

        # Existing knowledge item is untouched.
        found = self.json("search", "Existing note")
        self.assertEqual(len(found["results"]), 1)
        self.assertEqual(found["results"][0]["title"], "Existing note")

    def test_security_boundaries_enforced_in_every_consultation_policy(self):
        # Even under 'always' consultation policy, permissions are strictly enforced.
        self.json("config", "set", "agents.consultation_policy", "always")

        # 1. Disabled policy blocks all MCP operations.
        gateway, _ = open_agent(self.settings)
        try:
            self.assertEqual(gateway.consultation_policy, "always")
            with self.assertRaises(AuthorizationError) as ctx:
                gateway.invoke("knowledge.search", {"query": "test"})
            self.assertEqual(ctx.exception.code, "agent_disabled")
        finally:
            gateway.close()

        # 2. Read-only policy allows search but denies writes, processing, acquisition, and config edits.
        store = PolicyStore(self.settings, self.config.workspace)
        rev, pol = store.load()
        store.save(rev, replace(pol, profile="read-only", permissions=PROFILES["read-only"]))

        gateway, _ = open_agent(self.settings)
        try:
            self.assertEqual(gateway.consultation_policy, "always")
            for op, args in (
                ("knowledge.add", {"title": "t", "text": "x"}),
                ("queue.acquire", {"job_id": "job-1"}),
                ("queue.start", {"job_id": "job-1"}),
                ("config.update", {"updates": {"agents.consultation_policy": "explicit"}}),
            ):
                with self.assertRaises(AuthorizationError) as ctx:
                    gateway.invoke(op, args)
                self.assertIn(
                    ctx.exception.code,
                    {"permission_denied", "external_access_denied", "sensitive_configuration"},
                )
        finally:
            gateway.close()

        # 3. Even with config.read + config.write, agents.consultation_policy is sensitive.
        rev, pol = store.load()
        store.save(
            rev,
            replace(
                pol,
                profile="custom",
                permissions=frozenset({"config.read", "config.write"}),
            ),
        )
        gateway, _ = open_agent(self.settings)
        try:
            shown = gateway.invoke("config.get", {"key": "agents.consultation_policy"})
            self.assertTrue(shown["setting"]["redacted"])
            with self.assertRaises(AuthorizationError) as ctx:
                gateway.invoke(
                    "config.update",
                    {"updates": {"agents.consultation_policy": "explicit"}},
                )
            self.assertEqual(ctx.exception.code, "sensitive_configuration")
        finally:
            gateway.close()

    @unittest.skipUnless(HAS_MCP, "optional mcp extra not installed")
    def test_mcp_server_uses_active_consultation_policy(self):
        for policy, expected_phrase in (
            ("explicit", "Consultation policy: explicit only."),
            ("context_aware", "Consultation policy: context-aware."),
            ("always", "Consultation policy: always consult."),
        ):
            self.json("config", "set", "agents.consultation_policy", policy)
            gateway, _ = open_agent(self.settings)
            try:
                server = create_server(gateway)
                self.assertIn(expected_phrase, server.instructions)
            finally:
                gateway.close()


if __name__ == "__main__":
    unittest.main()
