"""Reusable hardware detection, installation profiles, guided setup, and note migration services."""

from __future__ import annotations

import ctypes
import importlib.util
import os
import platform
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from akb import agents, notes, telegram_cli, telegram_crypto
from akb.config import DEFAULT_CATEGORIES, DEFAULT_SCOPE, Config, load_config
from akb.config_service import ConfigurationService
from akb.errors import AKBError, RequestError
from akb.intelligence import ocr
from akb.intelligence.presentation import properties as render_properties
from akb.intelligence.presentation import render as render_note
from akb.intelligence.providers import (
    PROVIDER_SPECS,
    detect_providers,
    intelligence_mode,
    model_for_provider,
)
from akb.media import check_tool, executable
from akb.models import SMALL_EN, configured_model, configured_model_path
from akb.paths import SOURCE_ID, linked
from akb.process_control import no_console_options
from akb.records import current_record, job_path
from akb.vault import initialize as init_vault
from akb.watch_resources import MIB, available_memory_mib, free_disk_mib

DOMAIN_PRESETS: tuple[tuple[str, str], ...] = (
    ("Software development", "software development"),
    ("Artificial intelligence", "AI engineering"),
    ("UI/UX and digital product design", "UI/UX and digital product design"),
    ("Mobile development", "mobile development"),
    ("Game development", "game development"),
    ("3D and Blender", "3D and Blender workflows"),
    ("Cybersecurity", "cybersecurity"),
    ("Digital marketing", "digital marketing"),
    ("SEO", "SEO"),
    ("Copywriting", "copywriting"),
    ("Business and entrepreneurship", "business and entrepreneurship"),
    ("Photography and videography", "photography and videography"),
    ("Finance and economics", "finance and economics"),
    ("Productivity", "productivity"),
    ("Education and research", "education and research"),
)

BROAD_INTERESTS = tuple(topic for _, topic in DOMAIN_PRESETS) + (
    "science and nature",
    "history",
    "health and wellbeing",
    "art and culture",
    "food and cooking",
    "travel",
    "language and literature",
    "sports",
    "music",
    "home and practical skills",
    "society and politics",
    "philosophy and psychology",
)
BROAD_CATEGORIES = (
    "Technology",
    "Science",
    "Society",
    "Arts",
    "Business",
    "Health",
    "Education",
    "Everyday life",
    "Recreation",
    "Other",
)

INTELLIGENCE_MODES = ("fully_local", "hybrid", "fully_external")
PROCESSING_MODES = ("manual", "monitor", "login_service")
RELEVANCE_PRESETS = ("skip_irrelevant", "review_uncertain", "all_completed")


@dataclass(frozen=True)
class ProfileSpec:
    id: str
    title: str
    summary: str
    default_intelligence_mode: str
    requires_ollama: bool
    requires_media_tools: bool
    enables_ocr: bool
    ocr_device: str
    recommended_extras: tuple[str, ...]
    tested_platforms: tuple[str, ...]
    notes: tuple[str, ...]

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "summary": self.summary,
            "default_intelligence_mode": self.default_intelligence_mode,
            "requires_ollama": self.requires_ollama,
            "requires_media_tools": self.requires_media_tools,
            "enables_ocr": self.enables_ocr,
            "ocr_device": self.ocr_device,
            "recommended_extras": list(self.recommended_extras),
            "tested_platforms": list(self.tested_platforms),
            "notes": list(self.notes),
        }


