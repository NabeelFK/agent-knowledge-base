"""Owner-controlled CLI for inspecting, validating, and testing intelligence providers."""

from akb.config import Config
from akb.errors import RequestError
from akb.intelligence.providers import (
    PROVIDER_SPECS,
    ProviderRouter,
    authorize_external,
    build_disclosure,
    build_provider,
    detect_providers,
    model_for_provider,
    resolve_spec,
)
from akb.queries import add_json, emit


def add_providers_parser(commands):
    group = commands.add_parser("providers", help="Inspect and validate intelligence providers")
    actions = group.add_subparsers(dest="action", required=True)
    for name, explanation in (
        ("list", "List supported local and optional external intelligence providers"),
        ("detect", "Detect installed CLI executables and API credential presence (zero quota)"),
        ("status", "Show configured provider routing and external authorization status"),
        ("describe", "Describe capabilities and restrictions of one provider"),
        ("validate", "Validate configuration and offline readiness for one provider (zero quota)"),
        ("test", "Run a bounded synthetic inference check against one provider"),
    ):
        action = actions.add_parser(name, help=explanation)
        add_json(action)
        if name in {"describe", "validate", "test"}:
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


def providers_command(config: Config, args) -> int:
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

    if args.action == "status":
        router = ProviderRouter(config)
        output = {
            "routing": {
                "default": router.selected_for("default"),
                "relevance": router.selected_for("relevance"),
                "vision": router.selected_for("vision"),
                "synthesis": router.selected_for("synthesis"),
                "reassessment": router.selected_for("reassessment"),
            },
            "external_authorization": {
                "allow_external": config.providers.allow_external,
                "allow_external_images": config.providers.allow_external_images,
                "allow_external_reassessment": config.providers.allow_external_reassessment,
                "allowed_external": list(config.providers.allowed_external),
                "fallback": config.providers.fallback,
            },
            "providers": detect_providers(config),
        }
        if args.json:
            emit(output)
        else:
            print(f"Default provider: {output['routing']['default']}")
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
        if spec.provider_type == "api" and detected["authenticated"] != "env_key_present":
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
    provider = build_provider(config, spec.id)
    schema = {
        "type": "object",
        "properties": {"ok": {"type": "boolean"}},
        "required": ["ok"],
        "additionalProperties": False,
    }
    reply = provider.chat(
        'Return JSON {"ok": true} only.',
        {"ping": "synthetic"},
        schema,
        output_tokens=64,
        operation="test",
    )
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
