import os
import re
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from akb.config import (
    CONSULTATION_POLICIES,
    DEFAULT_CATEGORIES,
    DEFAULT_SCOPE,
    MAX_DAILY_REQUESTS,
    RETENTION,
    SEARCH_SCOPES,
    SHA256,
    AgentsConfig,
    Config,
    InboxConfig,
    IntelligenceConfig,
    OCRConfig,
    OllamaConfig,
    ProvidersConfig,
    SearchConfig,
    ServiceConfig,
    TrayConfig,
    UpdatesConfig,
    WatchConfig,
)
from akb.errors import AKBError, RequestError
from akb.intelligence.ollama import loopback_endpoint

NUMERIC = (int, float)
PRECEDENCE = ("default", "file", "environment", "runtime")
LIST_KINDS = frozenset(
    {
        "topics",
        "provider_list",
        "experimental_provider_list",
        "acknowledgement_list",
    }
)


@dataclass(frozen=True)
class Setting:
    description: str
    default: Any
    types: tuple[type, ...]
    kind: str = ""
    bounds: tuple[int | float, int | float] | None = None
    optional: bool = False
    environment: str | None = None
    runtime: str | None = None
    external_access: bool = False
    filesystem: bool = False
    sensitive: bool = False
    affects_processing: bool = True
    affects_relevance: bool = False
    setup: str | None = None

    def describe(self, key: str) -> dict:
        constraints = {}
        if self.bounds is not None:
            constraints.update(minimum=self.bounds[0], maximum=self.bounds[1])
        constraints.update(CONSTRAINTS.get(self.kind, {}))
        if key == "retention.video":
            constraints["allowed"] = ["keep", "discard"]
        return {
            "key": key,
            "description": self.description,
            "default": list(self.default) if self.kind in LIST_KINDS else self.default,
            "types": [item.__name__ for item in self.types],
            "kind": self.kind or "scalar",
            "constraints": constraints,
            "optional": self.optional,
            "environment": self.environment,
            "runtime": self.runtime,
            "sensitive": self.sensitive,
            "requires_authorization": self.sensitive,
            "external_access": self.external_access,
            "filesystem_access": self.filesystem,
            "affects_processing": self.affects_processing,
            "affects_relevance": self.affects_relevance,
            "setup": self.setup,
        }


PROVIDER_IDS = (
    "ollama",
    "claude-cli",
    "codex-cli",
    "antigravity-cli",
    "openai-api",
    "anthropic-api",
    "gemini-api",
)
RETIRED_PROVIDER_IDS = ("gemini-cli",)
EXTERNAL_PROVIDER_IDS = tuple(p for p in PROVIDER_IDS if p != "ollama")
EXPERIMENTAL_PROVIDER_IDS = ("codex-cli", "antigravity-cli")
FALLBACK_POLICIES = ("none", "local_only", "explicit_external")

CONSTRAINTS = {
    "path": {"format": "Local path, absolute or relative"},
    "executable": {"format": "Native executable name or local path"},
    "endpoint": {"format": "Loopback HTTP origin without credentials, query or fragment"},
    "ollama_model": {"format": "Local Ollama model name", "max_length": 128},
    "provider_id": {"allowed": list(PROVIDER_IDS)},
    "provider_list": {"allowed": list(EXTERNAL_PROVIDER_IDS), "max_items": 10},
    "experimental_provider_list": {"allowed": list(EXPERIMENTAL_PROVIDER_IDS), "max_items": 10},
    "acknowledgement_list": {
        "format": "List of <provider_id>:<16-hex-fingerprint> tokens",
        "max_items": 16,
    },
    "fallback_policy": {"allowed": list(FALLBACK_POLICIES)},
    "search_scope": {"allowed": list(SEARCH_SCOPES)},
    "consultation_policy": {"allowed": list(CONSULTATION_POLICIES)},
    "provider_model": {"format": "Provider model identifier", "max_length": 128},
    "topics": {
        "min_items": 1,
        "max_items": 50,
        "max_item_length": 100,
        "duplicates": "First spelling wins after trimming and case folding",
    },
    "digest": {"pattern": SHA256.pattern},
    "language": {"pattern": "[a-z]{2,3}|auto", "requires": "whisper.multilingual for non-English"},
    "device": {"pattern": "cpu|gpu:[0-9]{1,2}"},
    "duration": {"pattern": "0|[1-9][0-9]{0,3}(?:s|m|h)"},
    "retention": {"allowed": ["keep"], "pattern": "[0-9]{1,4}d"},
    "model_component": {"format": "One local directory name"},
    "telegram_id": {"format": "Positive Telegram user ID in quotes, or empty"},
}


def path(description, *, default=None, optional=True, **flags) -> Setting:
    return Setting(
        description,
        default,
        (str,),
        "path",
        optional=optional,
        filesystem=True,
        sensitive=True,
        **flags,
    )


def number(description, default, low, high, *, types=(int,), **flags) -> Setting:
    return Setting(description, default, types, bounds=(low, high), **flags)


