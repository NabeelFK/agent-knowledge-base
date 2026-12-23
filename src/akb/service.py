"""Optional owner-controlled user-login startup service built on the Phase 8.4 queue monitor."""

from __future__ import annotations

import hashlib
import json
import os
import plistlib
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
import xml.sax.saxutils as xml_escape
from collections.abc import Callable
from pathlib import Path
from typing import Any

from akb import connectivity, queue_watch, scheduler
from akb.config import Config, config_path, load_config
from akb.errors import AKBError, RequestError
from akb.paths import managed_child
from akb.process_control import no_console_options
from akb.storage import database

SUPPORTED_PLATFORMS = ("win32", "darwin", "linux")


def normalize_platform(platform_name: str | None = None) -> str:
    raw = (platform_name or sys.platform).lower()
    if raw.startswith("linux"):
        return "linux"
    if raw == "darwin":
        return "darwin"
    if raw == "win32":
        return "win32"
    return raw


def service_id(workspace: Path) -> str:
    """Stable workspace-bound service identifier."""
    digest = hashlib.sha256(str(workspace.expanduser().resolve()).encode("utf-8")).hexdigest()[:12]
    return f"akb-monitor-{digest}"


def service_label(workspace: Path) -> str:
    return f"io.akb.{service_id(workspace)}"


def windows_task_name(workspace: Path) -> str:
    return f"\\AKB\\{service_id(workspace)}"


def log_directory(workspace: Path) -> Path:
    return managed_child(workspace, "logs")


def log_file_path(workspace: Path) -> Path:
    return managed_child(log_directory(workspace), "monitor.log")


def sanitize_event(event: dict[str, Any]) -> dict[str, Any]:
    """Keep only privacy-safe aggregate status fields for rotating service logs."""
    tg = event.get("telegram") if isinstance(event.get("telegram"), dict) else {}
    return {
        "at": event.get("at", ""),
        "state": event.get("state", ""),
        "monitor_id": event.get("monitor_id", ""),
        "attempted": int(event.get("attempted", 0)),
        "completed": int(event.get("completed", 0)),
        "failed": int(event.get("failed", 0)),
        "canceled": int(event.get("canceled", 0)),
        "blocked": int(event.get("blocked", 0)),
        "deferred": int(event.get("deferred", 0)),
        "stage": event.get("stage", ""),
        "stop_reason": event.get("stop_reason", ""),
        "reason_codes": list(event.get("reason_codes", []))
        if isinstance(event.get("reason_codes"), list)
        else [],
        "telegram_reason_code": tg.get("reason_code", ""),
    }


class StatusLogWriter:
    """Bounded, privacy-safe rotating JSONL logger for background monitor status events."""

    def __init__(self, workspace: Path, *, max_bytes: int = 1024 * 1024, backups: int = 3) -> None:
        self.workspace = workspace.expanduser().resolve()
        self.max_bytes = max(65536, int(max_bytes))
        self.backups = max(1, int(backups))
        self.directory = log_directory(self.workspace)
        self.path = log_file_path(self.workspace)

    def write(self, event: dict[str, Any]) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        line = json.dumps(sanitize_event(event), ensure_ascii=True, separators=(",", ":")) + "\n"
        encoded = line.encode("utf-8")
        if self.path.exists() and self.path.stat().st_size + len(encoded) > self.max_bytes:
            self._rotate()
        with self.path.open("ab") as handle:
            handle.write(encoded)

    def _rotate(self) -> None:
        for index in range(self.backups - 1, 0, -1):
            src = self.directory / f"monitor.log.{index}"
            dst = self.directory / f"monitor.log.{index + 1}"
            if src.is_file():
                os.replace(src, dst)
        if self.path.is_file():
            os.replace(self.path, self.directory / "monitor.log.1")


