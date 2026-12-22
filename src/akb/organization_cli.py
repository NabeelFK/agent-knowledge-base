"""CLI argument handling and display for organization and reassessment services."""

from akb import collections, reassessment, retrieval
from akb.config import Config
from akb.errors import RequestError
from akb.queries import add_json, add_paging, emit, more, shown
from akb.storage import database, processor_lock


def add_organization_parsers(commands) -> None:
    group = commands.add_parser("collections", help="Manage groups of sources and resources")
    actions = group.add_subparsers(dest="action", required=True)
    for name, help_text in (
        ("list", "List collections"),
        ("create", "Create a collection"),
        ("show", "Show collection metadata and members"),
        ("rename", "Rename a collection"),
        ("describe", "Update a collection description"),
        ("add", "Add sources or resources"),
        ("remove", "Remove membership links"),
        ("item", "List the collections for an item"),
        ("delete", "Preview or explicitly delete a collection"),
        ("import-instagram", "Map previously imported Instagram folders to knowledge collections"),
    ):
        action = actions.add_parser(name, help=help_text)
        add_json(action)
        if name in {"list", "show", "item"}:
            add_paging(action, 20)
        if name in {"show", "rename", "describe", "add", "remove", "delete"}:
            action.add_argument("identity", metavar="COLLECTION", help="Collection name or ID")
        if name in {"create", "rename"}:
            action.add_argument("name")
        if name in {"create", "describe"}:
            action.add_argument(
                "--description",
                required=name == "describe",
                default="",
                help="Use --description= to clear",
            )
        if name in {"add", "remove"}:
            action.add_argument(
                "--source", action="append", default=[], help="Source ID. Repeatable"
            )
            action.add_argument(
                "--resource", action="append", default=[], help="Resource ID. Repeatable"
            )
        if name == "item":
            choice = action.add_mutually_exclusive_group(required=True)
            choice.add_argument("--source", help="Source ID")
            choice.add_argument("--resource", help="Resource ID")
        if name == "delete":
            choice = action.add_mutually_exclusive_group(required=True)
            choice.add_argument(
                "--dry-run", action="store_true", help="Preview affected memberships"
            )
            choice.add_argument(
                "--yes", action="store_true", help="Delete metadata and memberships"
            )

    group = commands.add_parser(
        "reassess", help="Plan and run relevance checks on imported sources"
    )
    actions = group.add_subparsers(dest="action", required=True)
    for name, help_text in (
        ("plan", "Select candidates without inference or writes"),
        ("run", "Run bounded local relevance inference"),
        ("status", "Inspect one run and its outcomes"),
        ("history", "List runs"),
        ("resume", "Continue a run's pending items"),
    ):
        action = actions.add_parser(name, help=help_text)
        add_json(action)
        if name in {"plan", "run"}:
            action.add_argument("--limit", type=int, required=name == "run", default=20)
            action.add_argument("--source-id", help="Select an imported source")
            action.add_argument("--relevance", choices=retrieval.RELEVANCE)
            action.add_argument("--status", dest="source_status", choices=retrieval.STATUSES)
            action.add_argument("--platform")
            action.add_argument(
                "--collection", help="Collection name or ID for direct source memberships"
            )
            action.add_argument(
                "--stale-scope", action="store_true", help="Select earlier or unknown scope"
            )
            action.add_argument(
                "--include-overridden", action="store_true", help="Preserve the manual decision"
            )
            action.add_argument(
                "--include-current", action="store_true", help="Repeat current-scope decisions"
            )
        if name in {"status", "resume"}:
            action.add_argument("run_id")
        if name == "history":
            add_paging(action, 20)