def boolean(description, default, **flags) -> Setting:
    return Setting(description, default, (bool,), **flags)


def string(description, default, kind, **flags) -> Setting:
    return Setting(description, default, (str,), kind, **flags)


def tool(description, default, *, external_access=False) -> Setting:
    return string(
        description,
        default,
        "executable",
        filesystem=True,
        sensitive=True,
        external_access=external_access,
        setup="Install the optional tool to use it.",
    )


_core = Config(Path(".akb"))
_ollama = OllamaConfig()
_providers = ProvidersConfig()
_ocr = OCRConfig()
_intelligence = IntelligenceConfig()
_inbox = InboxConfig()
_watch = WatchConfig()
_search = SearchConfig()
_service = ServiceConfig()
_tray = TrayConfig()
_updates = UpdatesConfig()
_agents = AgentsConfig()
_model_setup = "Verify the locally installed model with akb doctor when using intelligence."
_ocr_setup = "Configure local PaddleOCR and model files before enabling OCR."
SETTINGS = MappingProxyType(
    {
        "paths.workspace": path(
            "Processing workspace and parent of state.sqlite3.",
            default=".akb",
            optional=False,
            environment="AKB_WORKSPACE",
            runtime="--workspace",
        ),
        "paths.vault": path(
            "Optional Obsidian vault.", environment="AKB_VAULT", runtime="init --vault"
        ),
        "whisper.model": path(
            "Optional Whisper weights file.",
            environment="AKB_MODEL",
            setup="Verify local weights with akb model verify before transcription.",
        ),
        "whisper.sha256": string(
            "Trusted checksum for custom Whisper weights.",
            None,
            "digest",
            optional=True,
            sensitive=True,
        ),
        "whisper.language": string("Whisper transcription language.", _core.language, "language"),
        "whisper.multilingual": boolean("Enable multilingual Whisper weights.", _core.multilingual),
        "whisper.gpu": boolean("Enable GPU transcription.", _core.gpu),
        "media.frame_rate": number(
            "Sampled frames per second.", _core.frame_rate, 0.01, 10, types=NUMERIC
        ),
        "media.automatic_download": boolean(
            "Let the queue monitor download supported Instagram and TikTok videos without "
            "--allow-download, including captionless ones whose relevance needs the video.",
            _core.automatic_download,
            sensitive=True,
            external_access=True,
            affects_processing=False,
            setup="Install yt-dlp and FFmpeg. Downloads keep the configured pacing.",
        ),
        "media.pace_seconds": number(
            "Minimum delay between downloader operations.",
            _core.pace_seconds,
            2,
            300,
            types=NUMERIC,
            external_access=True,
            sensitive=True,
        ),
        "tools.ffmpeg": tool("FFmpeg executable.", _core.ffmpeg),
        "tools.ffprobe": tool("FFprobe executable.", _core.ffprobe),
        "tools.yt_dlp": tool("yt-dlp executable.", _core.yt_dlp, external_access=True),
        "ollama.endpoint": string(
            "Loopback Ollama HTTP origin.",
            _ollama.endpoint,
            "endpoint",
            external_access=True,
            sensitive=True,
            affects_relevance=True,
            setup=_model_setup,
        ),
        "ollama.model": string(
            "Local text model.",
            _ollama.model,
            "ollama_model",
            affects_relevance=True,
            setup=_model_setup,
        ),
        "ollama.vision_model": string(
            "Optional separate local vision model.",
            _ollama.vision_model,
            "ollama_model",
            optional=True,
            setup=_model_setup,
        ),
        "ollama.context": number(
            "Ollama context size in tokens.", _ollama.context, 2048, 131072, affects_relevance=True
        ),
        "ollama.temperature": number(
            "Ollama sampling temperature.",
            _ollama.temperature,
            0,
            2,
            types=NUMERIC,
            affects_relevance=True,
        ),
        "ollama.output_tokens": number(
            "Ollama output token limit, below ollama.context.",
            _ollama.output_tokens,
            128,
            32768,
            affects_relevance=True,
        ),
        "ollama.timeout": number(
            "Ollama request timeout in seconds.",
            _ollama.timeout,
            1,
            1800,
            types=NUMERIC,
            affects_relevance=True,
        ),
        "ollama.retries": number(
            "Ollama request retries.", _ollama.retries, 0, 3, affects_relevance=True
        ),
        "ollama.keep_alive": string(
            "Time Ollama keeps a model loaded.", _ollama.keep_alive, "duration"
        ),
        "ollama.think": boolean("Enable model thinking.", _ollama.think, affects_relevance=True),
        "providers.default": string(
            "Default intelligence provider.",
            _providers.default,
            "provider_id",
            external_access=True,
            sensitive=True,
            affects_relevance=True,
        ),
        "providers.relevance": string(
            "Optional provider override for relevance classification.",
            _providers.relevance,
            "provider_id",
            optional=True,
            external_access=True,
            sensitive=True,
            affects_relevance=True,
        ),
        "providers.vision": string(
            "Optional provider override for visual interpretation.",
            _providers.vision,
            "provider_id",
            optional=True,
            external_access=True,
            sensitive=True,
        ),
        "providers.synthesis": string(
            "Optional provider override for knowledge synthesis.",
            _providers.synthesis,
            "provider_id",
            optional=True,
            external_access=True,
            sensitive=True,
        ),
        "providers.reassessment": string(
            "Optional provider override for relevance reassessment.",
            _providers.reassessment,
            "provider_id",
            optional=True,
            external_access=True,
            sensitive=True,
            affects_relevance=True,
        ),
        "providers.relevance_model": string(
            "Optional model override for relevance classification (overrides provider default).",
            _providers.relevance_model,
            "provider_model",
            optional=True,
            sensitive=True,
            affects_relevance=True,
        ),
        "providers.vision_model": string(
            "Optional model override for visual interpretation (overrides provider default).",
            _providers.vision_model,
            "provider_model",
            optional=True,
            sensitive=True,
        ),
        "providers.synthesis_model": string(
            "Optional model override for knowledge synthesis (overrides provider default).",
            _providers.synthesis_model,
            "provider_model",
            optional=True,
            sensitive=True,
        ),
        "providers.reassessment_model": string(
            "Optional model override for relevance reassessment (overrides provider default).",
            _providers.reassessment_model,
            "provider_model",
            optional=True,
            sensitive=True,
            affects_relevance=True,
        ),
        "providers.allow_external": boolean(
            "Explicitly authorize sending bounded evidence to allowlisted external providers.",
            _providers.allow_external,
            external_access=True,
            sensitive=True,
        ),
        "providers.allow_external_images": boolean(
            "Explicitly authorize sending bounded images to allowlisted external providers.",
            _providers.allow_external_images,
            external_access=True,
            sensitive=True,
        ),
        "providers.allow_external_reassessment": boolean(
            "Explicitly authorize external providers for relevance reassessment.",
            _providers.allow_external_reassessment,
            external_access=True,
            sensitive=True,
        ),
        "providers.allowed_external": Setting(
            "Explicit allowlist of authorized external provider IDs.",
            _providers.allowed_external,
            (list,),
            "provider_list",
            external_access=True,
            sensitive=True,
        ),
        "providers.allow_unattended_external": boolean(
            "Explicitly authorize bounded unattended background processing with allowlisted "
            "non-experimental external providers. Off by default; revoke anytime by setting false.",
            _providers.allow_unattended_external,
            external_access=True,
            sensitive=True,
        ),
        "providers.unattended_max_requests_per_day": number(
            "Daily external AI request allowance for background and manual processing "
            "(bounds request count only; not a guaranteed monetary spending limit).",
            _providers.unattended_max_requests_per_day,
            1,
            MAX_DAILY_REQUESTS,
            external_access=True,
            sensitive=True,
        ),
        "providers.unattended_max_failures_per_hour": number(
            "Hourly external failure circuit-breaker threshold for unattended processing.",
            _providers.unattended_max_failures_per_hour,
            1,
            50,
            external_access=True,
            sensitive=True,
        ),
        "providers.allow_experimental": boolean(
            "Explicitly enable experimental CLI providers (requires per-provider allowlist and risk acknowledgement).",
            _providers.allow_experimental,
            external_access=True,
            sensitive=True,
        ),
        "providers.allowed_experimental": Setting(
            "Explicit allowlist of authorized experimental CLI provider IDs.",
            _providers.allowed_experimental,
            (list,),
            "experimental_provider_list",
            external_access=True,
            sensitive=True,
        ),
        "providers.acknowledged_experimental": Setting(
            "Durable owner risk acknowledgement tokens bound to provider execution restrictions.",
            _providers.acknowledged_experimental,
            (list,),
            "acknowledgement_list",
            external_access=True,
            sensitive=True,
        ),
        "providers.allow_experimental_text": boolean(
            "Explicitly authorize sending text evidence to experimental CLI providers.",
            _providers.allow_experimental_text,
            external_access=True,
            sensitive=True,
        ),
        "providers.allow_experimental_images": boolean(
            "Explicitly authorize sending bounded images to experimental CLI providers (when supported).",
            _providers.allow_experimental_images,
            external_access=True,
            sensitive=True,
        ),
        "providers.allow_experimental_reassessment": boolean(
            "Explicitly authorize experimental CLI providers for relevance reassessment.",
            _providers.allow_experimental_reassessment,
            external_access=True,
            sensitive=True,
        ),
        "providers.allow_experimental_fallback": boolean(
            "Explicitly allow fallback to an authorized experimental CLI provider.",
            _providers.allow_experimental_fallback,
            external_access=True,
            sensitive=True,
        ),
        "providers.allow_experimental_bulk": boolean(
            "Explicitly authorize bulk processing with experimental CLI providers.",
            _providers.allow_experimental_bulk,
            external_access=True,
            sensitive=True,
        ),
        "providers.allow_experimental_unattended": boolean(
            "Explicitly authorize unattended execution for experimental providers whose assurance model permits it.",
            _providers.allow_experimental_unattended,
            external_access=True,
            sensitive=True,
        ),
        "providers.fallback": string(
            "Fallback policy when the selected provider fails.",
            _providers.fallback,
            "fallback_policy",
            external_access=True,
            sensitive=True,
        ),
        "providers.claude_model": string(
            "Model alias or ID for Claude Code CLI provider.",
            _providers.claude_model,
            "provider_model",
            sensitive=True,
        ),
        "providers.codex_model": string(
            "Optional model override for OpenAI Codex CLI provider.",
            _providers.codex_model,
            "provider_model",
            sensitive=True,
        ),
        "providers.antigravity_model": string(
            "Optional model override for Antigravity CLI provider.",
            _providers.antigravity_model,
            "provider_model",
            sensitive=True,
        ),
        "providers.openai_model": string(
            "Model ID for optional OpenAI API provider.",
            _providers.openai_model,
            "provider_model",
            sensitive=True,
        ),
        "providers.anthropic_model": string(
            "Model ID for optional Anthropic API provider.",
            _providers.anthropic_model,
            "provider_model",
            sensitive=True,
        ),
        "providers.gemini_model": string(
            "Model ID for optional Google Gemini API provider.",
            _providers.gemini_model,
            "provider_model",
            sensitive=True,
        ),
        "providers.timeout": number(
            "External provider request timeout in seconds.",
            _providers.timeout,
            1,
            600,
            types=NUMERIC,
            external_access=True,
            sensitive=True,
        ),
        "providers.retries": number(
            "External provider retry limit for transient failures.",
            _providers.retries,
            0,
            3,
            external_access=True,
            sensitive=True,
        ),
        "ocr.enabled": boolean("Enable optional PaddleOCR.", _ocr.enabled, setup=_ocr_setup),
        "ocr.python": path("Existing interpreter for the OCR worker.", setup=_ocr_setup),
        "ocr.device": string(
            "OCR compute device.", _ocr.device, "device", runtime="extract --ocr-device"
        ),
        "ocr.cpu_fallback": boolean("Retry GPU OCR on CPU if necessary.", _ocr.cpu_fallback),
        "ocr.enable_mkldnn": boolean("Enable oneDNN for CPU OCR.", _ocr.enable_mkldnn),
        "ocr.detection_dir": path("Local OCR detection weights directory.", setup=_ocr_setup),
        "ocr.recognition_dir": path("Local OCR recognition weights directory.", setup=_ocr_setup),
        "ocr.detection_model": string(
            "OCR detection model directory name.",
            _ocr.detection_model,
            "model_component",
            setup=_ocr_setup,
        ),
        "ocr.recognition_model": string(
            "OCR recognition model directory name.",
            _ocr.recognition_model,
            "model_component",
            setup=_ocr_setup,
        ),
        "ocr.cache_dir": path("Local PaddleX cache directory.", setup=_ocr_setup),
        "ocr.max_frames": number("Maximum frames passed to OCR.", _ocr.max_frames, 1, 240),
        "ocr.max_side": number("Maximum OCR input dimension.", _ocr.max_side, 640, 8192),
        "ocr.timeout": number("OCR timeout in seconds.", _ocr.timeout, 1, 14400, types=NUMERIC),
        "intelligence.vision": boolean("Enable vision inference.", _intelligence.vision),
        "intelligence.vision_frames": number(
            "Maximum frames sent to vision.", _intelligence.vision_frames, 1, 8
        ),
        "intelligence.evidence_chars": number(
            "Synthesis evidence character budget.", _intelligence.evidence_chars, 256, 100000
        ),
        "intelligence.chunk_chars": number(
            "Per-request evidence character budget.", _intelligence.chunk_chars, 256, 20000
        ),
        "intelligence.scope": Setting(
            "Domains, topics and inclusion preferences used for future relevance decisions.",
            DEFAULT_SCOPE,
            (list,),
            "topics",
            affects_relevance=True,
        ),
        "intelligence.categories": Setting(
            "Category labels for newly extracted knowledge. Unclassified knowledge uses other.",
            DEFAULT_CATEGORIES,
            (list,),
            "topics",
        ),
        "visuals.max_per_source": number(
            "Maximum selected visual references per source.", _core.visual_references, 0, 24
        ),
        "inbox.default_priority": number(
            "Default priority for new queued processing jobs (0-100).",
            _inbox.default_priority,
            0,
            100,
        ),
        "inbox.max_submission_bytes": number(
            "Maximum accepted file or text size for durable inbox staging in bytes.",
            _inbox.max_submission_bytes,
            1024,
            50 * 1024 * 1024,
            sensitive=True,
            filesystem=True,
        ),
        "inbox.default_max_attempts": number(
            "Default maximum processing attempts per queued job.",
            _inbox.default_max_attempts,
            1,
            10,
            sensitive=True,
            affects_processing=True,
        ),
        "inbox.default_list_limit": number(
            "Default page size for inbox and queue listing commands.",
            _inbox.default_list_limit,
            1,
            500,
        ),
        "inbox.lease_seconds": number(
            "Default worker lease duration in seconds for claimed jobs.",
            _inbox.lease_seconds,
            10,
            3600,
            sensitive=True,
        ),
        "inbox.default_run_limit": number(
            "Default conservative maximum jobs executed by a manual queue run.",
            _inbox.default_run_limit,
            1,
            20,
        ),
        "inbox.lease_renew_seconds": number(
            "Background heartbeat interval in seconds for renewing active worker leases.",
            _inbox.lease_renew_seconds,
            5,
            600,
            sensitive=True,
        ),
        "inbox.retry_backoff_seconds": number(
            "Initial local retry backoff in seconds for retryable provider failures.",
            _inbox.retry_backoff_seconds,
            5,
            3600,
            sensitive=True,
        ),
        "inbox.max_retry_backoff_seconds": number(
            "Maximum local retry backoff cap in seconds.",
            _inbox.max_retry_backoff_seconds,
            10,
            86400,
            sensitive=True,
        ),
        "inbox.unknown_reset_defer_seconds": number(
            "Conservative deferral in seconds when a provider reports a limit with an unknown reset time.",
            _inbox.unknown_reset_defer_seconds,
            60,
            86400,
            sensitive=True,
        ),
        "inbox.max_schedule_inspect": number(
            "Maximum eligible jobs inspected per manual scheduling pass.",
            _inbox.max_schedule_inspect,
            1,
            200,
        ),
        "watch.poll_seconds": number(
            "Initial queue watch polling interval.", _watch.poll_seconds, 1, 60
        ),
        "watch.idle_poll_seconds": number(
            "Maximum idle queue watch interval.", _watch.idle_poll_seconds, 1, 60
        ),
        "watch.resource_seconds": number(
            "Resource observation cache lifetime.", _watch.resource_seconds, 1, 300
        ),
        "watch.min_memory_mib": number(
            "Minimum available memory for inference or media work, in MiB. Zero disables the check.",
            _watch.min_memory_mib,
            0,
            1048576,
            sensitive=True,
        ),
        "watch.min_disk_mib": number(
            "Minimum available disk space on each applicable volume, in MiB. Zero disables the check.",
            _watch.min_disk_mib,
            0,
            1048576,
            sensitive=True,
        ),
        "watch.min_gpu_mib": number(
            "Minimum measured free NVIDIA VRAM for explicitly configured GPU work, in MiB. Zero disables the check.",
            _watch.min_gpu_mib,
            0,
            262144,
            sensitive=True,
        ),
        "watch.window": string(
            "Optional local-time daily processing window, HH:MM-HH:MM.",
            _watch.window,
            "watch_window",
            sensitive=True,
        ),
        "search.results": number(
            "Default number of search results per page.",
            _search.results,
            1,
            100,
            affects_processing=False,
        ),
        "search.scope": string(
            "Search using effective relevance or include all completed knowledge.",
            _search.scope,
            "search_scope",
            affects_processing=False,
        ),
        "search.semantic": boolean(
            "Add search by meaning with a local embedding model. Off by default.",
            _search.semantic,
            affects_processing=False,
            setup="Install an embedding model in Ollama, set search.embedding_model, then run "
            "'akb index embed'.",
        ),
        "search.embedding_model": string(
            "Local Ollama embedding model for search by meaning.",
            _search.embedding_model,
            "ollama_model",
            optional=True,
            affects_processing=False,
            setup="Pull an embedding model explicitly. AKB never downloads one.",
        ),
        "search.dimensions": number(
            "Numbers stored for each passage. Zero keeps all that the model returns.",
            _search.dimensions,
            0,
            4096,
            affects_processing=False,
        ),
        "search.gpu": boolean(
            "Let Ollama use the GPU for embeddings. Off keeps GPU memory for other models.",
            _search.gpu,
            affects_processing=False,
        ),
        "search.keep_alive": string(
            "Time Ollama keeps the embedding model loaded after a search.",
            _search.keep_alive,
            "duration",
            affects_processing=False,
        ),
        "search.timeout": number(
            "Seconds to wait for the embedding of one search before using words only.",
            _search.timeout,
            1,
            120,
            types=NUMERIC,
            affects_processing=False,
        ),
        "search.candidates": number(
            "Maximum entries that search by meaning adds to one request.",
            _search.candidates,
            1,
            200,
            affects_processing=False,
        ),
        "search.min_similarity": number(
            "Minimum similarity of a result found by meaning.",
            _search.min_similarity,
            0,
            1,
            types=NUMERIC,
            affects_processing=False,
        ),
        "search.passages": number(
            "Maximum passages stored for each entry in the semantic index.",
            _search.passages,
            1,
            100,
            affects_processing=False,
        ),
        "capture.directory": path(
            "Folder that receives capture files from local programs. Folder capture is off when unset.",
            affects_processing=False,
            setup="Create the folder first. Its files become inbox submissions.",
        ),
        "telegram.enabled": boolean(
            "Let the queue monitor and Telegram commands contact the owner's bot. Off by default.",
            _core.telegram_enabled,
            sensitive=True,
            external_access=True,
            affects_processing=False,
            setup="Set telegram.user_id, accept 'akb telegram notice', then run 'akb telegram setup'.",
        ),
        "telegram.user_id": string(
            "Numeric user ID authorized to send captures to the Telegram bot in private.",
            "",
            "telegram_id",
            sensitive=True,
            external_access=True,
            affects_processing=False,
        ),
        "service.write_note": boolean(
            "Let the optional user-login monitor write notes to the configured Obsidian vault.",
            _service.write_note,
            sensitive=True,
            filesystem=True,
            affects_processing=False,
        ),
        "service.log_max_bytes": number(
            "Maximum bytes per rotating login-service status log file.",
            _service.log_max_bytes,
            65536,
            10 * 1024 * 1024,
            sensitive=True,
            filesystem=True,
            affects_processing=False,
        ),
        "service.log_backups": number(
            "Maximum rotated login-service status log backup files to retain.",
            _service.log_backups,
            1,
            10,
            sensitive=True,
            filesystem=True,
            affects_processing=False,
        ),
        "tray.notifications": boolean(
            "Show optional desktop status notifications in the system tray or menu bar utility.",
            _tray.notifications,
            affects_processing=False,
        ),
        "tray.poll_seconds": number(
            "Seconds between status refreshes in the system tray or menu bar utility.",
            _tray.poll_seconds,
            1,
            60,
            affects_processing=False,
        ),
        "updates.automatic": boolean(
            "Let the tray and AKB Setup ask GitHub for new stable releases. Nothing about the "
            "workspace is sent, and nothing is downloaded or installed.",
            _updates.automatic,
            external_access=True,
            affects_processing=False,
        ),
        "updates.interval_hours": number(
            "Hours between automatic update checks.",
            _updates.interval_hours,
            1,
            720,
            affects_processing=False,
        ),
        "agents.consultation_policy": string(
            "Controls when connected agents are encouraged to consult existing AKB knowledge "
            "(explicit, context_aware, or always). Does not grant additional permissions.",
            _agents.consultation_policy,
            "consultation_policy",
            sensitive=True,
            affects_processing=False,
            setup=(
                "Run 'akb agents sync --yes' (or save in AKB Setup) to update existing managed "
                "agent skills, then restart active agent sessions."
            ),
        ),
        **{
            f"retention.{name}": string(
                f"Retention period for {name}.",
                "discard" if name == "video" else "keep",
                "retention",
                sensitive=True,
                filesystem=True,
                affects_processing=name == "video",
            )
            for name in RETENTION
        },
    }
)


