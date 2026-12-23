"""Owner-controlled CLI for the persistent inbox and durable processing queue."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from akb import acquisition, connectivity, inbox, queue_service, queue_watch, queue_worker
from akb.config import Config, config_path, load_config
from akb.errors import RequestError
from akb.intelligence.providers import (
    PROVIDER_SPECS,
    WorkloadAuthorization,
    WorkloadRoute,
    detect_installed_version,
    intelligence_mode,
    model_for_provider,
)
from akb.queries import add_json, emit
from akb.storage import database, processor_lock
from akb.watch_resources import ResourceObserver


def add_inbox_parsers(commands) -> None:
    ib = commands.add_parser("inbox", help="Submit and inspect durable inbox items")
    ib_actions = ib.add_subparsers(dest="inbox_action", required=True)

    add = ib_actions.add_parser("add", help="Submit a URL, local file, text, or existing source ID")
    add.add_argument("url", nargs="?", help="Public URL to register offline and queue")
    add.add_argument("--file", type=Path, help="Supported local text, Markdown, or image file")
    add.add_argument("--text", help="Inline UTF-8 text to submit")
    add.add_argument("--source-id", help="Existing registered source ID to queue")
    add.add_argument("--title", default="", help="Optional user-supplied title")
    add.add_argument("--note", default="", help="Optional user-supplied note")
    add.add_argument("--collection", default="", help="Optional collection name to associate")
    add.add_argument("--priority", type=int, help="Job priority (0-100; default from config)")
    add.add_argument("--reprocess", action="store_true", help="Queue an explicit reprocess job")
    add.add_argument(
        "--reassess",
        action="store_true",
        help="Queue a bounded reassessment job for an existing --source-id",
    )
    add.add_argument("--origin", default="cli", help="Descriptive submission origin label")
    add.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview submission and job without writing to disk or migrating the database",
    )

    ib_list = ib_actions.add_parser("list", help="List recorded inbox submissions")
    ib_list.add_argument(
        "--status", help="Filter by status (accepted, deduplicated, rejected, staged_missing)"
    )
    ib_list.add_argument("--type", dest="submission_type", help="Filter by submission type")
    ib_list.add_argument("--source-id", help="Filter by canonical source ID")
    ib_list.add_argument("--limit", type=int, help="Maximum submissions to return (1-500)")
    ib_list.add_argument("--offset", type=int, default=0, help="Pagination offset")

    ib_get = ib_actions.add_parser("get", help="Inspect one inbox submission")
    ib_get.add_argument("submission_id", help="Stable submission ID (sub-...)")

    ib_stats = ib_actions.add_parser("stats", help="Show inbox submission counts and staged bytes")
    add_json(add, ib_list, ib_get, ib_stats)

    q = commands.add_parser("queue", help="Inspect and manage durable processing jobs")
    q_actions = q.add_subparsers(dest="queue_action", required=True)

    q_add = q_actions.add_parser(
        "add", help="Queue a group of imported sources without deciding their relevance"
    )
    q_add.add_argument("--collection", help="Use only the sources of this collection")
    q_add.add_argument(
        "--relevance",
        choices=acquisition.BATCH_RELEVANCE,
        default="review",
        help="Current relevance of the sources to queue (default: review, the uncertain ones)",
    )
    q_add.add_argument("--limit", type=int, default=20, help="Maximum sources to queue (1-100)")
    q_add.add_argument("--priority", type=int, help="Priority of the new jobs")
    q_add.add_argument("--dry-run", action="store_true", help="Show the batch without queueing it")

    q_list = q_actions.add_parser("list", help="List processing jobs ordered by priority")
    q_list.add_argument("--state", help="Filter by job state")
    q_list.add_argument("--source-id", help="Filter by canonical source ID")
    q_list.add_argument("--type", dest="job_type", help="Filter by job type")
    q_list.add_argument("--limit", type=int, help="Maximum jobs to return (1-500)")
    q_list.add_argument("--offset", type=int, default=0, help="Pagination offset")

    q_get = q_actions.add_parser("get", help="Inspect one processing job")
    q_get.add_argument("job_id", help="Stable job ID (job-...)")

    q_status = q_actions.add_parser("status", help="Show durable queue summary counts")

    q_prio = q_actions.add_parser("priority", help="Update priority of a non-terminal job")
    q_prio.add_argument("job_id", help="Stable job ID (job-...)")
    q_prio.add_argument("priority", type=int, help="New priority (0-100)")
    q_prio.add_argument("--dry-run", action="store_true", help="Preview without modifying queue")

    for name, help_text in (
        ("pause", "Pause a queued, deferred, retry_wait, or blocked job"),
        ("resume", "Resume a paused job back to queued"),
        ("cancel", "Cancel a job (or request cancellation if running)"),
        ("retry", "Re-queue a failed, canceled, retry_wait, or blocked job"),
    ):
        sub = q_actions.add_parser(name, help=help_text)
        sub.add_argument("job_id", help="Stable job ID (job-...)")
        sub.add_argument("--dry-run", action="store_true", help="Preview without modifying queue")
        add_json(sub)

    q_att = q_actions.add_parser("attempts", help="Show processing attempt history for a job")
    q_att.add_argument("job_id", help="Stable job ID (job-...)")

    q_chk = q_actions.add_parser(
        "checkpoints", help="Show durable stage checkpoints and dispatch markers for a job"
    )
    q_chk.add_argument("job_id", help="Stable job ID (job-...)")

    q_rec = q_actions.add_parser(
        "reconcile",
        help="Inspect and explicitly reconcile a blocked job with uncertain prior execution",
    )
    q_rec.add_argument("job_id", help="Stable job ID (job-...)")
    q_rec.add_argument(
        "--resolution",
        choices=["requeue", "fail", "cancel"],
        default="requeue",
        help="Target resolution after confirming prior execution stopped",
    )
    q_rec.add_argument(
        "--confirm-stopped",
        action="store_true",
        help="Explicitly confirm you verified prior execution stopped",
    )
    q_rec.add_argument("--note", default="", help="Optional reconciliation audit note")
    q_rec.add_argument(
        "--dry-run", action="store_true", help="Inspect reconciliation without changes"
    )

    q_run = q_actions.add_parser(
        "run", help="Manually execute a bounded batch of eligible queue jobs"
    )
    q_run.add_argument(
        "--limit", type=int, help="Maximum jobs to execute in this run (default from config, 1-50)"
    )
    q_run.add_argument("--job", dest="job_id", help="Execute one specific eligible job ID")
    q_run.add_argument(
        "--no-download",
        action="store_true",
        help="Use only existing cached media/evidence without network media downloads",
    )
    q_run.add_argument(
        "--write-note", action="store_true", help="Generate or update Markdown notes in the vault"
    )
    q_run.add_argument(
        "--fresh",
        action="store_true",
        help="Repeat model inference instead of reusing model caches",
    )
    q_run.add_argument(
        "--dry-run", action="store_true", help="Plan eligible jobs without claiming or executing"
    )
    q_run.add_argument(
        "--authorize-external",
        metavar="PROVIDER",
        help="Explicitly authorize ONE named external provider for this invocation only (never persisted)",
    )
    q_run.add_argument(
        "--max-requests",
        type=int,
        help="Required with --authorize-external: maximum external provider requests for this invocation (1-100)",
    )
    for flag in ("route", "fallback"):
        q_run.add_argument(
            f"--authorize-{flag}",
            action="append",
            default=[],
            nargs=3,
            metavar=("OPERATION", "PROVIDER", "MODEL"),
            help=f"Authorize an exact external {flag} for this run. Repeat for other operations.",
        )
    q_run.add_argument("--max-failures", type=int, default=1, help="External failure limit (1-10)")
    q_run.add_argument(
        "--auth-ttl-seconds",
        type=int,
        default=300,
        help="Invocation-scoped authorization TTL in seconds (10-3600, default 300)",
    )
    q_run.add_argument(
        "--allow-images",
        action="store_true",
        help="Explicitly permit external image transmission within this invocation-scoped authorization",
    )
    q_run.add_argument(
        "--auth-model",
        default="",
        help="Optional model restriction for invocation-scoped external authorization",
    )

    q_plan = q_actions.add_parser(
        "plan",
        help="Show provider-aware scheduling plan, cooldowns, and authorization disclosure (read-only)",
    )
    q_plan.add_argument("--limit", type=int, help="Maximum jobs to select in plan (1-50)")
    q_plan.add_argument("--job", dest="job_id", help="Inspect one specific job ID")
    q_plan.add_argument(
        "--no-download",
        action="store_true",
        help="Plan without network media downloads",
    )

    q_watch = q_actions.add_parser("watch", help="Run a foreground local-inference queue monitor")
    q_watch.add_argument("--max-jobs", type=int, help="Stop after this many claimed attempts")
    q_watch.add_argument(
        "--max-runtime-seconds", type=int, help="Stop claiming after this duration"
    )
    q_watch.add_argument(
        "--exit-when-idle", action="store_true", help="Exit if no work is runnable now"
    )
    q_watch.add_argument(
        "--dry-run", action="store_true", help="Inspect without starting a monitor"
    )
    q_watch.add_argument("--write-note", action="store_true", help="Write configured vault notes")
    downloads = q_watch.add_mutually_exclusive_group()
    downloads.add_argument(
        "--allow-download",
        action="store_true",
        default=None,
        help="Permit supported media downloads in this session",
    )
    downloads.add_argument(
        "--no-download",
        action="store_false",
        dest="allow_download",
        default=None,
        help="Use local media only in this session, even with media.automatic_download",
    )
    q_monitor = q_actions.add_parser(
        "monitor-status", help="Check whether a foreground monitor holds the workspace session lock"
    )

    add_json(
        q_add,
        q_list,
        q_get,
        q_status,
        q_prio,
        q_att,
        q_chk,
        q_rec,
        q_run,
        q_plan,
        q_watch,
        q_monitor,
    )


def inbox_command(config: Config, args: argparse.Namespace) -> int:
    action = args.inbox_action
    if action == "add":
        supplied = sum(
            bool(x)
            for x in (args.url, args.file is not None, args.text is not None, args.source_id)
        )
        if supplied != 1:
            raise RequestError(
                "Supply exactly one of <url>, --file <path>, --text <text>, or --source-id <id>.",
                "invalid_submission",
            )
        common = {
            "title": args.title,
            "note": args.note,
            "collection_name": args.collection,
            "priority": args.priority,
            "reprocess": args.reprocess,
            "origin": args.origin,
            "runtime_channel": "cli",
            "dry_run": args.dry_run,
        }
        with database(config.database, readonly=args.dry_run) as conn:
            if args.url:
                result = inbox.submit_url(conn, config, args.url, **common)
            elif args.file is not None:
                result = inbox.submit_file(conn, config, args.file, **common)
            elif args.text is not None:
                result = inbox.submit_text(conn, config, args.text, **common)
            else:
                result = inbox.submit_source(
                    conn, config, args.source_id, reassess=args.reassess, **common
                )
        if args.json:
            emit(result)
        elif args.dry_run:
            print(f"Dry-run: source={result['source_id']} job={result['job']['action']}")
        else:
            sub = result["submission"]
            job = result["job"]
            if job is None:
                print(
                    f"{sub['id']}  {sub['status']}  source={sub['source_id']}  "
                    f"job=none ({result['job_action']})"
                )
            else:
                print(
                    f"{sub['id']}  {sub['status']}  source={sub['source_id']}  "
                    f"job={job['id']} ({result['job_action']}, priority={job['priority']})"
                )
        return 0

    with database(config.database, readonly=True) as conn:
        if action == "list":
            limit = config.inbox.default_list_limit if args.limit is None else args.limit
            result = inbox.list_submissions(
                conn,
                status=args.status,
                submission_type=args.submission_type,
                source_id=args.source_id,
                limit=limit,
                offset=args.offset,
            )
            if args.json:
                emit(result)
            else:
                print(
                    f"Inbox submissions: {result['total']} total (showing {len(result['submissions'])})"
                )
                for item in result["submissions"]:
                    print(
                        f"  {item['id']}  {item['status']}  {item['submission_type']}  "
                        f"source={item['source_id']}  job={item['job_id']}"
                    )
            return 0
        if action == "get":
            result = inbox.get_submission(conn, args.submission_id)
            if args.json:
                emit(result)
            else:
                print(
                    f"{result['id']}  status={result['status']}  type={result['submission_type']}"
                )
                print(f"  source={result['source_id']}  job={result['job_id']}")
                if result["staged_path"]:
                    print(f"  staged={result['staged_path']} ({result['staged_bytes']} bytes)")
            return 0
        # stats
        result = inbox.inbox_stats(conn)
        if args.json:
            emit(result)
        else:
            print(f"Inbox total: {result['total']}  staged_bytes={result['staged_bytes']}")
            for k, v in result["by_status"].items():
                if v:
                    print(f"  {k}: {v}")
        return 0


def _downloads(config: Config, args: argparse.Namespace) -> bool:
    """A session flag wins. Without one, the owner's standing setting decides."""
    return config.automatic_download if args.allow_download is None else args.allow_download