def collection_command(config: Config, args) -> int:
    action = args.action
    readonly = action in {"list", "show", "item"} or (action == "delete" and args.dry_run)
    if readonly:
        with database(config.database, readonly=True) as conn:
            if action == "list":
                result = collections.list_collections(conn, limit=args.limit, offset=args.offset)
            elif action == "show":
                result = collections.members(
                    conn, args.identity, limit=args.limit, offset=args.offset
                )
            elif action == "item":
                kind = "source" if args.source else "resource"
                result = collections.item_collections(
                    conn,
                    kind,
                    args.source or args.resource,
                    limit=args.limit,
                    offset=args.offset,
                )
            else:
                result = collections.preview_delete(conn, args.identity)
    else:
        with processor_lock(config.workspace), database(config.database) as conn:
            if action == "create":
                result = {"collection": collections.create(conn, args.name, args.description)}
            elif action == "import-instagram":
                result = collections.import_instagram(conn)
            elif action == "rename":
                result = {"collection": collections.update(conn, args.identity, name=args.name)}
            elif action == "describe":
                result = {
                    "collection": collections.update(
                        conn, args.identity, description=args.description
                    )
                }
            elif action == "delete":
                if not args.yes:
                    raise RequestError("Use --yes to delete a collection.")
                result = collections.delete(conn, args.identity)
            else:
                entries = [("source", key) for key in args.source] + [
                    ("resource", key) for key in args.resource
                ]
                result = collections.change_members(
                    conn, args.identity, entries, add=action == "add"
                )
    if args.json:
        emit(result)
        return 0
    for item in result.get("collections", [result["collection"]] if "collection" in result else []):
        print(f"{shown(item['name'])}  {item['id']}")
        print(
            f"  {item['knowledge_count']} completed knowledge / {item['source_count']} sources / {item['resource_count']} resources"
        )
        if item["description"]:
            print(f"  {shown(item['description'])}")
    for member in result.get("members", []):
        print(f"  {shown(member['id'])}  {member['status']}  {shown(member['title'] or '')}")
    if "changed" in result:
        print(f"{result['changed']} membership link(s) changed.")
    if action == "import-instagram":
        print(
            f"{result['collections_created']} collections created, {result['memberships_added']} memberships added."
        )
    if "deleted" in result:
        print(
            "Collection deleted." if result["deleted"] else "Deletion preview. Use --yes to apply."
        )
    if "page" in result:
        more(result["page"])
    return 0


def reassessment_command(config: Config, args) -> int:
    action = args.action
    if action in {"plan", "run"}:
        selection = reassessment.Selection(
            source_id=args.source_id,
            relevance=args.relevance,
            status=args.source_status,
            platform=args.platform,
            collection=args.collection,
            stale_scope=args.stale_scope,
            include_overridden=args.include_overridden,
            include_current=args.include_current,
        )
    if action == "run":
        result = reassessment.execute(config, selection, args.limit)
    elif action == "resume":
        result = reassessment.resume(config, args.run_id)
    else:
        with database(config.database, readonly=True) as conn:
            if action == "plan":
                result = reassessment.plan(conn, config, selection, args.limit)
            elif action == "status":
                result = reassessment.status(conn, args.run_id)
            else:
                result = reassessment.history(conn, limit=args.limit, offset=args.offset)
    if args.json:
        emit(result)
    elif action == "history":
        for run in result["runs"]:
            print(
                f"{run['run_id']}  {run['created_at']}  {run['selected']} selected, {run['remaining_pending']} pending, {run['failed']} failed"
            )
        more(result["page"])
    elif result.get("run_id"):
        print(f"{result['run_id']}  {shown(result['model'])}")
        for entry in result["outcomes"]:
            parts = [entry["source_id"], entry["state"], entry.get("effective"), entry.get("rule")]
            print("  ".join(shown(part) for part in parts if part))
        print(
            ", ".join(f"{value} {key.replace('_', ' ')}" for key, value in result["totals"].items())
        )
        if result.get("stopped"):
            print(f"{result['message']} Continue with 'akb reassess resume {result['run_id']}'.")
    else:
        print("Scope  " + ", ".join(shown(value) for value in result["scope"]))
        selection_count = result["selected"]
        print(
            ", ".join(f"{value} {key.replace('_', ' ')}" for key, value in result["counts"].items())
        )
        for item in selection_count:
            print(
                f"{item['source_id']}  "
                + ("requires local model" if item["requires_backend"] else "insufficient evidence")
            )
    return int(
        action in {"run", "resume"}
        and bool(
            result.get("totals", {}).get("failed")
            or result.get("remaining_pending")
            or result.get("index_errors")
        )
    )
