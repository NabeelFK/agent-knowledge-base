import argparse
import json

from akb.config_schema import InvalidConfiguration
from akb.config_service import SCOPE, ConfigurationService, describe, parse_cli_value
from akb.queries import add_json, emit, shown


def add_config_parser(commands) -> None:
    config = commands.add_parser("config", help="Inspect and manage local TOML settings")
    actions = config.add_subparsers(dest="config_action", required=True)
    for name, help_text in (
        ("show", "List settings, effective values and origins"),
        ("get", "Inspect one setting"),
        ("describe", "Show one setting's schema"),
        ("validate", "Validate configuration and check optional local setup"),
        ("set", "Set a persistent value"),
        ("reset", "Remove a persistent value"),
    ):
        action = actions.add_parser(name, help=help_text)
        add_json(action)
        if name in {"get", "describe", "set", "reset"}:
            action.add_argument("key")
        if name == "set":
            action.add_argument("value", help="Literal value, or a JSON array for topics")
        if name in {"set", "reset"}:
            action.add_argument("--dry-run", action="store_true", help="Preview without writing")
    topics = actions.add_parser("topics", help="Manage the relevance scope")
    topic_actions = topics.add_subparsers(dest="topic_action", required=True)
    for name in ("list", "add", "remove", "replace", "reset"):
        action = topic_actions.add_parser(name)
        add_json(action)
        if name in {"add", "remove", "replace"}:
            action.add_argument("topics", nargs="+")
        if name != "list":
            action.add_argument("--dry-run", action="store_true", help="Preview without writing")


def render(value: object) -> str:
    return shown(json.dumps(value, ensure_ascii=False))


def display(output: dict) -> None:
    if "file" in output:
        print(f"Configuration file  {shown(output['file'])}")
    if "precedence" in output:
        print("Precedence  " + " < ".join(output["precedence"]))
    if "valid" in output:
        print("Configuration valid" if output["valid"] else "Configuration invalid")
    if "changes" in output:
        label = (
            "Saved"
            if output.get("applied")
            else ("Preview" if output["would_write"] else "No change")
        )
        print(label)
        for change in output["changes"]:
            before, after = change["before"], change["after"]
            print(
                f"  {change['key']}  {render(before['configured'])} → {render(after['configured'])}"
            )
            print(f"    Effective  {render(after['effective'])} ({after['origin']})")
            for flag, text in (
                ("overridden", "A runtime or environment value overrides this setting."),
                (
                    "affects_relevance",
                    "Applies to future decisions. To review earlier imports, run akb reassess plan --stale-scope.",
                ),
                ("filesystem_access", "Affects filesystem access."),
                ("external_access", "Affects a service or network-related operation."),
                ("requires_authorization", "Marked sensitive for future agent authorization."),
                ("setup", change.get("setup")),
            ):
                if change.get(flag):
                    print(f"    {text}")
    for item in output.get("settings", [output["setting"]] if "setting" in output else []):
        print(f"{item['key']}  {item['description']}")
        print(f"  Default  {render(item['default'])}")
        if "origin" in item:
            print(f"  Configured  {render(item['configured'])}")
            print(f"  Effective  {render(item['effective'])} ({item['origin']})")
        else:
            for key in (
                "types",
                "constraints",
                "optional",
                "environment",
                "runtime",
                "sensitive",
                "setup",
            ):
                if item[key] is not None:
                    print(f"  {key.capitalize()}  {render(item[key])}")
    for kind in ("errors", "warnings"):
        for issue in output.get(kind, []):
            print(f"{kind[:-1].capitalize()}  {issue['message']}")


def config_command(args: argparse.Namespace, overrides: dict) -> int:
    service = ConfigurationService(args.config, overrides=overrides)
    action = args.config_action
    try:
        if action == "describe":
            output = {"setting": describe(args.key)}
        elif action == "show":
            output = service.inspect()
        elif action == "get":
            output = service.inspect(args.key)
        elif action == "validate":
            output = service.validate()
        elif action == "topics" and args.topic_action == "list":
            output = service.inspect(SCOPE)
        else:
            if action == "set":
                change = service.prepare(updates={args.key: parse_cli_value(args.key, args.value)})
            elif action == "reset":
                change = service.prepare(resets=[args.key])
            elif args.topic_action == "replace":
                change = service.prepare(updates={SCOPE: args.topics})
            elif args.topic_action == "reset":
                change = service.prepare(resets=[SCOPE])
            elif args.topic_action == "add":
                change = service.prepare_topics(add=args.topics)
            else:
                change = service.prepare_topics(remove=args.topics)
            output = {**change.report, "applied": False} if args.dry_run else service.apply(change)
    except InvalidConfiguration as error:
        output = {"valid": False, "errors": error.issues}
    (emit if args.json else display)(output)
    return 2 if output.get("valid") is False else 0
