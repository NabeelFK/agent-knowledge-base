"""Owner setup shared by the terminal and Windows onboarding app."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from akb.agents import CLIENTS, install_integration, registration_status, sync_integrations
from akb.config import config_path
from akb.config_schema import CONSTRAINTS, definition, local_path, resolve_settings, validate_value
from akb.config_service import ConfigurationService, inspect_setting
from akb.errors import AKBError, RequestError
from akb.intelligence.ollama import Ollama, loopback_endpoint
from akb.intelligence.providers import (
    PROVIDER_SPECS,
    discover_models,
    intelligence_mode,
    list_api_model_ids,
    model_for_provider,
)
from akb.models import SMALL_EN, configured_model_path
from akb.onboarding_copy import (
    AGENT_HELP,
    CONSULTATION_HELP,
    MODE_HELP,
    OPERATIONS,
    PAGES,
    PERMISSION_COPY,
    TOPIC_GROUPS,
)
from akb.process_control import no_console_options
from akb.setup_discovery import embedding_models, media_candidates, paddle_build
from akb.setup_service import (
    BROAD_CATEGORIES,
    BROAD_INTERESTS,
    build_intelligence_updates,
    recommend_watch_thresholds,
)
from akb.vault import initialize as init_vault

ROUTES = ("relevance", "vision", "synthesis", "reassessment")


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    kind: str = "text"
    choices: tuple = ()
    advanced: bool = False
    help: str = ""


MODES = (
    ("existing", "Keep current settings"),
    ("fully_local", "Local"),
    ("fully_external", "Cloud"),
    ("hybrid", "Hybrid"),
    ("offline", "Set up AI processing later"),
)
PROVIDER_LABELS = {
    "ollama": "Ollama",
    "claude-cli": "Claude Code",
    "codex-cli": "OpenAI Codex",
    "antigravity-cli": "Antigravity",
    "openai-api": "OpenAI API",
    "anthropic-api": "Anthropic API",
    "gemini-api": "Google Gemini API",
}
EXTERNAL = tuple(
    (spec.id, PROVIDER_LABELS[spec.id])
    for spec in PROVIDER_SPECS.values()
    if spec.id != "ollama" and spec.support_tier != "experimental_cli"
)
ROUTE_CHOICES = (("", "Follow processing mode"), ("ollama", "Ollama"), *EXTERNAL)
PROVIDER_MODEL_FIELDS = {
    "claude-cli": "providers.claude_model",
    "openai-api": "providers.openai_model",
    "anthropic-api": "providers.anthropic_model",
    "gemini-api": "providers.gemini_model",
}
# Suggestions for the existing generation adapters. API entries support text
# output, image input and structured output. IDs are also used for account matching.
MODEL_CHOICES = {
    "claude-cli": {
        "sonnet": "Sonnet (client alias)",
        "haiku": "Haiku (client alias)",
        "opus": "Opus (client alias)",
        "fable": "Fable (client alias)",
        "claude-sonnet-5-5": "Sonnet 5.5 (fixed version)",
        "claude-haiku-5-5": "Haiku 5.5 (fixed version)",
        "claude-opus-5-5": "Opus 5.5 (fixed version)",
        "claude-fable-5-2": "Fable 5.2 (fixed version)",
    },
    "openai-api": {
        "gpt-6.2-sol": "GPT-6.2 Sol",
        "gpt-6.3-astra": "GPT-6.3 Astra",
        "gpt-6-luna": "GPT-6 Luna",
        "gpt-6.1-terra": "GPT-6.1 Terra",
        "gpt-6.2-astra": "GPT-6.2 Astra",
        "gpt-5.6-luna": "GPT-5.6 Luna",
        "gpt-5.6-sol": "GPT-5.6 Sol",
        "gpt-5.4-mini": "GPT-5.4 mini",
        "gpt-5-mini": "GPT-5 mini",
        "gpt-4o-mini": "GPT-4o mini",
    },
    "anthropic-api": {
        "claude-sonnet-5-5": "Claude Sonnet 5.5",
        "claude-haiku-5-5": "Claude Haiku 5.5",
        "claude-opus-5-5": "Claude Opus 5.5",
        "claude-fable-5-2": "Claude Fable 5.2",
        "claude-fable-5-1": "Claude Fable 5.1",
        "claude-opus-4-8": "Claude Opus 4.8",
        "claude-sonnet-4-6": "Claude Sonnet 4.6",
        "claude-haiku-4-5-20251001": "Claude Haiku 4.5",
    },
    "gemini-api": {
        "gemini-4-neon": "Gemini Neon",
        "gemini-4-carbon": "Gemini Carbon",
        "gemini-helium": "Gemini Helium",
        "gemini-4-hydrogen": "Gemini Hydrogen",
        "gemini-3.8-flash": "Gemini 3.8 Flash",
        "gemini-3.6-flash": "Gemini 3.6 Flash",
        "gemini-3.5-flash-lite": "Gemini 3.5 Flash-Lite",
        "gemini-3.1-flash-lite": "Gemini 3.1 Flash-Lite",
        "gemini-3.1-pro-preview": "Gemini 3.1 Pro Preview",
        "gemini-3-flash-preview": "Gemini 3 Flash Preview",
    },
}
INTERESTS = tuple(topic for _, group in TOPIC_GROUPS for topic, _ in group)

SECTIONS = (
    ("paths", "Workspace", (Field("paths.workspace", "Workspace folder", "folder"),)),
    (
        "topics",
        "Knowledge interests",
        (
            Field("intelligence.scope", "Interests", "topics"),
            Field(
                "intelligence.categories",
                "Knowledge categories",
                "topics",
                advanced=True,
                help="Categories organize notes. Interests determine what is relevant.",
            ),
        ),
    ),
    (
        "relevance",
        "Search preferences",
        (
            Field(
                "search.scope",
                "Search results",
                "choice",
                (
                    ("effective", "Show relevant knowledge only"),
                    ("completed", "Show all processed knowledge"),
                ),
            ),
            Field(
                "search.semantic",
                "Search by meaning",
                "bool",
                help="Optional. Use a local Ollama embedding model to find related wording instead of generating answers.",
            ),
            Field(
                "search.embedding_model",
                "Local embedding model ID",
                help="Use the exact installed Ollama name and tag. Install the model separately if missing.",
            ),
            Field(
                "search.gpu",
                "Allow GPU acceleration for embeddings",
                "bool",
                help="Optional. Leave off to reserve graphics memory for processing.",
            ),
            Field(
                "search.dimensions",
                "Embedding dimensions",
                "number",
                help="Use 0 for the full model output. The default of 256 saves space and may reduce accuracy.",
            ),
        ),
    ),
    (
        "intelligence",
        "AI processing",
        (
            Field("mode", "Processing mode", "choice", MODES),
            Field("external", "Cloud provider", "choice", EXTERNAL),
            *(
                Field(key, f"{dict(EXTERNAL)[provider]} default model", advanced=True)
                for provider, key in PROVIDER_MODEL_FIELDS.items()
                if provider in dict(EXTERNAL)
            ),
            Field("ollama.model", "Local model", "model"),
            Field(
                "ollama.endpoint",
                "Ollama address",
                advanced=True,
                help="Only addresses on this computer are allowed here. Change the port if your Ollama setup uses a different one.",
            ),
            Field("intelligence.vision", "Let AI interpret video frames", "bool", advanced=True),
            Field(
                "providers.allow_external_images",
                "Allow video frames to be sent to cloud AI",
                "bool",
            ),
            Field(
                "providers.allow_external_reassessment",
                "Allow cloud AI to recheck past items",
                "bool",
            ),
            Field(
                "providers.allow_unattended_external",
                "Allow cloud AI while AKB runs in the background",
                "bool",
                help="Background requests may use your subscription allowance or incur API charges.",
            ),
            Field(
                "providers.unattended_max_requests_per_day",
                "Maximum cloud requests per day",
                "number",
                help="This limits requests, not charges.",
            ),
            Field(
                "providers.fallback",
                "What happens if the selected model fails?",
                "choice",
                (
                    ("", "Follow processing mode"),
                    ("none", "Stop and report the error"),
                    ("local_only", "Try the configured local model if a cloud provider fails"),
                ),
                True,
            ),
            *(
                Field(
                    f"providers.{op}",
                    f"{OPERATIONS[op][0]} provider",
                    "choice",
                    ROUTE_CHOICES,
                    True,
                )
                for op in ROUTES
            ),
            *(
                Field(f"providers.{op}_model", f"{OPERATIONS[op][0]} model", advanced=True)
                for op in ROUTES
            ),
        ),
    ),
    (
        "models",
        "Media tools",
        (
            Field("tools.ffmpeg", "FFmpeg executable", "file", advanced=True),
            Field("tools.ffprobe", "FFprobe executable", "file", advanced=True),
            Field("tools.yt_dlp", "yt-dlp executable", "file", advanced=True),
            Field("whisper.model", "Existing Whisper model", "file"),
            Field("whisper.sha256", "Whisper model checksum", advanced=True),
            Field("whisper.gpu", "Use GPU for transcription", "bool", advanced=True),
            Field("ocr.enabled", "Read on-screen text", "bool"),
            Field(
                "ocr.device",
                "Text recognition device",
                "choice",
                (("cpu", "CPU"), ("gpu:0", "NVIDIA GPU")),
            ),
            Field("ocr.python", "Python program for PaddleOCR", "file", advanced=True),
            Field("ocr.detection_dir", "Models that find text in frames", "folder", advanced=True),
            Field("ocr.recognition_dir", "Models that read the text", "folder", advanced=True),
            Field("ollama.keep_alive", "Keep local model loaded", advanced=True),
        ),
    ),
    (
        "storage",
        "Storage and resource limits",
        (
            Field(
                "retention.video",
                "Original video retention",
                "retention",
                help="Timed cleanup applies when you run storage cleanup.",
            ),
            Field("watch.min_memory_mib", "Minimum free RAM (MiB)", "number", advanced=True),
            Field("watch.min_disk_mib", "Minimum free disk space (MiB)", "number", advanced=True),
            Field("watch.min_gpu_mib", "Minimum free GPU memory (MiB)", "number", advanced=True),
        ),
    ),
    (
        "obsidian",
        "Obsidian",
        (
            Field(
                "vault_mode",
                "Obsidian setup",
                "choice",
                (
                    ("keep", "Keep current vault"),
                    ("existing", "Use an existing vault"),
                    ("create", "Create a new vault"),
                    ("skip", "Skip for now"),
                ),
            ),
            Field("paths.vault", "Obsidian vault folder", "folder"),
            Field(
                "init_vault",
                "Create missing AKB folders and templates",
                "bool",
                help="Existing notes and templates stay in place.",
            ),
            Field("service.write_note", "Write notes during background processing", "bool"),
        ),
    ),
    (
        "capture",
        "Desktop capture",
        (
            Field(
                "capture.directory",
                "Capture folder",
                "folder",
                help=(
                    "For browser capture, open the extension's Options, choose Save, and use the folder it shows."
                ),
            ),
            Field(
                "media.automatic_download",
                "Allow automatic downloads of supported public videos",
                "bool",
            ),
        ),
    ),
    (
        "telegram",
        "Phone capture",
        (
            Field(
                "telegram.enabled",
                "Receive links and files from Telegram",
                "bool",
                help="Use your own BotFather bot. Pair it after saving.",
            ),
            Field("telegram.user_id", "Telegram account number", advanced=True),
        ),
    ),
    (
        "permissions",
        "Agent connections",
        (
            Field(
                "agent_policy",
                "Agent permissions",
                "choice",
                (
                    ("", "Keep current policy"),
                    ("disabled", "Disabled"),
                    ("read-only", "Read only"),
                    ("inbox-capture", "Read and capture"),
                    ("knowledge-editor", "Read and edit knowledge"),
                    ("knowledge-worker", "Capture, organize and process locally"),
                ),
            ),
            Field(
                "agent_client",
                "Connect an agent in a project",
                "choice",
                (
                    ("", "Leave client settings alone"),
                    ("claude-code", "Claude Code"),
                    ("codex", "Codex"),
                ),
            ),
            Field(
                "agent_clients",
                "AI agents",
                "multichoice",
                tuple((client.id, client.display_name) for client in CLIENTS.values()),
            ),
            Field(
                "agent_scope",
                "Where to connect",
                "choice",
                (
                    ("skip", "Skip connection setup"),
                    ("user", "Across my projects"),
                    ("project", "Only in one project"),
                ),
            ),
            Field("agent_project", "Project folder", "folder"),
            Field(
                "agents.consultation_policy",
                "Knowledge consultation policy",
                "choice",
                (
                    ("explicit", "Explicit only"),
                    ("context_aware", "Context-aware"),
                    ("always", "Always consult"),
                ),
                help=(
                    "Controls when connected agents are encouraged to search existing knowledge. "
                    "Does not grant additional permissions."
                ),
            ),
            Field("agent_grants", "Individual permissions", "multichoice", advanced=True),
        ),
    ),
    (
        "tray",
        "Background and tray",
        (
            Field(
                "processing_schedule",
                "When to process captures",
                "choice",
                (
                    ("keep", "Keep current startup settings"),
                    ("login", "Start automatically when I sign in"),
                    ("manual", "Start manually from the system tray"),
                    ("demand", "Run only when requested"),
                ),
            ),
            Field("tray.notifications", "Show tray notifications", "bool"),
            Field("updates.automatic", "Check GitHub for new AKB releases", "bool"),
        ),
    ),
)
FIELDS = {field.key: field for _, _, fields in SECTIONS for field in fields}
FIELD_HINTS = {
    "paths.workspace": "Required. Choose a writable local folder for the database, evidence and processing files. The suggested folder can be changed.",
    "paths.vault": "Choose the root folder for Markdown notes. An existing vault must already exist. For a new vault you can keep the suggested location.",
    "agent_project": "Select the existing project root to limit client registration to that project.",
    "tools.ffmpeg": "For audio and frame extraction, keep the detected command or browse to ffmpeg.exe.",
    "tools.ffprobe": "For media details, keep the detected command or choose ffprobe.exe from the same FFmpeg package.",
    "tools.yt_dlp": "For supported downloads, keep the detected command or select yt-dlp.exe. This does not authorize downloads.",
    "whisper.model": "Optional for text-only use. Choose a whisper.cpp GGML .bin file for speech recognition. PyTorch .pt files cannot be used.",
    "whisper.sha256": "Paste the publisher's 64-digit SHA-256 for a custom model. AKB knows the checksum for ggml-small.en.bin.",
    "ocr.python": "Select python.exe in the trusted environment with PaddlePaddle and PaddleOCR. Leave blank only if the bundled interpreter has both.",
    "ocr.detection_dir": "Folder containing inference.yml and inference.pdiparams for finding text. Leave blank to use the detected PaddleX cache.",
    "ocr.recognition_dir": "Folder containing inference.yml and inference.pdiparams for reading text. Leave blank to use the detected PaddleX cache.",
    "telegram.user_id": "Optional numeric account ID. Pairing still requires a current private message from that account.",
    "ollama.keep_alive": "Use 0 to release memory immediately or a duration such as 5m to keep a local model ready.",
    "watch.min_memory_mib": "Keep this much RAM free before starting a background job.",
    "watch.min_disk_mib": "Pause background processing below this much free workspace disk space.",
    "watch.min_gpu_mib": "Reserve this much free graphics memory. Use 0 to skip the GPU memory check.",
}
FIELDS["start_at_login"] = Field("start_at_login", "Start when I sign in", "bool")
SPECIAL = {
    "mode",
    "external",
    "init_vault",
    "agent_policy",
    "agent_client",
    "agent_project",
    "agent_scope",
    "start_at_login",
    "vault_mode",
    "agent_clients",
    "agent_grants",
    "processing_schedule",
}
ROUTE_FIELDS = {f"providers.{op}" for op in ROUTES}
OPTIONAL_PATHS = {
    "paths.vault",
    "capture.directory",
    "whisper.model",
    "whisper.sha256",
    "ocr.python",
    "ocr.detection_dir",
    "ocr.recognition_dir",
    "telegram.user_id",
}


def downloads_folder():
    """Suggest the OS Downloads folder without reading a browser profile."""
    if os.name == "nt":
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                location, _ = winreg.QueryValueEx(key, "{374DE290-123F-4565-9164-39C4925E467B}")
                return Path(os.path.expandvars(location))
        except OSError:
            pass
    return Path.home() / "Downloads"


def known_obsidian_vaults():
    """Read the Windows app's vault list when the owner asks to find a vault."""
    app_data = os.environ.get("APPDATA")
    if os.name != "nt" or not app_data:
        return []
    index = Path(app_data) / "Obsidian" / "obsidian.json"
    from akb.config_schema import local_path

    try:
        with index.open("rb") as handle:
            raw = json.loads(handle.read(262144))
        candidates = []
        for record in raw.get("vaults", {}).values():
            candidate = record.get("path") if isinstance(record, dict) else None
            if isinstance(candidate, str):
                try:
                    candidates.append(str(local_path(candidate, index.parent, resolve=False)))
                except (AKBError, ValueError):
                    continue
        return list(dict.fromkeys(candidates))
    except (AttributeError, OSError, ValueError):
        return []