def definition(key: str) -> Setting:
    try:
        return SETTINGS[key]
    except KeyError:
        raise RequestError(
            "Unsupported configuration key. Use config show to list keys.", "unknown_setting"
        ) from None


def topic_identity(topic: str) -> str:
    return topic.strip().casefold()


def local_path(value: str, base: Path, *, resolve: bool = True) -> Path:
    if not value.strip() or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError
    if re.match(r"^[a-z][a-z0-9+.-]*://", value, re.I):
        raise ValueError
    if os.name == "nt" and (
        value.replace("\\", "/").startswith("//")
        or ":" in value[2:]
        or (":" in value and not re.match(r"^[a-z]:[/\\]", value, re.I))
        or any(
            re.search(r'[<>|?*"]', part) or part.rstrip(" .") != part
            for part in re.split(r"[/\\]", value[2:] if ":" in value else value)
            if part not in {".", ".."}
        )
        or any(
            re.match(r"^(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)", part, re.I)
            for part in re.split(r"[/\\]", value)
        )
    ):
        raise ValueError
    path = base / Path(value).expanduser()
    return path.resolve() if resolve else path


def validate_value(key: str, value: Any, base: Path) -> Any:
    """Validate one file-shaped value and return its runtime representation."""
    spec = definition(key)
    if value is None and spec.optional:
        return None
    if type(value) not in spec.types:
        raise RequestError(f"Invalid type for {key}.", "invalid_configuration")
    if spec.bounds is not None:
        lo, hi = spec.bounds
        if not lo <= value <= hi:
            raise RequestError(f"Use {key} between {lo} and {hi}.", "invalid_configuration")
        return float(value) if spec.types == NUMERIC else value

    try:
        match spec.kind:
            case "path":
                path = local_path(value, base)
                expects_file = key in {"whisper.model", "ocr.python"}
                matches = path.is_file() if expects_file else path.is_dir()
                if not matches and path.exists():
                    raise RequestError(
                        f"{key} requires a {'file' if expects_file else 'directory'} path.",
                        "invalid_configuration",
                    )
                return path
            case "executable":
                if "/" in value or "\\" in value:
                    return str(local_path(value, base))
                if not re.fullmatch(r"[^\x00-\x1f\x7f]+", value) or not value.strip():
                    raise ValueError
                local_path(value, base)
            case "endpoint":
                loopback_endpoint(value)
            case "ollama_model":
                from akb.intelligence.ollama import validate_model_name

                validate_model_name(value)
            case "provider_id":
                if value in RETIRED_PROVIDER_IDS:
                    raise RequestError(
                        f"Standalone '{value}' intelligence provider has been retired because Google "
                        "retired individual Gemini Code Assist authentication for that client. "
                        "Select 'antigravity-cli', 'gemini-api', or 'ollama' explicitly.",
                        "retired_provider",
                    )
                if value not in PROVIDER_IDS:
                    raise ValueError
            case "provider_list":
                if any(isinstance(item, str) and item in RETIRED_PROVIDER_IDS for item in value):
                    raise RequestError(
                        "Standalone 'gemini-cli' intelligence provider has been retired. "
                        "Remove it from providers.allowed_external and select 'antigravity-cli', "
                        "'gemini-api', or 'ollama' explicitly.",
                        "retired_provider",
                    )
                if len(value) > 10 or any(
                    not isinstance(item, str) or item not in EXTERNAL_PROVIDER_IDS for item in value
                ):
                    raise ValueError
                return tuple(dict.fromkeys(value))
            case "experimental_provider_list":
                if any(isinstance(item, str) and item in RETIRED_PROVIDER_IDS for item in value):
                    raise RequestError(
                        "Standalone 'gemini-cli' intelligence provider has been retired. "
                        "Remove it from providers.allowed_experimental.",
                        "retired_provider",
                    )
                if len(value) > 10 or any(
                    not isinstance(item, str) or item not in EXPERIMENTAL_PROVIDER_IDS
                    for item in value
                ):
                    raise ValueError
                return tuple(dict.fromkeys(value))
            case "telegram_id":
                if value and (not re.fullmatch(r"[1-9][0-9]{0,15}", value) or int(value) >= 2**52):
                    raise ValueError
            case "acknowledgement_list":
                if any(
                    isinstance(item, str) and item.split(":", 1)[0] in RETIRED_PROVIDER_IDS
                    for item in value
                ):
                    raise RequestError(
                        "Standalone 'gemini-cli' intelligence provider has been retired. "
                        "Remove obsolete 'gemini-cli:*' tokens from providers.acknowledged_experimental.",
                        "retired_provider",
                    )
                if len(value) > 16 or any(
                    not isinstance(item, str)
                    or not re.fullmatch(r"[a-z0-9-]+:[a-f0-9]{16}", item)
                    or item.split(":", 1)[0] not in EXPERIMENTAL_PROVIDER_IDS
                    for item in value
                ):
                    raise ValueError
                return tuple(dict.fromkeys(value))
            case "search_scope":
                if value not in SEARCH_SCOPES:
                    raise ValueError
            case "consultation_policy":
                if value not in CONSULTATION_POLICIES:
                    raise ValueError
            case "fallback_policy":
                if value not in FALLBACK_POLICIES:
                    raise ValueError
            case "watch_window":
                if value and (
                    not re.fullmatch(
                        r"(?:[01][0-9]|2[0-3]):[0-5][0-9]-(?:[01][0-9]|2[0-3]):[0-5][0-9]", value
                    )
                    or value[:5] == value[6:]
                ):
                    raise ValueError
            case "provider_model":
                if len(value) > 128 or (
                    value and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", value)
                ):
                    raise ValueError
            case "topics":
                limits = CONSTRAINTS["topics"]
                if not limits["min_items"] <= len(value) <= limits["max_items"]:
                    raise ValueError
                topics = {}
                for topic in value:
                    if (
                        not isinstance(topic, str)
                        or not 1 <= len(topic.strip()) <= limits["max_item_length"]
                    ):
                        raise ValueError
                    if any(ord(char) < 32 or ord(char) == 127 for char in topic.strip()):
                        raise ValueError
                    topic.encode("utf-8")
                    topics.setdefault(topic_identity(topic), topic.strip())
                return tuple(topics.values())
            case "model_component":
                if value in {"", ".", ".."} or not re.fullmatch(r"[A-Za-z0-9_.-]+", value):
                    raise ValueError
                local_path(value, base)
            case "retention":
                if value == "keep" or (key == "retention.video" and value == "discard"):
                    return value
                if not re.fullmatch(CONSTRAINTS[spec.kind]["pattern"], value):
                    raise ValueError
            case "digest" | "language" | "device" | "duration":
                if not re.fullmatch(CONSTRAINTS[spec.kind]["pattern"], value):
                    raise ValueError
                if spec.kind == "digest":
                    return value.lower()
    except RequestError:
        raise
    except (AKBError, ValueError, RuntimeError, OSError):
        constraint = CONSTRAINTS.get(spec.kind, {})
        detail = constraint.get("format") or constraint.get("pattern")
        if spec.kind == "topics":
            detail = (
                f"{constraint['min_items']} to {constraint['max_items']} nonempty entries, "
                f"up to {constraint['max_item_length']} characters each"
            )
        raise RequestError(
            f"Invalid value for {key}" + (f". Expected {detail}." if detail else "."),
            "invalid_configuration",
        ) from None
    return value


