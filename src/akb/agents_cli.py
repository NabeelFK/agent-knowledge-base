"""Owner-controlled CLI for inspecting, planning, installing, and removing agent integrations."""

from pathlib import Path

from akb.agents import (
    CLIENTS,
    detect_clients,
    inspect_status,
    install_integration,
    plan_integration,
    uninstall_integration,
)
from akb.config import config_path
from akb.queries import add_json, emit


def add_agents_parser(commands):
    group = commands.add_parser("agents", help="Manage local AI agent integrations")
    actions = group.add_subparsers(dest="action", required=True)
    for name, explanation in (
        ("list", "List supported AI agent clients"),
        ("detect", "Detect installed AI agent executables and versions"),
        ("status", "Inspect AKB integration status for one client"),
        ("plan", "Preview skill materialization and MCP registration without writing"),
        ("install", "Materialize the AKB skill and register local MCP for one client"),
        ("uninstall", "Remove AKB-managed skill files and MCP entry for one client"),
    ):
        action = actions.add_parser(name, help=explanation)
        add_json(action)
        if name in {"status", "plan", "install", "uninstall"}:
            action.add_argument(
                "client", help="Client ID (claude-code, codex, gemini-cli, antigravity)"
            )
            action.add_argument(
                "--scope",
                choices=("project", "user"),
                default="project",
                help="Configuration scope (default: project)",
            )
            action.add_argument(
                "--target",
                type=Path,
                help="Absolute target directory (required for project scope)",
            )
        if name in {"plan", "install"}:
            action.add_argument(
                "--executable",
                type=Path,
                help="Explicit path to akb-mcp executable",
            )
        if name in {"install", "uninstall"}:
            action.add_argument(
                "--yes",
                action="store_true",
                required=True,
                help="Confirm this local agent integration change",
            )


def agents_command(args) -> int:
    if args.action == "list":
        output = {"clients": [spec.public() for spec in CLIENTS.values()]}
        if args.json:
            emit(output)
        else:
            for item in output["clients"]:
                print(
                    f"{item['client']}  {item['display_name']}  "
                    f"({item['config_format']}, {item['explicit_invocation_control']})"
                )
        return 0

    if args.action == "detect":
        output = {"clients": detect_clients()}
        if args.json:
            emit(output)
        else:
            for item in output["clients"]:
                state = f"detected ({item['version']})" if item["detected"] else "not found"
                print(f"{item['client']}  {state}")
        return 0

    if args.action == "status":
        output = inspect_status(args.client, scope=args.scope, target=args.target)
        if args.json:
            emit(output)
        else:
            state = "installed" if output["installed"] else "not installed"
            print(f"{output['client']} ({output['scope']})  {state}")
            for conflict in output["conflicts"]:
                print(f"  Conflict: {conflict}")
        return 0

    if args.action == "plan":
        output = plan_integration(
            args.client,
            config_path(args.config),
            scope=args.scope,
            target=args.target,
            executable=args.executable,
        )
        if args.json:
            emit(output)
        else:
            print(f"Plan: {output['client']} ({output['scope']})")
            print(f"  Skill: {output['skill_destination']}")
            print(f"  MCP:   {output['mcp_registration']['path']}")
            for conflict in output["conflicts"]:
                print(f"  Conflict: {conflict}")
        return 0

    if args.action == "install":
        output = install_integration(
            args.client,
            config_path(args.config),
            scope=args.scope,
            target=args.target,
            executable=args.executable,
        )
        if args.json:
            emit(output)
        else:
            print(f"Installed AKB integration for {output['client']} ({output['scope']}).")
            print(f"  Skill: {output['skill_dir']}")
            print(f"  MCP:   {output['mcp_config']}")
        return 0

    output = uninstall_integration(args.client, scope=args.scope, target=args.target)
    if args.json:
        emit(output)
    else:
        state = "Removed" if output["uninstalled"] else "No managed integration found for"
        print(f"{state} {output['client']} ({output['scope']}).")
    return 0