def effective_routes(config, *, mode="existing", external=None, overrides=None):
    routes = []
    for operation, (label, explanation) in OPERATIONS.items():
        provider = getattr(config.providers, operation) or config.providers.default
        spec = PROVIDER_SPECS.get(provider)
        model = model_for_provider(
            config, provider, operation=operation, vision=operation == "vision"
        )
        automatic = (
            external if mode == "hybrid" and operation == "synthesis" else config.providers.default
        )
        provider_override = (
            getattr(config.providers, operation) if overrides is None else overrides.get(operation)
        )
        model_override = getattr(config.providers, f"{operation}_model")
        blocked = ""
        if spec and spec.locality == "external":
            if (
                not config.providers.allow_external
                or provider not in config.providers.allowed_external
            ):
                blocked = "Cloud processing permission required"
            elif operation == "vision" and not (
                spec.capabilities.vision and config.providers.allow_external_images
            ):
                blocked = "Cloud image processing needs a compatible provider and image permission"
            elif operation == "reassessment" and not config.providers.allow_external_reassessment:
                blocked = "Cloud reassessment permission required"
        without_override = replace(
            config, providers=replace(config.providers, **{f"{operation}_model": None})
        )
        routes.append(
            {
                "operation": operation,
                "label": label,
                "help": explanation,
                "provider": provider,
                "provider_label": PROVIDER_LABELS.get(provider, provider),
                "model": model or "Set by the provider client",
                "defaults": {
                    provider_id: model_for_provider(
                        without_override,
                        provider_id,
                        operation=operation,
                        vision=operation == "vision",
                    )
                    or "Client’s default"
                    for provider_id in PROVIDER_SPECS
                },
                "automatic_provider": automatic,
                "automatic_label": PROVIDER_LABELS.get(automatic, automatic),
                "overridden": bool(provider_override or model_override),
                "blocked": blocked,
                "enabled": operation != "vision" or config.intelligence.vision,
            }
        )
    return routes


