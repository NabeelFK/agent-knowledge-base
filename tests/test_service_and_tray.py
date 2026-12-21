"""Tests for Phase 12 user-login startup service, monitor pause/stop, and lightweight tray utility."""

from __future__ import annotations

import io
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import threading
import types
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from test_queue_worker import _FakeClient, _synthesis_reply

from akb import cli, inbox, queue_watch, queue_worker, scheduler, service, tray, tray_state
from akb.authorization import open_agent
from akb.config import load_config
from akb.intelligence.evidence import INSIGHT_SCHEMA
from akb.mcp_tools import dispatch_tool
from akb.storage import database, now


class FakeRunner:
    def __init__(self, *, fail_query: bool = False):
        self.commands: list[list[str]] = []
        self.installed_tasks: set[str] = set()
        self.fail_query = fail_query

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess:
        self.commands.append(list(argv))
        if argv[:2] == ["schtasks", "/Create"]:
            tn = argv[argv.index("/TN") + 1]
            self.installed_tasks.add(tn)
            return subprocess.CompletedProcess(argv, 0, "SUCCESS", "")
        if argv[:2] == ["schtasks", "/Delete"]:
            tn = argv[argv.index("/TN") + 1]
            existed = tn in self.installed_tasks
            self.installed_tasks.discard(tn)
            return subprocess.CompletedProcess(argv, 0 if existed else 1, "", "")
        if argv[:2] == ["schtasks", "/Query"]:
            tn = argv[argv.index("/TN") + 1]
            ok = (not self.fail_query) and (tn in self.installed_tasks)
            return subprocess.CompletedProcess(argv, 0 if ok else 1, "", "")
        return subprocess.CompletedProcess(argv, 0, "OK", "")


class ServiceAndTrayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="akb-phase12-svc-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.reg_root = self.root / "registrations"
        self.reg_root.mkdir()
        self.cfg_file = self.root / "config.toml"
        self.cfg_file.write_text(
            f'[paths]\nworkspace = "{self.workspace.as_posix()}"\n', encoding="utf-8"
        )
        self.config = load_config(self.cfg_file)

    def test_media_is_not_ai_and_open_breaker_runs_only_local_inference(self):
        cfg = replace(
            self.config,
            providers=replace(
                self.config.providers,
                allow_external=True,
                allow_unattended_external=True,
                allowed_external=("claude-cli",),
                fallback="local_only",
                synthesis="claude-cli",
                synthesis_model="sonnet",
                relevance="ollama",
                relevance_model="local-review",
                unattended_max_failures_per_hour=1,
            ),
        )
        text = "Spring easing cubic-bezier(0.22, 1, 0.36, 1) 280ms."
        with database(cfg.database) as conn:
            job = inbox.submit_text(conn, cfg, text, title="Spring Motion")["job"]

            def failed(operation, provider):
                marker = queue_worker.record_dispatch_intent(
                    conn,
                    job_id=job["id"],
                    attempt_id="test",
                    operation=operation,
                    provider_id=provider,
                )
                queue_worker.update_dispatch_marker(conn, marker, status="failed")

            failed("media_acquisition", "instagram")
            failed("media_acquisition", "tiktok")
            failed("metadata_lookup", "claude-cli")
            failed("external_synthesis", "ollama")
            auth, before = scheduler.build_unattended_workload_auth(conn, cfg)
            self.assertIsNotNone(auth)
            earlier_auth = auth
            self.assertEqual((before["requests_used_today"], before["failures_last_hour"]), (0, 0))
            failed("external_synthesis", "claude-cli")
            auth, after = scheduler.build_unattended_workload_auth(conn, cfg)
            self.assertIsNone(auth)
            self.assertTrue(after["failure_limit_reached"])
            self.assertEqual(after["requests_used_today"], 1)
            external = replace(cfg, providers=replace(cfg.providers, fallback="none"))
            held = scheduler.evaluate_job_schedule(conn, external, job, unattended=True)
            self.assertEqual(held["reason_code"], "unattended_failure_limit_reached")
            ev = scheduler.evaluate_job_schedule(conn, cfg, job, unattended=True)
            self.assertEqual(ev["decision"], "ready_local")
            self.assertEqual(ev["effective_models"]["synthesis"], cfg.ollama.model)
            stale = scheduler.evaluate_job_schedule(
                conn, cfg, job, unattended=True, workload_auth=earlier_auth
            )
            self.assertEqual(stale["decision"], "ready_local")

        def local(effective, auth):
            self.assertIsNone(auth)
            self.assertEqual(effective.providers.synthesis, "ollama")
            self.assertIsNone(effective.providers.synthesis_model)
            self.assertEqual(effective.providers.relevance_model, "local-review")
            return _FakeClient([_synthesis_reply(text)])

        denied = queue_worker.run_queue(
            cfg,
            unattended=True,
            limit=1,
            admit=lambda ev: dict(ev, decision="deferred_resources"),
            client_factory=local,
        )
        self.assertEqual(denied["processed"], 0)
        result = queue_worker.run_queue(cfg, unattended=True, limit=1, client_factory=local)
        self.assertEqual(result["results"][0]["job"]["state"], "completed")
        self.assertEqual(cfg.providers.synthesis, "claude-cli")
        with database(cfg.database) as conn:
            budget = scheduler.unattended_external_budget(conn, cfg)
            self.assertEqual((budget["requests_used_today"], budget["failures_last_hour"]), (1, 1))

    def test_tray_reports_all_waiting_states(self):
        with database(self.config.database) as conn:
            for state in ("retry_wait", "deferred", "paused", "failed"):
                job = inbox.submit_text(conn, self.config, f"Example {state}", title=state)["job"]
                with conn:
                    conn.execute(
                        "UPDATE processing_jobs SET state=? WHERE id=?", (state, job["id"])
                    )
        status = tray_state.collect_status(
            self.config,
            self.cfg_file,
            platform_name="linux",
            runner=FakeRunner(),
            registration_root=self.reg_root,
        )
        self.assertEqual(status["queue"]["pending"], 3)
        self.assertIn("1 failed", tray_state.format_tooltip(status))
        label = next(i["label"] for i in tray_state.menu_items(status) if i["id"] == "status_queue")
        for text in ("1 waiting to retry", "1 deferred", "1 paused", "1 failed"):
            self.assertIn(text, label)

    def test_windows_tray_is_single_instance_per_workspace(self):
        def duplicate(*args, **kwargs):
            return tray.run_tray(self.cfg_file, backend="windows")

        with patch.object(tray, "run_windows_tray", side_effect=duplicate) as native:
            self.assertEqual(duplicate(), 0)
            native.assert_called_once()
        with patch.object(tray, "run_windows_tray", return_value=0) as native:
            duplicate()
            native.assert_called_once()

    def test_registered_running_monitor_is_not_started_twice(self):
        with patch.object(
            service,
            "service_status",
            return_value=dict(installed=True, platform="win32", service_id="test", running=True),
        ):
            self.assertFalse(service.start_service(self.config, self.cfg_file)["started"])

    def test_windows_tray_can_refresh_without_querying_startup(self):
        runner = FakeRunner()
        runner.installed_tasks.add(service.windows_task_name(self.workspace))
        for _ in range(2):
            snapshot = tray_state.collect_status(
                self.config,
                self.cfg_file,
                platform_name="win32",
                runner=runner,
                check_startup=False,
            )
            self.assertEqual(snapshot["monitor"]["state"], "stopped")
        self.assertEqual(runner.commands, [])
        snapshot = tray_state.collect_status(
            self.config, self.cfg_file, platform_name="win32", runner=runner
        )
        self.assertTrue(snapshot["startup"]["installed"])
        self.assertEqual(
            runner.commands,
            [["schtasks", "/Query", "/TN", service.windows_task_name(self.workspace)]],
        )

    @unittest.skipUnless(sys.platform == "win32", "Windows launch flags")
    def test_windows_service_commands_are_windowless_and_keep_captured_output(self):
        argv = ["schtasks", "/Query", "/TN", service.windows_task_name(self.workspace)]
        with patch("akb.service.subprocess.run") as run:
            self.assertIs(service._default_runner(argv), run.return_value)
        self.assertEqual(run.call_args.args, (argv,))
        self.assertTrue(run.call_args.kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW)
        self.assertTrue(run.call_args.kwargs["capture_output"])
        self.assertEqual(run.call_args.kwargs["timeout"], 15)
        console_python = self.root / "python.exe"
        windowless_python = self.root / "pythonw.exe"
        windowless_python.touch()
        with patch.object(sys, "executable", str(console_python)):
            self.assertIn(
                str(windowless_python),
                service.render_windows_task_xml(self.cfg_file, self.workspace),
            )

    def test_windows_registration_binds_trigger_and_principal_to_same_caller(self):
        sid = "S-1-5-21-100-200-300-1001"
        with patch.object(service, "_windows_user_sid", return_value=sid) as lookup:
            result = service.install_service(
                self.config, self.cfg_file, platform_name="win32", runner=FakeRunner()
            )
        lookup.assert_called_once_with()
        task = ET.fromstring(result["definition"])
        ns = {"": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        self.assertEqual(task.findtext("Triggers/LogonTrigger/UserId", namespaces=ns), sid)
        principal = task.find("Principals/Principal", ns)
        self.assertEqual(principal.findtext("UserId", namespaces=ns), sid)
        self.assertEqual(principal.findtext("LogonType", namespaces=ns), "InteractiveToken")
        self.assertEqual(principal.findtext("RunLevel", namespaces=ns), "LeastPrivilege")
        self.assertEqual(task.find("Actions", ns).get("Context"), principal.get("id"))

    def test_windows_registration_never_falls_back_to_all_users(self):
        for outcome in (OSError("private details"), ""):
            runner = FakeRunner()
            with patch.object(service, "_windows_user_sid", side_effect=[outcome]):
                with self.assertRaises(service.SchedulerError) as caught:
                    service.install_service(
                        self.config, self.cfg_file, platform_name="win32", runner=runner
                    )
            self.assertNotIn("private details", str(caught.exception))
            self.assertEqual(runner.commands, [])

    @patch.object(service, "_windows_user_sid", new=lambda: "S-1-5-21-100-200-300-1001")
    def test_windows_macos_linux_definitions_are_user_level_workspace_bound_and_bounded(self):
        win_xml = service.render_windows_task_xml(
            self.cfg_file, self.workspace, python_executable="C:/Python313/python.exe"
        )
        self.assertIn("<LogonTrigger>", win_xml)
        self.assertIn("<RunLevel>LeastPrivilege</RunLevel>", win_xml)
        self.assertIn("<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>", win_xml)
        self.assertIn("<Count>3</Count>", win_xml)
        self.assertIn("service run", win_xml)

        mac_raw = service.render_macos_plist(
            self.cfg_file, self.workspace, python_executable="/usr/bin/python3"
        )
        mac_plist = plistlib.loads(mac_raw)
        self.assertTrue(mac_plist["RunAtLoad"])
        self.assertEqual(mac_plist["KeepAlive"], {"SuccessfulExit": False})
        self.assertEqual(mac_plist["ThrottleInterval"], 60)
        self.assertEqual(mac_plist["Label"], service.service_label(self.workspace))
        self.assertIn("service", mac_plist["ProgramArguments"])

        unit = service.render_linux_systemd_unit(
            self.cfg_file, self.workspace, python_executable="/usr/bin/python3"
        )
        self.assertIn("Restart=on-failure", unit)
        self.assertIn("StartLimitBurst=3", unit)
        self.assertIn("StartLimitIntervalSec=300", unit)
        self.assertIn("WantedBy=default.target", unit)

    @patch.object(service, "_windows_user_sid", new=lambda: "S-1-5-21-100-200-300-1001")
    def test_install_status_start_stop_uninstall_preserves_user_data_on_all_platforms(self):
        sentinel = self.workspace / "state.sqlite3"
        sentinel.write_bytes(b"synthetic-user-db")

        for plat in ("win32", "darwin", "linux"):
            with self.subTest(platform=plat):
                runner = FakeRunner()
                dry = service.install_service(
                    self.config,
                    self.cfg_file,
                    dry_run=True,
                    platform_name=plat,
                    runner=runner,
                    registration_root=self.reg_root,
                )
                self.assertTrue(dry["dry_run"])
                self.assertEqual(runner.commands, [])

                installed = service.install_service(
                    self.config,
                    self.cfg_file,
                    platform_name=plat,
                    runner=runner,
                    registration_root=self.reg_root,
                )
                self.assertTrue(installed["installed"])
                self.assertEqual(installed["privileges"], "user_level_only")

                st = service.service_status(
                    self.config,
                    self.cfg_file,
                    platform_name=plat,
                    runner=runner,
                    registration_root=self.reg_root,
                )
                self.assertTrue(st["installed"])
                self.assertTrue(st["local_only_inference"])

                started = service.start_service(
                    self.config,
                    self.cfg_file,
                    platform_name=plat,
                    runner=runner,
                    registration_root=self.reg_root,
                )
                self.assertTrue(started["started"])

                stopped = service.stop_service(
                    self.config,
                    self.cfg_file,
                    platform_name=plat,
                    runner=runner,
                    registration_root=self.reg_root,
                    wait_seconds=0.0,
                )
                self.assertTrue(stopped["stop_requested"])

                removed = service.uninstall_service(
                    self.config,
                    self.cfg_file,
                    platform_name=plat,
                    runner=runner,
                    registration_root=self.reg_root,
                )
                self.assertTrue(removed["removed"])
                self.assertTrue(removed["user_data_preserved"])
                self.assertEqual(sentinel.read_bytes(), b"synthetic-user-db")
                self.assertTrue(self.cfg_file.is_file())

    def test_rotating_status_log_sanitizes_and_bounds_size(self):
        writer = service.StatusLogWriter(self.workspace, max_bytes=65536, backups=2)
        for i in range(5):
            writer.write(
                {
                    "at": f"2026-12-19T00:00:0{i}+00:00",
                    "state": "idle",
                    "monitor_id": "watch-test",
                    "completed": i,
                    "secret_token": "DO-NOT-LOG-THIS",
                    "caption_text": "PRIVATE-USER-TEXT",
                }
            )
        raw = service.log_file_path(self.workspace).read_text(encoding="utf-8")
        self.assertNotIn("DO-NOT-LOG-THIS", raw)
        self.assertNotIn("PRIVATE-USER-TEXT", raw)
        entries = service.read_logs(self.workspace, lines=10)
        self.assertEqual(len(entries), 5)
        self.assertEqual(entries[-1]["completed"], 4)

    def test_monitor_pause_resume_and_cooperative_stop_marker(self):
        events: list[str] = []
        queue_watch.pause_monitor(self.workspace)
        self.assertTrue(queue_watch.monitor_paused(self.workspace))
        # While paused, exit_when_idle exits promptly with paused_by_owner and writes status snapshot.
        final = queue_watch.watch(
            self.config,
            exit_when_idle=True,
            on_event=lambda ev: events.append(ev["state"]),
            wait=lambda _s: None,
        )
        self.assertIn("paused_by_owner", events)
        self.assertEqual(final["stop_reason"], "paused_by_owner")
        snap = queue_watch.read_monitor_status(self.workspace)
        self.assertIsNotNone(snap)
        self.assertEqual(snap["stop_reason"], "paused_by_owner")

        queue_watch.resume_monitor(self.workspace)
        self.assertFalse(queue_watch.monitor_paused(self.workspace))

        # Cooperative stop marker stops a running monitor cleanly.
        stop = queue_watch.StopRequest()
        started = threading.Event()

        def on_ev(ev):
            if ev["state"] in {"starting", "idle"}:
                started.set()

        result_box: dict = {}

        def target():
            result_box["out"] = queue_watch.watch(self.config, stop=stop, on_event=on_ev)

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        self.assertTrue(started.wait(5))
        queue_watch.request_monitor_stop(self.workspace)
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result_box["out"]["stop_reason"], "stop_requested")

    def test_tray_state_menu_notifications_and_actions(self):
        runner = FakeRunner()
        snap = tray_state.collect_status(
            self.config,
            self.cfg_file,
            platform_name="linux",
            runner=runner,
            registration_root=self.reg_root,
        )
        self.assertEqual(snap["monitor"]["state"], "stopped")
        self.assertEqual(snap["telegram"]["state"], "disabled")
        self.assertFalse(snap["notifications_enabled"])
        self.assertFalse(snap["startup"]["installed"])

        items = tray_state.menu_items(snap)
        ids = {item["id"] for item in items}
        self.assertTrue(
            {
                "status_monitor",
                "status_telegram",
                "status_queue",
                "toggle_pause",
                "toggle_monitor",
                "toggle_notifications",
                "toggle_startup",
                "quit",
            }
            <= ids
        )
        self.assertIn("AKB: Stopped", tray_state.format_tooltip(snap))

        # Notifications are suppressed when disabled.
        snap_done = {
            **snap,
            "queue": {**snap["queue"], "completed": 2, "blocked": 1},
            "notifications_enabled": False,
        }
        self.assertEqual(tray_state.detect_notifications(snap, snap_done), [])

        # Notifications fire when enabled and carry privacy-safe aggregate text only.
        snap_done_on = {**snap_done, "notifications_enabled": True}
        alerts = tray_state.detect_notifications(snap, snap_done_on)
        self.assertEqual(len(alerts), 2)
        self.assertIn("Completed 2 queued jobs", alerts[0][1])

        # Toggle pause/resume, notifications, startup, and monitor spawn.
        paused = tray_state.perform_action("toggle_pause", self.cfg_file)
        self.assertEqual(paused["action"], "pause")
        resumed = tray_state.perform_action("toggle_pause", self.cfg_file)
        self.assertEqual(resumed["action"], "resume")

        notif_on = tray_state.perform_action("toggle_notifications", self.cfg_file)
        self.assertTrue(notif_on["notifications_enabled"])
        self.assertTrue(load_config(self.cfg_file).tray.notifications)

        inst = tray_state.perform_action(
            "toggle_startup",
            self.cfg_file,
            platform_name="linux",
            runner=runner,
            registration_root=self.reg_root,
        )
        self.assertEqual(inst["action"], "install_startup")
        uninst = tray_state.perform_action(
            "toggle_startup",
            self.cfg_file,
            platform_name="linux",
            runner=runner,
            registration_root=self.reg_root,
        )
        self.assertEqual(uninst["action"], "uninstall_startup")

        spawned = []
        started = tray_state.perform_action(
            "toggle_monitor",
            self.cfg_file,
            spawner=lambda cfg_p, ws: spawned.append((cfg_p, ws)),
        )
        self.assertEqual(started["action"], "start_monitor")
        self.assertEqual(len(spawned), 1)

    def test_ordinary_cli_never_imports_tray_and_missing_pystray_reports_clean_hint(self):
        repo_src = str(Path(__file__).resolve().parents[1] / "src")
        env = dict(os.environ, PYTHONPATH=repo_src, PYTHONDONTWRITEBYTECODE="1")
        out = subprocess.check_output(
            [
                sys.executable,
                "-B",
                "-c",
                "import sys; from akb.cli import main; "
                "assert main(['permissions', 'list', '--json']) == 0; "
                "print('tray_loaded=' + str('akb.tray' in sys.modules or 'pystray' in sys.modules))",
            ],
            env=env,
            text=True,
        )
        self.assertIn("tray_loaded=False", out)

        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.dict(sys.modules, {"pystray": None}),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = tray.main(["--config", str(self.cfg_file), "--backend", "pystray"])
        self.assertEqual(code, 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("agent-knowledge-base[tray]", stderr.getvalue())

        # Headless status works via akb tray status --json and akb-tray --status --json.
        buf = io.StringIO()
        with redirect_stdout(buf):
            code2 = cli.main(["--config", str(self.cfg_file), "tray", "status", "--json"])
        self.assertEqual(code2, 0)
        self.assertIn("monitor", json.loads(buf.getvalue()))

    def test_pystray_backend_runs_with_synthetic_module(self):
        events: list[str] = []

        class FakeMenu:
            SEPARATOR = "---"

            def __init__(self, *items):
                self.items = items

        class FakeMenuItem:
            def __init__(self, text, action, **kwargs):
                self.text = text
                self.action = action
                self.kwargs = kwargs

        class FakeIcon:
            def __init__(self, name, image, title):
                self.name = name
                self.icon = image
                self.title = title
                self.menu = None
                self.visible = False

            def update_menu(self):
                events.append("update_menu")

            def notify(self, msg, title):
                events.append(f"notify:{title}:{msg}")

            def stop(self):
                events.append("stop")

            def run(self, setup=None):
                if setup:
                    setup(self)
                # Invoke Quit item to exit cleanly.
                quit_item = self.menu.items[-1]
                quit_item.action(self, quit_item)

        fake_pystray = types.SimpleNamespace(Icon=FakeIcon, Menu=FakeMenu, MenuItem=FakeMenuItem)

        class FakeImage:
            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                pass

            def convert(self, mode):
                events.append(mode)
                return "fake-img"

        def open_icon(path):
            self.assertEqual(path.name, "stopped.ico")
            self.assertTrue(path.is_file())
            return FakeImage()

        fake_image = types.SimpleNamespace(open=open_icon)
        with patch("akb.tray.load_pystray", return_value=(fake_pystray, fake_image)):
            code = tray.run_pystray(self.cfg_file)
        self.assertEqual(code, 0)
        self.assertIn("stop", events)
        self.assertIn("RGBA", events)

    def test_agents_cannot_control_login_service_or_edit_sensitive_service_settings(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            cli.main(
                [
                    "--config",
                    str(self.cfg_file),
                    "permissions",
                    "profile",
                    "knowledge-editor",
                    "--yes",
                ]
            )
            cli.main(
                ["--config", str(self.cfg_file), "permissions", "grant", "config.write", "--yes"]
            )
        gateway, _ = open_agent(self.cfg_file, environ={})
        self.addCleanup(gateway.close)

        for op_name in (
            "service.install",
            "service.uninstall",
            "service.control",
            "setup.configure",
        ):
            err, _, failed = dispatch_tool(gateway, op_name, {})
            self.assertTrue(failed)
            self.assertEqual(err["error"]["code"], "unknown_operation")

        err2, _, failed2 = dispatch_tool(
            gateway, "akb_update_config", {"updates": {"service.write_note": True}}
        )
        self.assertTrue(failed2)
        self.assertEqual(err2["error"]["code"], "sensitive_configuration")

    @unittest.skipUnless(sys.platform == "win32", "Windows native Win32 tray check")
    def test_windows_native_tray_window_and_icon_lifecycle(self):
        code = tray.run_windows_tray(self.cfg_file, _auto_quit_ms=100)
        self.assertEqual(code, 0)

    def test_unattended_external_opt_in_daily_limit_revocation_and_tray_display(self):
        # Configure fully_external cloud mode (openai-api) with unattended OFF by default.
        self.cfg_file.write_text(
            f'[paths]\nworkspace = "{self.workspace.as_posix()}"\n'
            "[intelligence]\nvision = false\n"
            "[providers]\n"
            'default = "openai-api"\n'
            'synthesis = "openai-api"\n'
            "allow_external = true\n"
            'allowed_external = ["openai-api"]\n'
            "allow_external_images = false\n"
            "allow_unattended_external = false\n"
            "unattended_max_requests_per_day = 3\n"
            "[tray]\nnotifications = true\n",
            encoding="utf-8",
        )
        with patch.dict(os.environ, {"OPENAI_API_KEY": "synthetic-key-only"}):
            cfg_off = load_config(self.cfg_file)
            with database(cfg_off.database) as conn:
                submitted = inbox.submit_text(
                    conn,
                    cfg_off,
                    "Synthetic cloud note on caching patterns.",
                    title="Cloud Note 1",
                )
            job1 = submitted["job"]["id"]

            # Default off: monitor stays manual_external_only and blocks unattended dispatch.
            st_off = service.service_status(
                cfg_off,
                self.cfg_file,
                platform_name="linux",
                runner=FakeRunner(),
                registration_root=self.reg_root,
            )
            self.assertTrue(st_off["local_only_inference"])
            self.assertFalse(st_off["unattended_external"]["enabled"])
            self.assertIn("not a guaranteed", st_off["unattended_external"]["notice"])

            snap_off = tray_state.collect_status(
                cfg_off,
                self.cfg_file,
                platform_name="linux",
                runner=FakeRunner(),
                registration_root=self.reg_root,
            )
            labels_off = [
                item["label"] for item in tray_state.menu_items(snap_off) if "label" in item
            ]
            self.assertTrue(any("Local-only monitor" in label for label in labels_off))

            # Enable explicit owner opt-in for bounded unattended external processing.
            self.cfg_file.write_text(
                self.cfg_file.read_text(encoding="utf-8").replace(
                    "allow_unattended_external = false",
                    "allow_unattended_external = true",
                ),
                encoding="utf-8",
            )
            cfg_on = load_config(self.cfg_file)
            with database(cfg_on.database, readonly=True) as conn:
                auth, budget = scheduler.build_unattended_workload_auth(conn, cfg_on)
            self.assertIsNotNone(auth)
            self.assertFalse(auth.allow_images)
            self.assertEqual(budget["requests_remaining_today"], 3)

            # Run unattended monitor with a mocked external client: job1 completes automatically!
            class _ExternalFakeClient(_FakeClient):
                def __init__(self, responses):
                    super().__init__(responses)
                    self.before_dispatch = None
                    self.after_dispatch = None
                    self.provenance_history = [{"provider": "openai-api", "model": "gpt-4o-mini"}]
                    self.last_provenance = self.provenance_history[-1]

                def selected_for(self, operation: str) -> str:
                    return "openai-api"

                def model_for(self, operation: str, *, vision: bool = False) -> str:
                    return "gpt-4o-mini"

                def chat(self, *args, **kwargs) -> dict:
                    is_insight = len(args) > 2 and args[2] == INSIGHT_SCHEMA
                    op = kwargs.get("operation", "synthesis")
                    if not is_insight and self.before_dispatch is not None:
                        self.before_dispatch("openai-api", op, "gpt-4o-mini", False)
                    try:
                        out = super().chat(*args, **kwargs)
                    except BaseException as exc:
                        if not is_insight and self.after_dispatch is not None:
                            self.after_dispatch("openai-api", op, "gpt-4o-mini", False, exc)
                        raise
                    if not is_insight and self.after_dispatch is not None:
                        self.after_dispatch("openai-api", op, "gpt-4o-mini", False, None)
                    return out

            fake_client = _ExternalFakeClient(
                [_synthesis_reply("Synthetic cloud note on caching patterns.")]
            )
            result = queue_watch.watch(
                cfg_on,
                exit_when_idle=True,
                client_factory=lambda _cfg, _auth: fake_client,
                wait=lambda _s: None,
            )
            self.assertEqual(result["authorization"], "bounded_unattended_external")
            self.assertEqual(result["completed"], 1)

            # Service status & tray show remaining allowance (1/3) after extraction + insight dispatches.
            st_after = service.service_status(
                cfg_on,
                self.cfg_file,
                platform_name="linux",
                runner=FakeRunner(),
                registration_root=self.reg_root,
            )
            self.assertFalse(st_after["local_only_inference"])
            self.assertTrue(st_after["unattended_external"]["enabled"])
            self.assertEqual(st_after["unattended_external"]["requests_used_today"], 2)
            self.assertEqual(st_after["unattended_external"]["requests_remaining_today"], 1)

            snap_after = tray_state.collect_status(
                cfg_on,
                self.cfg_file,
                platform_name="linux",
                runner=FakeRunner(),
                registration_root=self.reg_root,
            )
            labels_after = [
                item["label"] for item in tray_state.menu_items(snap_after) if "label" in item
            ]
            self.assertTrue(any("1/3 reqs left" in label for label in labels_after))
            self.assertIn("Ext AI: 1/3", tray_state.format_tooltip(snap_after))

            # Exhaust the daily request allowance -> next job defers with deferred_budget.
            with database(cfg_on.database) as conn:
                with conn:
                    conn.execute(
                        """INSERT INTO job_dispatch_markers (
                            id, job_id, attempt_id, operation, provider_id, model_id,
                            status, quota_uncertain, created_at, updated_at
                        ) VALUES ('disp-cap-2', ?, 'att-cap', 'synthesis', 'openai-api', 'gpt-4o-mini',
                            'persisted', 0, ?, ?)""",
                        (job1, now(), now()),
                    )
                inbox.submit_text(
                    conn, cfg_on, "Second synthetic cloud note.", title="Cloud Note 2"
                )
            plan = queue_watch.inspect_queue(
                cfg_on,
                queue_watch.ResourceObserver(),
                instant=queue_watch.datetime.now(queue_watch.timezone.utc),
                no_download=True,
                write_note=False,
            )
            self.assertEqual(plan["selected"], [])
            self.assertEqual(plan["skipped"][0]["decision"], "deferred_budget")
            self.assertEqual(
                plan["skipped"][0]["reason_code"], "unattended_daily_request_limit_reached"
            )
            self.assertEqual(queue_watch._waiting_state(plan), "waiting_for_daily_budget")

            snap_capped = tray_state.collect_status(
                cfg_on,
                self.cfg_file,
                platform_name="linux",
                runner=FakeRunner(),
                registration_root=self.reg_root,
            )
            alerts = tray_state.detect_notifications(snap_after, snap_capped)
            self.assertTrue(any("Request Allowance" in title for title, _ in alerts))

            # Owner can revoke unattended external processing at any time with immediate effect.
            with redirect_stdout(io.StringIO()):
                cli.main(
                    [
                        "--config",
                        str(self.cfg_file),
                        "config",
                        "set",
                        "providers.allow_unattended_external",
                        "false",
                    ]
                )
            cfg_revoked = load_config(self.cfg_file)
            st_revoked = service.service_status(
                cfg_revoked,
                self.cfg_file,
                platform_name="linux",
                runner=FakeRunner(),
                registration_root=self.reg_root,
            )
            self.assertTrue(st_revoked["local_only_inference"])
            self.assertFalse(st_revoked["unattended_external"]["enabled"])
            plan_revoked = queue_watch.inspect_queue(
                cfg_revoked,
                queue_watch.ResourceObserver(),
                instant=queue_watch.datetime.now(queue_watch.timezone.utc),
                no_download=True,
                write_note=False,
            )
            self.assertEqual(plan_revoked["selected"], [])
            self.assertEqual(
                plan_revoked["skipped"][0]["reason_code"],
                "authorization_required",
            )

            # Experimental CLIs stay permanently excluded even when unattended external is enabled.
            self.cfg_file.write_text(
                f'[paths]\nworkspace = "{self.workspace.as_posix()}"\n'
                "[providers]\n"
                'default = "codex-cli"\n'
                "allow_external = true\n"
                'allowed_external = ["codex-cli"]\n'
                "allow_unattended_external = true\n",
                encoding="utf-8",
            )
            cfg_exp = load_config(self.cfg_file)
            with database(cfg_exp.database, readonly=True) as conn:
                exp_auth, exp_budget = scheduler.build_unattended_workload_auth(conn, cfg_exp)
            self.assertIsNone(exp_auth)
            self.assertFalse(exp_budget["enabled"])
            self.assertEqual(exp_budget["allowed_providers"], [])

            # Agents cannot enable or modify unattended external settings.
            buf = io.StringIO()
            with redirect_stdout(buf):
                cli.main(
                    [
                        "--config",
                        str(self.cfg_file),
                        "permissions",
                        "profile",
                        "knowledge-editor",
                        "--yes",
                    ]
                )
                cli.main(
                    [
                        "--config",
                        str(self.cfg_file),
                        "permissions",
                        "grant",
                        "config.write",
                        "--yes",
                    ]
                )
            gateway, _ = open_agent(self.cfg_file, environ={})
            self.addCleanup(gateway.close)
            err, _, failed = dispatch_tool(
                gateway,
                "akb_update_config",
                {"updates": {"providers.allow_unattended_external": True}},
            )
            self.assertTrue(failed)
            self.assertEqual(err["error"]["code"], "sensitive_configuration")

    def test_unattended_external_authorization_and_daily_cap_enforced_at_dispatch_time(self):
        """Even with a pre-minted WorkloadAuthorization, revocation and daily caps block at dispatch time."""
        from akb import inbox, queue_worker, scheduler
        from akb.intelligence.providers import provider_readiness
        from akb.storage import database, now

        self.cfg_file.write_text(
            f'[paths]\nworkspace = "{self.workspace.as_posix()}"\n'
            "[providers]\n"
            'default = "openai-api"\n'
            "allow_external = true\n"
            'allowed_external = ["openai-api"]\n'
            "allow_unattended_external = true\n"
            "unattended_max_requests_per_day = 2\n",
            encoding="utf-8",
        )
        cfg = load_config(self.cfg_file)
        with database(cfg.database) as conn:
            job_cap = inbox.submit_text(
                conn, cfg, "Synthetic note testing dispatch-time daily cap.", title="Cap Note"
            )["job"]["id"]
            job_rev = inbox.submit_text(
                conn, cfg, "Synthetic note testing dispatch-time revocation.", title="Revoke Note"
            )["job"]["id"]
            auth_cap, _ = scheduler.build_unattended_workload_auth(conn, cfg)
            auth_rev, _ = scheduler.build_unattended_workload_auth(conn, cfg)
            self.assertIsNotNone(auth_cap)
            self.assertIsNotNone(auth_rev)
            # Simulate concurrent external dispatches exhausting the daily allowance AFTER auth was minted.
            with conn:
                for idx in range(2):
                    conn.execute(
                        """INSERT INTO job_dispatch_markers (
                            id, job_id, attempt_id, operation, provider_id, model_id,
                            status, quota_uncertain, created_at, updated_at
                        ) VALUES (?, ?, 'att-conc', 'synthesis', 'openai-api', 'gpt-4o-mini',
                            'persisted', 0, ?, ?)""",
                        (f"disp-conc-{idx}", job_cap, now(), now()),
                    )

        real_readiness = provider_readiness

        def fake_readiness(c, pid, **kw):
            if pid == "openai-api":
                return {
                    "provider": "openai-api",
                    "available": True,
                    "status": "ready",
                    "support_tier": "official_api",
                    "installed_version": "api",
                }
            return real_readiness(c, pid, **kw)

        provider_calls: list[str] = []

        class _CountingExternalClient(_FakeClient):
            def __init__(self, responses):
                super().__init__(responses)
                self.before_dispatch = None
                self.after_dispatch = None

            def selected_for(self, operation="default"):
                return "openai-api"

            def model_for(self, operation="default", *, vision=False):
                return "gpt-4o-mini"

            def chat(self, *args, **kwargs):
                op = kwargs.get("operation", "synthesis")
                if self.before_dispatch is not None:
                    self.before_dispatch("openai-api", op, "gpt-4o-mini", False)
                provider_calls.append(op)
                return super().chat(*args, **kwargs)

        with (
            patch.object(scheduler, "provider_readiness", side_effect=fake_readiness),
            patch.object(
                queue_worker,
                "_check_execution_authorization",
                return_value=(True, "", "", []),
            ),
        ):
            # 1. Dispatch-time daily request allowance enforcement (zero provider calls made).
            res_cap = queue_worker.run_queue(
                cfg,
                job_id=job_cap,
                workload_auth=auth_cap,
                no_download=True,
                write_note=False,
                unattended=True,
                config_file=self.cfg_file,
                client_factory=lambda _c, _a: _CountingExternalClient(
                    [_synthesis_reply("Should never execute.")]
                ),
            )
            self.assertEqual(provider_calls, [])
            self.assertEqual(res_cap["results"][0]["job"]["state"], "retry_wait")
            self.assertEqual(
                res_cap["results"][0]["error_code"],
                "unattended_daily_request_limit_reached",
            )

            # 2. Dispatch-time live config revocation (owner disables allow_unattended_external after auth minted).
            self.cfg_file.write_text(
                f'[paths]\nworkspace = "{self.workspace.as_posix()}"\n'
                "[providers]\n"
                'default = "openai-api"\n'
                "allow_external = true\n"
                'allowed_external = ["openai-api"]\n'
                "allow_unattended_external = false\n"
                "unattended_max_requests_per_day = 50\n",
                encoding="utf-8",
            )
            res_rev = queue_worker.run_queue(
                cfg,
                job_id=job_rev,
                workload_auth=auth_rev,
                no_download=True,
                write_note=False,
                unattended=True,
                config_file=self.cfg_file,
                client_factory=lambda _c, _a: _CountingExternalClient(
                    [_synthesis_reply("Should never execute after revocation.")]
                ),
            )
            self.assertEqual(provider_calls, [])
            self.assertEqual(res_rev["results"][0]["job"]["state"], "blocked")
            self.assertEqual(
                res_rev["results"][0]["job"]["blocked_reason"], "authorization_required"
            )


if __name__ == "__main__":
    unittest.main()