def watch_command(config: Config, args: argparse.Namespace) -> int:
    if args.write_note and config.vault is None:
        raise RequestError("Configure a vault before requesting --write-note.")
    if args.dry_run:
        plan = queue_watch.inspect_queue(
            config,
            ResourceObserver(),
            instant=datetime.now(timezone.utc),
            no_download=not _downloads(config, args),
            write_note=args.write_note,
            max_selected=config.inbox.max_schedule_inspect,
        )
        del plan["position"]
        if args.json:
            emit({"dry_run": True, **plan})
        else:
            print(
                f"Queue watch preview: {len(plan['selected'])} ready, {len(plan['skipped'])} skipped"
            )
            for item in plan["skipped"]:
                print(f"  {item['job_id']} {item['decision']} ({item['reason_code']})")
            if not plan["window_open"]:
                print("The processing window is closed.")
            elif not plan["inspection_complete"]:
                print("More jobs follow. The monitor continues past this preview.")
        return 0

    target = config_path(args.config)
    seen_file = args.config is not None or target.exists()
    environ = dict(os.environ)
    overrides = {
        key: value
        for key, value in (
            ("paths.workspace", args.workspace),
            ("paths.vault", getattr(args, "vault", None)),
            ("ocr.device", getattr(args, "ocr_device", None)),
        )
        if value is not None
    }

    def reload_config() -> Config:
        nonlocal seen_file
        seen_file = seen_file or target.exists()
        return load_config(target if seen_file else None, environ=environ, overrides=overrides)

    def on_event(event):
        if args.json:
            print(json.dumps(event, ensure_ascii=True, separators=(",", ":")), flush=True)
        else:
            detail = event.get("stage") or event.get("stop_reason") or event.get("outcome")
            if not detail:
                detail = ", ".join(event.get("reason_codes", []))
            print(" ".join(filter(None, (event["state"], event.get("job_id"), detail))), flush=True)

    request = queue_watch.StopRequest()
    with queue_watch.console_stop(request):
        result = queue_watch.watch(
            config,
            config_file=target if seen_file else None,
            reload_config=reload_config,
            stop=request,
            max_jobs=args.max_jobs,
            max_runtime_seconds=args.max_runtime_seconds,
            exit_when_idle=args.exit_when_idle,
            # None follows media.automatic_download, which the monitor reads on every scan.
            no_download=None if args.allow_download is None else not args.allow_download,
            write_note=args.write_note,
            on_event=on_event,
        )
    return 130 if result["stop_reason"] == "interrupted" or request.cancel.is_set() else 0