def retention_label(value, keep_video):
    if not keep_video:
        return "Delete downloaded videos after extraction"
    if value is None:
        return "Keep downloaded videos indefinitely"
    return f"Eligible for cleanup after {value} {'day' if value == 1 else 'days'}"


def setup_summary_rows(config, draft, routes, discovery, config_file):
    from akb.permissions import PolicyStore
    from akb.telegram_cli import status as telegram_status

    def enabled(value):
        return "On" if value else "Off"

    processed = [r for r in routes if r["enabled"]]
    providers = {r["provider"] for r in processed}
    mode = draft.get("mode")
    if mode in {None, "existing"}:
        mode = (
            "fully_local"
            if providers == {"ollama"}
            else "hybrid"
            if "ollama" in providers
            else "fully_external"
        )
    media = discovery.get("environment", {})
    tools = media.get("tools", {})
    schedule = dict(FIELDS["processing_schedule"].choices)
    policy = dict(FIELDS["agent_policy"].choices)
    schedule_value = draft.get("processing_schedule") or (
        "login" if draft.get("start_at_login") else "keep" if config_file.is_file() else "demand"
    )
    clients = [
        *draft.get("agent_clients", []),
        *([draft["agent_client"]] if draft.get("agent_client") else []),
    ]
    client_names = dict(FIELDS["agent_clients"].choices)
    agent_policy = draft.get("agent_policy", "")
    if "agent_grants" in draft:
        access = [
            "Custom access" if draft["agent_grants"] else "Disabled",
            *[". ".join(PERMISSION_COPY[key]) for key in draft["agent_grants"]],
        ]
    elif agent_policy:
        from akb.permissions import PROFILES
        from akb.setup_cli import DELEGATED_INBOX_PERMISSIONS

        grants = (
            DELEGATED_INBOX_PERMISSIONS
            if agent_policy == "inbox-capture"
            else PROFILES[agent_policy]
        )
        access = [
            policy[agent_policy],
            *[". ".join(PERMISSION_COPY[key]) for key in sorted(grants)],
        ]
    else:
        try:
            _, saved_policy = PolicyStore(config_file, config.workspace).load()
            access = [
                policy.get(saved_policy.profile, "Custom access")
                if saved_policy.permissions
                else "Disabled",
                *[". ".join(PERMISSION_COPY[key]) for key in sorted(saved_policy.permissions)],
            ]
        except AKBError:
            access = ["Saved agent policy needs review."]
    telegram = telegram_status(config) if config.telegram_enabled else {}
    ocr = media.get("ocr", {})
    whisper = media.get("whisper", {})
    ocr_description = (
        "Off"
        if not config.ocr.enabled
        else f"{config.ocr.device.upper()}. "
        + (
            "Packages and model directories found. Check device compatibility before processing."
            if ocr.get("paddle_available") and ocr.get("models_available")
            else "PaddleOCR packages or model directories need setup."
            if ocr
            else "Dependencies have not been checked."
        )
    )
    route_provider_names = {route["provider"] for route in processed}
    ollama = discovery.get("ollama", {})
    local_status = {
        "models_found": "Ollama responded with an installed model list",
        "no_models": "Ollama responded with an empty model list",
        "unreachable": "Ollama did not respond",
        "address_requires_review": "Ollama address needs review",
    }
    return {
        "paths": [str(config.workspace)],
        "topics": [
            ", ".join(config.intelligence.scope) or "No interests selected",
            "Categories: " + ", ".join(config.intelligence.categories),
        ],
        "relevance": [
            dict(FIELDS["search.scope"].choices)[config.search.scope],
            f"Search by meaning with {config.search.embedding_model} ({'GPU allowed' if config.search.gpu else 'CPU'}, {config.search.dimensions or 'full'} dimensions)"
            if config.search.semantic
            else "Search by meaning off",
        ],
        "intelligence": [
            dict(MODES).get(mode, "Saved processing routes"),
            *(
                ["Local defaults remain active if you start processing and Ollama is available."]
                if mode == "offline"
                else []
            ),
            *[
                f"{r['label']}: {r['provider_label']} · {r['model']}"
                if r["enabled"]
                else f"{r['label']}: Off"
                for r in routes
            ],
            *(
                [local_status.get(ollama.get("state"), "Ollama has not been checked")]
                if mode != "offline" and "ollama" in route_provider_names
                else []
            ),
            "If a cloud provider fails: "
            + {
                "local_only": "Try the local model",
                "explicit_external": "Try an eligible cloud provider when separately authorized",
            }.get(config.providers.fallback, "Stop"),
            f"Cloud processing: {enabled(config.providers.allow_external)}",
            f"Send images to cloud providers: {enabled(config.providers.allow_external_images)}",
            f"Cloud reassessment: {enabled(config.providers.allow_external_reassessment)}",
            (
                "Background cloud processing: "
                + enabled(config.providers.allow_unattended_external)
                + (
                    f" · {config.providers.unattended_max_requests_per_day} requests per day"
                    if config.providers.allow_unattended_external
                    else ""
                )
            ),
        ],
        "models": [
            *(
                [
                    f"{name}: "
                    + (
                        media.get("resolved_tools", {}).get(name) or "Available on PATH"
                        if tools[tool]["available"]
                        else "Unavailable"
                    )
                    for name, tool in (
                        ("FFmpeg", "ffmpeg"),
                        ("FFprobe", "ffprobe"),
                        ("yt-dlp", "yt_dlp"),
                    )
                ]
                if tools
                else ["Media tools have not been checked."]
            ),
            f"Whisper: {configured_model_path(config)}",
            (
                "Whisper model verified"
                if whisper.get("verified")
                else "Whisper model not verified"
                if whisper
                else "Whisper has not been checked."
            ),
            f"On-screen text: {ocr_description}",
        ],
        "storage": [
            f"Downloaded videos: {retention_label(config.retention.video, config.retention.keep_video)}",
            f"Minimum free memory: {config.watch.min_memory_mib} MiB",
            f"Minimum free disk space: {config.watch.min_disk_mib} MiB",
            f"Minimum free GPU memory: {config.watch.min_gpu_mib} MiB",
        ],
        "obsidian": [
            str(config.vault) if config.vault else "Off",
            *(
                [f"Write vault notes in the background: {enabled(config.service.write_note)}"]
                if config.vault
                else []
            ),
        ],
        "capture": [
            str(config.capture.directory) if config.capture.directory else "Capture folder: Off",
            f"Download public videos automatically: {enabled(config.automatic_download)}",
        ],
        "telegram": [
            "Paired and consent recorded"
            if telegram.get("paired") and telegram.get("consented")
            else "Pair after saving"
            if config.telegram_enabled
            else "Intentionally disabled",
            *(
                [f"Authorized account ID: {config.telegram_user_id}"]
                if config.telegram_enabled and config.telegram_user_id
                else []
            ),
        ],
        "permissions": [
            *access,
            "Consultation policy: "
            + dict(FIELDS["agents.consultation_policy"].choices)[config.agents.consultation_policy],
            *[f"{client_names.get(c, c)} · connect after saving" for c in clients],
            *(
                [f"Project folder: {draft.get('agent_project', '')}"]
                if clients and draft.get("agent_scope", "project") == "project"
                else ["Connection scope: Across your projects"]
                if clients
                else []
            ),
        ],
        "tray": [
            schedule[schedule_value],
            f"Tray notifications: {enabled(config.tray.notifications)}",
            f"Automatic update checks: {enabled(config.updates.automatic)}",
        ],
    }