@dataclass
class Resolution:
    configured: dict
    effective: dict
    origins: dict[str, str]
    warnings: list[dict]
    errors: list[dict]


def resolve_settings(raw: dict, folder: Path, *, environ=None, overrides=None) -> Resolution:
    """Resolve only supported keys, retaining safe provenance for each value."""
    environ = os.environ if environ is None else environ
    overrides = {} if overrides is None else overrides
    resolved = Resolution({}, {}, {}, [], [])
    known = {}
    unknown = 0
    for key in SETTINGS:
        section, leaf = key.split(".")
        known.setdefault(section, set()).add(leaf)
    for section, table in raw.items():
        if section not in known:
            unknown += 1
        elif not isinstance(table, dict):
            resolved.errors.append({"key": section, "message": f"[{section}] must be a table."})
        else:
            unknown += len(table.keys() - known[section])
    if unknown:
        resolved.warnings.append(
            {
                "code": "unsupported_keys",
                "count": unknown,
                "message": "Unsupported fields are ignored and preserved. Check TOML for typos.",
            }
        )
    for key, spec in SETTINGS.items():
        section, leaf = key.split(".")
        table = raw.get(section, {})
        if not isinstance(table, dict):
            continue
        default = list(spec.default) if spec.kind in LIST_KINDS else spec.default
        origin = "file" if leaf in table else "default"
        value = table.get(leaf, default)
        try:
            normalized = validate_value(key, value, folder)
            if origin == "file":
                resolved.configured[key] = value
            if key in overrides:
                if spec.runtime is None:
                    raise RequestError(f"{key} does not support a runtime override.")
                origin = "runtime"
                value = overrides[key]
                if isinstance(value, Path):
                    value = os.fspath(value)
                normalized = validate_value(key, value, Path.cwd())
            elif spec.environment and environ.get(spec.environment):
                origin = "environment"
                normalized = validate_value(key, environ[spec.environment], Path.cwd())
            resolved.effective[key] = normalized
            resolved.origins[key] = origin
        except RequestError as error:
            resolved.errors.append({"key": key, "origin": origin, "message": str(error)})
    if overrides.keys() - SETTINGS.keys():
        resolved.errors.append({"message": "Unsupported runtime override."})
    values = resolved.effective
    if {"ollama.output_tokens", "ollama.context"} <= values.keys() and (
        values["ollama.output_tokens"] >= values["ollama.context"]
    ):
        resolved.errors.append(
            {
                "key": "ollama.output_tokens",
                "message": "ollama.output_tokens must be smaller than ollama.context.",
            }
        )
    if {"inbox.lease_renew_seconds", "inbox.lease_seconds"} <= values.keys() and (
        values["inbox.lease_renew_seconds"] * 2 > values["inbox.lease_seconds"]
    ):
        resolved.errors.append(
            {
                "key": "inbox.lease_renew_seconds",
                "message": (
                    "inbox.lease_renew_seconds must be at most half of inbox.lease_seconds "
                    "to provide a safe renewal margin."
                ),
            }
        )
    if {"inbox.retry_backoff_seconds", "inbox.max_retry_backoff_seconds"} <= values.keys() and (
        values["inbox.retry_backoff_seconds"] > values["inbox.max_retry_backoff_seconds"]
    ):
        resolved.errors.append(
            {
                "key": "inbox.retry_backoff_seconds",
                "message": (
                    "inbox.retry_backoff_seconds must not exceed inbox.max_retry_backoff_seconds."
                ),
            }
        )
    captures, workspace = values.get("capture.directory"), values.get("paths.workspace")
    if captures and workspace and (captures == workspace or workspace in captures.parents):
        resolved.errors.append(
            {
                "key": "capture.directory",
                "message": "capture.directory must be outside the processing workspace.",
            }
        )
    if {"watch.poll_seconds", "watch.idle_poll_seconds"} <= values.keys() and (
        values["watch.poll_seconds"] > values["watch.idle_poll_seconds"]
    ):
        resolved.errors.append(
            {
                "key": "watch.poll_seconds",
                "message": "watch.poll_seconds must not exceed watch.idle_poll_seconds.",
            }
        )
    if {"whisper.multilingual", "whisper.language"} <= values.keys() and (
        not values["whisper.multilingual"] and values["whisper.language"] != "en"
    ):
        resolved.errors.append(
            {
                "key": "whisper.language",
                "message": "Set whisper.multilingual for auto or non-English transcription.",
            }
        )
    return resolved


class InvalidConfiguration(RequestError):
    def __init__(self, issues: list[dict]) -> None:
        super().__init__(issues[0]["message"], "invalid_configuration")
        self.issues = issues


def require_valid(resolution: Resolution) -> None:
    if resolution.errors:
        raise InvalidConfiguration(resolution.errors)