PROFILES: MappingProxyType[str, ProfileSpec] = MappingProxyType(
    {
        "core": ProfileSpec(
            id="core",
            title="Core-only (zero optional dependencies)",
            summary=(
                "Offline imports, manual knowledge management, collections, SQLite full-text "
                "search, and optional Obsidian notes without AI models or media tools."
            ),
            default_intelligence_mode="fully_local",
            requires_ollama=False,
            requires_media_tools=False,
            enables_ocr=False,
            ocr_device="cpu",
            recommended_extras=(),
            tested_platforms=("windows-11", "ubuntu-linux"),
            notes=(
                "Zero mandatory runtime dependencies.",
                "Add FFmpeg, yt-dlp, Ollama, cloud providers, MCP, or Telegram later at any time.",
            ),
        ),
        "local-cpu": ProfileSpec(
            id="local-cpu",
            title="Local intelligence (CPU)",
            summary=(
                "Local-first AI extraction with Ollama, optional FFmpeg/yt-dlp/Whisper media "
                "transcription, and CPU PaddleOCR without a dedicated GPU."
            ),
            default_intelligence_mode="fully_local",
            requires_ollama=True,
            requires_media_tools=True,
            enables_ocr=True,
            ocr_device="cpu",
            recommended_extras=(),
            tested_platforms=("windows-11",),
            notes=(
                "Keeps all processing local with no API keys or external accounts.",
                "Windows CPU PaddleOCR keeps ocr.enable_mkldnn = false for stability.",
                "CPU OCR and local LLM inference are slower on laptops; keep modest queue limits.",
            ),
        ),
        "nvidia-gpu": ProfileSpec(
            id="nvidia-gpu",
            title="Local intelligence (NVIDIA GPU)",
            summary=(
                "Local-first AI extraction with Ollama and GPU-accelerated PaddleOCR on an "
                "NVIDIA GPU, using ollama.keep_alive = '0' so VRAM is freed for OCR."
            ),
            default_intelligence_mode="fully_local",
            requires_ollama=True,
            requires_media_tools=True,
            enables_ocr=True,
            ocr_device="gpu:0",
            recommended_extras=(),
            tested_platforms=("windows-11-rtx-3070-ti-8gb",),
            notes=(
                "Keep GPU PaddleOCR in a separate Python 3.12 virtual environment (cu126).",
                "Sets ollama.keep_alive = '0' to avoid VRAM contention between Ollama and OCR.",
                "Monitor laptop GPU temperatures and RAM under sustained queues.",
            ),
        ),
        "custom": ProfileSpec(
            id="custom",
            title="Custom (local, cloud, or hybrid AI)",
            summary=(
                "Choose local, cloud (fully_external), or hybrid AI routing independently per "
                "operation, with optional media tools, OCR, MCP, Telegram, and tray support."
            ),
            default_intelligence_mode="fully_local",
            requires_ollama=False,
            requires_media_tools=False,
            enables_ocr=False,
            ocr_device="cpu",
            recommended_extras=(),
            tested_platforms=("windows-11", "ubuntu-linux"),
            notes=(
                "Cloud (fully_external) setups do not require Ollama or local general-purpose LLMs.",
                "Local, cloud, and hybrid modes are all first-class choices; local is the default.",
            ),
        ),
    }
)


def total_memory_mib() -> int | None:
    """Measure total physical RAM in MiB using Python standard library only."""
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
            return status.total // MIB
    elif sys.platform.startswith("linux"):
        try:
            with Path("/proc/meminfo").open(encoding="ascii") as handle:
                for line in handle:
                    if line.startswith("MemTotal:"):
                        return int(line.split()[1]) // 1024
        except (OSError, ValueError):
            return None
    elif sys.platform == "darwin":
        try:
            result = subprocess.run(
                ["sysctl", "-n", "hw.memsize"],
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=3,
                check=False,
                encoding="ascii",
            )
            if result.returncode == 0 and result.stdout.strip().isdigit():
                return int(result.stdout.strip()) // MIB
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
    return None


