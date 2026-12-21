import importlib.util
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import ANY, patch

from akb import credentials
from akb.agents import CLIENTS, client_paths
from akb.cli import main
from akb.errors import RequestError
from akb.intelligence.providers import (
    PROVIDER_SPECS,
    ProviderRouter,
    api_credential_status,
    build_provider,
    list_api_model_ids,
)
from akb.onboarding import SetupSession
from akb.setup_service import load_or_default_config


class OnboardingTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.config = self.root / "akb.toml"
        self.workspace = self.root / "workspace"

    def test_first_save_starts_only_registered_automatic_monitor(self):
        for schedule in ("manual", "demand", "login", "failed"):
            with (
                self.subTest(schedule=schedule),
                patch("akb.service.install_service") as install,
                patch("akb.service.start_service") as start,
                patch("akb.service.service_status", return_value={"installed": False}),
            ):
                path = self.root / f"{schedule}.toml"
                session = SetupSession(path)
                if schedule == "failed":
                    install.side_effect = OSError("registration failed")
                draft = {
                    "paths.workspace": str(self.workspace),
                    "mode": "offline",
                    "processing_schedule": "login" if schedule == "failed" else schedule,
                }
                session.preview(draft)
                start.assert_not_called()
                start.side_effect = lambda *_: self.assertTrue(path.is_file())
                result = session.apply()
                self.assertTrue(result["initial_setup"])
                self.assertEqual(start.call_count, int(schedule == "login"))
                session = SetupSession(path)
                session.preview(draft)
                self.assertFalse(session.apply()["initial_setup"])
                self.assertEqual(start.call_count, int(schedule == "login"))

    def test_preview_and_cancel_do_not_create_workspace_or_config(self):
        session = SetupSession(self.config)
        self.assertFalse(session.describe()["existing"])
        preview = session.preview({"paths.workspace": str(self.workspace), "mode": "offline"})
        self.assertTrue(preview["would_write"])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_review_uses_the_same_absolute_default_workspace_as_first_page(self):
        session = SetupSession(self.config)
        initial = session.describe()["values"]["paths.workspace"]
        preview = session.preview({})
        self.assertEqual(preview["summary"]["paths"], [initial])
        change = next(item for item in preview["changes"] if item["key"] == "paths.workspace")
        self.assertEqual(change["after"]["configured"], ".akb")
        session.apply()
        self.assertEqual(str(session.service.effective().workspace), initial)

    def test_route_review_shows_the_effective_models_and_consent_stays_explicit(self):
        session = SetupSession(self.config)
        plan = session.preview(
            {
                "mode": "hybrid",
                "external": "openai-api",
                "ollama.model": "local-fixture",
                "providers.synthesis_model": "cloud-fixture",
                "retention.video": "30d",
            }
        )
        routes = {item["operation"]: item for item in plan["routes"]}
        self.assertEqual(routes["relevance"]["model"], "local-fixture")
        self.assertEqual(routes["synthesis"]["provider"], "openai-api")
        self.assertEqual(routes["synthesis"]["model"], "cloud-fixture")
        self.assertIn("Eligible for cleanup after 30 days", " ".join(plan["summary"]["storage"]))
        self.assertIn("Send images to cloud providers: Off", plan["summary"]["intelligence"])
        self.assertFalse(self.config.exists())

    def test_discovery_reports_unreachable_ollama_separately_from_empty_catalog(self):
        session = SetupSession(self.config)
        environment = {"ocr": {}}
        with (
            patch("akb.setup_service.detect_environment", return_value=environment),
            patch("akb.setup_service.detect_hardware", return_value={"nvidia_gpus": []}),
            patch("akb.onboarding.SetupSession.check_paddle", return_value=False),
            patch("akb.onboarding.discover_models") as discover,
        ):
            discover.return_value = {"discovery_mode": "local_unavailable", "models": []}
            self.assertEqual(session.discover()["ollama"]["state"], "unreachable")
            self.assertEqual(discover.call_args.args[0].ollama.timeout, 2)
            discover.return_value = {"discovery_mode": "local_installed", "models": []}
            self.assertEqual(session.discover()["ollama"]["state"], "no_models")
            discover.return_value["models"] = [{"id": "fixture-local-model"}]
            with patch(
                "akb.onboarding.Ollama.request", return_value={"capabilities": ["embedding"]}
            ):
                state = session.discover()
                self.assertEqual(state["ollama"]["state"], "models_found")
                self.assertEqual(state["models"][0]["capabilities"], ["embedding"])
            self.assertEqual(
                session.discover({"mode": "fully_external", "external": "openai-api"})["ollama"][
                    "state"
                ],
                "not_checked",
            )

    def test_existing_settings_survive_edit_and_reload(self):
        self.config.write_text('[paths]\nworkspace = "workspace"\n[third_party]\nflag = 1\n')
        session = SetupSession(self.config)
        session.preview({"intelligence.scope": ["Keyboard navigation"]})
        self.assertTrue(session.apply()["saved"])
        self.assertIn("[third_party]\nflag = 1", self.config.read_text())
        self.assertEqual(
            SetupSession(self.config).describe()["values"]["intelligence.scope"],
            ["Keyboard navigation"],
        )
        self.assertTrue(self.workspace.is_dir())

    def test_page_validation_reports_topic_issues_without_preparing_a_save(self):
        session = SetupSession(self.config)
        draft = {"intelligence.scope": [], "intelligence.categories": ["Reference", "reference"]}
        self.assertEqual(set(session.validate_sections(draft, "topics")), set(draft))
        self.assertEqual(session.validate_sections(draft, "paths"), {})
        self.assertIsNone(session.prepared)
        self.assertFalse(self.config.exists())

    def test_topic_limits_and_reopening_existing_setup(self):
        entries = [f"{i:03}" + "x" * 97 for i in range(50)]
        self.config.write_text(
            f'[intelligence]\nscope = {json.dumps(entries[:20])}\ncategories = ["Original"]\n',
            encoding="utf-8",
        )
        session = SetupSession(self.config)
        description = session.describe()
        self.assertEqual(description["topic_limits"]["max_items"], 50)
        self.assertEqual(description["topic_limits"]["max_item_length"], 100)
        self.assertEqual(description["values"]["intelligence.scope"], entries[:20])
        self.assertEqual(description["values"]["intelligence.categories"], ["Original"])
        draft = {"intelligence.scope": entries, "intelligence.categories": entries[::-1]}
        self.assertEqual(session.validate_sections(draft, "topics"), {})
        for key in draft:
            for invalid in (entries + ["Extra"], ["x" * 101]):
                with self.subTest(key=key, count=len(invalid)):
                    bad = {**draft, key: invalid}
                    issues = session.validate_sections(bad, "topics")
                    self.assertEqual(set(issues), {key})
                    self.assertIn("1 to 50", issues[key])
                    with self.assertRaises(RequestError):
                        session.preview(bad)
        session.preview({**draft, "paths.workspace": str(self.workspace)})
        self.assertTrue(session.apply()["saved"])
        values = SetupSession(self.config).describe()["values"]
        for key, expected in draft.items():
            self.assertEqual(values[key], expected)

    def test_resource_suggestion_ignores_an_invalid_retention_draft(self):
        session = SetupSession(self.config)
        draft = {"retention.video": "discar", "paths.workspace": str(self.workspace)}
        self.assertIn("retention.video", session.validate_sections(draft, "storage"))
        with patch(
            "akb.setup_service.detect_hardware",
            return_value={"memory_total_mib": 16384, "disk_free_mib": 8192, "nvidia_gpus": []},
        ):
            self.assertEqual(
                set(session.resource_suggestion(draft)),
                {"watch.min_memory_mib", "watch.min_disk_mib", "watch.min_gpu_mib"},
            )
        self.assertIsNone(session.prepared)

    def test_retention_validation_and_defaults_survive_save_and_reload(self):
        session = SetupSession(self.config)
        initial = session.describe()
        self.assertEqual(initial["values"]["retention.video"], "discard")
        self.assertFalse(initial["retention_saved"])
        for value, keep, days in (
            ("discard", False, None),
            ("30d", True, 30),
            ("keep", True, None),
        ):
            with self.subTest(value=value):
                self.assertEqual(
                    session.validate_sections({"retention.video": value}, "storage"), {}
                )
                session.preview({"retention.video": value})
                session.apply()
                reopened = SetupSession(self.config)
                self.assertEqual(reopened.describe()["values"]["retention.video"], value)
                self.assertTrue(reopened.describe()["retention_saved"])
                self.assertEqual(reopened.service.effective().retention.keep_video, keep)
                self.assertEqual(reopened.service.effective().retention.video, days)

    def test_deferred_ai_describes_remaining_runtime_defaults(self):
        session = SetupSession(self.config)
        preview = session.preview({"mode": "offline"})
        self.assertTrue(preview["processing_later"])
        self.assertIn("Local defaults remain active", " ".join(preview["summary"]["intelligence"]))
        session.apply()
        self.assertEqual(session.service.effective().providers.default, "ollama")

    def test_describe_uses_supported_agent_clients_and_permission_presets(self):
        from akb.agents import CLIENTS
        from akb.setup_cli import DELEGATED_INBOX_PERMISSIONS

        session = SetupSession(self.config)
        description = session.describe("permissions")
        fields = {field["key"]: field for field in description["sections"][0]["fields"]}
        self.assertEqual(set(dict(fields["agent_clients"]["choices"])), set(CLIENTS))
        self.assertEqual(
            set(description["agent_presets"]["inbox-capture"]), DELEGATED_INBOX_PERMISSIONS
        )
        self.assertIn(
            "agent_project", session.validate_sections({"agent_clients": ["antigravity"]})
        )

    def test_save_rejects_an_edit_after_review(self):
        self.config.write_text('[paths]\nworkspace = "workspace"\n')
        session = SetupSession(self.config)
        session.preview({"paths.workspace": str(self.workspace)})
        self.config.write_text(self.config.read_text() + "# changed while reviewing\n")
        with self.assertRaises(RequestError):
            session.apply()
        self.assertIn("# changed while reviewing", self.config.read_text())
        self.assertFalse(self.workspace.exists())

    def test_invalid_vault_selection_cannot_publish_a_preview(self):
        session = SetupSession(self.config)
        session.preview({"paths.workspace": str(self.workspace)})
        with self.assertRaisesRegex(RequestError, "existing Obsidian vault"):
            session.preview({"vault_mode": "existing", "paths.vault": str(self.root / "missing")})
        with self.assertRaisesRegex(RequestError, "Review your settings"):
            session.apply()
        self.assertFalse(self.config.exists())

    def test_offline_and_disabled_capture_ignore_inactive_draft_answers(self):
        session = SetupSession(self.config)
        report = session.preview(
            {
                "mode": "offline",
                "external": "openai-api",
                "providers.synthesis": "openai-api",
                "providers.allow_unattended_external": True,
                "intelligence.vision": True,
                "telegram.enabled": False,
                "telegram.user_id": "12345678",
                "ocr.enabled": False,
                "ocr.device": "gpu:0",
            }
        )
        self.assertIn("Set up AI processing later", report["summary"]["intelligence"])
        self.assertIn("Understand video frames: Off", report["summary"]["intelligence"])
        self.assertEqual(report["summary"]["telegram"], ["Intentionally disabled"])
        result = session.apply()
        self.assertEqual(result["api_providers"], [])
        self.assertEqual(result["telegram_owner"], "")
        self.assertEqual(session.service.effective().ocr.device, "cpu")

    def test_cloud_model_applies_to_routes_without_an_override(self):
        session = SetupSession(self.config)
        report = session.preview(
            {
                "mode": "fully_external",
                "external": "openai-api",
                "providers.openai_model": "fixture-default",
                "providers.synthesis_model": "fixture-override",
            }
        )
        routes = {route["operation"]: route["model"] for route in report["routes"]}
        self.assertEqual(routes["relevance"], "fixture-default")
        self.assertEqual(routes["synthesis"], "fixture-override")
        synthesis = next(route for route in report["routes"] if route["operation"] == "synthesis")
        self.assertEqual(synthesis["defaults"]["openai-api"], "fixture-default")
        self.assertEqual(synthesis["defaults"]["claude-cli"], "sonnet")
        self.assertEqual(session.apply()["api_providers"], [["openai-api", "OpenAI API"]])

    def test_saved_cloud_routes_inherit_and_explicit_overrides_can_be_reset(self):
        session = SetupSession(self.config)
        session.preview(
            {
                "mode": "fully_external",
                "external": "gemini-api",
                "providers.relevance": "claude-cli",
                "providers.relevance_model": "sonnet",
            }
        )
        session.apply()
        config = session.service.effective()
        self.assertIsNone(config.providers.synthesis)
        self.assertEqual(ProviderRouter(config).selected_for("synthesis"), "gemini-api")
        session = SetupSession(self.config)
        self.assertEqual(session.describe()["values"]["external"], "gemini-api")
        changes = {"mode": "fully_external", "external": "anthropic-api"}
        routes = {item["operation"]: item for item in session.route_preview(changes)}
        self.assertTrue(routes["relevance"]["overridden"])
        self.assertEqual(routes["relevance"]["provider"], "claude-cli")
        self.assertFalse(routes["synthesis"]["overridden"])
        self.assertEqual(routes["synthesis"]["provider"], "anthropic-api")
        changes.update({"providers.relevance": "", "providers.relevance_model": ""})
        routes = {item["operation"]: item for item in session.preview(changes)["routes"]}
        self.assertFalse(routes["relevance"]["overridden"])
        self.assertEqual(routes["relevance"]["provider"], "anthropic-api")
        self.assertIn("permission required", routes["reassessment"]["blocked"])
        session.apply()
        router = ProviderRouter(session.service.effective())
        self.assertEqual(router.selected_for("relevance"), "anthropic-api")
        self.assertEqual(router.model_for("relevance"), routes["relevance"]["model"])

    def test_api_catalog_is_explicit_authenticated_get_and_filters_non_generation(self):
        session = SetupSession(self.config)
        session.preview({"mode": "fully_external", "external": "gemini-api"})
        config = session.service.projected(session.prepared)
        data = b'{"models":[{"name":"models/gemini-4-neon","supportedGenerationMethods":["generateContent"]},{"name":"models/embedding","supportedGenerationMethods":["embedContent"]}]}'
        with (
            patch.dict(os.environ, {"GEMINI_API_KEY": "synthetic-catalog-key"}),
            patch("akb.intelligence.providers.build_opener") as opener,
        ):
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value = data
            self.assertEqual(list_api_model_ids(config, "gemini-api"), {"gemini-4-neon"})
            self.assertEqual(
                session.available_models(
                    {"mode": "fully_external", "external": "gemini-api"}, "gemini-api"
                ),
                ["gemini-4-neon"],
            )
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.get_method(), "GET")
            self.assertTrue(
                request.full_url.startswith(
                    "https://generativelanguage.googleapis.com/v1beta/models?"
                )
            )
            self.assertEqual(request.get_header("X-goog-api-key"), "synthetic-catalog-key")
            self.assertNotIn("synthetic-catalog-key", request.full_url)
            self.assertIsNone(request.data)
            with self.assertRaises(RequestError):
                session.available_models({"mode": "fully_local"}, "gemini-api")
            self.assertEqual(opener.return_value.open.call_count, 2)

    def test_account_catalog_checks_generation_capabilities(self):
        scenarios = {
            "openai-api": {
                "data": [
                    {"id": "gpt-6.3-astra"},
                    {"id": "gpt-6.2-sol"},
                    {"id": "gpt-6.3-astra"},
                    {"id": "gpt-image-1"},
                ]
            },
            "anthropic-api": {
                "data": [
                    {"id": "claude-fable-5-2"},
                    {
                        "id": "claude-fixture-future",
                        "capabilities": {
                            "image_input": {"supported": True},
                            "structured_outputs": {"supported": True},
                        },
                    },
                    {"id": "claude-opus-5-5", "lifecycle": "retired"},
                    {
                        "id": "claude-fixture-text-only",
                        "capabilities": {
                            "image_input": {"supported": False},
                            "structured_outputs": {"supported": True},
                        },
                    },
                ]
            },
        }
        expected = {
            "openai-api": ["gpt-6.2-sol", "gpt-6.3-astra"],
            "anthropic-api": ["claude-fable-5-2", "claude-fixture-future"],
        }
        for provider, catalog in scenarios.items():
            with (
                self.subTest(provider=provider),
                patch.dict(
                    os.environ,
                    {
                        "OPENAI_API_KEY": "synthetic-openai-key",
                        "ANTHROPIC_API_KEY": "synthetic-anthropic-key",
                    },
                ),
                patch("akb.intelligence.providers.build_opener") as opener,
            ):
                response = opener.return_value.open.return_value.__enter__.return_value
                response.read.return_value = json.dumps(catalog).encode()
                session = SetupSession(self.config)
                self.assertEqual(
                    session.available_models(
                        {"mode": "fully_external", "external": provider}, provider
                    ),
                    expected[provider],
                )
                self.assertFalse(self.config.exists())

    def test_registration_scopes_preserve_unrelated_entries_and_permissions(self):
        from akb.permissions import PolicyStore

        for scope in ("project", "user"):
            with self.subTest(scope=scope):
                home = self.root / f"{scope}-account"
                project = self.root / f"{scope}-project"
                home.mkdir()
                project.mkdir()
                setup_path = self.root / f"{scope}.toml"
                session = SetupSession(setup_path, agent_user_root=home)
                root = home if scope == "user" else project
                files = {}
                for name, spec in CLIENTS.items():
                    _, path, _ = client_paths(spec, scope, root)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    sample = (
                        '[mcp_servers.elsewhere]\ncommand = "fixture"\n'
                        if spec.config_format == "toml"
                        else '{"mcpServers":{"elsewhere":{"command":"fixture"}}}'
                    )
                    path.write_text(sample, encoding="utf-8")
                    files[name] = path
                original = {name: path.read_bytes() for name, path in files.items()}
                draft = {
                    "agent_scope": scope,
                    "agent_project": str(project),
                    "agent_clients": list(CLIENTS),
                }
                report = session.preview(draft)
                self.assertEqual(set(report["agent_registration"].values()), {"not_configured"})
                self.assertEqual(
                    {name: path.read_bytes() for name, path in files.items()}, original
                )
                self.assertEqual(session.apply()["pending_actions"], [])
                for path in files.values():
                    self.assertIn(b"elsewhere", path.read_bytes())
                self.assertEqual(
                    set(session.preview(draft)["agent_registration"].values()), {"configured"}
                )
                alternate = "project" if scope == "user" else "user"
                self.assertEqual(
                    set(
                        session.check_agent_connections(
                            alternate, str(project), list(CLIENTS)
                        ).values()
                    ),
                    {"scope_conflict"},
                )
                policy = PolicyStore(setup_path, session.service.effective().workspace).load()[1]
                self.assertFalse(policy.permissions)

    def test_hybrid_and_cloud_ocr_consent_stay_independent(self):
        session = SetupSession(self.config)
        session.preview(
            {
                "paths.workspace": str(self.workspace),
                "mode": "hybrid",
                "external": "openai-api",
                "providers.relevance": "ollama",
                "providers.synthesis": "openai-api",
                "providers.synthesis_model": "example-model",
                "ocr.enabled": True,
                "ocr.device": "gpu:0",
            }
        )
        session.apply()
        config = load_or_default_config(self.config)
        self.assertEqual(config.providers.synthesis, "openai-api")
        self.assertEqual(config.providers.synthesis_model, "example-model")
        self.assertEqual(config.ocr.device, "gpu:0")
        self.assertFalse(config.providers.allow_unattended_external)
        self.assertFalse(config.providers.allow_external_images)

    def test_provider_key_falls_back_to_workspace_store_without_changing_environment(self):
        setup = SetupSession(self.config)
        setup.preview(
            {
                "paths.workspace": str(self.workspace),
                "mode": "fully_external",
                "external": "openai-api",
            }
        )
        setup.apply()
        config = load_or_default_config(self.config)
        spec = PROVIDER_SPECS["openai-api"]
        with (
            patch.dict(os.environ, clear=True),
            patch.object(
                credentials, "read_rest_key", return_value=credentials.Secret("fixture")
            ) as get,
        ):
            provider = build_provider(config, spec.id)
            self.assertEqual(api_credential_status(config, spec), "stored_key_present")
            self.assertEqual(provider._require_key(), "fixture")
            get.assert_called_with(ANY, spec.id)
            self.assertEqual(get.call_args.args[0].resolve(), self.workspace.resolve())
            self.assertNotIn(spec.auth_env, os.environ)
            os.environ[spec.auth_env] = "explicit-fixture"
            get.reset_mock()
            self.assertEqual(provider._require_key(), "explicit-fixture")
            get.assert_not_called()

    def test_version_flags_use_installed_metadata_without_opening_config(self):
        for flag in ("--version", "-V"):
            with (
                self.subTest(flag=flag),
                patch("importlib.metadata.version", return_value="1.2.3") as version,
                redirect_stdout(io.StringIO()) as output,
                self.assertRaises(SystemExit) as exit,
            ):
                main(["--config", str(self.config), flag])
            self.assertEqual(exit.exception.code, 0)
            version.assert_called_once_with("agent-knowledge-base")
            self.assertEqual(output.getvalue(), "akb 1.2.3\n")

    @unittest.skipUnless(importlib.util.find_spec("prompt_toolkit"), "Terminal extra unavailable")
    def test_keyboard_arrow_and_enter_confirm_selected_option(self):
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput

        from akb.onboarding_terminal import edit

        with create_pipe_input() as keys, create_app_session(input=keys, output=DummyOutput()):
            keys.send_text("\x1b[B\r")
            self.assertEqual(
                edit(
                    {
                        "label": "Processing mode",
                        "kind": "choice",
                        "choices": [("local", "Local"), ("cloud", "Cloud")],
                    },
                    "local",
                    "AKB Setup",
                    [],
                    [],
                ),
                "cloud",
            )

    @unittest.skipUnless(importlib.util.find_spec("prompt_toolkit"), "Terminal extra unavailable")
    def test_terminal_back_retains_workspace_and_cancel_preserves_disk(self):
        from akb import onboarding_terminal

        session = SetupSession(self.config)
        with (
            patch.object(
                onboarding_terminal,
                "choice",
                side_effect=["paths.workspace", "@next", "@back", "@review"],
            ) as choices,
            patch.object(onboarding_terminal, "edit", return_value=str(self.workspace)),
            patch.object(onboarding_terminal, "button_dialog") as review,
        ):
            review.return_value.run.return_value = None
            self.assertEqual(onboarding_terminal.run(session), 0)
        back_options = choices.call_args.args[0]
        self.assertIn("Workspace", back_options)
        self.assertIn(str(self.workspace), review.call_args.kwargs["text"])
        self.assertFalse(self.config.exists())
        self.assertFalse(self.workspace.exists())
