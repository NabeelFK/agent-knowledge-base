"""Interactive terminal onboarding wizard and noninteractive setup CLI."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from akb.agents import sync_integrations
from akb.config import CONSULTATION_POLICIES, MAX_DAILY_REQUESTS, config_path, load_config
from akb.errors import AKBError, RequestError
from akb.intelligence.providers import PROVIDER_SPECS, discover_models, model_for_provider
from akb.permissions import PROFILES as PERMISSION_PROFILES
from akb.permissions import PolicyStore
from akb.queries import add_json, emit
from akb.setup_service import (
    BROAD_CATEGORIES,
    BROAD_INTERESTS,
    DOMAIN_PRESETS,
    INTELLIGENCE_MODES,
    PROFILES,
    apply_setup_plan,
    build_intelligence_updates,
    build_profile_updates,
    detect_environment,
    detect_hardware,
    load_or_default_config,
    migrate_legacy_notes,
    plan_note_migration,
    provider_tier_catalog,
    recommend_setup,
    recommend_watch_thresholds,
    setup_summary,
)
from akb.telegram_privacy import NOTICE

WIZARD_SECTIONS = (
    "paths",
    "profile",
    "topics",
    "relevance",
    "intelligence",
    "models",
    "storage",
    "obsidian",
    "capture",
    "telegram",
    "agents",
    "permissions",
    "tray",
)

DELEGATED_INBOX_PERMISSIONS = frozenset(
    PERMISSION_PROFILES["read-only"] | {"inbox.submit", "sources.register"}
)


def add_setup_parser(commands) -> None:
    setup = commands.add_parser(
        "setup",
        help="Run the interactive onboarding wizard, detect hardware, or configure AKB",
    )
    setup.add_argument(
        "--non-interactive",
        action="store_true",
        help="Apply selected options without interactive prompts (for scripts and coding agents)",
    )
    setup.add_argument("--plain", action="store_true", help="Use the line-by-line setup prompts")
    setup.add_argument(
        "--only",
        choices=WIZARD_SECTIONS,
        help="Re-run one configuration section without repeating the full wizard",
    )
    setup.add_argument(
        "--profile",
        choices=tuple(PROFILES),
        help="Installation profile (core, local-cpu, nvidia-gpu, custom)",
    )
    setup.add_argument(
        "--intelligence-mode",
        choices=INTELLIGENCE_MODES,
        help="Intelligence mode (fully_local default, hybrid, or fully_external cloud)",
    )
    setup.add_argument(
        "--external-provider",
        choices=tuple(pid for pid in PROVIDER_SPECS if pid != "ollama"),
        help="Primary external provider when using hybrid or fully_external mode",
    )
    setup.add_argument(
        "--ollama-model",
        help="Local Ollama text model name (for fully_local or hybrid mode)",
    )
    setup.add_argument(
        "--allow-external-images",
        action="store_true",
        help="Explicitly allow external image transmission in hybrid or fully_external mode",
    )
    setup.add_argument(
        "--allow-external-reassessment",
        action="store_true",
        help="Explicitly allow external reassessment in hybrid or fully_external mode",
    )
    setup.add_argument(
        "--allow-unattended-external",
        action="store_true",
        help="Explicitly opt in to bounded unattended background external processing (non-experimental providers only)",
    )
    setup.add_argument(
        "--unattended-daily-requests",
        type=int,
        help="Daily external AI request allowance for background and manual processing (1-5000, recommended default: 50; not a guaranteed monetary spending limit)",
    )
    setup.add_argument("--vault", type=Path, help="Optional Obsidian vault directory")
    setup.add_argument(
        "--init-vault",
        action="store_true",
        help="Initialize the Obsidian vault scaffold when paths.vault is configured",
    )
    setup.add_argument(
        "--topic",
        action="append",
        default=[],
        help="Knowledge scope topic (repeat to supply multiple topics)",
    )
    setup.add_argument(
        "--category",
        action="append",
        default=[],
        help="Knowledge extraction category (repeat to supply multiple categories)",
    )
    setup.add_argument(
        "--search-scope",
        choices=("effective", "completed"),
        help="Default search scope (effective or completed)",
    )
    setup.add_argument("--capture-dir", type=Path, help="Optional local capture folder")
    setup.add_argument(
        "--automatic-download",
        choices=("true", "false"),
        help="Explicit opt-in for automatic monitor video downloads (default: false)",
    )
    setup.add_argument(
        "--agent-profile",
        choices=("disabled", "read-only", "knowledge-editor", "inbox-capture", "knowledge-worker"),
        help="Optional local MCP agent permission preset",
    )
    setup.add_argument(
        "--consultation-policy",
        choices=CONSULTATION_POLICIES,
        help="When connected agents are encouraged to consult existing AKB knowledge (explicit, context_aware, always)",
    )
    setup.add_argument(
        "--tray-notifications",
        choices=("true", "false"),
        help="Enable or disable optional tray/menu bar desktop notifications",
    )
    setup.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview resulting configuration changes without writing to disk",
    )
    add_json(setup)

    sub = setup.add_subparsers(dest="setup_action")
    detect = sub.add_parser(
        "detect", help="Detect local hardware, tools, providers, agent clients, and profile"
    )
    profiles = sub.add_parser("profiles", help="List installation profiles and tested platforms")
    migrate = sub.add_parser(
        "migrate-notes",
        help="Preview or upgrade legacy Obsidian notes created before AKB markers",
    )
    migrate.add_argument("--dry-run", action="store_true", help="Inspect without changing notes")
    migrate.add_argument(
        "--yes",
        action="store_true",
        help="Apply marker migration while preserving prior note content",
    )
    add_json(detect, profiles, migrate)


def _ask(
    prompt: str,
    default: str = "",
    *,
    input_fn: Callable[[str], str] = input,
) -> str:
    suffix = f" [{default}]" if default else ""
    try:
        raw = input_fn(f"{prompt}{suffix}: ")
    except EOFError:
        return default
    text = raw.strip()
    return text if text else default


def _ask_yes_no(
    prompt: str,
    default: bool = False,
    *,
    input_fn: Callable[[str], str] = input,
) -> bool:
    hint = "Y/n" if default else "y/N"
    while True:
        answer = _ask(f"{prompt} ({hint})", "", input_fn=input_fn).lower()
        if not answer:
            return default
        if answer in {"y", "yes"}:
            return True
        if answer in {"n", "no"}:
            return False


def _ask_choice(
    prompt: str,
    options: list[tuple[str, str]],
    default_index: int = 1,
    *,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> str:
    output_fn(prompt)
    for idx, (_, label) in enumerate(options, start=1):
        output_fn(f"  [{idx}] {label}")
    while True:
        chosen = _ask("Select an option", str(default_index), input_fn=input_fn)
        if chosen.isdigit():
            num = int(chosen)
            if 1 <= num <= len(options):
                return options[num - 1][0]
        for key, _ in options:
            if chosen.lower() == key.lower():
                return key
        output_fn(f"Enter a number between 1 and {len(options)}.")


def _apply_agent_policy(config_file: Path | None, workspace: Path, preset: str) -> dict[str, Any]:
    store = PolicyStore(config_path(config_file), workspace)
    if preset == "disabled":
        policy = store.reset()
        return {"profile": policy.profile, "enabled": False}
    revision, policy = store.load()
    if preset == "inbox-capture":
        updated = replace(policy, profile="custom", permissions=DELEGATED_INBOX_PERMISSIONS)
    else:
        updated = replace(policy, profile=preset, permissions=PERMISSION_PROFILES[preset])
    if updated != policy:
        policy = store.save(revision, updated)
    return {
        "profile": policy.profile,
        "enabled": policy.profile != "disabled",
        "permissions": sorted(policy.permissions),
    }


def run_wizard(
    config_file: Path | None,
    *,
    overrides: dict[str, Any] | None = None,
    only: str | None = None,
    dry_run: bool = False,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Interactive terminal onboarding and configuration wizard backed by ConfigurationService."""
    current = load_or_default_config(config_file, overrides=overrides)
    hw = detect_hardware(current.workspace)
    env = detect_environment(current)
    rec = recommend_setup(hw, env)

    selected_sections = {only} if only else set(WIZARD_SECTIONS)
    updates: dict[str, Any] = {}
    resets: list[str] = []
    init_vault_flag = False
    chosen_profile = rec["recommended_profile"]
    chosen_mode = env["intelligence_mode"]["mode"]
    agent_preset: str | None = None
    next_steps: list[str] = []

    output_fn("Welcome to Agent Knowledge Base (AKB)")
    output_fn(
        "This wizard configures your knowledge base safely. Existing unrelated settings are "
        "preserved, and nothing is written until you review and confirm."
    )

    # Hardware summary (always helpful at start of full wizard or profile/storage).
    if only is None or only in {"profile", "storage", "models"}:
        ram = f"{hw['memory_total_mib']} MiB" if hw["memory_total_mib"] else "unknown"
        disk = f"{hw['disk_free_mib']} MiB free" if hw["disk_free_mib"] else "unknown"
        gpu_text = (
            ", ".join(f"{g['name']} ({g['total_mib']} MiB)" for g in hw["nvidia_gpus"])
            if hw["nvidia_gpus"]
            else ("Apple Silicon" if hw["apple_silicon"] else "none detected")
        )
        output_fn("")
        output_fn(
            f"Detected host: {hw['system']} ({hw['architecture']}) | Python {hw['python_version']} "
            f"| CPU {hw['cpu_count']} | RAM {ram} | Disk {disk} | GPU: {gpu_text}"
        )
        output_fn(f"Recommended profile: {rec['recommended_profile']} — {rec['reason']}")

    # 1. Knowledge base location
    if "paths" in selected_sections:
        output_fn("")
        output_fn("Step: Knowledge base workspace location")
        ws = _ask("Workspace directory", str(current.workspace), input_fn=input_fn)
        if ws and ws != str(current.workspace):
            updates["paths.workspace"] = ws

    # 2. Installation profile
    if "profile" in selected_sections:
        output_fn("")
        profile_options = [
            (pid, f"{spec.title} — {spec.summary}") for pid, spec in PROFILES.items()
        ]
        default_idx = list(PROFILES).index(rec["recommended_profile"]) + 1
        chosen_profile = _ask_choice(
            "Step: Select an installation profile",
            profile_options,
            default_idx,
            input_fn=input_fn,
            output_fn=output_fn,
        )

    # 3. Knowledge domains & custom topics
    if "topics" in selected_sections:
        output_fn("")
        output_fn("Step: Knowledge domains and interests (optional examples, not a fixed taxonomy)")
        for idx, (label, _) in enumerate(DOMAIN_PRESETS, start=1):
            output_fn(f"  [{idx:2d}] {label}")
        output_fn(
            "Enter comma-separated numbers to replace your scope, or press Enter to keep current."
        )
        output_fn(
            "Enter broad for an editable mix of interests and categories across many subjects."
        )
        raw_picks = _ask("Domains", "", input_fn=input_fn)
        chosen_topics: list[str] = []
        if raw_picks.strip().lower() == "broad":
            topics = _ask(
                "Interests (comma-separated)", ", ".join(BROAD_INTERESTS), input_fn=input_fn
            )
            chosen_topics = [t.strip() for t in topics.split(",") if t.strip()]
            updates["intelligence.categories"] = list(BROAD_CATEGORIES)
        if raw_picks:
            for part in raw_picks.split(","):
                part = part.strip()
                if part.isdigit():
                    num = int(part)
                    if 1 <= num <= len(DOMAIN_PRESETS):
                        chosen_topics.append(DOMAIN_PRESETS[num - 1][1])
        custom_raw = _ask("Custom topics to add (comma-separated, optional)", "", input_fn=input_fn)
        if custom_raw:
            base = chosen_topics if chosen_topics else list(current.intelligence.scope)
            for item in custom_raw.split(","):
                cleaned = item.strip()
                if cleaned:
                    base.append(cleaned)
            chosen_topics = base
        if chosen_topics:
            updates["intelligence.scope"] = chosen_topics
        if _ask_yes_no("Customize knowledge categories too?", False, input_fn=input_fn):
            cat_raw = _ask(
                "Categories (comma-separated)",
                ", ".join(updates.get("intelligence.categories", current.intelligence.categories)),
                input_fn=input_fn,
            )
            cats = [c.strip() for c in cat_raw.split(",") if c.strip()]
            if cats:
                updates["intelligence.categories"] = cats

    # 4. Relevance filtering & search preferences
    if "relevance" in selected_sections:
        output_fn("")
        rel_choice = _ask_choice(
            "Step: How should default search handle relevance filtering?",
            [
                ("effective", "Respect current effective relevance (recommended default)"),
                ("completed", "Include all completed knowledge regardless of relevance"),
            ],
            1 if current.search.scope == "effective" else 2,
            input_fn=input_fn,
            output_fn=output_fn,
        )
        if rel_choice != current.search.scope:
            updates["search.scope"] = rel_choice
        output_fn(
            "Optional search by meaning matches related wording. A local Ollama embedding model converts text to numbers instead of writing answers."
        )
        from akb.setup_discovery import embedding_models

        models = embedding_models(current)
        output_fn(
            "Detected embedding models: "
            + (
                ", ".join(models)
                if models
                else "none verified. Start Ollama or install an embedding model separately."
            )
        )
        model = _ask(
            "Installed embedding model ID (blank keeps settings, off disables)",
            "",
            input_fn=input_fn,
        )
        if model.lower() == "off":
            updates["search.semantic"] = False
        elif model:
            from akb.semantic import local_model

            candidate = replace(
                current, search=replace(current.search, semantic=True, embedding_model=model)
            )
            local_model(candidate, timeout=3)
            updates.update({"search.semantic": True, "search.embedding_model": model})
            next_steps.append("akb index embed  # index existing notes for search by meaning")
        if "intelligence.scope" in updates:
            apply_choice = _ask_choice(
                "How should updated topic preferences apply to previously imported sources?",
                [
                    ("future", "Future imports only (keep existing assessments as-is)"),
                    ("reassess", "Also plan reassessment of previously imported sources"),
                ],
                1,
                input_fn=input_fn,
                output_fn=output_fn,
            )
            if apply_choice == "reassess":
                next_steps.append(
                    "akb reassess plan --stale-scope --limit 25  # review earlier sources under your new scope"
                )

    # 5. Intelligence mode & provider selection (local, cloud, hybrid as first-class choices)
    if "intelligence" in selected_sections:
        output_fn("")
        output_fn(
            "Step: Intelligence configuration (local, cloud, and hybrid are first-class choices)"
        )
        for tier in provider_tier_catalog():
            if tier["support_tier"] == "experimental_cli":
                continue
            output_fn(
                f"  - {tier['provider']} ({tier['tier_title']}): vision={tier['vision']} | {tier['billing']}"
            )
        output_fn(
            "  - Experimental CLI providers (codex-cli, antigravity-cli): disabled by default; "
            "enable separately via 'akb providers experimental enable <provider> --acknowledge-risks'."
        )
        mode_choice = _ask_choice(
            "Which intelligence mode would you like to use?",
            [
                ("fully_local", "Local AI via Ollama (recommended default, zero API keys)"),
                ("fully_external", "Cloud AI provider (no Ollama or local LLM required)"),
                ("hybrid", "Hybrid AI (mix local Ollama and a cloud provider per operation)"),
                ("keep", "Keep current configuration / configure later"),
            ],
            1,
            input_fn=input_fn,
            output_fn=output_fn,
        )
        if mode_choice != "keep":
            chosen_mode = mode_choice
            ext_provider: str | None = None
            ollama_model: str | None = None
            allow_images = False
            allow_reassess = False
            allow_unattended = False
            daily_requests: int | None = None
            op_providers: dict[str, str] = {}
            op_models: dict[str, str] = {}
            if mode_choice in {"fully_local", "hybrid"}:
                ollama_model = _ask(
                    "Local Ollama model name", current.ollama.model, input_fn=input_fn
                )
            if mode_choice in {"fully_external", "hybrid"}:
                ext_options = [
                    (
                        spec.id,
                        f"{spec.display_name} ({spec.support_tier}, vision={spec.capabilities.vision})",
                    )
                    for spec in PROVIDER_SPECS.values()
                    if spec.id != "ollama" and spec.support_tier != "experimental_cli"
                ]
                ext_provider = _ask_choice(
                    "Select primary cloud/external provider",
                    ext_options,
                    1,
                    input_fn=input_fn,
                    output_fn=output_fn,
                )
                try:
                    discovered = discover_models(current, ext_provider)
                    models_list = discovered.get("models", [])[:6]
                    if models_list:
                        output_fn(f"Available models for {ext_provider}: {', '.join(models_list)}")
                except AKBError:
                    pass
                custom_model = _ask(
                    f"Model override for {ext_provider} (blank for default "
                    f"'{model_for_provider(current, ext_provider)}')",
                    "",
                    input_fn=input_fn,
                )
                if custom_model:
                    op_models["synthesis"] = custom_model
                    if mode_choice == "fully_external":
                        for op in ("relevance", "vision", "reassessment"):
                            op_models[op] = custom_model
                if mode_choice == "hybrid":
                    output_fn(
                        "Hybrid default routes relevance/vision/reassessment to local Ollama and "
                        "synthesis to your cloud provider."
                    )
                    if _ask_yes_no("Customize per-operation providers?", False, input_fn=input_fn):
                        for op in ("relevance", "vision", "synthesis", "reassessment"):
                            op_default = ext_provider if op == "synthesis" else "ollama"
                            picked = _ask(
                                f"Provider for {op} (ollama or {ext_provider})",
                                op_default,
                                input_fn=input_fn,
                            )
                            if (
                                picked in PROVIDER_SPECS
                                and PROVIDER_SPECS[picked].support_tier != "experimental_cli"
                            ):
                                op_providers[op] = picked
                allow_images = _ask_yes_no(
                    "Allow sending selected visual frames to this external provider?",
                    False,
                    input_fn=input_fn,
                )
                allow_reassess = _ask_yes_no(
                    "Allow external relevance reassessment?",
                    False,
                    input_fn=input_fn,
                )
                output_fn("")
                output_fn(
                    "Automatic background processing with external AI (optional, off by default):"
                )
                output_fn(
                    "  Selected evidence (and visual frames only if enabled above) will be sent "
                    "to your chosen cloud provider when captured items are processed automatically. "
                    "Depending on your provider plan or API key, requests may incur usage or "
                    "billing charges."
                )
                output_fn(
                    "  A daily request allowance bounds the number of external dispatches per UTC "
                    "day, and is NOT a guaranteed monetary spending limit. Revoke at any time with "
                    "'akb config set providers.allow_unattended_external false'."
                )
                allow_unattended = _ask_yes_no(
                    "Enable bounded automatic background processing with this external provider?",
                    current.providers.allow_unattended_external,
                    input_fn=input_fn,
                )
                if allow_unattended:
                    raw_limit = _ask(
                        f"Daily external request allowance (1-{MAX_DAILY_REQUESTS}, recommended default 50)",
                        str(current.providers.unattended_max_requests_per_day),
                        input_fn=input_fn,
                    )
                    if raw_limit.isdigit():
                        daily_requests = max(1, min(MAX_DAILY_REQUESTS, int(raw_limit)))
                    else:
                        daily_requests = current.providers.unattended_max_requests_per_day
            intel = build_intelligence_updates(
                mode=mode_choice,
                external_provider=ext_provider,
                operation_providers=op_providers,
                operation_models=op_models,
                ollama_model=ollama_model,
                allow_external_images=allow_images,
                allow_external_reassessment=allow_reassess,
                allow_unattended_external=allow_unattended,
                unattended_max_requests_per_day=daily_requests,
            )
            updates.update(intel["updates"])
            resets.extend(intel["resets"])
            next_steps.extend(intel["authorization_commands"])

    # Apply profile updates (preserving cloud choice if user selected fully_external).
    if "profile" in selected_sections:
        profile_updates = build_profile_updates(
            chosen_profile, hw, intelligence_mode_choice=chosen_mode
        )
        for key, value in profile_updates.items():
            updates.setdefault(key, value)

    # 6. Local models & OCR (skipped when core-only or cloud-only)
    if "models" in selected_sections and (only == "models" or chosen_profile != "core"):
        output_fn("")
        output_fn("Step: Local media, OCR, and model verification")
        from akb.setup_discovery import media_candidates

        accepted = set()
        for suggestion in media_candidates(current, env):
            if accepted.intersection(suggestion["updates"]):
                continue
            output_fn(suggestion["label"] + " - " + ", ".join(suggestion["updates"].values()))
            if _ask_yes_no("Use these detected settings?", False, input_fn=input_fn):
                updates.update(suggestion["updates"])
                accepted.update(suggestion["updates"])
        if chosen_mode != "fully_external":
            output_fn(
                f"Local Ollama model: {updates.get('ollama.model', current.ollama.model)} "
                "(pull explicitly with 'ollama pull <model>')."
            )
            if chosen_profile == "nvidia-gpu":
                output_fn("Tip: Keep ollama.keep_alive = '0' so VRAM is freed for GPU OCR.")
        else:
            output_fn("Cloud mode selected: no local Ollama installation or local LLM is required.")
        if not env["whisper"]["verified"] and "whisper.model" not in updates:
            output_fn(
                "Whisper speech model is not yet verified. Download explicitly when ready via "
                "'akb model download --yes' (~466 MiB) and verify with 'akb model verify'."
            )
            next_steps.extend(("akb model download --yes", "akb model verify"))
        if _ask_yes_no(
            "Enable optional local PaddleOCR on-screen text extraction?",
            updates.get("ocr.enabled", current.ocr.enabled),
            input_fn=input_fn,
        ):
            updates["ocr.enabled"] = True
            ocr_dev = _ask(
                "OCR device (cpu or gpu:0)",
                updates.get("ocr.device", current.ocr.device),
                input_fn=input_fn,
            )
            updates["ocr.device"] = ocr_dev
        else:
            updates["ocr.enabled"] = False

    # 7. Storage, retention & resource thresholds
    if "storage" in selected_sections:
        output_fn("")
        rec_thresh = recommend_watch_thresholds(hw, chosen_profile, chosen_mode)
        output_fn("Step: Storage, retention, and resource thresholds")
        output_fn(f"Guidance: {rec_thresh['execution_guidance']}")
        for note in rec_thresh["advisories"]:
            output_fn(f"  Note: {note}")
        if _ask_yes_no("Apply recommended [watch] resource thresholds?", True, input_fn=input_fn):
            updates["watch.min_memory_mib"] = rec_thresh["watch.min_memory_mib"]
            updates["watch.min_disk_mib"] = rec_thresh["watch.min_disk_mib"]
            updates["watch.min_gpu_mib"] = rec_thresh["watch.min_gpu_mib"]
        vid_ret = _ask(
            "Video retention after extraction (discard, keep, or e.g. 30d)",
            "discard" if not current.retention.keep_video else "keep",
            input_fn=input_fn,
        )
        if vid_ret:
            updates["retention.video"] = vid_ret

    # 8. Optional Obsidian integration
    if "obsidian" in selected_sections:
        output_fn("")
        output_fn(
            "Step: Optional Obsidian vault integration (AKB also works fully without Obsidian)"
        )
        vault_default = str(current.vault) if current.vault else ""
        if _ask_yes_no(
            "Configure an Obsidian vault for Markdown notes?",
            bool(current.vault),
            input_fn=input_fn,
        ):
            vault_path = _ask("Obsidian vault path", vault_default, input_fn=input_fn)
            if vault_path:
                updates["paths.vault"] = vault_path
                init_vault_flag = _ask_yes_no(
                    "Initialize missing AKB vault folders and templates (never overwrites existing notes)?",
                    True,
                    input_fn=input_fn,
                )

    # 9. Continuous capture, processing mode, Telegram, mobile & automatic media download
    if "capture" in selected_sections:
        output_fn("")
        proc_mode = _ask_choice(
            "Step: How would you like to process new captured content?",
            [
                ("manual", "Manually via 'akb queue run'"),
                ("monitor", "Foreground monitor started manually via 'akb queue watch'"),
                (
                    "login_service",
                    "Optional automatic startup at user login ('akb service install')",
                ),
            ],
            2,
            input_fn=input_fn,
            output_fn=output_fn,
        )
        if proc_mode == "login_service":
            next_steps.append("akb service install  # opt in to user-level login startup")
        cap_default = str(current.capture.directory) if current.capture.directory else ""
        if _ask_yes_no(
            "Configure a local capture folder (for browser extension or scripts)?",
            bool(current.capture.directory),
            input_fn=input_fn,
        ):
            output_fn(
                "Tip: Keep the capture folder outside your AKB workspace. If you use a synced "
                "folder, keep files available offline on this device."
            )
            cap_dir = _ask("Capture folder path", cap_default, input_fn=input_fn)
            if cap_dir:
                updates["capture.directory"] = cap_dir
            next_steps.append("akb capture browser  # install the Chrome/Edge/Brave button")

        output_fn("")
        output_fn("Automatic video download consent (off by default):")
        output_fn(
            "  Downloads public Instagram Reels / TikTok videos via yt-dlp without browser cookies, "
            "using configured pacing and topic relevance filtering. Never enables external AI."
        )
        missing_media = [
            name
            for name in ("yt_dlp", "ffmpeg", "ffmpeg_whisper")
            if not env["tools"][name]["available"]
        ]
        if missing_media:
            output_fn(f"  Missing optional media tools: {', '.join(missing_media)}")
        auto_dl = _ask_yes_no(
            "Permit the queue monitor to download captured Instagram/TikTok videos automatically?",
            current.automatic_download,
            input_fn=input_fn,
        )
        if auto_dl != current.automatic_download:
            updates["media.automatic_download"] = auto_dl

    if "telegram" in selected_sections:
        output_fn("")
        output_fn("Step: Optional Telegram & mobile capture (experimental, off by default)")
        output_fn(
            "  Uses one Telegram bot that you create and control via BotFather. Messages sent to "
            "your bot are stored by Telegram per Telegram's policies."
        )
        telegram_enabled = _ask_yes_no(
            "Enable optional Telegram mobile capture?", current.telegram_enabled, input_fn=input_fn
        )
        if telegram_enabled != current.telegram_enabled:
            updates["telegram.enabled"] = telegram_enabled
        if telegram_enabled:
            uid = _ask(
                "Authorized numeric Telegram user ID (blank to discover later via 'akb telegram identify')",
                current.telegram_user_id,
                input_fn=input_fn,
            )
            if uid:
                updates["telegram.user_id"] = uid
            next_steps.extend(
                [
                    "Create or configure your own bot: docs/telegram.md#create-your-personal-bot",
                    "After saving, use the same AKB configuration for each command below.",
                ]
            )
            if not uid:
                next_steps.extend(
                    [
                        "Send your bot a private message from your own Telegram account.",
                        "akb telegram identify",
                        "Replace YOUR_USER_ID with the numeric account ID printed by identify.",
                        'akb config set telegram.user_id "YOUR_USER_ID"',
                    ]
                )
            next_steps.extend(
                [
                    "akb telegram notice",
                    "Read the notice and your bot policy. Accept only if you agree.",
                    f"akb telegram consent --accept-policy {NOTICE}",
                    "akb telegram key init",
                    "Replace RECOVERY_FILE with a new private path outside the workspace.",
                    'akb telegram key export --file "RECOVERY_FILE"',
                    "Use the hidden prompt to give AKB your bot token.",
                    "akb telegram setup",
                    "See docs/mobile.md for phone sharing and the iPhone Shortcut.",
                ]
            )

    # 10. Optional AI agent & MCP integration
    if "agents" in selected_sections:
        output_fn("")
        output_fn("Step: Optional AI agent and MCP integration")
        detected_clients = [c["client"] for c in env["agent_clients"] if c.get("installed")]
        output_fn(
            f"Detected agent clients: {', '.join(detected_clients) if detected_clients else 'none detected'}"
        )
        if not env["extras"]["mcp"]:
            output_fn(
                'Note: Install the optional MCP extra when ready: pip install "agent-knowledge-base[mcp]"'
            )
        if detected_clients:
            next_steps.append(
                f"akb agents install {detected_clients[0]} --scope project --target <repo> --yes"
            )

    # 11. MCP permissions
    if "permissions" in selected_sections:
        output_fn("")
        agent_preset = _ask_choice(
            "Step: Select local AI agent (MCP) permission level",
            [
                ("keep", "Keep current agent policy unchanged"),
                ("disabled", "Disabled (no agent access)"),
                ("read-only", "Read-only knowledge retrieval"),
                ("inbox-capture", "Read-only + delegated inbox/URL submission"),
                ("knowledge-editor", "Read and knowledge write access"),
                (
                    "knowledge-worker",
                    "Read, capture, organize and process locally. Grants "
                    + ", ".join(sorted(PERMISSION_PROFILES["knowledge-worker"])),
                ),
            ],
            1,
            input_fn=input_fn,
            output_fn=output_fn,
        )
        if agent_preset == "keep":
            agent_preset = None
        output_fn(
            "Note: Policy administration, sensitive settings, login service control, and "
            "destructive cleanup always remain direct owner CLI operations."
        )
        consultation_default = {"explicit": 1, "context_aware": 2, "always": 3}.get(
            current.agents.consultation_policy, 1
        )
        chosen_consultation = _ask_choice(
            "Step: Select when connected agents should consult existing AKB knowledge",
            [
                (
                    "explicit",
                    "Explicit only (default) — consult AKB only when you explicitly ask",
                ),
                (
                    "context_aware",
                    "Context-aware — proactively search existing knowledge when it can meaningfully improve a task",
                ),
                (
                    "always",
                    "Always consult — search existing knowledge at the start of substantive tasks",
                ),
            ],
            consultation_default,
            input_fn=input_fn,
            output_fn=output_fn,
        )
        if chosen_consultation != current.agents.consultation_policy:
            updates["agents.consultation_policy"] = chosen_consultation
        output_fn(
            "Note: Consultation policy only encourages read-only retrieval of existing knowledge. "
            "It never grants additional permissions, and asking an agent to skip AKB always overrides it."
        )

    # 12. Lightweight system tray / menu bar utility
    if "tray" in selected_sections:
        output_fn("")
        output_fn(
            "Step: Optional lightweight system tray / menu bar utility "
            "(CLI, MCP, and headless operation always remain independent)"
        )
        tray_notif = _ask_yes_no(
            "Enable optional desktop status notifications in the tray utility?",
            current.tray.notifications,
            input_fn=input_fn,
        )
        if tray_notif != current.tray.notifications:
            updates["tray.notifications"] = tray_notif
        next_steps.append("akb tray  # optional system tray / menu bar status utility")

    if "media.automatic_download" in updates or (
        "models" in selected_sections and (only == "models" or chosen_profile != "core")
    ):
        from akb.onboarding import SetupSession

        checks = SetupSession(config_file, overrides=overrides).prerequisites(updates, "models")
        if checks:
            raise RequestError(" ".join(checks.values()))

    # 13. Preview and confirm before writing
    preview = apply_setup_plan(
        config_file,
        updates=updates,
        resets=resets,
        dry_run=True,
        overrides=overrides,
    )
    changes = preview["report"].get("changes", [])
    output_fn("")
    output_fn("Review planned configuration changes:")
    if not changes:
        output_fn("  (No configuration file changes.)")
    else:
        for item in changes:
            output_fn(f"  - {item['key']}: {item['before']!r} -> {item['after']!r}")
    if agent_preset is not None:
        output_fn(f"  - MCP agent policy preset: {agent_preset}")

    applied = False
    policy_result = None
    final_result = preview
    if not dry_run and (changes or agent_preset is not None or init_vault_flag):
        if _ask_yes_no("Apply these configuration changes now?", True, input_fn=input_fn):
            final_result = apply_setup_plan(
                config_file,
                updates=updates,
                resets=resets,
                dry_run=False,
                init_vault_scaffold=init_vault_flag,
                overrides=overrides,
            )
            applied = True
            if agent_preset is not None:
                effective_cfg = load_or_default_config(config_file, overrides=overrides)
                policy_result = _apply_agent_policy(
                    config_file, effective_cfg.workspace, agent_preset
                )
            if "agents.consultation_policy" in updates:
                synced = sync_integrations(config_file, scope="user")
                if synced["updated"]:
                    names = ", ".join(item["client"] for item in synced["updated"])
                    output_fn(
                        f"Updated managed agent skills ({names}). Restart active agent sessions "
                        "for updated instructions to take effect."
                    )
            output_fn("Configuration saved.")
            if final_result.get("vault_templates_created"):
                output_fn(
                    f"Obsidian vault initialized ({final_result['vault_templates_created']} template(s))."
                )
            val = final_result.get("validation") or {}
            output_fn(
                f"Validation: valid={val.get('valid')} | warnings={len(val.get('warnings', []))}"
            )
        else:
            output_fn("Canceled without writing changes.")

    if next_steps:
        output_fn("")
        output_fn("Suggested next steps:")
        for step in dict.fromkeys(next_steps):
            output_fn(f"  {step}")

    return {
        "applied": applied,
        "dry_run": dry_run,
        "profile": chosen_profile,
        "intelligence_mode": chosen_mode,
        "config": final_result,
        "agent_policy": policy_result,
        "next_steps": list(dict.fromkeys(next_steps)),
    }