def selected_agents(draft):
    return list(
        dict.fromkeys(
            [
                *draft.get("agent_clients", []),
                *([draft["agent_client"]] if draft.get("agent_client") else []),
            ]
        )
    )


class SetupSession:
    def __init__(self, config=None, *, overrides=None, agent_user_root=None):
        self.path = config_path(config)
        self.overrides = overrides or {}
        self.agent_user_root = agent_user_root
        self.service = ConfigurationService(self.path, overrides=self.overrides)
        self.prepared = None
        self.draft = {}
        self.discovery = {}
        self.telegram_discovery = None
        self.recovered_owner = None

    def describe(self, only=None):
        exists = self.path.is_file()
        if exists:
            rows = self.service.inspect()["settings"]
        else:
            resolved = resolve_settings({}, self.path.parent, overrides=self.overrides)
            rows = [inspect_setting(key, resolved) for key in FIELDS if key not in SPECIAL]
        values = {row["key"]: row["effective"] for row in rows if row["key"] in FIELDS}
        for key in ROUTE_FIELDS | {"providers.fallback"}:
            values[key] = next((row["configured"] for row in rows if row["key"] == key), None) or ""
        active_provider = self.service.effective().providers.default if exists else ""
        values.update(
            mode="existing" if exists else "offline",
            external=active_provider if active_provider in dict(EXTERNAL) else EXTERNAL[0][0],
            agent_policy="",
            agent_client="",
            agent_project="",
            agent_scope="skip",
            agent_clients=[],
            agent_grants=[],
            vault_mode="keep" if exists else "skip",
            processing_schedule="keep" if exists else "demand",
            init_vault=False,
            start_at_login=False,
        )
        from akb.permissions import PERMISSIONS, PROFILES, PolicyStore
        from akb.setup_cli import DELEGATED_INBOX_PERMISSIONS
        from akb.telegram_crypto import MIN_PASSPHRASE

        if exists:
            try:
                _, policy = PolicyStore(self.path, Path(values["paths.workspace"])).load()
                values["agent_grants"] = sorted(policy.permissions)
                values["saved_agent_policy"] = policy.profile
            except AKBError:
                values["saved_agent_policy"] = "Policy needs review"
        fields = {
            "agent_grants": [
                (permission, PERMISSION_COPY[permission][0]) for permission in PERMISSIONS
            ]
        }
        return {
            "config": str(self.path),
            "existing": exists,
            "values": values,
            "interests": INTERESTS,
            "topic_groups": TOPIC_GROUPS,
            "broad_topics": {
                "intelligence.scope": list(BROAD_INTERESTS),
                "intelligence.categories": list(BROAD_CATEGORIES),
            },
            "mode_help": MODE_HELP,
            "provider_model_fields": PROVIDER_MODEL_FIELDS,
            "model_choices": MODEL_CHOICES,
            "agent_help": AGENT_HELP,
            "consultation_help": CONSULTATION_HELP,
            "permission_help": {key: help for key, (_, help) in PERMISSION_COPY.items()},
            "retention_saved": next(
                (row["configured"] is not None for row in rows if row["key"] == "retention.video"),
                False,
            ),
            "agent_presets": {
                **{
                    key: sorted(PROFILES[key])
                    for key in ("disabled", "read-only", "knowledge-editor", "knowledge-worker")
                },
                "inbox-capture": sorted(DELEGATED_INBOX_PERMISSIONS),
            },
            "topic_limits": CONSTRAINTS["topics"],
            "topic_defaults": {
                key: definition(key).default
                for key in ("intelligence.scope", "intelligence.categories")
            },
            "recovery_min_length": MIN_PASSPHRASE,
            "default_vault": str(self.path.parent / "AKB Notes"),
            "whisper_download": {
                "url": SMALL_EN.url,
                "size_mib": round(SMALL_EN.size / (1024 * 1024)),
            },
            "sections": [
                {
                    "id": key,
                    "title": label,
                    "intro": PAGES[key][0],
                    "help": PAGES[key][1],
                    "fields": [
                        {
                            **asdict(f),
                            "help": FIELD_HINTS.get(f.key, f.help),
                            "choices": fields.get(f.key, f.choices),
                        }
                        for f in section_fields
                    ],
                }
                for key, label, section_fields in SECTIONS
                if only is None or key == only
            ],
            "api_providers": [item for item in EXTERNAL if PROVIDER_SPECS[item[0]].auth_env],
        }

    def validate_sections(self, draft, section=None):
        """Validate draft fields without discovery, saving, or applying side effects."""
        issues = {}
        for section_id, _, fields in SECTIONS:
            if section is not None and section_id != section:
                continue
            for field in fields:
                key = field.key
                if key not in draft or key in SPECIAL:
                    continue
                if (
                    draft.get("search.semantic") is False
                    and key.startswith("search.")
                    and key not in {"search.semantic", "search.scope"}
                    or draft.get("vault_mode") == "skip"
                    and key == "paths.vault"
                    or draft.get("telegram.enabled") is False
                    and key == "telegram.user_id"
                    or draft.get("ocr.enabled") is False
                    and key.startswith("ocr.")
                    and key != "ocr.enabled"
                    or draft.get("mode") == "offline"
                    and key.startswith(("providers.", "ollama."))
                ):
                    continue
                value = draft[key]
                if value in ("", None) and (
                    key in OPTIONAL_PATHS
                    or key in ROUTE_FIELDS
                    or key.endswith("_model")
                    or key == "providers.fallback"
                ):
                    continue
                spec = definition(key)
                try:
                    normalized = validate_value(key, value, self.path.parent)
                    if field.kind == "topics" and len(normalized) != len(value):
                        issues[key] = (
                            "Remove repeated entries. Names are compared without matching capitalization."
                        )
                except (AKBError, OSError, ValueError):
                    if field.kind == "topics":
                        limits = CONSTRAINTS["topics"]
                        message = (
                            f"Select {limits['min_items']} to {limits['max_items']} entries. "
                            f"Each can contain up to {limits['max_item_length']} characters."
                        )
                    elif spec.bounds:
                        lo, hi = spec.bounds
                        message = f"Enter a whole number from {lo:,} to {hi:,}."
                    elif field.kind in {"folder", "file"}:
                        message = "Choose a valid local " + field.kind + "."
                    elif field.kind == "retention":
                        message = "Choose a retention period from 0 to 9,999 days."
                    elif key == "telegram.user_id":
                        message = "Enter a positive numeric Telegram account ID, or leave it blank."
                    elif key == "ollama.endpoint":
                        message = "Enter a local HTTP address such as http://127.0.0.1:11434."
                    else:
                        message = f"{field.label}: use the format shown in the field description."
                        if spec.kind == "provider_model":
                            message = (
                                "Remove spaces from the model ID. Copy the exact ID from the provider."
                                if isinstance(value, str) and any(c.isspace() for c in value)
                                else "Use 1 to 128 characters. Start with a letter or digit and use only letters, digits, . _ : / or -."
                            )
                    issues[key] = message
        if (
            section in (None, "permissions")
            and draft.get("agent_scope", "project") == "project"
            and selected_agents(draft)
        ):
            project = Path(draft.get("agent_project") or "")
            if not project.is_absolute() or not project.is_dir():
                issues["agent_project"] = (
                    "Choose an existing project folder for the selected clients."
                )
        if section in (None, "obsidian") and draft.get("vault_mode") == "existing":
            vault = draft.get("paths.vault", self.describe()["values"]["paths.vault"])
            try:
                present = bool(vault and local_path(vault, self.path.parent).is_dir())
            except (AKBError, OSError, ValueError):
                present = False
            if not present:
                issues["paths.vault"] = "Choose the folder of an existing Obsidian vault."
        if section in (None, "relevance") and (
            "search.semantic" in draft or "search.embedding_model" in draft
        ):
            saved = self.describe()["values"]
            if draft.get("search.semantic", saved["search.semantic"]) and not draft.get(
                "search.embedding_model", saved["search.embedding_model"]
            ):
                issues["search.embedding_model"] = (
                    "Choose an installed Ollama embedding model or turn off search by meaning."
                )
        return issues

    def feature_config(self, draft):
        """Project only the fields needed for read-only prerequisite checks."""
        updates = {}
        resets = []
        for key, value in draft.items():
            if key not in FIELDS or not (
                key.startswith(("ocr.", "tools.", "whisper.", "search."))
                or key in {"ollama.endpoint", "paths.workspace"}
            ):
                continue
            if (
                draft.get("search.semantic") is False
                and key.startswith("search.")
                and key != "search.semantic"
            ):
                continue
            if (
                draft.get("ocr.enabled") is False
                and key.startswith("ocr.")
                and key != "ocr.enabled"
            ):
                continue
            if value in ("", None):
                resets.append(key)
            else:
                updates[key] = value
        return self.service.projected(self.service.prepare(updates=updates, resets=tuple(resets)))

    def prerequisites(self, draft, section=None):
        from akb.intelligence import ocr
        from akb.media import check_tool
        from akb.models import configured_model
        from akb.semantic import local_model
        from akb.setup_service import detect_hardware

        issues = {}
        if section not in (None, "models", "relevance", "capture"):
            return issues
        if section == "relevance":
            draft = {
                key: value
                for key, value in draft.items()
                if key.startswith("search.") or key == "ollama.endpoint"
            }
        elif section is not None:
            draft = {
                key: value
                for key, value in draft.items()
                if key.startswith(("ocr.", "whisper.", "tools."))
                or key in {"paths.workspace", "media.automatic_download"}
            }
        config = self.feature_config(draft)
        if (
            section in (None, "relevance")
            and config.search.semantic
            and any(
                k.startswith("search.") and k != "search.scope" or k == "ollama.endpoint"
                for k in draft
            )
        ):
            try:
                local_model(config, timeout=3)
            except AKBError:
                issues["search.embedding_model"] = (
                    "Start local Ollama and select an installed embedding model, or switch off search by meaning."
                )
        if section in (None, "models", "capture"):
            required = set()
            if config.ocr.enabled and any(k.startswith(("ocr.", "tools.ff")) for k in draft):
                required.update(("ffmpeg", "ffprobe"))
                interpreter = config.ocr.python or sys.executable
                if not self.check_paddle(interpreter):
                    issues["ocr.python"] = (
                        "Choose a trusted Python with PaddleOCR and PaddlePaddle installed or turn off on-screen text."
                    )
                try:
                    ocr.model_paths(config.ocr)
                except AKBError:
                    issues["ocr.detection_dir"] = (
                        "Select both local PaddleOCR inference folders or turn off on-screen text."
                    )
                if config.ocr.device.startswith("gpu:"):
                    devices = detect_hardware(config.workspace)["nvidia_gpus"]
                    if (
                        int(config.ocr.device.split(":")[1]) >= len(devices)
                        or paddle_build(interpreter) == "CPU"
                    ):
                        issues["ocr.device"] = (
                            "Select CPU or choose a GPU PaddlePaddle environment and a detected NVIDIA device."
                        )
                if not issues.keys() & {"ocr.python", "ocr.device", "ocr.detection_dir"}:
                    try:
                        ocr.invoke(config.ocr, config.ocr.device, [], check=True)
                    except AKBError:
                        issues["ocr.python"] = (
                            "The selected environment failed its Paddle package check. Verify the Python path and CPU or GPU build."
                        )
            if any(k.startswith("whisper.") and draft[k] for k in draft) or (
                config.model is not None and "tools.ffmpeg" in draft
            ):
                required.update(("ffmpeg", "ffprobe"))
                try:
                    configured_model(config)
                except (AKBError, OSError):
                    issues["whisper.model"] = (
                        "Choose a valid GGML file and its trusted checksum or clear the custom model."
                    )
                try:
                    check_tool(
                        config.ffmpeg, ["-hide_banner", "-h", "filter=whisper"], "Filter whisper"
                    )
                except AKBError:
                    issues["tools.ffmpeg"] = (
                        "Choose an FFmpeg build with the Whisper filter for speech recognition."
                    )
            if draft.get("media.automatic_download", config.automatic_download) and (
                "media.automatic_download" in draft or any(k.startswith("tools.") for k in draft)
            ):
                required.update(("ffmpeg", "ffprobe", "yt_dlp"))
            for tool in ("ffmpeg", "ffprobe", "yt_dlp"):
                key = "tools." + tool
                if tool in required or key in draft:
                    try:
                        check_tool(
                            getattr(config, tool),
                            ["--ignore-config", "--no-plugin-dirs", "--version"]
                            if tool == "yt_dlp"
                            else ["-version"],
                            None if tool == "yt_dlp" else tool + " version",
                        )
                    except AKBError:
                        issues[key] = (
                            f"Select a working {FIELDS[key].label} on Media tools or disable the feature that needs it."
                        )
        return issues

    def check_agent_connections(self, scope, project, clients):
        if scope not in {"project", "user"}:
            raise RequestError("Choose where AKB should connect first.", "invalid_request")
        target = Path(project) if project else None
        if scope == "project" and (
            target is None or not target.is_absolute() or not target.is_dir()
        ):
            raise RequestError("Choose an existing project folder.", "invalid_request")
        if not isinstance(clients, list) or any(name not in CLIENTS for name in clients):
            raise RequestError("Choose clients from the list.", "invalid_request")
        results = {}
        for name in clients:
            try:
                results[name] = registration_status(
                    name,
                    self.path.absolute(),
                    scope=scope,
                    project=target,
                    user_root=self.agent_user_root,
                )
            except (AKBError, OSError):
                results[name] = "unreadable"
        return results

    def locations(self, draft):
        value = draft.get("paths.workspace") or self.describe()["values"]["paths.workspace"]
        path = local_path(value, self.path.parent)
        folder = next((p for p in (path, *path.parents) if p.is_dir()), None)
        try:
            free = shutil.disk_usage(folder).free if folder else None
        except OSError:
            free = None
        return {
            "workspace": str(path),
            "free_bytes": free,
            "extension": str(Path(__file__).with_name("browser")),
            "downloads": str(downloads_folder()),
        }

    def route_preview(self, draft):
        allowed = {
            key
            for key in FIELDS
            if key.startswith(("providers.", "ollama."))
            or key in {"mode", "external", "intelligence.vision"}
        }
        prepared, previous = self.prepared, self.draft
        try:
            inputs = {k: v for k, v in draft.items() if k in allowed}
            # Preview only valid fields. Keep the original draft for Review and save.
            for key in self.validate_sections(inputs):
                inputs.pop(key, None)
            return self.preview(inputs)["routes"]
        finally:
            self.prepared, self.draft = prepared, previous

    def available_models(self, draft, provider):
        if provider not in dict(EXTERNAL) or not PROVIDER_SPECS[provider].auth_env:
            raise RequestError("Choose a supported API provider.", "invalid_request")
        prepared, previous = self.prepared, self.draft
        try:
            invalid = self.validate_sections(draft, "intelligence")
            self.preview(
                {
                    key: value
                    for key, value in draft.items()
                    if key not in invalid
                    and (
                        key in {"mode", "external", "paths.workspace", "intelligence.vision"}
                        or key.startswith(("providers.", "ollama."))
                    )
                }
            )
            config = self.service.projected(self.prepared)
        finally:
            self.prepared, self.draft = prepared, previous
        suggestions = MODEL_CHOICES[provider]
        available = list_api_model_ids(config, provider, generation_choices=suggestions)
        return [model for model in suggestions if model in available] + sorted(
            available - suggestions.keys()
        )

    def resource_suggestion(self, draft):
        from akb.setup_service import detect_hardware, load_or_default_config

        workspace = Path(self.locations(draft)["workspace"])
        current = load_or_default_config(self.path, overrides=self.overrides)
        mode = draft.get("mode", "existing")
        effective = intelligence_mode(current)["mode"] if mode == "existing" else mode
        ocr_enabled = draft.get("ocr.enabled", current.ocr.enabled)
        ocr_device = draft.get("ocr.device", current.ocr.device)
        gpu = (ocr_enabled and ocr_device.startswith("gpu:")) or draft.get(
            "whisper.gpu", current.gpu
        )
        profile = "nvidia-gpu" if gpu else "core" if mode == "offline" else "custom"
        recommendation = recommend_watch_thresholds(
            detect_hardware(workspace), profile, "hybrid" if gpu else effective
        )
        return {key: value for key, value in recommendation.items() if key.startswith("watch.")}

    def discover(self, answers=None):
        from akb.setup_service import detect_environment, detect_hardware

        answers = answers or {}
        locations = self.locations(answers)
        prepared, previous = self.prepared, self.draft
        try:
            self.preview(
                {
                    key: value
                    for key, value in answers.items()
                    if key == "paths.workspace"
                    or key in {"mode", "external", "intelligence.vision"}
                    or key.startswith(("providers.", "ollama.", "ocr.", "whisper.", "tools."))
                }
            )
            config = self.service.projected(self.prepared)
        finally:
            self.prepared, self.draft = prepared, previous
        environment = detect_environment(config)
        environment["resolved_tools"] = {
            name: shutil.which(value)
            for name, value in {
                "FFmpeg": config.ffmpeg,
                "FFprobe": config.ffprobe,
                "yt-dlp": config.yt_dlp,
            }.items()
        }
        interpreter = config.ocr.python or sys.executable
        environment["ocr"]["interpreter"] = str(interpreter)
        environment["ocr"]["paddle_available"] = self.check_paddle(interpreter)
        from akb.intelligence import ocr

        environment["ocr"]["build"] = paddle_build(interpreter)
        if environment["ocr"].get("models_available"):
            environment["ocr"]["folders"] = [str(path) for path in ocr.model_paths(config.ocr)]
        endpoint = config.ollama.endpoint
        ollama_installed = bool(shutil.which("ollama"))
        local_app_data = os.environ.get("LOCALAPPDATA")
        if os.name == "nt" and local_app_data and not ollama_installed:
            ollama_installed = (Path(local_app_data) / "Programs/Ollama/ollama.exe").is_file()
        try:
            loopback_endpoint(endpoint)
        except AKBError:
            is_local = False
        else:
            is_local = True
        uses_ollama = (
            answers.get("mode") != "fully_external"
            or config.providers.fallback == "local_only"
            or any(route["provider"] == "ollama" for route in effective_routes(config))
        )
        if not uses_ollama:
            catalog = {}
        elif is_local:
            bounded = replace(config, ollama=replace(config.ollama, timeout=2, retries=0))
            try:
                catalog = discover_models(bounded, "ollama")
            except AKBError:
                catalog = {}
        else:
            catalog = {}
        models = catalog.get("models", [])
        if models:
            probe = Ollama(replace(config.ollama, timeout=1, retries=0))

            def capabilities(item):
                try:
                    data = probe.request("/api/show", {"model": item["id"]})
                except AKBError:
                    return []
                values = data.get("capabilities")
                return (
                    [value for value in values if isinstance(value, str)]
                    if isinstance(values, list)
                    else []
                )

            # Keep checks bounded even when a computer has many downloaded models.
            selected = {
                model_for_provider(config, "ollama", operation=op, vision=op == "vision")
                for op in ROUTES
            } | {config.ollama.model}
            candidates = sorted(models, key=lambda item: item["id"] not in selected)[:18]
            with ThreadPoolExecutor(max_workers=6) as pool:
                for item, features in zip(
                    candidates, pool.map(capabilities, candidates), strict=True
                ):
                    item["capabilities"] = features
        ollama_state = (
            "not_checked"
            if not uses_ollama
            else "models_found"
            if models
            else "no_models"
            if catalog.get("discovery_mode") == "local_installed"
            else "unreachable"
            if is_local
            else "address_requires_review"
        )
        hardware = detect_hardware(config.workspace)
        mode = intelligence_mode(config)["mode"]
        gpu_ocr = config.ocr.enabled and config.ocr.device.startswith("gpu:")
        gpu_media = gpu_ocr or config.gpu
        profile = (
            "nvidia-gpu" if gpu_media else "core" if answers.get("mode") == "offline" else "custom"
        )
        limits = recommend_watch_thresholds(hardware, profile, "hybrid" if gpu_media else mode)
        self.discovery = {
            **locations,
            "hardware": hardware,
            "environment": environment,
            "models": models,
            "ollama": {"state": ollama_state, "endpoint": endpoint, "installed": ollama_installed},
            "resource_suggestion": {
                key: value for key, value in limits.items() if key.startswith("watch.")
            },
        }
        return self.discovery

    @staticmethod
    def check_paddle(interpreter):
        probe = (
            "from importlib.util import find_spec; "
            "raise SystemExit(not (find_spec('paddle') and find_spec('paddleocr')))"
        )
        clean = {
            name: value
            for name, value in os.environ.items()
            if not name.upper().endswith(("_API_KEY", "_TOKEN"))
        }
        try:
            return (
                subprocess.run(
                    [str(interpreter), "-I", "-c", probe],
                    env=clean,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                    **no_console_options(),
                ).returncode
                == 0
            )
        except (OSError, subprocess.TimeoutExpired):
            return False

    def preview(self, draft):
        self.prepared = None
        self.draft = {}
        if not isinstance(draft, dict) or set(draft) - FIELDS.keys():
            raise RequestError("One or more setup fields are unknown.", "invalid_request")
        for key, value in draft.items():
            field = FIELDS[key]
            if field.kind == "choice" and value not in dict(field.choices):
                raise RequestError(f"{field.label}: choose an available option.", "invalid_request")
            if field.kind == "bool" and type(value) is not bool:
                raise RequestError(f"{field.label}: choose On or Off.", "invalid_request")
            if field.kind == "number" and type(value) is not int:
                raise RequestError(f"{field.label}: enter a whole number.", "invalid_request")
            if field.kind == "multichoice":
                from akb.permissions import PERMISSIONS

                choices = PERMISSIONS if key == "agent_grants" else dict(field.choices)
                if not isinstance(value, list) or any(
                    not isinstance(v, str) or v not in choices for v in value
                ):
                    raise RequestError(
                        f"{field.label}: choose from the listed options.", "invalid_request"
                    )
        draft = draft.copy()
        if draft.get("search.semantic") is False:
            for key in ("search.embedding_model", "search.dimensions", "search.gpu"):
                draft.pop(key, None)
        agent_scope = draft.get("agent_scope", "project")
        clients = selected_agents(draft) if agent_scope != "skip" else []
        if clients:
            agent_status = self.check_agent_connections(
                agent_scope, draft.get("agent_project", ""), clients
            )
        else:
            draft.pop("agent_client", None)
            draft.pop("agent_clients", None)
            agent_status = {}
        if draft.get("mode") == "offline":
            for key in tuple(draft):
                if key == "ollama.endpoint" and draft.get("search.semantic"):
                    continue
                if key.startswith(("providers.", "ollama.")) or key == "intelligence.vision":
                    del draft[key]
            draft["intelligence.vision"] = False
        if draft.get("telegram.enabled") is False:
            draft.pop("telegram.user_id", None)
        if draft.get("ocr.enabled") is False:
            for key in ("ocr.device", "ocr.python", "ocr.detection_dir", "ocr.recognition_dir"):
                draft.pop(key, None)
        if draft.get("vault_mode") == "skip":
            draft["paths.vault"] = ""
            draft["init_vault"] = False
        elif draft.get("vault_mode") == "create":
            draft["paths.vault"] = draft.get("paths.vault") or str(self.path.parent / "AKB Notes")
            draft.setdefault("init_vault", True)
        elif draft.get("vault_mode") == "existing" and not (
            draft.get("paths.vault") or self.describe()["values"]["paths.vault"]
        ):
            raise RequestError("Choose an existing Obsidian vault folder.", "invalid_request")
        schedule = draft.get("processing_schedule")
        if schedule and schedule != "keep":
            draft["start_at_login"] = schedule == "login"
        updates = {}
        resets = []
        mode = draft.get("mode", "existing")
        if mode not in dict(MODES):
            raise RequestError("Choose a processing mode.", "invalid_request")
        if mode == "offline":
            mode = "fully_local"
        routes = None
        saved = self.service.effective().providers if self.path.is_file() else None
        saved_default = saved.default if saved else ""
        external = draft.get("external") or (
            saved_default if saved_default in dict(EXTERNAL) else EXTERNAL[0][0]
        )
        if mode != "existing":
            routes = {
                op: value
                for op in ROUTES
                if (value := draft.get(f"providers.{op}", getattr(saved, op, None)))
                and (mode != "fully_local" or value == "ollama")
            }
            if draft.get("mode") == "offline":
                routes = {}
            if any(route not in PROVIDER_SPECS for route in routes.values()):
                raise RequestError("Choose a supported provider for each route.", "invalid_request")
            plan = build_intelligence_updates(
                mode=mode,
                external_provider=external,
                operation_providers=routes,
                allow_external_images=draft.get("providers.allow_external_images", False),
                allow_external_reassessment=draft.get(
                    "providers.allow_external_reassessment", False
                ),
                allow_unattended_external=draft.get("providers.allow_unattended_external", False),
                unattended_max_requests_per_day=draft.get(
                    "providers.unattended_max_requests_per_day"
                ),
                fallback=draft.get("providers.fallback") or None,
            )
            updates.update(plan["updates"])
            resets.extend(plan["resets"])
            # Store overrides only. Hybrid synthesis has a separate cloud mode default.
            for operation in ROUTES:
                if operation not in routes and not (mode == "hybrid" and operation == "synthesis"):
                    key = f"providers.{operation}"
                    updates.pop(key, None)
                    resets.append(key)
        for key, value in draft.items():
            if key in SPECIAL or (
                mode != "existing"
                and key
                in {
                    *ROUTE_FIELDS,
                    "providers.fallback",
                    "providers.allow_external_images",
                    "providers.allow_external_reassessment",
                    "providers.allow_unattended_external",
                    "providers.unattended_max_requests_per_day",
                }
            ):
                continue
            if value in ("", None) and (
                key in OPTIONAL_PATHS
                or key in ROUTE_FIELDS
                or key.endswith("_model")
                or key == "providers.fallback"
            ):
                resets.append(key)
            elif value not in ("", None):
                updates[key] = value
        if not self.path.exists() and "paths.workspace" not in updates:
            updates["paths.workspace"] = ".akb"
        prepared = self.service.prepare(
            updates=updates,
            resets=tuple(dict.fromkeys(key for key in resets if key not in updates)),
        )
        config = self.service.projected(prepared)
        if (
            config.search.semantic
            and not config.search.embedding_model
            and ("search.semantic" in draft or "search.embedding_model" in draft)
        ):
            raise RequestError("Select a local embedding model before enabling search by meaning.")
        if config.workspace.is_file():
            raise RequestError("Choose a folder for the workspace.", "invalid_request")
        if draft.get("vault_mode") == "existing" and (
            not config.vault or not config.vault.is_dir()
        ):
            raise RequestError("Choose an existing Obsidian vault folder.", "invalid_request")
        actions = (
            [f"Create workspace folder: {config.workspace}"]
            if not config.workspace.exists()
            else []
        )
        if (
            draft.get("capture.directory")
            and config.capture.directory
            and not config.capture.directory.exists()
        ):
            actions.append(f"Create capture folder: {config.capture.directory}")
        if draft.get("init_vault") and config.vault:
            actions.append(f"Prepare Obsidian vault: {config.vault}")
        if draft.get("agent_policy") or "agent_grants" in draft:
            actions.append("Update agent access")
        if "agents.consultation_policy" in updates:
            actions.append("Update managed agent skills for the selected consultation policy")
        if "not_configured" in agent_status.values():
            actions.append(
                "Register the selected agents for your Windows account"
                if agent_scope == "user"
                else "Register the selected agents in the selected project"
            )
        if draft.get("start_at_login"):
            actions.append("Register the monitor at sign-in")
        elif schedule in {"manual", "demand"} and self.path.is_file():
            from akb.service import service_status

            if service_status(config, self.path)["installed"]:
                actions.append("Remove sign-in startup for this workspace")
        routes = effective_routes(config, mode=mode, external=external, overrides=routes)
        media = self.discovery.get("environment", {})
        tools = media.get("tools", {})
        whisper = media.get("whisper", {})
        ocr = media.get("ocr", {})
        readiness = {
            name: (
                "Detected"
                if tools.get(key, {}).get("available")
                else "Setup required"
                if tools
                else "Not verified"
            )
            for name, key in (("FFmpeg", "ffmpeg"), ("FFprobe", "ffprobe"), ("yt-dlp", "yt_dlp"))
        }
        readiness["Speech transcription"] = (
            "Ready"
            if whisper.get("verified") and tools.get("ffmpeg_whisper", {}).get("available")
            else "Verified model. FFmpeg setup required"
            if whisper.get("verified")
            else "Setup required. Choose or download a verified model."
            if whisper
            else "Not verified"
        )
        readiness["Read text in frames"] = (
            "Disabled"
            if not config.ocr.enabled
            else "Detected. Compatibility not verified"
            if ocr.get("paddle_available") and ocr.get("models_available")
            else "Setup required"
        )
        self.prepared = prepared
        self.draft = draft
        return {
            **self.prepared.report,
            "actions": actions,
            "routes": routes,
            "processing_later": draft.get("mode") == "offline",
            "agent_registration": agent_status,
            "media_readiness": readiness,
            "review_topics": {
                "Interests": config.intelligence.scope,
                "Categories": config.intelligence.categories,
            },
            "summary": setup_summary_rows(config, draft, routes, self.discovery, self.path),
        }

    def apply(self):
        if self.prepared is None:
            raise RequestError("Review your settings before saving.", "confirmation_required")
        initial_setup = not self.path.exists()
        report = self.service.apply(self.prepared)
        self.prepared = None
        config = self.service.effective()
        from akb.service import SchedulerError

        failures = []
        explanations = {}
        actions = {"Workspace folder": lambda: config.workspace.mkdir(parents=True, exist_ok=True)}
        if self.draft.get("capture.directory") and config.capture.directory is not None:
            actions["Capture folder"] = lambda: config.capture.directory.mkdir(
                parents=True, exist_ok=True
            )
        if self.draft.get("init_vault") and config.vault is not None:
            actions["Obsidian folders"] = lambda: init_vault(config.vault)
        if self.draft.get("agent_policy") or "agent_grants" in self.draft:
            from akb.permissions import PolicyStore
            from akb.setup_cli import _apply_agent_policy

            def update_policy():
                if self.draft.get("agent_policy") and "agent_grants" not in self.draft:
                    _apply_agent_policy(self.path, config.workspace, self.draft["agent_policy"])
                if "agent_grants" in self.draft:
                    store = PolicyStore(self.path, config.workspace)
                    revision, policy = store.load()
                    permissions = frozenset(self.draft["agent_grants"])
                    if policy.permissions != permissions:
                        store.save(
                            revision, replace(policy, profile="custom", permissions=permissions)
                        )

            actions["Agent access"] = update_policy
        clients = selected_agents(self.draft)
        scope = self.draft.get("agent_scope", "project")
        project = self.draft.get("agent_project", "")
        schedule = self.draft.get("processing_schedule")
        consultation_changed = "agents.consultation_policy" in self.draft
        if (
            self.draft.get("start_at_login")
            or clients
            or consultation_changed
            or schedule in {"manual", "demand"}
        ):
            from akb.service import install_service

            def register_agent(client):
                state = self.check_agent_connections(scope, project, [client])[client]
                if state == "configured":
                    return
                if state != "not_configured":
                    raise RequestError("Review the agent’s existing AKB connection first.")
                install_integration(
                    client,
                    self.path,
                    scope=scope,
                    target=Path(project) if scope == "project" else self.agent_user_root,
                )

            def sync_managed_agents():
                sync_integrations(self.path, scope="user", target=self.agent_user_root)
                if scope == "project" and project and Path(project).is_dir():
                    sync_integrations(self.path, scope="project", target=Path(project))

            def start_at_login():
                install_service(config, self.path)

            for client in clients:
                actions[f"Connect {client}"] = lambda client=client: register_agent(client)
            if consultation_changed:
                actions["Update managed agent skills"] = sync_managed_agents
            if self.draft.get("start_at_login"):
                actions["Login registration"] = start_at_login
                if initial_setup:
                    from akb.service import start_service

                    def start_monitor():
                        if (
                            "Login registration" not in failures
                            and "Workspace folder" not in failures
                        ):
                            start_service(config, self.path)

                    actions["Start background monitor"] = start_monitor
            elif schedule in {"manual", "demand"}:
                from akb.service import service_status, uninstall_service

                def remove_login():
                    if service_status(config, self.path)["installed"]:
                        uninstall_service(config, self.path)

                actions["Remove sign-in startup"] = remove_login
        for label, perform in actions.items():
            try:
                perform()
            except (AKBError, OSError, subprocess.TimeoutExpired) as error:
                failures.append(label)
                if isinstance(error, SchedulerError):
                    explanations[label] = str(error)
                elif isinstance(error, subprocess.TimeoutExpired):
                    explanations[label] = (
                        "The operation timed out. Check its status before retrying."
                    )
        return {
            "saved": True,
            "initial_setup": initial_setup,
            "report": report,
            "pending_actions": failures,
            "action_errors": explanations,
            "semantic_enabled": config.search.semantic,
            "telegram_enabled": config.telegram_enabled,
            "telegram_owner": config.telegram_user_id,
            "api_providers": [
                [provider, label]
                for provider, label in EXTERNAL
                if config.providers.allow_external
                and provider in config.providers.allowed_external
                and PROVIDER_SPECS[provider].auth_env
            ],
            "capture_enabled": config.capture.directory is not None,
            "workspace": str(config.workspace),
            "vault": str(config.vault) if config.vault else "",
            "processing_later": self.draft.get("mode") == "offline",
            "connected_projects": [
                dict(FIELDS["agent_clients"].choices).get(client, client)
                for client in clients
                if f"Connect {client}" not in failures
            ],
        }