def route_acknowledgement(provider: str) -> str:
    spec = PROVIDER_SPECS.get(provider)
    if spec is None or spec.locality != "external":
        raise RequestError(f"'{provider}' is not a supported external intelligence provider.")
    if spec.support_tier == "experimental_cli":
        version = detect_installed_version(provider)
        if version:
            return spec.acknowledgement_token(installed_version=version, mode="supervised")
    return ""


def workload_routes(config: Config, args) -> tuple[WorkloadRoute, ...]:
    routes = []
    if (args.authorize_route or args.authorize_fallback) and (
        args.authorize_external or args.auth_model
    ):
        raise RequestError("Use exact route authorizations or the single-provider options per run.")
    operations = intelligence_mode(config)["operations"]
    for fallback, entries in ((False, args.authorize_route), (True, args.authorize_fallback)):
        seen = set()
        for operation, provider, model in entries:
            if not operations.get(operation) or operation in seen:
                raise RequestError("Specify one primary and at most one fallback per operation.")
            vision = operation == "vision"
            if vision and not args.allow_images:
                raise RequestError("An external vision route requires --allow-images.")
            if fallback:
                if (
                    config.providers.fallback != "explicit_external"
                    or operations[operation] == provider
                ):
                    raise RequestError(
                        "External fallback requires explicit_external and a different provider."
                    )
            elif operations[operation] != provider:
                raise RequestError(
                    f"Provider for {operation} must match the configured primary route."
                )
            expected = model_for_provider(config, provider, operation=operation, vision=vision)
            if (expected or "(client-default)") != model:
                raise RequestError(
                    f"Model for {operation} must match the configured model for {provider}."
                )
            routes.append(
                WorkloadRoute(provider, model, operation, route_acknowledgement(provider), fallback)
            )
            seen.add(operation)
    return tuple(routes)