def detect_nvidia_gpus() -> list[dict[str, Any]]:
    """Probe local NVIDIA GPUs via nvidia-smi without modifying driver or GPU state."""
    try:
        tool = executable("nvidia-smi")
    except AKBError:
        return []
    try:
        result = subprocess.run(
            [
                tool,
                "--query-gpu=name,memory.total,memory.free,driver_version",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=3,
            check=False,
            encoding="utf-8",
            errors="replace",
            **no_console_options(),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    gpus: list[dict[str, Any]] = []
    for index, raw in enumerate(result.stdout.splitlines()):
        parts = [part.strip() for part in raw.split(",")]
        if len(parts) < 4:
            continue
        try:
            total_mib = int(float(parts[1]))
            free_mib = int(float(parts[2]))
        except ValueError:
            continue
        gpus.append(
            {
                "index": index,
                "name": parts[0],
                "total_mib": total_mib,
                "free_mib": free_mib,
                "driver_version": parts[3],
            }
        )
    return gpus


def detect_hardware(workspace: Path | None = None) -> dict[str, Any]:
    """Detect local OS, Python, CPU, RAM, disk, and GPU capabilities offline."""
    disk_target = workspace if workspace is not None else Path.cwd()
    try:
        disk_free = free_disk_mib(disk_target)
    except OSError:
        disk_free = None
    try:
        ram_available = available_memory_mib()
    except OSError:
        ram_available = None
    gpus = detect_nvidia_gpus()
    machine = platform.machine() or ""
    apple_silicon = sys.platform == "darwin" and machine.lower() in {"arm64", "aarch64"}
    return {
        "os": sys.platform,
        "system": platform.system(),
        "release": platform.release(),
        "architecture": machine,
        "python_version": sys.version.split()[0],
        "in_venv": sys.prefix != sys.base_prefix,
        "cpu_count": os.cpu_count() or 1,
        "memory_total_mib": total_memory_mib(),
        "memory_available_mib": ram_available,
        "disk_free_mib": disk_free,
        "nvidia_gpus": gpus,
        "apple_silicon": apple_silicon,
    }


def _check_optional_tool(command: str, flags: list[str], expected: str | None = None) -> dict:
    try:
        check_tool(command, flags, expected)
        return {"available": True, "detail": "ready"}
    except AKBError as error:
        return {"available": False, "detail": str(error)}


def detect_environment(config: Config) -> dict[str, Any]:
    """Detect local tools, models, optional extras, intelligence providers, and agent clients."""
    tools = {
        "ffmpeg": _check_optional_tool(config.ffmpeg, ["-version"], "ffmpeg version"),
        "ffprobe": _check_optional_tool(config.ffprobe, ["-version"], "ffprobe version"),
        "ffmpeg_whisper": _check_optional_tool(
            config.ffmpeg, ["-hide_banner", "-h", "filter=whisper"], "Filter whisper"
        ),
        "yt_dlp": _check_optional_tool(
            config.yt_dlp, ["--ignore-config", "--no-plugin-dirs", "--version"]
        ),
    }
    whisper_path = configured_model_path(config)
    try:
        configured_model(config)
        whisper = {"verified": True, "path": str(whisper_path), "detail": "SHA-256 verified"}
    except (AKBError, OSError) as error:
        whisper = {
            "verified": False,
            "path": str(whisper_path),
            "detail": str(error)
            if isinstance(error, AKBError)
            else "Model file could not be read.",
        }
    ocr_python_ok = False
    try:
        executable(config.ocr.python or sys.executable)
        ocr_python_ok = True
    except AKBError:
        ocr_python_ok = False
    ocr_models_ok = False
    try:
        ocr.model_paths(config.ocr)
        ocr_models_ok = True
    except AKBError:
        ocr_models_ok = False
    extras = {
        "mcp": importlib.util.find_spec("mcp") is not None,
        "telegram": telegram_crypto.available(),
        "tray_pystray": importlib.util.find_spec("pystray") is not None,
        "tray_pillow": importlib.util.find_spec("PIL") is not None,
        "tray_native_windows": sys.platform == "win32",
    }
    return {
        "tools": tools,
        "whisper": whisper,
        "ocr": {
            "enabled": config.ocr.enabled,
            "device": config.ocr.device,
            "python_available": ocr_python_ok,
            "models_available": ocr_models_ok,
        },
        "extras": extras,
        "intelligence_mode": intelligence_mode(config),
        "providers": detect_providers(config),
        "agent_clients": agents.detect_clients(),
        "telegram": telegram_cli.status(config),
    }


def recommend_watch_thresholds(
    hardware: dict[str, Any],
    profile: str,
    mode: str = "fully_local",
) -> dict[str, Any]:
    """Recommend conservative [watch] resource thresholds and execution guidance for this host."""
    total_ram = hardware.get("memory_total_mib") or 0
    gpus = hardware.get("nvidia_gpus") or []
    best_vram = max((g.get("total_mib", 0) for g in gpus), default=0)
    disk_free = hardware.get("disk_free_mib") or 0

    if profile == "core" or mode == "fully_external":
        min_memory = 512 if total_ram >= 4096 else 256
        min_disk = 512 if disk_free >= 4096 else 256
        min_gpu = 0
        execution_guidance = (
            "Cloud (fully_external) setups do not require local GPU or Ollama memory. Use manual "
            "bounded runs ('akb queue run --authorize-external ...') or opt in to bounded "
            "unattended background processing ('providers.allow_unattended_external = true') with "
            "a configurable daily request allowance."
            if mode == "fully_external"
            else "Core-only mode uses minimal RAM and disk. Manual processing or a lightweight "
            "monitor both work comfortably."
        )
    elif profile == "nvidia-gpu" and best_vram >= 6144:
        min_memory = 1536 if total_ram >= 12288 else 1024
        min_disk = 1024 if disk_free >= 8192 else 512
        min_gpu = 2048 if best_vram >= 7500 else 1536
        execution_guidance = (
            "Foreground monitor ('akb queue watch') or opt-in login startup works well for local "
            "processing. Keep ollama.keep_alive = '0' so VRAM is released before GPU OCR."
        )
    else:
        min_memory = 1536 if total_ram >= 12288 else (1024 if total_ram >= 6144 else 512)
        min_disk = 1024 if disk_free >= 8192 else 512
        min_gpu = 0
        execution_guidance = (
            "Local CPU inference works with foreground monitoring, but sustained queues can slow "
            "down laptops. Consider setting a watch.window or using manual bounded runs."
        )

    advisories: list[str] = []
    if total_ram and total_ram <= 16384 and mode != "fully_external" and profile != "core":
        advisories.append(
            "With 16 GiB RAM or less, running local Ollama and OCR together can leave tight free "
            "memory; keep ollama.keep_alive = '0' and set watch.min_memory_mib."
        )
    if best_vram and best_vram <= 8192 and profile == "nvidia-gpu":
        advisories.append(
            "On 8 GiB GPUs, run one local model at a time and expect laptop thermal throttling "
            "during long continuous queues."
        )
    if mode in {"hybrid", "fully_external"}:
        advisories.append(
            "Background monitoring ('akb queue watch' / login service) keeps external inference "
            "off by default until you explicitly opt in via providers.allow_unattended_external "
            "(bounded by a daily request allowance, which is not a guaranteed monetary spending "
            "limit). Experimental CLI providers always require interactive supervision."
        )
    return {
        "watch.min_memory_mib": min_memory,
        "watch.min_disk_mib": min_disk,
        "watch.min_gpu_mib": min_gpu,
        "execution_guidance": execution_guidance,
        "advisories": advisories,
    }


def recommend_setup(hardware: dict[str, Any], environment: dict[str, Any]) -> dict[str, Any]:
    """Recommend an installation profile, intelligence mode, and resource thresholds."""
    gpus = hardware.get("nvidia_gpus") or []
    best_vram = max((g.get("total_mib", 0) for g in gpus), default=0)
    total_ram = hardware.get("memory_total_mib") or 0
    providers_by_id = {p["provider"]: p for p in environment.get("providers", [])}
    ollama_installed = bool(providers_by_id.get("ollama", {}).get("installed"))
    external_ready = [
        p["provider"]
        for p in environment.get("providers", [])
        if p["provider"] != "ollama" and p.get("installed")
    ]

    if best_vram >= 6144 and (total_ram == 0 or total_ram >= 8192):
        profile = "nvidia-gpu"
        reason = (
            f"Detected NVIDIA GPU ({gpus[0]['name']}, {best_vram} MiB VRAM). "
            "Local NVIDIA GPU profile enables fast local extraction and GPU OCR."
        )
    elif total_ram == 0 or total_ram >= 8192:
        profile = "local-cpu"
        reason = (
            "No compatible NVIDIA GPU detected, with sufficient system RAM for local CPU "
            "intelligence (Ollama + optional CPU OCR)."
        )
    else:
        profile = "core"
        reason = (
            "Limited system RAM detected. Core-only profile (or Custom with a cloud provider) "
            "avoids local LLM memory pressure."
        )

    thresholds = recommend_watch_thresholds(hardware, profile, "fully_local")
    return {
        "recommended_profile": profile,
        "recommended_intelligence_mode": "fully_local",
        "reason": reason,
        "ollama_detected": ollama_installed,
        "detected_external_providers": external_ready,
        "thresholds": thresholds,
        "tested_vs_unverified": {
            "verified": [
                "Windows 11 + Python 3.12/3.13 (core, local-cpu, nvidia-gpu RTX 3070 Ti 8 GB, MCP)",
                "Ubuntu Linux + Python 3.11/3.12 (core, CLI, MCP in CI)",
            ],
            "unverified": [
                "macOS runtime, Apple Silicon local inference, and LaunchAgent live startup",
                "Linux systemd user service and Linux GPU OCR",
                "AMD / Intel GPUs and non-cu126 CUDA builds",
            ],
        },
    }


def provider_tier_catalog() -> list[dict[str, Any]]:
    """Return all supported intelligence provider tiers with warnings and billing distinctions."""
    tiers = {
        "local": (
            "Recommended default local AI",
            "Runs on localhost via Ollama. Zero API keys, subscriptions, or external data sharing.",
        ),
        "standard_local": (
            "Recommended default local AI",
            "Runs on localhost via Ollama. Zero API keys, subscriptions, or external data sharing.",
        ),
        "standard_external": (
            "Standard cloud CLI provider",
            "Uses your existing authenticated CLI subscription. Transmits selected evidence externally.",
        ),
        "optional_api": (
            "Optional cloud REST API provider",
            "Billed per API token using your environment variable API key. Transmits selected evidence externally.",
        ),
        "experimental_cli": (
            "Experimental CLI provider (supervised only)",
            "Coding-agent CLI with residual tool/shell risks. Disabled by default; requires explicit "
            "risk acknowledgement and interactive supervision.",
        ),
    }
    default_cfg = Config(Path(".akb"))
    catalog: list[dict[str, Any]] = []
    for spec in PROVIDER_SPECS.values():
        tier_title, tier_note = tiers.get(spec.support_tier, (spec.support_tier, ""))
        catalog.append(
            {
                "provider": spec.id,
                "display_name": spec.display_name,
                "support_tier": spec.support_tier,
                "tier_title": tier_title,
                "tier_note": tier_note,
                "locality": spec.locality,
                "vision": spec.capabilities.vision,
                "billing": spec.restriction_note,
                "experimental": spec.support_tier == "experimental_cli",
                "default_model": model_for_provider(default_cfg, spec.id),
            }
        )
    return catalog


def build_intelligence_updates(
    *,
    mode: str = "fully_local",
    external_provider: str | None = None,
    operation_providers: dict[str, str] | None = None,
    operation_models: dict[str, str] | None = None,
    ollama_model: str | None = None,
    allow_external_images: bool = False,
    allow_external_reassessment: bool = False,
    allow_unattended_external: bool = False,
    unattended_max_requests_per_day: int | None = None,
    fallback: str | None = None,
) -> dict[str, Any]:
    """Build validated [providers] and [ollama] configuration updates for local, cloud, or hybrid mode."""
    if mode not in INTELLIGENCE_MODES:
        raise RequestError(
            f"Unsupported intelligence mode '{mode}'. Choose from: {', '.join(INTELLIGENCE_MODES)}.",
            "invalid_request",
        )
    updates: dict[str, Any] = {}
    resets: list[str] = []

    if ollama_model:
        updates["ollama.model"] = ollama_model

    if mode == "fully_local":
        updates["providers.default"] = "ollama"
        updates["providers.allow_external"] = False
        updates["providers.allow_external_images"] = False
        updates["providers.allow_external_reassessment"] = False
        updates["providers.allow_unattended_external"] = False
        updates["providers.fallback"] = fallback or "none"
        resets.extend(
            [
                "providers.relevance",
                "providers.vision",
                "providers.synthesis",
                "providers.reassessment",
                "providers.allowed_external",
            ]
        )
        return {"updates": updates, "resets": resets, "authorization_commands": []}

    # Cloud (fully_external) or hybrid mode.
    chosen_ops = dict(operation_providers or {})
    if mode == "fully_external":
        primary = external_provider or chosen_ops.get("synthesis") or "claude-cli"
        if primary == "ollama" or primary not in PROVIDER_SPECS:
            raise RequestError(
                "Cloud (fully_external) mode requires a supported external provider.",
                "invalid_request",
            )
        spec = PROVIDER_SPECS[primary]
        updates["providers.default"] = primary
        for op in ("relevance", "synthesis", "reassessment"):
            updates[f"providers.{op}"] = chosen_ops.get(op, primary)
        if chosen_ops.get("vision"):
            updates["providers.vision"] = chosen_ops["vision"]
        elif spec.capabilities.vision:
            updates["providers.vision"] = primary
        else:
            updates["intelligence.vision"] = False
    else:
        # Hybrid: default stays local Ollama; selected operations (default synthesis) use external.
        primary = external_provider or chosen_ops.get("synthesis") or "claude-cli"
        if primary == "ollama" or primary not in PROVIDER_SPECS:
            raise RequestError(
                "Hybrid mode requires at least one supported external provider.",
                "invalid_request",
            )
        updates["providers.default"] = "ollama"
        updates["providers.relevance"] = chosen_ops.get("relevance", "ollama")
        updates["providers.vision"] = chosen_ops.get("vision", "ollama")
        updates["providers.synthesis"] = chosen_ops.get("synthesis", primary)
        updates["providers.reassessment"] = chosen_ops.get("reassessment", "ollama")

    external_used = sorted(
        {
            updates[key]
            for key in (
                "providers.default",
                "providers.relevance",
                "providers.vision",
                "providers.synthesis",
                "providers.reassessment",
            )
            if key in updates and updates[key] != "ollama"
        }
    )
    if any(PROVIDER_SPECS[pid].support_tier == "experimental_cli" for pid in external_used):
        raise RequestError(
            "Experimental CLI providers require explicit risk acknowledgement via "
            "'akb providers experimental enable <provider> --acknowledge-risks'.",
            "experimental_provider_not_enabled",
        )

    updates["providers.allow_external"] = True
    updates["providers.allowed_external"] = external_used
    updates["providers.allow_external_images"] = bool(allow_external_images)
    updates["providers.allow_external_reassessment"] = bool(allow_external_reassessment)
    updates["providers.allow_unattended_external"] = bool(allow_unattended_external)
    if unattended_max_requests_per_day is not None:
        updates["providers.unattended_max_requests_per_day"] = int(unattended_max_requests_per_day)
    if fallback is not None:
        updates["providers.fallback"] = fallback
    elif mode == "hybrid":
        updates["providers.fallback"] = "local_only"
    else:
        updates["providers.fallback"] = "none"

    for op, model in (operation_models or {}).items():
        if op in {"relevance", "vision", "synthesis", "reassessment"} and model:
            updates[f"providers.{op}_model"] = model

    # Build owner workload authorization examples for setup guidance.
    auth_examples: list[str] = []
    if len(external_used) == 1:
        pid = external_used[0]
        img_flag = " --allow-images" if allow_external_images else ""
        auth_examples.append(
            f"akb queue run --limit 3 --authorize-external {pid} --max-requests 10{img_flag}"
        )
    route_flags: list[str] = []
    default_cfg = Config(Path(".akb"))
    for op in ("relevance", "vision", "synthesis", "reassessment"):
        pid = updates.get(f"providers.{op}")
        if pid and pid != "ollama":
            model = updates.get(f"providers.{op}_model") or model_for_provider(
                default_cfg, pid, operation=op
            )
            route_flags.append(f"--authorize-route {op} {pid} {model}")
    if route_flags:
        img_flag = " --allow-images" if allow_external_images else ""
        auth_examples.append(
            f"akb queue run --limit 3 --max-requests 10 {' '.join(route_flags)}{img_flag}"
        )
    return {"updates": updates, "resets": resets, "authorization_commands": auth_examples}


def build_profile_updates(
    profile_id: str,
    hardware: dict[str, Any],
    *,
    intelligence_mode_choice: str = "fully_local",
) -> dict[str, Any]:
    """Return profile-specific configuration updates without touching unrelated user settings."""
    if profile_id not in PROFILES:
        raise RequestError(
            f"Unknown installation profile '{profile_id}'. Choose from: {', '.join(PROFILES)}.",
            "invalid_request",
        )
    thresholds = recommend_watch_thresholds(hardware, profile_id, intelligence_mode_choice)
    updates: dict[str, Any] = {
        "watch.min_memory_mib": thresholds["watch.min_memory_mib"],
        "watch.min_disk_mib": thresholds["watch.min_disk_mib"],
        "watch.min_gpu_mib": thresholds["watch.min_gpu_mib"],
    }
    if profile_id == "core":
        updates["ocr.enabled"] = False
        updates["whisper.gpu"] = False
    elif profile_id == "local-cpu":
        updates["ocr.enabled"] = True
        updates["ocr.device"] = "cpu"
        updates["ocr.enable_mkldnn"] = False
        updates["whisper.gpu"] = False
        updates["ollama.keep_alive"] = "0"
    elif profile_id == "nvidia-gpu":
        updates["ocr.enabled"] = True
        updates["ocr.device"] = "gpu:0"
        updates["ocr.cpu_fallback"] = True
        updates["whisper.gpu"] = False
        updates["ollama.keep_alive"] = "0"
    return updates


def apply_setup_plan(
    config_file: Path | None,
    *,
    updates: dict[str, Any],
    resets: list[str] | tuple[str, ...] = (),
    dry_run: bool = False,
    init_vault_scaffold: bool = False,
    overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Preview or apply setup configuration atomically through ConfigurationService."""
    service = ConfigurationService(config_file, overrides=overrides)
    effective_resets = [k for k in resets if k not in updates]
    prepared = service.prepare(updates=updates, resets=effective_resets)
    report = prepared.report
    created_templates = 0
    if not dry_run:
        if report["would_write"] or not prepared.path.exists():
            # Materialize a default config file when absent and no explicit updates were supplied.
            if report["would_write"]:
                service.apply(prepared)
            elif not prepared.path.exists():
                default_prep = service.prepare(updates={"paths.workspace": ".akb"})
                service.apply(default_prep)
                report = default_prep.report
        cfg = service.effective()
        cfg.workspace.mkdir(parents=True, exist_ok=True)
        if init_vault_scaffold and cfg.vault is not None:
            created_templates = init_vault(cfg.vault.expanduser().resolve())
    validation = service.validate() if not dry_run else None
    return {
        "dry_run": dry_run,
        "report": report,
        "vault_templates_created": created_templates,
        "validation": validation,
    }


def plan_note_migration(config: Config) -> dict[str, Any]:
    """Inspect an Obsidian vault for legacy pre-marker notes created before %% akb:begin %%."""
    if config.vault is None:
        raise RequestError(
            "Configure paths.vault or AKB_VAULT before inspecting note migration.",
            "invalid_request",
        )
    vault = config.vault.expanduser().resolve()
    if not vault.is_dir():
        raise RequestError("Configured vault directory does not exist.", "not_found")

    candidates: list[dict[str, Any]] = []
    already_marked = 0
    for root, folders, names in os.walk(vault, followlinks=False):
        folder = Path(root)
        folders[:] = [
            name for name in folders if not name.startswith(".") and not linked(folder / name)
        ]
        for name in sorted(names):
            path = folder / name
            if not name.endswith(".md") or linked(path):
                continue
            try:
                raw = path.read_bytes().decode("utf-8").replace("\r\n", "\n")
            except (OSError, UnicodeDecodeError):
                continue
            if notes.BEGIN in raw:
                already_marked += 1
                continue
            front = re.match(r"^---\n(.*?)\n---\n", raw, re.S)
            if not front:
                continue
            match = re.search(r'(?m)^source_id:\s*"?([a-z0-9-]+)"?\s*$', front.group(1))
            if not match or not SOURCE_ID.fullmatch(match.group(1)):
                continue
            source_id = match.group(1)
            record = current_record(job_path(config, source_id))
            status = "upgradeable" if record is not None else "missing_record"
            candidates.append(
                {
                    "source_id": source_id,
                    "path": str(path),
                    "relative_path": path.relative_to(vault).as_posix(),
                    "status": status,
                }
            )
    return {
        "vault": str(vault),
        "already_marked": already_marked,
        "legacy_notes": candidates,
        "upgradeable_count": sum(1 for item in candidates if item["status"] == "upgradeable"),
        "missing_record_count": sum(1 for item in candidates if item["status"] == "missing_record"),
    }


def migrate_legacy_notes(
    config: Config,
    *,
    dry_run: bool = True,
    preserve_body: bool = True,
) -> dict[str, Any]:
    """Upgrade legacy pre-marker AKB notes while preserving any user-written content."""
    plan = plan_note_migration(config)
    if dry_run or not plan["upgradeable_count"]:
        return {**plan, "dry_run": dry_run, "migrated": 0, "skipped": 0, "results": []}

    migrated = 0
    skipped = 0
    results: list[dict[str, Any]] = []
    for item in plan["legacy_notes"]:
        if item["status"] != "upgradeable":
            skipped += 1
            results.append({**item, "action": "skipped_missing_record"})
            continue
        path = Path(item["path"])
        if linked(path) or not path.is_file():
            skipped += 1
            results.append({**item, "action": "skipped_unavailable"})
            continue
        try:
            existing = path.read_bytes().decode("utf-8").replace("\r\n", "\n")
        except (OSError, UnicodeDecodeError):
            skipped += 1
            results.append({**item, "action": "skipped_unreadable"})
            continue
        if notes.BEGIN in existing:
            skipped += 1
            results.append({**item, "action": "already_marked"})
            continue
        job = job_path(config, item["source_id"])
        record = current_record(job)
        if record is None:
            skipped += 1
            results.append({**item, "action": "skipped_missing_record"})
            continue
        front = re.match(r"^---\n.*?\n---\n", existing, re.S)
        prior_body = existing[front.end() :].strip() if front else existing.strip()
        meta, generated_body = render_note(record, evidence_root=job)
        after = "\n"
        if preserve_body and prior_body and prior_body.strip() != generated_body.strip():
            after = f"\n\n## Preserved prior note\n\n{prior_body}\n"
        # Preserve existing frontmatter if present by generating canonical marked note and
        # carrying prior body safely outside %% akb:end %% so no user edits are ever lost.
        if front:
            fresh = notes.compose(meta, generated_body, after=after)
            generated_head = render_properties(meta)
            upgraded = front.group() + fresh[len(generated_head) :]
        else:
            upgraded = notes.compose(meta, generated_body, after=after)
        tmp = path.with_name(f".{path.name}.akb-migrate.tmp")
        try:
            tmp.write_text(upgraded, encoding="utf-8", newline="\n")
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        migrated += 1
        results.append({**item, "action": "migrated", "preserved_prior_body": after != "\n"})
    return {
        **plan,
        "dry_run": False,
        "migrated": migrated,
        "skipped": skipped,
        "results": results,
    }


def load_or_default_config(
    config_file: Path | None = None, *, overrides: dict[str, Any] | None = None
) -> Config:
    """Load an existing config file, or resolve defaults relative to a not-yet-created file."""
    target = config_file if (config_file is not None and config_file.exists()) else None
    return load_config(target, overrides=overrides)


def setup_summary(
    config_file: Path | None = None, *, overrides: dict[str, Any] | None = None
) -> dict:
    """Return one combined hardware, environment, profile, and recommendation report."""
    config = load_or_default_config(config_file, overrides=overrides)
    hw = detect_hardware(config.workspace)
    env = detect_environment(config)
    rec = recommend_setup(hw, env)
    return {
        "hardware": hw,
        "environment": env,
        "recommendation": rec,
        "profiles": [spec.public() for spec in PROFILES.values()],
        "provider_tiers": provider_tier_catalog(),
        "default_scope": list(DEFAULT_SCOPE),
        "default_categories": list(DEFAULT_CATEGORIES),
        "whisper_pinned": {
            "filename": SMALL_EN.filename,
            "sha256": SMALL_EN.sha256,
        },
        "configured_models": {
            op: model_for_provider(
                config,
                env["intelligence_mode"]["operations"].get(op) or "ollama",
                operation=op,
            )
            for op in ("relevance", "vision", "synthesis", "reassessment")
        },
    }
