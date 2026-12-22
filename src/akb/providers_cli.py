"""Owner-controlled CLI for inspecting, validating, and testing intelligence providers."""

from akb import scheduler
from akb.config import Config, config_path
from akb.config_service import ConfigurationService
from akb.errors import RequestError
from akb.external_usage import DirectRequests, ExternalAllowanceReached
from akb.intelligence.providers import (
    PROVIDER_SPECS,
    ProviderRouter,
    authorize_external,
    build_disclosure,
    build_provider,
    detect_installed_version,
    detect_providers,
    discover_models,
    intelligence_mode,
    model_for_provider,
    provider_readiness,
    resolve_spec,
)
from akb.queries import add_json, emit
from akb.storage import database


def add_providers_parser(commands):
    group = commands.add_parser("providers", help="Inspect and validate intelligence providers")
    actions = group.add_subparsers(dest="action", required=True)
    for name, explanation in (
        ("list", "List supported local and optional external intelligence providers"),
        ("detect", "Detect installed CLI executables and API credential presence (zero quota)"),
        ("status", "Show configured provider routing and external authorization status"),
        ("describe", "Describe capabilities and restrictions of one provider"),
        ("validate", "Validate configuration and offline readiness for one provider (zero quota)"),
        ("models", "List available or locally installed models for one provider (zero inference)"),
        ("test", "Run a bounded synthetic inference check against one provider"),
    ):
        action = actions.add_parser(name, help=explanation)
        add_json(action)
        if name in {"describe", "validate", "models", "test"}:
            action.add_argument(
                "provider", help="Provider ID (e.g. ollama, claude-cli, openai-api)"
            )
        if name == "test":
            action.add_argument(
                "--allow-external",
                action="store_true",
                help="Explicitly confirm transmitting synthetic test input to an external provider",
            )
            action.add_argument(
                "--yes",
                action="store_true",
                help="Confirm running actual model inference",
            )
    exp = actions.add_parser(
        "experimental",
        help="Inspect, acknowledge risks for, enable, or disable experimental CLI providers",
    )
    exp_actions = exp.add_subparsers(dest="exp_action", required=True)
    exp_status = exp_actions.add_parser(
        "status", help="Show experimental provider activation status"
    )
    exp_enable = exp_actions.add_parser(
        "enable", help="Preview or enable one experimental CLI provider with risk acknowledgement"
    )
    exp_enable.add_argument(
        "provider", help="Experimental provider ID (codex-cli, antigravity-cli)"
    )
    exp_enable.add_argument(
        "--acknowledge-risks",
        action="store_true",
        help="Explicitly acknowledge the provider-specific residual execution risks",
    )
    exp_enable.add_argument(
        "--dry-run", action="store_true", help="Preview warnings without writing config"
    )
    exp_disable = exp_actions.add_parser(
        "disable", help="Revoke experimental activation and risk acknowledgement for one provider"
    )
    exp_disable.add_argument("provider", help="Experimental provider ID")
    exp_disable.add_argument(
        "--dry-run", action="store_true", help="Preview revocation without writing config"
    )
    add_json(exp_status, exp_enable, exp_disable)

    rt = actions.add_parser(
        "runtime", help="Inspect cached provider runtime state and cooldowns (zero quota)"
    )
    rt.add_argument("provider", nargs="?", help="Optional provider ID filter")
    clr = actions.add_parser(
        "clear-cooldown",
        help="Explicitly clear a cached provider cooldown (preserves diagnostics, never grants auth)",
    )
    clr.add_argument("provider", help="Provider ID")
    clr.add_argument("--scope", default="default", help="Runtime scope key (default: default)")
    clr.add_argument("--note", default="", help="Optional audit note")
    clr.add_argument(
        "--dry-run", action="store_true", help="Preview without modifying runtime state"
    )
    add_json(rt, clr)