def _noninteractive_setup(args, overrides: dict[str, Any]) -> dict[str, Any]:
    current = load_or_default_config(args.config, overrides=overrides)
    hw = detect_hardware(current.workspace)
    updates: dict[str, Any] = {}
    resets: list[str] = []
    auth_commands: list[str] = []

    if args.workspace is not None:
        updates["paths.workspace"] = str(args.workspace)
    if args.vault is not None:
        updates["paths.vault"] = str(args.vault)
    if args.topic:
        updates["intelligence.scope"] = list(args.topic)
    if args.category:
        updates["intelligence.categories"] = list(args.category)
    if args.search_scope:
        updates["search.scope"] = args.search_scope
    if args.capture_dir is not None:
        updates["capture.directory"] = str(args.capture_dir)
    if args.automatic_download is not None:
        updates["media.automatic_download"] = args.automatic_download == "true"
    if args.tray_notifications is not None:
        updates["tray.notifications"] = args.tray_notifications == "true"
    if args.consultation_policy is not None:
        updates["agents.consultation_policy"] = args.consultation_policy

    mode = args.intelligence_mode or "fully_local"
    if args.profile:
        updates.update(build_profile_updates(args.profile, hw, intelligence_mode_choice=mode))
    if args.intelligence_mode or args.external_provider or args.ollama_model:
        intel = build_intelligence_updates(
            mode=mode,
            external_provider=args.external_provider,
            ollama_model=args.ollama_model,
            allow_external_images=args.allow_external_images,
            allow_external_reassessment=args.allow_external_reassessment,
            allow_unattended_external=args.allow_unattended_external,
            unattended_max_requests_per_day=args.unattended_daily_requests,
        )
        updates.update(intel["updates"])
        resets.extend(intel["resets"])
        auth_commands = intel["authorization_commands"]
    else:
        if args.allow_unattended_external:
            updates["providers.allow_unattended_external"] = True
        if args.unattended_daily_requests is not None:
            updates["providers.unattended_max_requests_per_day"] = args.unattended_daily_requests

    result = apply_setup_plan(
        args.config,
        updates=updates,
        resets=resets,
        dry_run=args.dry_run,
        init_vault_scaffold=args.init_vault,
        overrides=overrides,
    )
    policy_result = None
    if args.agent_profile and not args.dry_run:
        effective = load_or_default_config(args.config, overrides=overrides)
        policy_result = _apply_agent_policy(args.config, effective.workspace, args.agent_profile)
    agent_sync = None
    if args.consultation_policy is not None and not args.dry_run:
        agent_sync = sync_integrations(args.config, scope="user")

    return {
        "mode": "non_interactive",
        "profile": args.profile,
        "intelligence_mode": mode,
        "authorization_commands": auth_commands,
        "agent_policy": policy_result,
        "agent_sync": agent_sync,
        **result,
    }