def telegram_setup_action(session, action, request):
    import time

    from akb.credentials import parse_telegram_token
    from akb.storage import database
    from akb.telegram_api import require_enabled
    from akb.telegram_cli import _lock, identify_owner, pair_bot
    from akb.telegram_privacy import NOTICE, accept, disclosure, export_key, init_key

    config = session.service.effective()
    require_enabled(config)
    if action == "telegram_status":
        from akb.telegram_cli import status

        return status(config)
    if action == "telegram_test":
        from akb.telegram_cli import run_sync

        result = run_sync(config)
        return {"received": result["received"], "reason_code": result["reason_code"]}
    if action == "telegram_notice":
        return disclosure()
    if action == "telegram_identify":
        session.telegram_discovery = session.recovered_owner = None
        token = parse_telegram_token(request["token"])
        found = identify_owner(config, token)
        session.telegram_discovery = (
            hashlib.sha256(token.reveal().encode()).digest(),
            {str(user) for user in found["user_ids"]},
        )
        return found
    if action in {"telegram_pair", "telegram_recovery"}:
        token = parse_telegram_token(request["token"])
        owner = str(request["owner"])
        discovery = session.telegram_discovery
        if (
            not discovery
            or discovery[0] != hashlib.sha256(token.reveal().encode()).digest()
            or owner not in discovery[1]
        ):
            raise RequestError("Find your account again.", "telegram_discovery_required")
        if action == "telegram_pair":
            if owner != session.recovered_owner or owner != str(config.telegram_user_id):
                raise RequestError(
                    "Save recovery for this account first.", "telegram_discovery_required"
                )
            result = pair_bot(config, lambda: token)
            session.telegram_discovery = session.recovered_owner = None
            return result
    if action != "telegram_recovery":
        raise RequestError("Unknown Telegram setup action.", "invalid_request")
    if request["notice"] != NOTICE:
        raise RequestError(
            "Review the current Telegram notice before accepting.", "invalid_request"
        )
    session.recovered_owner = None
    prepared = session.service.prepare(updates={"telegram.user_id": owner})
    session.service.apply(prepared)
    config = session.service.effective()
    with _lock(config), database(config.database) as connection:
        accept(connection, config.telegram_user_id, NOTICE, time.time())
        init_key(connection, time.time())
        result = export_key(connection, config, Path(request["file"]), request["passphrase"])
        session.recovered_owner = owner
        return result