def providers_command(config: Config, args) -> int:
    if args.action == "runtime":
        with database(config.database, readonly=True) as conn:
            output = scheduler.get_provider_runtime(conn, args.provider)
        if args.json:
            emit(output)
        else:
            print(
                f"Provider runtime observations (origin={output['observation_origin']}, "
                f"live_probed={output['live_probed']}): {len(output['states'])}"
            )
            for st in output["states"]:
                print(
                    f"  {st['provider_id']}[{st['scope_key']}]  {st['availability']}  "
                    f"cooldown_active={st['cooldown_active']}  until={st['cooldown_until'] or '-'}  "
                    f"source={st['cooldown_source'] or '-'}  owner_action={st['owner_action_required']}"
                )
        return 0

    if args.action == "clear-cooldown":
        with database(config.database, readonly=args.dry_run) as conn:
            output = scheduler.clear_provider_cooldown(
                conn, args.provider, scope_key=args.scope, note=args.note, dry_run=args.dry_run
            )
        if args.json:
            emit(output)
        elif args.dry_run:
            print(
                f"Dry-run clear cooldown for {output['provider_id']}: "
                f"previous_until={output['previous_cooldown_until'] or '-'} "
                "(grants_authorization=False)"
            )
        else:
            print(f"Cleared cooldown for {output['provider_id']} (diagnostic history preserved).")
        return 0

    if args.action == "list":
        output = {"providers": [spec.public() for spec in PROVIDER_SPECS.values()]}
        if args.json:
            emit(output)
        else:
            for item in output["providers"]:
                print(
                    f"{item['provider']}  {item['display_name']}  "
                    f"({item['provider_type']}, {item['locality']})"
                )
        return 0

    if args.action == "detect":
        output = {"providers": detect_providers(config)}
        if args.json:
            emit(output)
        else:
            for item in output["providers"]:
                print(
                    f"{item['provider']}  installed={item['installed']}  "
                    f"auth={item['authenticated']}  authorized={item['authorized']}"
                )
        return 0

    if args.action == "experimental":
        if args.exp_action == "status":
            items = [
                {
                    **provider_readiness(config, spec.id, operation="synthesis"),
                    "installed_version": detect_installed_version(spec.id),
                    "acknowledgement_token": (
                        spec.acknowledgement_token(
                            installed_version=detect_installed_version(spec.id), mode="supervised"
                        )
                        if detect_installed_version(spec.id)
                        else None
                    ),
                    "residual_risks": list(spec.residual_risks),
                    "restriction_profile": spec.restriction_profile,
                    "restriction_note": spec.restriction_note,
                }
                for spec in PROVIDER_SPECS.values()
                if spec.support_tier == "experimental_cli"
            ]
            output = {
                "allow_experimental": config.providers.allow_experimental,
                "allowed_experimental": list(config.providers.allowed_experimental),
                "acknowledged_experimental": list(config.providers.acknowledged_experimental),
                "allow_experimental_text": config.providers.allow_experimental_text,
                "allow_experimental_images": config.providers.allow_experimental_images,
                "allow_experimental_reassessment": config.providers.allow_experimental_reassessment,
                "allow_experimental_fallback": config.providers.allow_experimental_fallback,
                "allow_experimental_bulk": config.providers.allow_experimental_bulk,
                "allow_experimental_unattended": config.providers.allow_experimental_unattended,
                "providers": items,
            }
            if args.json:
                emit(output)
            else:
                print(f"Experimental enabled: {output['allow_experimental']}")
                for item in items:
                    print(
                        f"  {item['provider']}  installed={item['installed']}  "
                        f"experimental_valid={item['experimental_valid']}  "
                        f"authorized={item['authorized']}  mode={'supervised-only' if item['requires_supervision'] else 'unattended'}"
                    )
            return 0

        spec = resolve_spec(args.provider)
        if spec.support_tier != "experimental_cli":
            raise RequestError(
                f"Provider '{spec.id}' is in tier '{spec.support_tier}', not 'experimental_cli'.",
                "invalid_request",
            )
        cfg_file = config_path(getattr(args, "config", None))
        svc = ConfigurationService(cfg_file)
        if args.exp_action == "enable":
            installed_ver = detect_installed_version(spec.id, use_cache=False)
            if not installed_ver:
                raise RequestError(
                    f"Cannot verify installed client version for '{spec.id}'. "
                    "Install the client and verify its --version output before enabling experimental activation.",
                    "provider_unavailable",
                )
            token = spec.acknowledgement_token(installed_version=installed_ver, mode="supervised")
            if not args.dry_run and not args.acknowledge_risks:
                raise RequestError(
                    "Review provider warnings with --dry-run and pass --acknowledge-risks to enable "
                    f"experimental provider '{spec.id}' ({installed_ver}). External transmission consent "
                    "(providers.allow_external and providers.allow_experimental_text) must still be enabled separately.",
                    "risk_acknowledgement_required",
                )
            new_allowed = list(dict.fromkeys([*config.providers.allowed_experimental, spec.id]))
            new_ack = list(
                dict.fromkeys(
                    [
                        item
                        for item in config.providers.acknowledged_experimental
                        if not item.startswith(f"{spec.id}:")
                    ]
                    + [token]
                )
            )
            updates = {
                "providers.allow_experimental": True,
                "providers.allowed_experimental": new_allowed,
                "providers.acknowledged_experimental": new_ack,
            }
            prepared = svc.prepare(updates=updates)
            if not args.dry_run:
                svc.apply(prepared)
            output = {
                "dry_run": args.dry_run,
                "provider": spec.id,
                "installed_version": installed_ver,
                "support_tier": spec.support_tier,
                "execution_assurance": spec.execution_assurance,
                "supported_modes": list(spec.supported_modes),
                "restriction_profile": spec.restriction_profile,
                "acknowledgement_token": token,
                "warnings": list(spec.residual_risks),
                "external_consent_separate": True,
                "text_consent_separate": True,
                "applied": not args.dry_run,
            }
            if args.json:
                emit(output)
            else:
                print(f"Experimental provider {spec.id} ({spec.execution_assurance}):")
                for warning in spec.residual_risks:
                    print(f"  WARNING: {warning}")
                print(
                    "Preview only (--dry-run)."
                    if args.dry_run
                    else f"Enabled experimental activation ({token}). External consent remains separate."
                )
            return 0

        # disable / revoke
        new_allowed = [item for item in config.providers.allowed_experimental if item != spec.id]
        new_ack = [
            item
            for item in config.providers.acknowledged_experimental
            if not item.startswith(f"{spec.id}:")
        ]
        updates = {
            "providers.allowed_experimental": new_allowed,
            "providers.acknowledged_experimental": new_ack,
            "providers.allow_experimental": bool(new_allowed),
        }
        prepared = svc.prepare(updates=updates)
        if not args.dry_run:
            svc.apply(prepared)
        output = {
            "dry_run": args.dry_run,
            "provider": spec.id,
            "revoked": not args.dry_run,
            "remaining_experimental": new_allowed,
        }
        if args.json:
            emit(output)
        else:
            print(f"Revoked experimental activation for {spec.id}.")
        return 0

    if args.action == "status":
        router = ProviderRouter(config)
        mode_info = intelligence_mode(config)
        output = {
            "intelligence_mode": mode_info,
            "routing": {
                "default": router.selected_for("default"),
                "relevance": router.selected_for("relevance"),
                "vision": router.selected_for("vision"),
                "synthesis": router.selected_for("synthesis"),
                "reassessment": router.selected_for("reassessment"),
            },
            "models": {
                "relevance": router.model_for("relevance") or "(client-default)",
                "vision": router.model_for("vision", vision=True) or "(client-default)",
                "synthesis": router.model_for("synthesis") or "(client-default)",
                "reassessment": router.model_for("reassessment") or "(client-default)",
            },
            "external_authorization": {
                "allow_external": config.providers.allow_external,
                "allow_external_images": config.providers.allow_external_images,
                "allow_external_reassessment": config.providers.allow_external_reassessment,
                "allowed_external": list(config.providers.allowed_external),
                "allow_experimental": config.providers.allow_experimental,
                "allowed_experimental": list(config.providers.allowed_experimental),
                "allow_experimental_text": config.providers.allow_experimental_text,
                "allow_experimental_images": config.providers.allow_experimental_images,
                "allow_experimental_reassessment": config.providers.allow_experimental_reassessment,
                "allow_experimental_fallback": config.providers.allow_experimental_fallback,
                "allow_experimental_bulk": config.providers.allow_experimental_bulk,
                "allow_experimental_unattended": config.providers.allow_experimental_unattended,
                "fallback": config.providers.fallback,
            },
            "providers": detect_providers(config),
        }
        if args.json:
            emit(output)
        else:
            print(f"Default provider: {output['routing']['default']}")
            print(f"Intelligence mode: {mode_info['mode']}")
            for operation, model in output["models"].items():
                print(f"  {operation}: {output['routing'][operation]} / {model}")
            print(f"External enabled: {output['external_authorization']['allow_external']}")
            print(f"Fallback policy:  {output['external_authorization']['fallback']}")
        return 0

    spec = resolve_spec(args.provider)
    if args.action == "describe":
        output = {"provider": spec.public(), "model": model_for_provider(config, spec.id)}
        if args.json:
            emit(output)
        else:
            print(f"{spec.id}  {spec.display_name} ({spec.provider_type}, {spec.locality})")
            print(f"  {spec.restriction_note}")
        return 0

    if args.action == "models":
        output = discover_models(config, spec.id)
        if args.json:
            emit(output)
        else:
            print(f"{spec.id}  discovery={output['discovery_mode']}")
            for m in output.get("models", []):
                print(f"  {m['id']}")
            if output.get("note"):
                print(f"  {output['note']}")
        return 0

    if args.action == "validate":
        detected = next(item for item in detect_providers(config) if item["provider"] == spec.id)
        disclosure = build_disclosure(
            config,
            spec.id,
            operation="validate",
            sources_count=0,
            evidence_categories=[],
            includes_images=False,
            approx_payload_bytes=0,
        )
        valid = bool(detected["installed"] and detected["supported_for_inference"])
        if spec.provider_type == "api" and detected["authenticated"] not in {
            "env_key_present",
            "stored_key_present",
        }:
            valid = False
        if spec.locality == "external" and not disclosure["authorized"]:
            valid = False
        output = {
            "provider": spec.id,
            "valid": valid,
            "detected": detected,
            "disclosure": disclosure,
        }
        if args.json:
            emit(output)
        else:
            print(f"{spec.id}  valid={valid}  authorized={disclosure['authorized']}")
        return 0 if valid else 2

    # args.action == "test"
    if not args.yes:
        raise RequestError(
            "Pass --yes to confirm running a live synthetic inference test.", "invalid_request"
        )
    if spec.locality == "external":
        if not args.allow_external:
            raise RequestError(
                "External provider tests require both --allow-external and --yes.",
                "external_access_denied",
            )
        authorize_external(config, spec.id, operation="test", includes_images=False)
    schema = {
        "type": "object",
        "properties": {"ok": {"type": "boolean"}},
        "required": ["ok"],
        "additionalProperties": False,
    }
    provider = build_provider(config, spec.id)

    def ask() -> dict:
        return provider.chat(
            'Return JSON {"ok": true} only.',
            {"ping": "synthetic"},
            schema,
            output_tokens=64,
            operation="test",
        )

    if spec.locality == "external":
        # A live test is one external request like any other, so it uses the daily allowance.
        with database(config.database) as conn:
            requests = DirectRequests(conn, config, "provider_test")
            try:
                requests.begin(spec.id, "test", model_for_provider(config, spec.id))
            except ExternalAllowanceReached as error:
                raise RequestError(str(error), error.code) from None
            provider.before_retry = requests.retry
            try:
                reply = ask()
            except ExternalAllowanceReached as error:
                raise RequestError(str(error), error.code) from None
            except BaseException as error:
                requests.finish(error)
                raise
            requests.finish(None)
    else:
        reply = ask()
    output = {
        "provider": spec.id,
        "ok": reply.get("ok") is True,
        "provenance": provider.last_provenance,
    }
    if args.json:
        emit(output)
    else:
        print(f"{spec.id}  ok={output['ok']}  model={output['provenance'].get('model')}")
    return 0 if output["ok"] else 1
