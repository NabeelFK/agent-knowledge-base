"""Owner-only CLI commands for the optional user-login background monitor service."""

from __future__ import annotations

from akb import connectivity, queue_watch, service
from akb.config import Config, config_path
from akb.queries import add_json, emit


def add_service_parser(commands) -> None:
    svc = commands.add_parser(
        "service",
        help="Manage optional user-level login startup for the local queue monitor",
    )
    actions = svc.add_subparsers(dest="service_action", required=True)
    for name, explanation in (
        ("install", "Register a user-level login startup service bound to this workspace"),
        ("uninstall", "Remove user-level login startup registration without touching user data"),
        ("start", "Start the registered user-level monitor service"),
        ("stop", "Gracefully stop the running monitor service"),
        ("restart", "Gracefully restart the registered monitor service"),
        ("pause", "Pause queue claiming for this workspace without stopping status checks"),
        ("resume", "Resume queue claiming for this workspace"),
        ("status", "Show user-level login service registration and live monitor state"),
        ("logs", "Show recent privacy-safe status log events for the monitor service"),
        ("run", "Run the local monitor with privacy-safe rotating status logging"),
    ):
        action = actions.add_parser(name, help=explanation)
        add_json(action)
        if name in {"install", "uninstall"}:
            action.add_argument(
                "--dry-run",
                action="store_true",
                help="Preview registration definition or removal without changing OS state",
            )
        if name == "logs":
            action.add_argument(
                "--lines", type=int, default=50, help="Maximum recent log lines to display (1-500)"
            )
        if name == "run":
            action.add_argument(
                "--max-jobs", type=int, help="Stop after this many claimed attempts"
            )
            action.add_argument(
                "--max-runtime-seconds", type=int, help="Stop claiming after this duration"
            )
            action.add_argument(
                "--exit-when-idle", action="store_true", help="Exit if no work is runnable now"
            )


def service_command(config: Config, args, overrides: dict) -> int:
    cfg_file = config_path(args.config)
    action = args.service_action

    if action == "install":
        output = service.install_service(config, cfg_file, dry_run=args.dry_run)
        if args.json:
            emit(output)
        else:
            verb = "Would register" if args.dry_run else "Registered"
            print(
                f"{verb} user-level login service {output['service_id']} "
                f"({output['platform']}) at {output['registration_target']}."
            )
        return 0

    if action == "uninstall":
        output = service.uninstall_service(config, cfg_file, dry_run=args.dry_run)
        if args.json:
            emit(output)
        else:
            verb = "Would remove" if args.dry_run else "Removed"
            print(
                f"{verb} login service registration {output['service_id']} "
                "(all knowledge, database, config, and vault files preserved)."
            )
        return 0

    if action == "start":
        output = service.start_service(config, cfg_file)
        if args.json:
            emit(output)
        else:
            print(f"Started service {output['service_id']}.")
        return 0

    if action == "stop":
        output = service.stop_service(config, cfg_file)
        if args.json:
            emit(output)
        else:
            print(
                f"Stop requested for service {output['service_id']} (stopped={output['stopped']})."
            )
        return 0

    if action == "restart":
        output = service.restart_service(config, cfg_file)
        if args.json:
            emit(output)
        else:
            print(f"Restarted service {output['service_id']}.")
        return 0

    if action == "pause":
        output = queue_watch.pause_monitor(config.workspace)
        if args.json:
            emit(output)
        else:
            print(f"Queue monitor paused (active={output['active']}).")
        return 0

    if action == "resume":
        output = queue_watch.resume_monitor(config.workspace)
        if args.json:
            emit(output)
        else:
            print(f"Queue monitor resumed (active={output['active']}).")
        return 0

    if action == "status":
        output = service.service_status(config, cfg_file)
        if args.json:
            emit(output)
        else:
            print(
                f"Service: {output['service_id']} | platform={output['platform']} | "
                f"installed={output['installed']} | state={output['state']}"
            )
            if output["running"] and output["responding"] is False:
                print(
                    "Monitor: the process is running but has not reported since "
                    f"{output['last_report_at']}. Its state is not confirmed."
                )
            if connection := output["telegram_connection"]:
                print(f"Telegram: {connection['label']}")
                print(connectivity.NETWORK_LABELS[connection["network"]])
            if output["waiting_for_network"]:
                print(f"Waiting for a connection: {output['waiting_for_network']} job(s)")
            ext = output["unattended_external"]
            print(
                f"Local-only inference: {output['local_only_inference']} | "
                f"automatic_download={output['automatic_download']} | "
                f"write_note={output['write_note']}"
            )
            if ext["enabled"]:
                print(
                    "Unattended external AI: enabled | "
                    f"providers={', '.join(ext['allowed_providers'])} | "
                    f"remaining_today={ext['requests_remaining_today']}/{ext['daily_request_limit']} "
                    f"(external_images={ext['external_images_allowed']})"
                )
                print(f"Note: {ext['notice']}")
            else:
                print(
                    "Unattended external AI: disabled (manual 'akb queue run' required for external providers)"
                )
            print(f"Log file: {output['log_file']}")
        return 0

    if action == "logs":
        entries = service.read_logs(config.workspace, lines=args.lines)
        output = {"log_file": str(service.log_file_path(config.workspace)), "entries": entries}
        if args.json:
            emit(output)
        else:
            if not entries:
                print("No monitor service status log entries yet.")
            for item in entries:
                print(
                    f"{item.get('at', '')}  {item.get('state', '')}  "
                    f"completed={item.get('completed', 0)} failed={item.get('failed', 0)} "
                    f"blocked={item.get('blocked', 0)}"
                )
        return 0

    if action == "run":
        output = service.run_service(
            args.config,
            overrides=overrides,
            max_jobs=args.max_jobs,
            max_runtime_seconds=args.max_runtime_seconds,
            exit_when_idle=args.exit_when_idle,
        )
        if args.json:
            emit(output)
        return 0

    return 1