def setup_command(args, overrides: dict[str, Any]) -> int:
    action = getattr(args, "setup_action", None)
    if action == "detect":
        output = setup_summary(args.config, overrides=overrides)
        if args.json:
            emit(output)
        else:
            hw = output["hardware"]
            rec = output["recommendation"]
            print(
                f"OS: {hw['system']} ({hw['architecture']}) | Python {hw['python_version']} | "
                f"CPU {hw['cpu_count']} | RAM {hw['memory_total_mib'] or '?'} MiB | "
                f"Disk {hw['disk_free_mib'] or '?'} MiB free"
            )
            if hw["nvidia_gpus"]:
                for gpu in hw["nvidia_gpus"]:
                    print(
                        f"NVIDIA GPU {gpu['index']}: {gpu['name']} "
                        f"({gpu['free_mib']}/{gpu['total_mib']} MiB free, driver {gpu['driver_version']})"
                    )
            else:
                print("NVIDIA GPU: none detected")
            print(f"Recommended profile: {rec['recommended_profile']}")
            print(f"Reason: {rec['reason']}")
            th = rec["thresholds"]
            print(
                "Recommended thresholds: "
                f"min_memory_mib={th['watch.min_memory_mib']}, "
                f"min_disk_mib={th['watch.min_disk_mib']}, "
                f"min_gpu_mib={th['watch.min_gpu_mib']}"
            )
            print(f"Guidance: {th['execution_guidance']}")
        return 0

    if action == "profiles":
        output = {"profiles": [spec.public() for spec in PROFILES.values()]}
        if args.json:
            emit(output)
        else:
            for spec in output["profiles"]:
                print(f"{spec['id']} — {spec['title']}")
                print(f"  {spec['summary']}")
                print(f"  Tested: {', '.join(spec['tested_platforms'])}")
        return 0

    if action == "migrate-notes":
        config = load_config(args.config, overrides=overrides)
        if not args.dry_run and not args.yes:
            raise RequestError(
                "Pass --dry-run to inspect legacy notes or --yes to apply migration.",
                "confirmation_required",
            )
        output = (
            {**plan_note_migration(config), "dry_run": True}
            if args.dry_run
            else migrate_legacy_notes(config, dry_run=False)
        )
        if args.json:
            emit(output)
        else:
            print(
                f"Vault: {output['vault']} | already_marked={output['already_marked']} | "
                f"upgradeable={output['upgradeable_count']} | "
                f"missing_record={output['missing_record_count']}"
            )
            if not output["dry_run"]:
                print(f"Migrated: {output['migrated']} | Skipped: {output['skipped']}")
        return 0

    if args.non_interactive:
        output = _noninteractive_setup(args, overrides)
        if args.json:
            emit(output)
        else:
            changes = output["report"].get("changes", [])
            verb = "Would apply" if args.dry_run else "Applied"
            print(f"{verb} {len(changes)} configuration change(s) to {output['report']['file']}.")
            for cmd in output.get("authorization_commands", []):
                print(f"External workload authorization example: {cmd}")
        return 0

    if (
        not args.plain
        and not args.json
        and os.environ.get("TERM") != "dumb"
        and sys.stdin.isatty()
        and sys.stdout.isatty()
    ):
        from akb.onboarding import SECTIONS, SetupSession

        if args.only is None or any(section[0] == args.only for section in SECTIONS):
            try:
                from akb.onboarding_terminal import run
            except ModuleNotFoundError as exc:
                if exc.name != "prompt_toolkit":
                    raise
            else:
                try:
                    return run(
                        SetupSession(args.config, overrides=overrides), args.only, args.dry_run
                    )
                except (KeyboardInterrupt, EOFError):
                    print("Setup closed without saving the current changes.")
                    return 0

    try:
        output = run_wizard(
            args.config,
            overrides=overrides,
            only=args.only,
            dry_run=args.dry_run,
        )
    except AKBError:
        raise
    if args.json:
        emit(output)
    return 0
