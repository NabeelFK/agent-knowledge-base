"""Direct local administration of the agent policy."""

from dataclasses import replace

from akb.access_paths import Boundary, lexical
from akb.config import config_path
from akb.errors import RequestError
from akb.operations import OPERATIONS
from akb.permissions import LIMITS, MAX_IMPORT_BOUNDARIES, PERMISSIONS, PROFILES, PolicyStore
from akb.queries import add_json, emit, shown


def add_permissions_parser(commands):
    group = commands.add_parser("permissions", help="Administer local agent access")
    actions = group.add_subparsers(dest="action", required=True)
    for name, explanation in (
        ("show", "Show the effective agent policy"),
        ("list", "List supported permissions and audited operations"),
        ("validate", "Validate the on-disk agent policy"),
        ("profile", "Select a built-in profile or start an empty custom profile"),
        ("grant", "Add a permission and switch to a custom profile"),
        ("revoke", "Remove a permission and switch to a custom profile"),
        ("allow-import", "Authorize a specific absolute file or directory"),
        ("remove-import", "Remove an approved import path"),
        ("limit", "Set a bounded operation limit"),
        ("reset", "Disable agent access and clear custom policy, including invalid policy"),
    ):
        action = actions.add_parser(name, help=explanation)
        add_json(action)
        if name == "profile":
            action.add_argument("profile", choices=tuple(PROFILES))
        if name in {"grant", "revoke"}:
            action.add_argument("permission")
        if name in {"allow-import", "remove-import"}:
            action.add_argument("path", help="Absolute path to a file or directory")
        if name == "limit":
            action.add_argument("name", choices=tuple(LIMITS))
            action.add_argument("value", type=int)
        if name in {"reset", "profile", "grant", "allow-import", "limit"}:
            action.add_argument(
                "--yes", action="store_true", required=True, help="Confirm this local policy change"
            )


def _edit(policy, args):
    action = args.action
    if action == "profile":
        return replace(policy, profile=args.profile, permissions=PROFILES[args.profile])
    if action in {"grant", "revoke"}:
        if args.permission not in PERMISSIONS:
            raise RequestError("Unknown permission. Use permissions list.", "unknown_permission")
        permissions = (
            (policy.permissions | {args.permission})
            if action == "grant"
            else (policy.permissions - {args.permission})
        )
        return (
            replace(policy, profile="custom", permissions=permissions)
            if permissions != policy.permissions
            else policy
        )
    if action in {"allow-import", "remove-import"}:
        selected = lexical(args.path)
        remaining = tuple(item for item in policy.imports if item.path != selected)
        if action == "allow-import":
            if len(remaining) >= MAX_IMPORT_BOUNDARIES:
                raise RequestError("Too many approved import paths.", "operation_limit_exceeded")
            remaining += (Boundary.capture(selected),)
        return replace(policy, imports=remaining)
    if action == "limit":
        if not 1 <= args.value <= LIMITS[args.name][1]:
            raise RequestError(
                "The limit is outside its allowed range.", "operation_limit_exceeded"
            )
        limits = {**dict(policy.limits), args.name: args.value}
        return replace(policy, limits=tuple(sorted(limits.items())))
    return policy


def permissions_command(config, args) -> int:
    if args.action == "list":
        output = {
            "permissions": dict(PERMISSIONS),
            "profiles": {name: sorted(values) for name, values in PROFILES.items()},
            "operations": [definition.public(name) for name, definition in OPERATIONS.items()],
            "limits": {
                name: {"default": default, "maximum": maximum}
                for name, (default, maximum) in LIMITS.items()
            },
        }
        if args.json:
            emit(output)
        else:
            for name, description in output["permissions"].items():
                print(f"{name}  {description}")
            for item in output["operations"]:
                channel = "Agent boundary" if item["agent"] else "Direct CLI"
                print(f"{item['operation']}  {channel}  {item['description']}")
        return 0

    store = PolicyStore(config_path(args.config), config.workspace)
    if args.action == "reset":
        policy = store.reset()
        exists = True
    else:
        revision, policy = store.load()
        exists = revision is not None
        if args.action == "validate" and policy.profile != "disabled":
            Boundary(policy.workspace, "directory", policy.workspace_identity).check()
            for allowed in policy.imports:
                allowed.check()
        updated = _edit(policy, args)
        if updated != policy:
            policy = store.save(revision, updated)
            exists = True
    output = {
        "file": str(store.path),
        "file_exists": exists,
        "valid": True,
        "enabled": policy.profile != "disabled",
        "policy": policy.document(),
        "profile_outdated": policy.profile != "custom"
        and policy.permissions != PROFILES[policy.profile],
    }
    if args.json:
        emit(output)
    else:
        print(f"Agent policy  {policy.profile}  {shown(store.path)}")
        if policy.revision:
            print(f"Revision  {policy.revision}")
        for name in sorted(policy.permissions):
            print(f"  {name}  {PERMISSIONS[name]}")
        if output["profile_outdated"]:
            print(
                f"This policy predates newer permissions in the {policy.profile} profile. "
                f"To accept them: akb permissions profile {policy.profile} --yes"
            )
        for scope in policy.imports:
            print(f"  Import {scope.kind}  {shown(scope.path)}")
    return 0