def read_logs(workspace: Path, *, lines: int = 50) -> list[dict[str, Any]]:
    """Read the last N sanitized status log records for this workspace."""
    path = log_file_path(workspace)
    if not path.is_file():
        return []
    count = max(1, min(int(lines), 500))
    raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    entries: list[dict[str, Any]] = []
    for line in raw_lines[-count:]:
        try:
            parsed = json.loads(line)
            if isinstance(parsed, dict):
                entries.append(parsed)
        except ValueError:
            continue
    return entries


def service_command_argv(
    config_file: Path,
    workspace: Path,
    *,
    python_executable: str | None = None,
) -> list[str]:
    exe = python_executable or sys.executable
    return [
        exe,
        "-m",
        "akb",
        "--config",
        str(config_file.expanduser().resolve()),
        "--workspace",
        str(workspace.expanduser().resolve()),
        "service",
        "run",
    ]


def _windows_user_sid() -> str:
    """Read TokenUser from the registering process, including for domain accounts."""
    import ctypes
    from ctypes import wintypes

    api = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    query = api.GetTokenInformation
    query.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    convert = api.ConvertSidToStringSidW
    convert.argtypes = [wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR)]
    kernel.LocalFree.argtypes = [wintypes.LPVOID]
    kernel.LocalFree.restype = wintypes.LPVOID
    token = wintypes.HANDLE(-4)  # GetCurrentProcessToken pseudo-handle, never closed.
    token_user = 1
    size = wintypes.DWORD()
    query(token, token_user, None, 0, ctypes.byref(size))
    if not size.value:
        raise ctypes.WinError(ctypes.get_last_error())
    buf = ctypes.create_string_buffer(size.value)
    if not query(token, token_user, buf, size.value, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    # TOKEN_USER starts with SID_AND_ATTRIBUTES.Sid, valid while buf is alive.
    sid = wintypes.LPVOID.from_buffer(buf)
    text = wintypes.LPWSTR()
    if not convert(sid, ctypes.byref(text)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return text.value
    finally:
        kernel.LocalFree(text)


def render_windows_task_xml(
    config_file: Path,
    workspace: Path,
    *,
    python_executable: str | None = None,
) -> str:
    """Render a least-privilege user-level Windows Task Scheduler XML definition."""
    try:
        user_sid = _windows_user_sid()
    except OSError:
        raise SchedulerError(
            "Could not identify the Windows account. Retry from your own signed-in session."
        ) from None
    if not user_sid:
        raise SchedulerError("A Windows user SID is required for sign-in startup.")
    if python_executable is None and sys.platform == "win32":
        console_python = Path(sys.executable)
        windowless_python = console_python.with_name("pythonw.exe")
        if console_python.name.lower() == "python.exe" and windowless_python.is_file():
            python_executable = str(windowless_python)
    argv = service_command_argv(config_file, workspace, python_executable=python_executable)
    exe = xml_escape.escape(argv[0])
    args = xml_escape.escape(subprocess.list2cmdline(argv[1:]))
    cwd = xml_escape.escape(str(config_file.expanduser().resolve().parent))
    desc = xml_escape.escape(
        f"Agent Knowledge Base user-login local monitor for workspace {service_id(workspace)}"
    )
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>{desc}</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{user_sid}</UserId>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{user_sid}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>true</Hidden>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <RestartOnFailure>
      <Interval>PT2M</Interval>
      <Count>3</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{exe}</Command>
      <Arguments>{args}</Arguments>
      <WorkingDirectory>{cwd}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def render_macos_plist(
    config_file: Path,
    workspace: Path,
    *,
    python_executable: str | None = None,
) -> bytes:
    """Render a user-level macOS LaunchAgent plist bound to this workspace."""
    argv = service_command_argv(config_file, workspace, python_executable=python_executable)
    logs = log_directory(workspace.expanduser().resolve())
    payload = {
        "Label": service_label(workspace),
        "ProgramArguments": argv,
        "WorkingDirectory": str(config_file.expanduser().resolve().parent),
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 60,
        "ExitTimeOut": 30,
        "ProcessType": "Background",
        "StandardOutPath": str(logs / "launchd.stdout.log"),
        "StandardErrorPath": str(logs / "launchd.stderr.log"),
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


def render_linux_systemd_unit(
    config_file: Path,
    workspace: Path,
    *,
    python_executable: str | None = None,
) -> str:
    """Render a user-level Linux systemd service unit with bounded restart limits."""
    argv = service_command_argv(config_file, workspace, python_executable=python_executable)
    exec_start = " ".join(shlex.quote(part) for part in argv)
    cwd = str(config_file.expanduser().resolve().parent)
    sid = service_id(workspace)
    return (
        "[Unit]\n"
        f"Description=Agent Knowledge Base local monitor ({sid})\n"
        "After=default.target\n"
        "StartLimitIntervalSec=300\n"
        "StartLimitBurst=3\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"WorkingDirectory={cwd}\n"
        f"ExecStart={exec_start}\n"
        "Restart=on-failure\n"
        "RestartSec=30\n"
        "TimeoutStopSec=30\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def registration_path(
    workspace: Path,
    *,
    platform_name: str | None = None,
    registration_root: Path | None = None,
) -> Path | None:
    plat = normalize_platform(platform_name)
    if plat == "darwin":
        base = registration_root or (Path.home() / "Library" / "LaunchAgents")
        return base / f"{service_label(workspace)}.plist"
    if plat == "linux":
        base = registration_root or (Path.home() / ".config" / "systemd" / "user")
        return base / f"{service_id(workspace)}.service"
    return None


def _default_runner(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=False,
        **no_console_options(),
    )


def manual_alternatives(config_file: Path, workspace: Path) -> dict[str, str]:
    """Document direct foreground and OS-manual alternatives when not using auto-registration."""
    cfg = str(config_file.expanduser().resolve())
    ws = str(workspace.expanduser().resolve())
    return {
        "foreground_monitor": f'akb --config "{cfg}" --workspace "{ws}" queue watch',
        "manual_batch": f'akb --config "{cfg}" --workspace "{ws}" queue run --limit 5',
        "windows_manual": "Create a user-level Task Scheduler logon task running 'akb service run'.",
        "macos_manual": "Place the LaunchAgent plist in ~/Library/LaunchAgents and run launchctl bootstrap.",
        "linux_manual": "Place the unit file in ~/.config/systemd/user and run systemctl --user enable --now.",
    }


def service_status(
    config: Config,
    config_file: Path,
    *,
    platform_name: str | None = None,
    runner: Callable[[list[str]], subprocess.CompletedProcess] = _default_runner,
    registration_root: Path | None = None,
    check_startup: bool = True,
) -> dict[str, Any]:
    """Inspect user-login registration and live monitor status without mutating OS state."""
    plat = normalize_platform(platform_name)
    workspace = config.workspace.expanduser().resolve()
    sid = service_id(workspace)
    mon = queue_watch.monitor_health(workspace)
    paused = queue_watch.monitor_paused(workspace)
    snapshot = queue_watch.read_monitor_status(workspace)
    installed = False
    reg_target = ""

    if not check_startup:
        installed = None
    elif plat == "win32":
        reg_target = windows_task_name(workspace)
        try:
            proc = runner(["schtasks", "/Query", "/TN", reg_target])
            installed = proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            installed = False
    elif plat == "darwin":
        path = registration_path(workspace, platform_name=plat, registration_root=registration_root)
        reg_target = str(path)
        installed = bool(path and path.is_file())
    elif plat == "linux":
        path = registration_path(workspace, platform_name=plat, registration_root=registration_root)
        reg_target = str(path)
        installed = bool(path and path.is_file())

    try:
        with database(config.database, readonly=True, timeout=0.25) as conn:
            unattended_external = scheduler.unattended_external_budget(conn, config)
    except (AKBError, OSError, sqlite3.Error):
        unattended_external = scheduler.unattended_external_budget(None, config)

    return {
        "service_id": sid,
        "platform": plat,
        "supported": plat in SUPPORTED_PLATFORMS,
        "installed": installed,
        "registration_target": reg_target,
        "workspace": str(workspace),
        "config_file": str(config_file.expanduser().resolve()),
        "running": mon["active"],
        "paused": paused,
        "state": (
            "paused" if mon["active"] and paused else ("running" if mon["active"] else "stopped")
        ),
        "responding": mon["responding"],
        "last_report_at": mon["last_report_at"],
        "active_stage": mon["stage"],
        "waiting_for_network": mon["waiting_for_network"],
        "telegram_connection": connectivity.describe(workspace, active=mon["active"])
        if config.telegram_enabled
        else None,
        "last_snapshot": snapshot,
        "log_file": str(log_file_path(workspace)),
        "local_only_inference": not unattended_external["enabled"],
        "unattended_external": unattended_external,
        "automatic_download": config.automatic_download,
        "write_note": bool(config.service.write_note and config.vault is not None),
        "manual_alternatives": manual_alternatives(config_file, workspace),
    }


class SchedulerError(RequestError):
    """Safe to display without exposing process output or arguments."""

    def __init__(self, message):
        super().__init__(message, "service_operation_failed")


def _register_task(runner, target, xml_path):
    try:
        proc = runner(["schtasks", "/Create", "/TN", target, "/XML", str(xml_path), "/F"])
    except subprocess.TimeoutExpired:
        raise SchedulerError(
            "Task Scheduler timed out. Check whether the task was created before retrying."
        ) from None
    except OSError as error:
        raise SchedulerError(
            f"Cannot start schtasks (OS error {error.errno}). Check Windows task permissions and availability."
        ) from None
    if proc.returncode:
        details = f"{proc.stderr} {proc.stdout}".casefold()
        if "access is denied" in details or "0x80070005" in details or proc.returncode == 5:
            reason = "Access denied. Ask your administrator to check task creation policy."
        elif "xml" in details:
            reason = "Task XML rejected. Check Task Scheduler history and report the error to AKB."
        elif "service" in details or "0x80041315" in details:
            reason = "Check that the Windows Task Scheduler service is running."
        else:
            reason = "Check Task Scheduler history or choose manual startup."
        raise SchedulerError(
            f"Task Scheduler registration failed (exit {proc.returncode}). {reason}"
        )


def install_service(
    config: Config,
    config_file: Path,
    *,
    dry_run: bool = False,
    platform_name: str | None = None,
    runner: Callable[[list[str]], subprocess.CompletedProcess] = _default_runner,
    registration_root: Path | None = None,
    python_executable: str | None = None,
) -> dict[str, Any]:
    """Register the workspace-bound user-level login startup service (never requires admin)."""
    plat = normalize_platform(platform_name)
    if plat not in SUPPORTED_PLATFORMS:
        raise RequestError(
            f"Automatic login startup is not supported on platform '{plat}'. "
            "Use 'akb queue watch' manually instead.",
            "unsupported_platform",
        )
    workspace = config.workspace.expanduser().resolve()
    resolved_cfg = config_file.expanduser().resolve()
    sid = service_id(workspace)

    if plat == "win32":
        definition = render_windows_task_xml(
            resolved_cfg, workspace, python_executable=python_executable
        )
        target = windows_task_name(workspace)
        if not dry_run:
            workspace.mkdir(parents=True, exist_ok=True)
            log_directory(workspace).mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-16",
                suffix=".xml",
                prefix="akb-task-",
                delete=False,
            ) as tmp:
                tmp.write(definition)
                xml_path = Path(tmp.name)
            try:
                _register_task(runner, target, xml_path)
            finally:
                xml_path.unlink(missing_ok=True)
    elif plat == "darwin":
        definition_bytes = render_macos_plist(
            resolved_cfg, workspace, python_executable=python_executable
        )
        definition = definition_bytes.decode("utf-8")
        path = registration_path(workspace, platform_name=plat, registration_root=registration_root)
        assert path is not None
        target = str(path)
        if not dry_run:
            workspace.mkdir(parents=True, exist_ok=True)
            log_directory(workspace).mkdir(parents=True, exist_ok=True)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(definition_bytes)
            uid = getattr(os, "getuid", lambda: 0)()
            runner(["launchctl", "bootout", f"gui/{uid}", str(path)])
            proc = runner(["launchctl", "bootstrap", f"gui/{uid}", str(path)])
            if proc.returncode != 0:
                raise RequestError(
                    f"LaunchAgent bootstrap failed: {proc.stderr.strip() or proc.stdout.strip()}",
                    "service_operation_failed",
                )
    else:
        definition = render_linux_systemd_unit(
            resolved_cfg, workspace, python_executable=python_executable
        )
        path = registration_path(workspace, platform_name=plat, registration_root=registration_root)
        assert path is not None
        target = str(path)
        if not dry_run:
            workspace.mkdir(parents=True, exist_ok=True)
            log_directory(workspace).mkdir(parents=True, exist_ok=True)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(definition, encoding="utf-8", newline="\n")
            runner(["systemctl", "--user", "daemon-reload"])
            proc = runner(["systemctl", "--user", "enable", f"{sid}.service"])
            if proc.returncode != 0:
                raise RequestError(
                    f"systemd user service enable failed: {proc.stderr.strip() or proc.stdout.strip()}",
                    "service_operation_failed",
                )

    return {
        "service_id": sid,
        "platform": plat,
        "installed": not dry_run,
        "dry_run": dry_run,
        "registration_target": target,
        "definition": definition,
        "local_only_inference": True,
        "privileges": "user_level_only",
        "restarts": "bounded",
    }


def uninstall_service(
    config: Config,
    config_file: Path,
    *,
    dry_run: bool = False,
    platform_name: str | None = None,
    runner: Callable[[list[str]], subprocess.CompletedProcess] = _default_runner,
    registration_root: Path | None = None,
) -> dict[str, Any]:
    """Remove only user-login registration; keep all knowledge, database, config, and vault files."""
    plat = normalize_platform(platform_name)
    workspace = config.workspace.expanduser().resolve()
    sid = service_id(workspace)
    removed = False
    target = ""

    if not dry_run and queue_watch.monitor_status(workspace)["active"]:
        queue_watch.request_monitor_stop(workspace)

    if plat == "win32":
        target = windows_task_name(workspace)
        if not dry_run:
            proc = runner(["schtasks", "/Delete", "/TN", target, "/F"])
            removed = proc.returncode == 0
    elif plat == "darwin":
        path = registration_path(workspace, platform_name=plat, registration_root=registration_root)
        assert path is not None
        target = str(path)
        if not dry_run and path.is_file():
            uid = getattr(os, "getuid", lambda: 0)()
            runner(["launchctl", "bootout", f"gui/{uid}", str(path)])
            path.unlink(missing_ok=True)
            removed = True
    elif plat == "linux":
        path = registration_path(workspace, platform_name=plat, registration_root=registration_root)
        assert path is not None
        target = str(path)
        if not dry_run:
            runner(["systemctl", "--user", "disable", "--now", f"{sid}.service"])
            if path.is_file():
                path.unlink(missing_ok=True)
                removed = True
            runner(["systemctl", "--user", "daemon-reload"])

    return {
        "service_id": sid,
        "platform": plat,
        "dry_run": dry_run,
        "removed": removed,
        "registration_target": target,
        "user_data_preserved": True,
    }


def start_service(
    config: Config,
    config_file: Path,
    *,
    platform_name: str | None = None,
    runner: Callable[[list[str]], subprocess.CompletedProcess] = _default_runner,
    registration_root: Path | None = None,
) -> dict[str, Any]:
    """Start the registered user-level service (or fail cleanly if not installed)."""
    status = service_status(
        config,
        config_file,
        platform_name=platform_name,
        runner=runner,
        registration_root=registration_root,
    )
    if not status["installed"]:
        raise RequestError(
            "Login service is not installed for this workspace. Run 'akb service install' first, "
            "or use 'akb queue watch' for a foreground monitor.",
            "service_not_installed",
        )
    plat = status["platform"]
    sid = status["service_id"]
    if plat == "win32":
        if status["running"]:
            return {"service_id": sid, "started": False, "platform": plat}
        proc = runner(["schtasks", "/Run", "/TN", status["registration_target"]])
    elif plat == "darwin":
        uid = getattr(os, "getuid", lambda: 0)()
        proc = runner(
            ["launchctl", "kickstart", "-k", f"gui/{uid}/{service_label(config.workspace)}"]
        )
    else:
        proc = runner(["systemctl", "--user", "start", f"{sid}.service"])
    if proc.returncode != 0:
        raise RequestError(
            f"Could not start service: {proc.stderr.strip() or proc.stdout.strip()}",
            "service_operation_failed",
        )
    return {"service_id": sid, "started": True, "platform": plat}


def stop_service(
    config: Config,
    config_file: Path,
    *,
    platform_name: str | None = None,
    runner: Callable[[list[str]], subprocess.CompletedProcess] = _default_runner,
    registration_root: Path | None = None,
    wait_seconds: float = 3.0,
) -> dict[str, Any]:
    """Request graceful stop via workspace stop marker, then notify the OS service manager."""
    plat = normalize_platform(platform_name)
    workspace = config.workspace.expanduser().resolve()
    sid = service_id(workspace)
    queue_watch.request_monitor_stop(workspace)
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while time.monotonic() < deadline and queue_watch.monitor_status(workspace)["active"]:
        time.sleep(0.2)
    if plat == "win32":
        runner(["schtasks", "/End", "/TN", windows_task_name(workspace)])
    elif plat == "darwin":
        path = registration_path(workspace, platform_name=plat, registration_root=registration_root)
        if path and path.is_file():
            uid = getattr(os, "getuid", lambda: 0)()
            runner(["launchctl", "kill", "SIGTERM", f"gui/{uid}/{service_label(workspace)}"])
    elif plat == "linux":
        runner(["systemctl", "--user", "stop", f"{sid}.service"])
    return {
        "service_id": sid,
        "stopped": not queue_watch.monitor_status(workspace)["active"],
        "stop_requested": True,
        "platform": plat,
    }


def restart_service(
    config: Config,
    config_file: Path,
    *,
    platform_name: str | None = None,
    runner: Callable[[list[str]], subprocess.CompletedProcess] = _default_runner,
    registration_root: Path | None = None,
) -> dict[str, Any]:
    stop_res = stop_service(
        config,
        config_file,
        platform_name=platform_name,
        runner=runner,
        registration_root=registration_root,
    )
    start_res = start_service(
        config,
        config_file,
        platform_name=platform_name,
        runner=runner,
        registration_root=registration_root,
    )
    return {
        "service_id": start_res["service_id"],
        "restarted": True,
        "stop": stop_res,
        "start": start_res,
    }


def run_service(
    config_file: Path | None,
    *,
    overrides: dict[str, Any] | None = None,
    max_jobs: int | None = None,
    max_runtime_seconds: int | None = None,
    exit_when_idle: bool = False,
) -> dict[str, Any]:
    """Run the workspace-bound local monitor with privacy-safe rotating status logs."""
    resolved_cfg = config_path(config_file)
    config = load_config(resolved_cfg if resolved_cfg.exists() else None, overrides=overrides)
    writer = StatusLogWriter(
        config.workspace,
        max_bytes=config.service.log_max_bytes,
        backups=config.service.log_backups,
    )
    stop = queue_watch.StopRequest()
    write_note = bool(config.service.write_note and config.vault is not None)

    def reload_cfg() -> Config:
        return load_config(resolved_cfg if resolved_cfg.exists() else None, overrides=overrides)

    with queue_watch.console_stop(stop):
        return queue_watch.watch(
            config,
            config_file=resolved_cfg if resolved_cfg.exists() else None,
            reload_config=reload_cfg,
            stop=stop,
            max_jobs=max_jobs,
            max_runtime_seconds=max_runtime_seconds,
            exit_when_idle=exit_when_idle,
            no_download=None,  # Strictly follows media.automatic_download (default False).
            write_note=write_note,
            on_event=writer.write,
        )
