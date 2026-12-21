import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from akb import service
from akb.config import Config
from akb.errors import AKBError, RequestError
from akb.models import SMALL_EN
from akb.onboarding import SetupSession, telegram_setup_action
from akb.permissions import PROFILES, PolicyStore
from akb.setup_discovery import embedding_models, media_candidates


class SetupFeatureTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.path = self.root / "test.toml"
        self.session = SetupSession(self.path)

    def test_semantic_reopen_and_disable(self):
        draft = {"search.semantic": True}
        self.assertIn("search.embedding_model", self.session.validate_sections(draft))
        with self.assertRaises(RequestError):
            self.session.preview(draft)
        draft.update(
            {
                "search.embedding_model": "fixture:latest",
                "search.dimensions": 128,
                "search.gpu": True,
            }
        )
        with patch("akb.semantic.local_model", side_effect=AKBError("missing")):
            self.assertIn("search.embedding_model", self.session.prerequisites(draft))
        with patch("akb.semantic.local_model") as check:
            self.assertEqual(self.session.prerequisites(draft), {})
            check.assert_called_once()
        self.session.preview(draft)
        self.assertTrue(self.session.apply()["semantic_enabled"])
        session = SetupSession(self.path)
        info = session.describe("relevance")
        for key, value in draft.items():
            self.assertEqual(info["values"][key], value)
        session.preview({"search.semantic": False, "search.embedding_model": ""})
        session.apply()
        self.assertFalse(session.service.effective().search.semantic)
        self.assertEqual(session.service.effective().search.embedding_model, "fixture:latest")
        session.preview({"search.semantic": True})
        session.apply()
        self.assertIn(
            "search.embedding_model", session.validate_sections({"search.embedding_model": ""})
        )

    def test_plain_wizard_reuses_presets_and_embedding_config(self):
        from akb.setup_cli import run_wizard

        with (
            patch("akb.setup_cli.detect_hardware"),
            patch(
                "akb.setup_cli.detect_environment",
                return_value={"intelligence_mode": {"mode": "fully_local"}},
            ),
            patch("akb.setup_cli.recommend_setup", return_value={"recommended_profile": "core"}),
            patch("akb.setup_discovery.embedding_models", return_value=["vectors"]),
            patch("akb.semantic.local_model") as check,
        ):
            for section, answers in (
                ("topics", ["broad", "", "Custom", "n", "y"]),
                ("relevance", ["", "vectors", "y"]),
            ):
                response = iter(answers)
                result = run_wizard(
                    self.path,
                    only=section,
                    input_fn=lambda _: next(response),
                    output_fn=lambda _: None,
                )
                self.assertTrue(result["applied"])
            check.assert_called_once()
        config = self.session.service.effective()
        self.assertIn("Custom", config.intelligence.scope)
        self.assertIn("Science", config.intelligence.categories)
        self.assertEqual(config.search.embedding_model, "vectors")
        self.assertTrue(config.search.semantic)

    def test_only_verified_local_embeddings(self):
        self.assertEqual(self.session.feature_config({}).search.semantic, False)

        def request(route, payload=None):
            if route == "/api/tags":
                return {
                    "models": [{"name": n, "size": 1} for n in ("chat", "vectors", "remote")]
                    + [{"name": "empty", "size": 0}]
                }
            self.assertEqual(route, "/api/show")
            name = payload["model"]
            return {
                "capabilities": ["completion" if name == "chat" else "embedding"],
                "remote_host": name == "remote",
            }

        with patch("akb.setup_discovery.Ollama.request", side_effect=request):
            self.assertEqual(embedding_models(Config(self.root)), ["vectors"])
        with patch("akb.setup_discovery.Ollama.request", side_effect=AKBError("offline")):
            self.assertIsNone(embedding_models(Config(self.root)))

    def test_media_candidates_no_interpreter_execution(self):
        folder = self.root / "models"
        folder.mkdir()
        (folder / SMALL_EN.filename).write_bytes(b"invalid")
        env = self.root / "ocr-gpu-env"
        interpreter = env / "Scripts" / "python.exe"
        interpreter.parent.mkdir(parents=True)
        interpreter.touch()
        site = env / "Lib" / "site-packages"
        for package in ["paddle", "paddleocr", "paddlepaddle_gpu-3.dist-info"]:
            (site / package).mkdir(parents=True)
            (site / package / ("METADATA" if package.endswith("info") else "__init__.py")).touch()
        environment = {"tools": {k: {"available": True} for k in ("ffmpeg", "ffprobe", "yt_dlp")}}
        with (
            patch("subprocess.run") as run,
            patch("akb.setup_discovery.Path.home", return_value=self.root),
        ):
            choices = media_candidates(Config(self.root), environment, roots=[self.root])
            run.assert_not_called()
            self.assertEqual([c["updates"] for c in choices], [{"ocr.python": str(interpreter)}])
            self.assertIn("GPU", choices[0]["label"])
            with patch("akb.setup_discovery.configured_model"):
                self.assertEqual(
                    media_candidates(Config(self.root), environment, roots=[self.root])[0][
                        "updates"
                    ]["whisper.sha256"],
                    SMALL_EN.sha256,
                )

    def test_missing_prerequisites_only_when_requested(self):
        with (
            patch.object(self.session, "check_paddle", return_value=False),
            patch("akb.intelligence.ocr.model_paths", side_effect=AKBError("missing")),
            patch("akb.media.check_tool", side_effect=AKBError("missing")),
            patch("akb.setup_service.detect_hardware", return_value={"nvidia_gpus": []}),
        ):
            self.assertEqual(self.session.prerequisites({"ocr.enabled": False}), {})
            issues = self.session.prerequisites(
                {"ocr.enabled": True, "ocr.device": "gpu:0", "media.automatic_download": True}
            )
            self.assertEqual(
                set(issues),
                {
                    "ocr.device",
                    "ocr.python",
                    "ocr.detection_dir",
                    "tools.ffmpeg",
                    "tools.ffprobe",
                    "tools.yt_dlp",
                },
            )

    def test_existing_gpu_environment_uses_metadata_check_without_inference(self):
        with (
            patch.object(self.session, "check_paddle", return_value=True),
            patch("akb.intelligence.ocr.model_paths"),
            patch("akb.intelligence.ocr.invoke") as worker,
            patch("akb.onboarding.paddle_build", return_value="GPU"),
            patch("akb.media.check_tool"),
            patch("akb.setup_service.detect_hardware", return_value={"nvidia_gpus": [{}]}),
        ):
            self.assertEqual(
                self.session.prerequisites({"ocr.enabled": True, "ocr.device": "gpu:0"}), {}
            )
            self.assertEqual(worker.call_args.args[1:], ("gpu:0", []))
            self.assertTrue(worker.call_args.kwargs["check"])

    def test_companion_suggested_only_after_validation(self):
        tool = self.root / "ffmpeg.exe"
        companion = self.root / "ffprobe.exe"
        companion.touch()
        env = {
            "whisper": {"verified": True},
            "tools": {"ffmpeg": {"available": True}, "yt_dlp": {"available": True}},
        }
        with (
            patch.dict("os.environ", {"LOCALAPPDATA": str(self.root)}),
            patch(
                "akb.setup_discovery.shutil.which",
                side_effect=lambda cmd: str(tool) if cmd == "ffmpeg" else None,
            ),
            patch("akb.setup_discovery.check_tool") as check,
        ):
            choices = media_candidates(Config(self.root), env, roots=[])
            self.assertEqual(choices[0]["updates"], {"tools.ffprobe": str(companion)})
            check.side_effect = AKBError("unusable")
            self.assertEqual(media_candidates(Config(self.root), env, roots=[]), [])

    def test_scoped_processing_and_editable_broad_topics(self):
        description = self.session.describe()
        topics = description["broad_topics"]
        draft = {**topics, "agent_policy": "knowledge-worker"}
        draft["intelligence.scope"] = [*topics["intelligence.scope"], "My topic"]
        self.assertEqual(self.session.validate_sections(draft), {})
        self.session.preview(draft)
        self.assertEqual(self.session.apply()["pending_actions"], [])
        config = self.session.service.effective()
        self.assertIn("My topic", config.intelligence.scope)
        _, policy = PolicyStore(self.path, config.workspace).load()
        self.assertEqual(policy.permissions, PROFILES["knowledge-worker"])
        self.assertTrue(
            PROFILES["knowledge-editor"]
            | {"inbox.submit", "sources.register", "processing.execute", "intelligence.local"}
            <= policy.permissions
        )
        self.assertFalse(
            {
                "intelligence.external",
                "external.fetch",
                "queue.download",
                "config.write",
                "destructive.execute",
            }
            & policy.permissions
        )
        self.session.preview(
            {"agent_policy": "knowledge-worker", "agent_grants": ["knowledge.read"]}
        )
        self.session.apply()
        self.assertEqual(
            PolicyStore(self.path, config.workspace).load()[1].permissions, {"knowledge.read"}
        )

    @patch.object(service, "_windows_user_sid", new=lambda: "S-1-5-21-100-200-300-1001")
    def test_scheduler_sanitizes_failures_and_timeout(self):
        for runner, expected in [
            (
                Mock(
                    return_value=subprocess.CompletedProcess([], 1, "", "Access is denied. PRIVATE")
                ),
                "Access denied",
            ),
            (Mock(side_effect=subprocess.TimeoutExpired(["PRIVATE"], 15)), "timed out"),
            (
                Mock(return_value=subprocess.CompletedProcess([], 2, "PRIVATE XML", "")),
                "XML rejected",
            ),
        ]:
            with self.assertRaises(service.SchedulerError) as caught:
                service.install_service(
                    Config(self.root), self.path, platform_name="win32", runner=runner
                )
            self.assertIn(expected, str(caught.exception))
            self.assertNotIn("PRIVATE", str(caught.exception))
            self.assertFalse(Path(runner.call_args.args[0][-2]).exists())
            self.session.preview({"processing_schedule": "login"})
            with patch("akb.service.install_service", side_effect=caught.exception):
                result = self.session.apply()
            self.assertEqual(result["pending_actions"], ["Login registration"])
            self.assertIn(expected, result["action_errors"]["Login registration"])

    def test_discovery_bound_to_token_owner_and_recovery(self):
        from akb.credentials import Secret
        from akb.telegram_privacy import NOTICE

        session = self.session
        session.service = Mock()
        session.service.effective.return_value = Config(
            self.root, telegram_enabled=True, telegram_user_id="123"
        )

        def call(action, token="synthetic", owner="123"):
            return telegram_setup_action(
                session, "telegram_" + action, {"token": token, "owner": owner}
            )

        with (
            patch("akb.credentials.parse_telegram_token", side_effect=Secret),
            patch("akb.telegram_cli.identify_owner", return_value={"user_ids": [123]}) as identify,
            patch("akb.telegram_cli.pair_bot", return_value={"paired": True}) as pair,
        ):
            with self.assertRaises(RequestError):
                call("pair")
            call("identify")
            with self.assertRaises(RequestError):
                call("pair")
            with (
                patch("akb.telegram_cli._lock"),
                patch("akb.storage.database"),
                patch("akb.telegram_privacy.accept"),
                patch("akb.telegram_privacy.init_key"),
                patch("akb.telegram_privacy.export_key", return_value={"saved": True}),
            ):
                telegram_setup_action(
                    session,
                    "telegram_recovery",
                    {
                        "token": "synthetic",
                        "owner": "123",
                        "file": str(self.root / "test.key"),
                        "passphrase": "synthetic",
                        "notice": NOTICE,
                    },
                )
            session.service.apply.assert_called_once()
            session.service.apply.reset_mock()
            for action in ("pair", "recovery"):
                with self.assertRaises(RequestError):
                    call(action, token="changed")
                with self.assertRaises(RequestError):
                    call(action, owner="456")
            pair.assert_not_called()
            self.assertTrue(call("pair")["paired"])
            with self.assertRaises(RequestError):
                call("pair")
            call("identify")
            identify.side_effect = AKBError("offline")
            with self.assertRaises(AKBError):
                call("identify")
            with self.assertRaises(RequestError):
                call("recovery")
            session.service.apply.assert_not_called()