def serve(config):
    """Private owner-only transport for the installed Windows setup executable."""
    from contextlib import redirect_stdout

    from akb.credentials import remove_rest_key, save_rest_key

    session = SetupSession(config)
    for line in iter(lambda: sys.stdin.readline(262145), ""):
        if len(line) > 262144 or not line.endswith("\n"):
            return 2
        try:
            request = json.loads(line)
            if request["version"] != 1:
                raise RequestError("Use the matching AKB Setup version.", "invalid_request")
            action = request["action"]
            with redirect_stdout(sys.stderr):
                if action == "describe":
                    data = session.describe()
                elif action == "discover":
                    data = session.discover(request.get("draft"))
                elif action == "locations":
                    data = session.locations(request.get("draft", {}))
                elif action == "validate":
                    data = session.validate_sections(request["draft"], request.get("section"))
                    if not data and request.get("prerequisites"):
                        data = session.prerequisites(request["draft"], request.get("section"))
                elif action == "embeddings":
                    data = embedding_models(session.feature_config(request["draft"]))
                elif action == "media_candidates":
                    inputs = request["draft"].copy()
                    for key in session.validate_sections(inputs):
                        inputs.pop(key, None)
                    data = media_candidates(
                        session.feature_config(inputs), session.discovery["environment"]
                    )
                elif action == "resources":
                    data = session.resource_suggestion(request["draft"])
                elif action == "obsidian_vaults":
                    data = known_obsidian_vaults()
                elif action == "agent_status":
                    data = session.check_agent_connections(
                        request.get("scope", "project"),
                        request.get("project", ""),
                        request.get("clients", list(CLIENTS)),
                    )
                elif action == "capture_check":
                    from akb.capture_cli import run_scan

                    result = run_scan(session.service.effective(), limit=20, dry_run=True)
                    data = {
                        key: result[key] for key in ("accepted", "duplicate", "rejected", "waiting")
                    }
                elif action == "routes":
                    data = session.route_preview(request.get("draft", {}))
                elif action == "available_models":
                    data = session.available_models(request["draft"], request["provider"])
                elif action == "preview":
                    data = session.preview(request["draft"])
                elif action == "apply":
                    data = session.apply()
                elif action.startswith("telegram_"):
                    data = telegram_setup_action(session, action, request)
                elif action in {"save_key", "remove_key"}:
                    workspace = session.service.effective().workspace
                    if action == "save_key":
                        save_rest_key(workspace, request["provider"], request["key"])
                    else:
                        remove_rest_key(workspace, request["provider"])
                    data = {"updated": True}
                else:
                    raise RequestError("Unknown setup action.", "invalid_request")
            response = {"ok": True, "data": data}
        except (ValueError, TypeError, KeyError, AttributeError):
            response = {"ok": False, "message": "AKB Setup received an invalid request."}
        except AKBError as exc:
            response = {"ok": False, "message": str(exc), "code": getattr(exc, "code", "")}
        except OSError:
            response = {"ok": False, "message": "AKB could not access the selected file or folder."}
        print(json.dumps(response, ensure_ascii=True), flush=True)
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(2)
    raise SystemExit(serve(Path(sys.argv[1])))
