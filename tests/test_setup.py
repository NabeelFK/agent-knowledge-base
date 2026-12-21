"""Tests for Phase 12 hardware detection, profiles, onboarding wizard, and note migration."""

from __future__ import annotations

import io
import json
import shlex
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from akb import cli, credentials, notes, setup_cli, setup_service, telegram_api, telegram_cli
from akb.config import load_config
from akb.errors import RequestError
from akb.permissions import PolicyStore
from akb.records import job_path, save_record


class SetupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="akb-phase12-setup-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg_file = self.root / "config.toml"
        self.workspace = self.root / "workspace"
        self.vault = self.root / "vault"

    def run_cli(self, *argv: str) -> tuple[int, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["--config", str(self.cfg_file), *argv])
        return code, buf.getvalue()

    def test_profile_recommendation_adapts_to_detected_hardware(self):
        env_base = {"providers": [{"provider": "ollama", "installed": True}]}
        gpu_hw = {
            "memory_total_mib": 16384,
            "disk_free_mib": 50000,
            "nvidia_gpus": [
                {
                    "index": 0,
                    "name": "Synthetic RTX",
                    "total_mib": 8192,
                    "free_mib": 7500,
                    "driver_version": "595.0",
                }
            ],
        }
        rec_gpu = setup_service.recommend_setup(gpu_hw, env_base)
        self.assertEqual(rec_gpu["recommended_profile"], "nvidia-gpu")
        self.assertEqual(rec_gpu["recommended_intelligence_mode"], "fully_local")
        self.assertGreater(rec_gpu["thresholds"]["watch.min_gpu_mib"], 0)
        self.assertTrue(rec_gpu["thresholds"]["advisories"])

        cpu_hw = {"memory_total_mib": 16384, "disk_free_mib": 50000, "nvidia_gpus": []}
        rec_cpu = setup_service.recommend_setup(cpu_hw, env_base)
        self.assertEqual(rec_cpu["recommended_profile"], "local-cpu")
        self.assertEqual(rec_cpu["thresholds"]["watch.min_gpu_mib"], 0)

        small_hw = {"memory_total_mib": 4096, "disk_free_mib": 2000, "nvidia_gpus": []}
        rec_small = setup_service.recommend_setup(small_hw, env_base)
        self.assertEqual(rec_small["recommended_profile"], "core")

    def test_intelligence_updates_support_local_cloud_and_hybrid_as_first_class(self):
        local = setup_service.build_intelligence_updates(
            mode="fully_local", ollama_model="qwen3.5:4b"
        )
        self.assertEqual(local["updates"]["providers.default"], "ollama")
        self.assertFalse(local["updates"]["providers.allow_external"])
        self.assertEqual(local["authorization_commands"], [])

        cloud = setup_service.build_intelligence_updates(
            mode="fully_external",
            external_provider="claude-cli",
            allow_external_images=True,
            allow_unattended_external=True,
            unattended_max_requests_per_day=75,
        )
        self.assertEqual(cloud["updates"]["providers.default"], "claude-cli")
        self.assertEqual(cloud["updates"]["providers.synthesis"], "claude-cli")
        self.assertTrue(cloud["updates"]["providers.allow_external"])
        self.assertEqual(cloud["updates"]["providers.allowed_external"], ["claude-cli"])
        self.assertTrue(cloud["updates"]["providers.allow_external_images"])
        self.assertTrue(cloud["updates"]["providers.allow_unattended_external"])
        self.assertEqual(cloud["updates"]["providers.unattended_max_requests_per_day"], 75)
        self.assertTrue(
            any("--authorize-external claude-cli" in cmd for cmd in cloud["authorization_commands"])
        )

        hybrid = setup_service.build_intelligence_updates(
            mode="hybrid",
            external_provider="openai-api",
            operation_models={"synthesis": "gpt-4o-mini"},
        )
        self.assertEqual(hybrid["updates"]["providers.default"], "ollama")
        self.assertEqual(hybrid["updates"]["providers.relevance"], "ollama")
        self.assertEqual(hybrid["updates"]["providers.synthesis"], "openai-api")
        self.assertEqual(hybrid["updates"]["providers.fallback"], "local_only")
        self.assertEqual(hybrid["updates"]["providers.synthesis_model"], "gpt-4o-mini")

        with self.assertRaises(RequestError) as ctx:
            setup_service.build_intelligence_updates(
                mode="fully_external", external_provider="codex-cli"
            )
        self.assertEqual(ctx.exception.code, "experimental_provider_not_enabled")

    def test_noninteractive_setup_creates_config_preserves_unrelated_keys_and_sets_policy(self):
        self.cfg_file.write_text(
            '# User comment preserved\n[custom_section]\nkeep_me = "yes"\n',
            encoding="utf-8",
        )
        code, out = self.run_cli(
            "--workspace",
            str(self.workspace),
            "setup",
            "--non-interactive",
            "--profile",
            "custom",
            "--intelligence-mode",
            "fully_external",
            "--external-provider",
            "claude-cli",
            "--allow-unattended-external",
            "--unattended-daily-requests",
            "60",
            "--topic",
            "Digital marketing",
            "--topic",
            "Photography",
            "--search-scope",
            "completed",
            "--vault",
            str(self.vault),
            "--init-vault",
            "--agent-profile",
            "inbox-capture",
            "--tray-notifications",
            "true",
            "--json",
        )
        self.assertEqual(code, 0, out)
        payload = json.loads(out)
        self.assertFalse(payload["dry_run"])
        self.assertGreater(payload["vault_templates_created"], 0)
        self.assertEqual(payload["agent_policy"]["profile"], "custom")
        self.assertIn("inbox.submit", payload["agent_policy"]["permissions"])

        text = self.cfg_file.read_text(encoding="utf-8")
        self.assertIn("# User comment preserved", text)
        self.assertIn('keep_me = "yes"', text)

        loaded = load_config(self.cfg_file)
        self.assertEqual(loaded.providers.default, "claude-cli")
        self.assertTrue(loaded.providers.allow_unattended_external)
        self.assertEqual(loaded.providers.unattended_max_requests_per_day, 60)
        self.assertEqual(loaded.search.scope, "completed")
        self.assertEqual(loaded.intelligence.scope, ("Digital marketing", "Photography"))
        self.assertTrue(loaded.tray.notifications)
        self.assertFalse(loaded.automatic_download)

        _, policy = PolicyStore(self.cfg_file, loaded.workspace).load()
        self.assertIn("inbox.submit", policy.permissions)
        self.assertIn("sources.register", policy.permissions)

    def test_noninteractive_dry_run_writes_nothing(self):
        code, out = self.run_cli(
            "setup",
            "--non-interactive",
            "--profile",
            "core",
            "--topic",
            "Finance",
            "--dry-run",
            "--json",
        )
        self.assertEqual(code, 0, out)
        self.assertFalse(self.cfg_file.exists())
        self.assertTrue(json.loads(out)["dry_run"])

    def test_detect_and_profiles_cli_commands_work_offline(self):
        code, out = self.run_cli("setup", "detect", "--json")
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertIn("hardware", data)
        self.assertIn("recommendation", data)
        self.assertEqual(len(data["profiles"]), 4)

        code2, out2 = self.run_cli("setup", "profiles", "--json")
        self.assertEqual(code2, 0)
        self.assertEqual(
            {p["id"] for p in json.loads(out2)["profiles"]},
            {"core", "local-cpu", "nvidia-gpu", "custom"},
        )

    def test_wizard_topic_limits_do_not_truncate(self):
        def run(interests, categories):
            answers = iter(["1", ",".join(interests), "y", ",".join(categories), "y"])
            return setup_cli.run_wizard(
                self.cfg_file,
                overrides={"paths.workspace": self.workspace},
                only="topics",
                input_fn=lambda _: next(answers),
                output_fn=lambda _: None,
            )

        # The first preset supplies one interest in addition to the custom ones.
        interests = [f"Interest {i}" for i in range(49)]
        categories = [f"Category {i}" for i in range(50)]
        with self.assertRaisesRegex(RequestError, "1 to 50"):
            run([*interests, "Extra"], categories)
        with self.assertRaisesRegex(RequestError, "1 to 50"):
            run(interests, [*categories, "Extra"])
        self.assertFalse(self.cfg_file.exists())
        self.assertTrue(run(interests, categories)["applied"])
        settings = load_config(self.cfg_file).intelligence
        self.assertEqual(settings.scope, ("software development", *interests))
        self.assertEqual(settings.categories, tuple(categories))

    def test_interactive_wizard_full_and_single_section_rerun(self):
        # Drive a single-section rerun for topics + confirmation.
        answers = iter(
            [
                "1,8",  # Software development, Digital marketing
                "Podcasting",  # custom topic
                "n",  # customize categories? no
                "y",  # apply? yes
            ]
        )
        lines: list[str] = []
        result = setup_cli.run_wizard(
            self.cfg_file,
            overrides={"paths.workspace": self.workspace},
            only="topics",
            input_fn=lambda _prompt: next(answers),
            output_fn=lines.append,
        )
        self.assertTrue(result["applied"])
        cfg = load_config(self.cfg_file)
        self.assertEqual(
            cfg.intelligence.scope,
            ("software development", "digital marketing", "Podcasting"),
        )

        # Cancel path writes nothing.
        cancel_answers = iter(["2", "", "n"])  # completed scope, keep embeddings, then cancel
        with patch("akb.setup_discovery.embedding_models", return_value=[]):
            canceled = setup_cli.run_wizard(
                self.cfg_file,
                only="relevance",
                input_fn=lambda _prompt: next(cancel_answers),
                output_fn=lines.append,
            )
        self.assertFalse(canceled["applied"])
        self.assertEqual(load_config(self.cfg_file).search.scope, "effective")

    def telegram_wizard(self, *answers):
        responses = iter(answers)
        lines = []
        result = setup_cli.run_wizard(
            self.cfg_file,
            only="telegram",
            input_fn=lambda _: next(responses),
            output_fn=lines.append,
        )
        self.assertEqual(list(responses), [])
        return result, lines

    def test_telegram_steps_use_separate_powershell_compatible_commands(self):
        result, lines = self.telegram_wizard("yes", "", "yes")
        steps = result["next_steps"]
        commands = [step for step in steps if step.startswith("akb ")]
        self.assertEqual(
            commands,
            [
                "akb telegram identify",
                'akb config set telegram.user_id "YOUR_USER_ID"',
                "akb telegram notice",
                "akb telegram consent --accept-policy telegram-v3",
                "akb telegram key init",
                'akb telegram key export --file "RECOVERY_FILE"',
                "akb telegram setup",
            ],
        )
        self.assertIn("docs/telegram.md#create-your-personal-bot", "\n".join(lines))
        for command in commands:
            self.assertIn(f"  {command}", lines)
            self.assertNotIn("&&", command)
            cli.parser().parse_args(shlex.split(command)[1:])
        self.assertTrue(result["applied"])
        self.assertEqual(load_config(self.cfg_file).telegram_user_id, "")

    def test_telegram_no_disables_on_reload_and_yes_requires_owner_confirmation(self):
        self.cfg_file.write_text(
            f'[paths]\nworkspace = "{self.workspace.as_posix()}"\n'
            '[telegram]\nenabled = true\nuser_id = "67890"\n',
            encoding="utf-8",
        )
        with (
            patch.object(
                credentials, "system_store", side_effect=AssertionError("credential store")
            ),
            patch.object(telegram_api, "live_request", side_effect=AssertionError("network")),
        ):
            disabled, _ = self.telegram_wizard("no", "yes")
            self.assertTrue(disabled["applied"])
            self.assertEqual(disabled["next_steps"], [])
            config = load_config(self.cfg_file)
            self.assertFalse(config.telegram_enabled)
            self.assertEqual(config.telegram_user_id, "67890")
            with self.assertRaises(RequestError) as denied:
                telegram_cli.run_sync(config)
            self.assertEqual(denied.exception.code, "telegram_disabled")

            canceled, _ = self.telegram_wizard("yes", "", "no")
            self.assertFalse(canceled["applied"])
            self.assertFalse(load_config(self.cfg_file).telegram_enabled)

            enabled, _ = self.telegram_wizard("yes", "", "yes")
            self.assertTrue(enabled["applied"])
            self.assertNotIn("akb telegram identify", enabled["next_steps"])
            config = load_config(self.cfg_file)
            self.assertTrue(config.telegram_enabled)
            self.assertEqual(config.telegram_user_id, "67890")
            with self.assertRaises(RequestError) as denied:
                telegram_cli.run_sync(config)
            self.assertEqual(denied.exception.code, "telegram_consent_required")

    def test_legacy_pre_marker_note_migration_preserves_user_edits(self):
        self.workspace.mkdir(parents=True)
        self.vault.mkdir(parents=True)
        self.cfg_file.write_text(
            f'[paths]\nworkspace = "{self.workspace.as_posix()}"\nvault = "{self.vault.as_posix()}"\n',
            encoding="utf-8",
        )
        cfg = load_config(self.cfg_file)
        source_id = "manual-1234567890abcdef12345678"
        job = job_path(cfg, source_id)
        job.mkdir(parents=True)
        save_record(
            job / "knowledge.json",
            {
                "schema_version": 2,
                "source_id": source_id,
                "platform": "manual",
                "status": "complete",
                "review_status": "verified",
                "title": "Legacy Reference Note",
                "source_url": "",
                "creator": {},
                "tags": ["testing"],
                "evidence": "evidence.json",
                "knowledge": {
                    "summary": [
                        {
                            "quote": "Synthetic extracted summary.",
                            "display": "Synthetic extracted summary.",
                            "evidence_id": "caption-1",
                        }
                    ],
                    "category": "development",
                    "tags": ["testing"],
                    "key_points": [],
                    "actionable_steps": [],
                    "workflows": [],
                    "prompts": [],
                    "tools_mentioned": [],
                    "resources": [],
                },
                "visual_observations": [],
                "review_flags": [],
            },
        )
        legacy_file = self.vault / "Legacy Reference Note.md"
        legacy_file.write_text(
            '---\ntitle: "Legacy Reference Note"\nsource_id: "manual-1234567890abcdef12345678"\n---\n\n'
            "My custom user commentary that must never be lost.\n",
            encoding="utf-8",
        )
        marked_file = self.vault / "Already Marked.md"
        marked_file.write_text(
            notes.compose(
                {"title": "Marked", "source_id": "manual-fedcba0987654321fedcba09"}, "Body"
            ),
            encoding="utf-8",
        )

        # Dry run leaves file untouched.
        code, dry_out = self.run_cli("setup", "migrate-notes", "--dry-run", "--json")
        self.assertEqual(code, 0, dry_out)
        dry_data = json.loads(dry_out)
        self.assertEqual(dry_data["upgradeable_count"], 1)
        self.assertEqual(dry_data["already_marked"], 1)
        self.assertNotIn(notes.BEGIN, legacy_file.read_text(encoding="utf-8"))

        # Apply upgrades with markers and preserves user text outside %% akb:end %%.
        code2, apply_out = self.run_cli("setup", "migrate-notes", "--yes", "--json")
        self.assertEqual(code2, 0, apply_out)
        apply_data = json.loads(apply_out)
        self.assertEqual(apply_data["migrated"], 1)
        upgraded = legacy_file.read_text(encoding="utf-8")
        self.assertIn(notes.BEGIN, upgraded)
        self.assertIn("%% akb:end ", upgraded)
        self.assertIn("My custom user commentary that must never be lost.", upgraded)
        self.assertIn("## Preserved prior note", upgraded)
        # User commentary sits after %% akb:end %% so future AKB refreshes keep it safe.
        self.assertGreater(
            upgraded.index("My custom user commentary"), upgraded.index("%% akb:end ")
        )

    def test_detect_nvidia_gpus_parses_csv_safely(self):
        fake = unittest.mock.Mock(returncode=0, stdout="Synthetic GPU 8GB, 8192, 7100, 595.97\n")
        with (
            patch("akb.setup_service.executable", return_value="nvidia-smi"),
            patch("akb.setup_service.subprocess.run", return_value=fake),
        ):
            gpus = setup_service.detect_nvidia_gpus()
        self.assertEqual(len(gpus), 1)
        self.assertEqual(gpus[0]["name"], "Synthetic GPU 8GB")
        self.assertEqual(gpus[0]["total_mib"], 8192)
        self.assertEqual(gpus[0]["free_mib"], 7100)


if __name__ == "__main__":
    unittest.main()
