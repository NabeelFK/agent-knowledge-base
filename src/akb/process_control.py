"""Cooperative cancellation for subprocesses launched by an AKB queue attempt."""

import ctypes
import os
import signal
import subprocess
import time
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path

cancellation_check: ContextVar[Callable[[], None] | None] = ContextVar(
    "cancellation_check", default=None
)
CHECK_SECONDS = 0.2


def checkpoint() -> None:
    if (check := cancellation_check.get()) is not None:
        check()


def no_console_options() -> dict:
    """Launch a noninteractive tool without a Windows console."""
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def group_options() -> dict:
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
    return {"start_new_session": True}


class WindowsChildJob:
    """An unnamed Job Object scoped to a child owned by this invocation."""

    def __init__(self, proc: subprocess.Popen) -> None:
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        kernel.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
        kernel.QueryInformationJobObject.argtypes = (
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.c_void_p,
        )
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        self._kernel = kernel
        self._handle = kernel.CreateJobObjectW(None, None)
        if self._handle and not kernel.AssignProcessToJobObject(self._handle, int(proc._handle)):
            self.close()

    def close(self) -> None:
        if self._handle:
            self._kernel.CloseHandle(self._handle)
            self._handle = None

    def terminate(self) -> bool:
        if not self._handle or not self._kernel.TerminateJobObject(self._handle, 1):
            return False

        class Accounting(ctypes.Structure):
            _fields_ = [
                ("times", ctypes.c_int64 * 4),
                ("faults", ctypes.c_uint32),
                ("total", ctypes.c_uint32),
                ("active", ctypes.c_uint32),
                ("terminated", ctypes.c_uint32),
            ]

        accounting = Accounting()
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            if (
                not self._kernel.QueryInformationJobObject(
                    self._handle, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None
                )
                or accounting.active == 0
            ):
                break
            time.sleep(0.02)
        return True


def start_child(args: list[str], **kwargs) -> tuple[subprocess.Popen, WindowsChildJob | None]:
    proc = subprocess.Popen(args, **group_options(), **kwargs)
    job = WindowsChildJob(proc) if os.name == "nt" else None
    return proc, job


def terminate_tree(proc: subprocess.Popen, job: WindowsChildJob | None = None) -> None:
    """Best-effort cleanup for an AKB-owned process started in its own group."""
    if os.name == "nt":
        # taskkill needs a living parent PID to find descendants.
        tool = Path(os.environ.get("SystemRoot", "")) / "System32" / "taskkill.exe"
        managed = job is not None and job.terminate()
        if not managed and proc.poll() is None and tool.is_absolute():
            try:
                subprocess.run(
                    [str(tool), "/F", "/T", "/PID", str(proc.pid)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass
            # A descendant may still hold a pipe after the group leader exits.
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass


def wait_child(proc: subprocess.Popen, timeout: float, *, check: Callable[[], None]) -> None:
    deadline = time.monotonic() + timeout
    while True:
        checkpoint()
        check()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        try:
            proc.wait(timeout=min(remaining, CHECK_SECONDS))
            return
        except subprocess.TimeoutExpired:
            continue


def run_child(args: list[str], *, timeout: float, capture_output: bool = False, **kwargs):
    """Keep the normal direct command behavior and poll only inside a queue attempt."""
    if cancellation_check.get() is None:
        return subprocess.run(
            args, timeout=timeout, capture_output=capture_output, **no_console_options(), **kwargs
        )
    checkpoint()
    if capture_output:
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    proc, job = start_child(args, **kwargs)
    deadline = time.monotonic() + timeout
    try:
        while True:
            checkpoint()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(args, timeout)
            try:
                stdout, stderr = proc.communicate(timeout=min(remaining, CHECK_SECONDS))
                break
            except subprocess.TimeoutExpired:
                continue
        checkpoint()
        return subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)
    except BaseException:
        terminate_tree(proc, job)
        raise
    finally:
        if job is not None:
            job.close()
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
