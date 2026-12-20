"""Local observations and admission policy for the foreground queue monitor."""

import ctypes
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from akb.config import Config
from akb.errors import AKBError
from akb.media import executable
from akb.process_control import no_console_options

MIB = 1024 * 1024


def available_memory_mib() -> int | None:
    if sys.platform == "win32":

        class MemoryStatus(ctypes.Structure):
            _fields_ = [
                ("length", ctypes.c_uint32),
                ("load", ctypes.c_uint32),
                ("total", ctypes.c_uint64),
                ("available", ctypes.c_uint64),
                ("pagefile_total", ctypes.c_uint64),
                ("pagefile_available", ctypes.c_uint64),
                ("virtual_total", ctypes.c_uint64),
                ("virtual_available", ctypes.c_uint64),
                ("extended_available", ctypes.c_uint64),
            ]

        status = MemoryStatus(length=ctypes.sizeof(MemoryStatus))
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return status.available // MIB
    elif sys.platform.startswith("linux"):
        with Path("/proc/meminfo").open(encoding="ascii") as handle:
            for line in handle:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    return None


def free_disk_mib(path: Path) -> int:
    while not path.exists() and path != path.parent:
        path = path.parent
    return shutil.disk_usage(path).free // MIB


def temp_volume_path() -> Path | None:
    """Find a likely temp directory without tempfile's write probe during preview."""
    candidates = [os.environ.get(key, "") for key in ("TMPDIR", "TEMP", "TMP")]
    if sys.platform == "win32":
        candidates += [str(Path.home() / "AppData" / "Local" / "Temp"), r"C:\TEMP", r"C:\TMP"]
    else:
        candidates += ["/tmp", "/var/tmp", "/usr/tmp"]
    for candidate in candidates:
        path = Path(candidate)
        if path.is_absolute() and path.is_dir() and os.access(path, os.W_OK):
            return path.resolve()
    return None


def free_nvidia_mib() -> int | None:
    try:
        tool = executable("nvidia-smi")
    except AKBError:
        return None
    result = subprocess.run(
        [tool, "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=3,
        check=False,
        encoding="ascii",
        **no_console_options(),
    )
    if result.returncode == 0:
        values = [int(line.strip()) for line in result.stdout.splitlines() if line.strip()]
        if values and min(values) >= 0:
            return min(values)
    return None


class ResourceObserver:
    """Sample lazily and cache both unavailable and successful observations."""

    def __init__(
        self,
        *,
        memory: Callable[[], int | None] = available_memory_mib,
        disk: Callable[[Path], int | None] = free_disk_mib,
        gpu: Callable[[], int | None] = free_nvidia_mib,
        monotonic: Callable[[], float] = time.monotonic,
        utcnow: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.memory = memory
        self.disk = disk
        self.gpu = gpu
        self.monotonic = monotonic
        self.utcnow = utcnow
        self._samples: dict[tuple[str, Path | None], tuple[float, str, int | None]] = {}

    def _observe(self, name, path, lifetime, measure, minimum) -> dict:
        key = (name, path)
        tick = self.monotonic()
        entry = self._samples.get(key)
        cached = entry is not None and tick - entry[0] < lifetime
        if not cached:
            try:
                value = measure()
            except (OSError, ValueError, subprocess.SubprocessError):
                value = None
            entry = (tick, self.utcnow().isoformat(timespec="seconds"), value)
            self._samples[key] = entry
        _, observed_at, value = entry
        return {
            "resource": name,
            "available_mib": value,
            "minimum_mib": minimum,
            "measurement": "unavailable" if value is None else "measured",
            "cached": cached,
            "observed_at": observed_at,
            "policy": "admission_threshold",
        }

    def snapshot(self, config: Config) -> list[dict]:
        """Measure the main resources even when the owner set no admission threshold."""
        policy = config.watch
        measured = [
            ("memory", None, self.memory, policy.min_memory_mib),
            (
                "workspace_disk",
                config.workspace,
                lambda: self.disk(config.workspace),
                policy.min_disk_mib,
            ),
        ]
        if policy.min_gpu_mib or config.gpu or config.ocr.device.startswith("gpu"):
            measured.append(("gpu", None, self.gpu, policy.min_gpu_mib))
        return [
            self._observe(name, path, policy.resource_seconds, measure, minimum)
            for name, path, measure, minimum in measured
        ]

    def evaluate(self, config: Config, work: dict, *, write_note: bool) -> dict:
        policy = config.watch
        observations = []

        def observe(name, path, measure, minimum):
            if minimum:
                observations.append(
                    self._observe(name, path, policy.resource_seconds, measure, minimum)
                )

        if any(work.values()):
            observe("memory", None, self.memory, policy.min_memory_mib)
        observe(
            "workspace_disk",
            config.workspace,
            lambda: self.disk(config.workspace),
            policy.min_disk_mib,
        )
        if write_note and config.vault is not None:
            observe(
                "vault_disk", config.vault, lambda: self.disk(config.vault), policy.min_disk_mib
            )
        ocr = work["visual_media"] and config.ocr.enabled
        if ocr and policy.min_disk_mib:
            temp = temp_volume_path()
            observe(
                "temporary_disk",
                temp,
                lambda: self.disk(temp) if temp else None,
                policy.min_disk_mib,
            )
            if config.ocr.cache_dir is not None:
                cache = config.ocr.cache_dir
                observe("ocr_cache_disk", cache, lambda: self.disk(cache), policy.min_disk_mib)
        if (ocr and config.ocr.device.startswith("gpu")) or (work["video_media"] and config.gpu):
            observe("gpu", None, self.gpu, policy.min_gpu_mib)

        reason = ""
        for item in observations:
            value = item["available_mib"]
            if value is None:
                reason = f"{item['resource']}_observation_unavailable"
                break
            if value < item["minimum_mib"]:
                reason = f"insufficient_{item['resource']}"
                break
        return {"ready": not reason, "reason_code": reason, "observations": observations}