def queue_command(config: Config, args: argparse.Namespace) -> int:
    action = args.queue_action
    if action == "monitor-status":
        status = queue_watch.monitor_health(config.workspace)
        status["paused"] = queue_watch.monitor_paused(config.workspace)
        if config.telegram_enabled:
            status["telegram"] = connectivity.describe(config.workspace, active=status["active"])
        with database(config.database, readonly=True) as conn:
            status["ai_providers"] = connectivity.provider_status(conn)
        if args.json:
            emit(status)
            return 0
        print("Queue monitor is active." if status["active"] else "Queue monitor is inactive.")
        if status["active"] and status["responding"] is False:
            print(f"It has not reported since {status['last_report_at']}.")
        if status["paused"]:
            print("Processing is paused.")
        if status["waiting_for_network"]:
            print(f"{status['waiting_for_network']} job(s) wait for a connection.")
        if found := status.get("telegram"):
            print(f"Telegram: {found['label']}")
            print(connectivity.NETWORK_LABELS[found["network"]])
        for item in status["ai_providers"]:
            detail = f" ({item['last_error_code']})" if item["last_error_code"] else ""
            print(f"AI provider {item['provider_id']}: {item['availability']}{detail}")
        return 0
    if action == "watch":
        return watch_command(config, args)
    if action == "plan":
        with database(config.database, readonly=True) as conn:
            result = queue_worker.plan_queue_run(
                conn, config, limit=args.limit, job_id=args.job_id, no_download=args.no_download
            )
        if args.json:
            emit(result)
        else:
            print(
                f"Queue plan: ready={result['ready_count']} deferred={result['deferred_count']} "
                f"blocked={result['blocked_count']} mode={result['intelligence_mode']}"
            )
            for item in result["selected"]:
                print(
                    f"  [READY] {item['job_id']}  {item['decision']}  {item['job_type']}  "
                    f"source={item['source_id']}  providers={item['required_providers']}"
                )
            for item in result["skipped"]:
                print(
                    f"  [SKIP]  {item['job_id']}  {item['decision']} ({item['reason_code']})  "
                    f"source={item['source_id']}"
                )
            if not result["inspection_complete"]:
                print(
                    f"Checked {result['inspected']} of {result['waiting_jobs']} waiting jobs. "
                    "A run continues past this preview until it finds work."
                )
        return 0

    if action == "run":
        cfg_file = config_path(getattr(args, "config", None))
        workload_auth: WorkloadAuthorization | None = None
        routes = workload_routes(config, args)
        if args.authorize_external or routes:
            prov = (args.authorize_external or "").strip()
            if (
                args.max_requests is None
                or isinstance(args.max_requests, bool)
                or not 1 <= args.max_requests <= 100
            ):
                raise RequestError(
                    "External authorization requires --max-requests between 1 and 100.",
                    "invalid_request",
                )
            if not 10 <= args.auth_ttl_seconds <= 3600:
                raise RequestError(
                    "--auth-ttl-seconds must be between 10 and 3600.", "invalid_request"
                )
            if not 1 <= args.max_failures <= min(10, args.max_requests):
                raise RequestError(
                    "Use a failure limit between 1 and 10 within the request budget."
                )
            ack_token = route_acknowledgement(prov) if prov else ""
            expires_at = (
                datetime.now(timezone.utc) + timedelta(seconds=args.auth_ttl_seconds)
            ).isoformat(timespec="seconds")
            src_scope: tuple[str, ...] = ()
            if args.job_id:
                with database(config.database, readonly=True) as rconn:
                    src_scope = (queue_service.get_job(rconn, args.job_id)["source_id"],)
            ev_cats = ("text", "image") if args.allow_images else ("text",)
            workload_auth = WorkloadAuthorization(
                provider=prov,
                model=args.auth_model or "",
                operations=("relevance", "synthesis", "reassessment", "vision")
                if args.allow_images
                else ("relevance", "synthesis", "reassessment"),
                evidence_categories=ev_cats,
                source_ids=src_scope,
                max_sources=1 if args.job_id else (args.limit or config.inbox.default_run_limit),
                max_requests=args.max_requests,
                expires_at=expires_at,
                acknowledgement_token=ack_token,
                allow_images=bool(args.allow_images),
                supervised=True,
                max_failures=args.max_failures,
                routes=routes,
            )

        def _progress(event: dict) -> None:
            if not args.json:
                tag = "reused" if event.get("reused") else event.get("status", "")
                print(
                    f"[{event['job_id']}] {event['source_id']} :: {event['stage']} ({tag})",
                    file=sys.stderr,
                )

        result = queue_worker.run_queue(
            config,
            limit=args.limit,
            job_id=args.job_id,
            no_download=args.no_download,
            write_note=args.write_note,
            fresh=args.fresh,
            dry_run=args.dry_run,
            workload_auth=workload_auth,
            config_file=cfg_file if cfg_file.is_file() else None,
            on_progress=_progress,
        )
        if args.json:
            emit(result)
        elif args.dry_run:
            print(
                f"Dry-run queue plan: eligible={result['eligible_count']} "
                f"selected={len(result['selected'])} mode={result['intelligence_mode']}"
            )
            for item in result["selected"]:
                print(
                    f"  {item['job_id']}  {item['job_type']}  source={item['source_id']}  "
                    f"p={item['priority']}  {item['decision']}"
                )
        else:
            print(
                f"Queue run processed={result['processed']}/{result['limit']} "
                f"in {result['elapsed_s']}s (worker={result['worker_id']})"
            )
            for item in result["results"]:
                j = item["job"]
                print(
                    f"  {j['id']}  state={j['state']}  outcome={item['outcome']}  "
                    f"source={j['source_id']}"
                )
        return 0

    readonly = action in {"list", "get", "status", "attempts", "checkpoints"} or bool(
        getattr(args, "dry_run", False)
    )
    with database(config.database, readonly=readonly) as conn:
        if action == "add":
            if conn is None:
                raise RequestError("Import your saved posts first.", "workspace_unavailable")
            result = acquisition.queue_batch(
                conn,
                config,
                collection=args.collection,
                relevance=args.relevance,
                limit=args.limit,
                priority=args.priority,
                dry_run=args.dry_run,
            )
            if args.json:
                emit(result)
                return 0
            verb = "Would queue" if args.dry_run else "Queued"
            print(
                f"{verb} {len(result['sources'])} of {result['matched']} matching source(s). "
                f"{result['remaining']} more can follow."
            )
            for reason, count in result["skipped"].items():
                print(f"  skipped {count}: {reason.replace('_', ' ')}")
            print("No relevance decision was recorded.")
            if not result["monitor_may_download"]:
                print(
                    "The monitor may not download videos (media.automatic_download is off). "
                    "'akb queue run' downloads for that run unless you add --no-download."
                )
            return 0
        if action == "list":
            limit = config.inbox.default_list_limit if args.limit is None else args.limit
            result = queue_service.list_jobs(
                conn,
                state=args.state,
                source_id=args.source_id,
                job_type=args.job_type,
                limit=limit,
                offset=args.offset,
            )
            if args.json:
                emit(result)
            else:
                print(f"Queue jobs: {result['total']} total (showing {len(result['jobs'])})")
                for j in result["jobs"]:
                    print(
                        f"  {j['id']}  {j['state']}  p={j['priority']}  {j['job_type']}  "
                        f"source={j['source_id']}  attempts={j['attempts']}/{j['max_attempts']}"
                    )
            return 0
        if action == "get":
            result = queue_service.get_job(conn, args.job_id)
            if args.json:
                emit(result)
            else:
                print(f"{result['id']}  state={result['state']}  priority={result['priority']}")
                print(
                    f"  source={result['source_id']}  type={result['job_type']}  "
                    f"attempts={result['attempts']}/{result['max_attempts']}"
                )
            return 0
        if action == "status":
            result = queue_service.queue_status(conn)
            if args.json:
                emit(result)
            else:
                print(
                    f"Queue total={result['total']} active={result['active']} "
                    f"eligible_now={result['eligible_now']} expired_leases={result['expired_leases']} "
                    f"reconciliation_required={result['reconciliation_required']}"
                )
                for st, n in result["by_state"].items():
                    if n:
                        print(f"  {st}: {n}")
            return 0
        if action == "attempts":
            result = queue_service.job_attempts(conn, args.job_id)
            if args.json:
                emit(result)
            else:
                print(f"Attempts for {result['job_id']}: {len(result['attempts'])}")
                for att in result["attempts"]:
                    print(
                        f"  #{att['attempt_number']}  {att['outcome']}  owner={att['owner_id']}  "
                        f"started={att['started_at']}"
                    )
            return 0
        if action == "checkpoints":
            result = queue_worker.list_checkpoints(conn, args.job_id)
            if args.json:
                emit(result)
            else:
                print(
                    f"Checkpoints for {result['job_id']} (source={result['source_id']}): "
                    f"{len(result['checkpoints'])}"
                )
                for chk in result["checkpoints"]:
                    print(
                        f"  {chk['stage']}  {chk['status']}  artifact={chk['artifact_path'] or '-'}"
                    )
                if result["dispatch_markers"]:
                    print(f"Dispatch markers: {len(result['dispatch_markers'])}")
                    for dsp in result["dispatch_markers"]:
                        print(
                            f"  {dsp['id']}  {dsp['operation']}  status={dsp['status']}  "
                            f"quota_uncertain={bool(dsp['quota_uncertain'])}"
                        )
            return 0
        if action == "reconcile":
            if not args.dry_run:
                with processor_lock(config.workspace):
                    result = queue_service.reconcile_job(
                        conn,
                        args.job_id,
                        resolution=args.resolution,
                        confirm_stopped=args.confirm_stopped,
                        note=args.note,
                        dry_run=False,
                    )
            else:
                result = queue_service.reconcile_job(
                    conn,
                    args.job_id,
                    resolution=args.resolution,
                    confirm_stopped=args.confirm_stopped,
                    note=args.note,
                    dry_run=True,
                )
            if args.json:
                emit(result)
            elif args.dry_run:
                print(
                    f"Dry-run reconcile {result['job_id']}: state={result['previous_state']} "
                    f"reason={result['blocked_reason']} proposed={result['proposed_resolution']}"
                )
                for w in result["warnings"]:
                    print(f"  WARNING: {w}")
            else:
                j = result["job"]
                print(f"Reconciled {j['id']} -> state={j['state']}")
            return 0
        if action == "priority":
            result = queue_service.set_priority(
                conn, args.job_id, args.priority, dry_run=args.dry_run
            )
        elif action == "pause":
            result = queue_service.pause_job(conn, args.job_id, dry_run=args.dry_run)
        elif action == "resume":
            result = queue_service.resume_job(conn, args.job_id, dry_run=args.dry_run)
        elif action == "cancel":
            result = queue_service.cancel_job(conn, args.job_id, dry_run=args.dry_run)
        else:
            result = queue_service.retry_job(conn, args.job_id, dry_run=args.dry_run)
    if args.json:
        emit(result)
    elif args.dry_run:
        print(f"Dry-run: {result}")
    else:
        j = result["job"]
        print(f"{j['id']}  state={j['state']}  priority={j['priority']}")
    return 0
