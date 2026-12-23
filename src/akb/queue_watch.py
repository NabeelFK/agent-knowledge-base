"""Foreground continuous queue execution built on the bounded queue worker."""

import hashlib
import json
import os
import queue
import re
import signal
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from akb import (
    acquisition,
    capture,
    connectivity,
    queue_service,
    queue_worker,
    scheduler,
    telegram_cli,
)
from akb.config import Config
from akb.errors import AKBError, RequestError
from akb.paths import LockBusy, file_lock, managed_child
from akb.storage import database, queued
from akb.watch_resources import ResourceObserver


def window_open(window: str, local: datetime) -> bool:
    if not window:
        return True
    start, end = window.split("-")
    current = local.strftime("%H:%M")
    return start <= current < end if start < end else current >= start or current < end


class StopRequest:
    def __init__(self) -> None:
        self.stop = threading.Event()
        self.cancel = threading.Event()

    def request(self) -> None:
        if self.stop.is_set():
            self.cancel.set()
        self.stop.set()

    def wait(self, seconds: float) -> None:
        """Wait for a stop request. Windows runs signal handlers only between short waits."""
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0 and not self.stop.wait(min(left, 0.5)):
            pass


@contextmanager
def console_stop(request: StopRequest):
    """Drain on the first signal and request cooperative cancellation on repetition."""
    signals = {signal.SIGINT, signal.SIGTERM}
    if hasattr(signal, "SIGBREAK"):
        signals.add(signal.SIGBREAK)
    previous = {}
    try:
        for signum in signals:
            previous[signum] = signal.signal(signum, lambda *_: request.request())
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def monitor_status(workspace: Path) -> dict:
    """Probe the OS lock, independently of whether the stable lock file exists."""
    lock = managed_child(workspace, "watch.lock")
    try:
        with file_lock(lock, "A queue monitor is active.", create=False):
            return {"active": False}
    except FileNotFoundError:
        return {"active": False}
    except LockBusy:
        return {"active": True}


def monitor_paused(workspace: Path) -> bool:
    """Report whether the owner paused queue claiming for this workspace."""
    try:
        return managed_child(workspace, "watch.pause").is_file()
    except (AKBError, OSError):
        return False


def pause_monitor(workspace: Path) -> dict:
    """Persist an owner pause marker so a running monitor stops claiming new jobs cleanly."""
    workspace.mkdir(parents=True, exist_ok=True)
    marker = managed_child(workspace, "watch.pause")
    marker.write_text("paused\n", encoding="utf-8")
    return {**monitor_status(workspace), "paused": True}


def resume_monitor(workspace: Path) -> dict:
    """Clear the owner pause marker so a running monitor resumes claiming jobs."""
    marker = managed_child(workspace, "watch.pause")
    marker.unlink(missing_ok=True)
    return {**monitor_status(workspace), "paused": False}


def request_monitor_stop(workspace: Path) -> dict:
    """Create a cooperative stop marker so a running monitor drains and exits cleanly."""
    workspace.mkdir(parents=True, exist_ok=True)
    # A stop overrides the restart that an earlier update left behind.
    managed_child(managed_child(workspace, "updates"), "pending.json").unlink(missing_ok=True)
    marker = managed_child(workspace, "watch.stop")
    temporary = managed_child(workspace, f".watch.stop.{uuid.uuid4().hex}.tmp")
    # Publish after closing the file so Windows can remove it as soon as the monitor sees it.
    handle = temporary.open("x", encoding="utf-8")
    try:
        with handle:
            handle.write("stop\n")
        temporary.replace(marker)
    finally:
        temporary.unlink(missing_ok=True)
    return {
        "stop_requested": True,
        **monitor_status(workspace),
        "paused": monitor_paused(workspace),
    }


def read_monitor_status(workspace: Path) -> dict | None:
    """Read the last privacy-safe aggregate status snapshot written by a monitor."""
    try:
        path = managed_child(workspace, "watch.status.json")
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (AKBError, OSError, ValueError):
        return None


HEARTBEAT_SECONDS = 15
# A monitor that has not reported for this long is not described as working.
SILENT_SECONDS = 90


def monitor_health(workspace: Path, *, now: datetime | None = None) -> dict:
    """Combine the process lock with the age of the last report.

    responding is None when the running monitor comes from a version without a heartbeat.
    """
    active = monitor_status(workspace)["active"]
    snapshot = read_monitor_status(workspace) or {}
    reported, responding = snapshot.get("heartbeat_at"), None
    if active and isinstance(reported, str):
        try:
            age = (now or datetime.now(timezone.utc)) - datetime.fromisoformat(reported)
            responding = abs(age.total_seconds()) <= SILENT_SECONDS
        except (TypeError, ValueError):
            responding = False
    current = active and responding is not False
    return {
        "active": active,
        "responding": responding if active else False,
        "last_report_at": reported or snapshot.get("updated_at"),
        # A stopped or silent monitor leaves its last state behind. That is history, not status.
        "stage": snapshot.get("stage", "")
        if current and snapshot.get("state") == "processing"
        else "",
        "waiting_for_network": int(snapshot.get("waiting_for_network") or 0) if current else 0,
    }


def _write_monitor_status(workspace: Path, payload: dict) -> None:
    """Atomically persist privacy-safe aggregate monitor state (counts and codes only)."""
    try:
        target = managed_child(workspace, "watch.status.json")
        tmp = managed_child(workspace, f".watch.status.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=True), encoding="utf-8")
        os.replace(tmp, target)
    except (AKBError, OSError):
        pass


def inspect_queue(
    config: Config,
    resources: ResourceObserver,
    *,
    instant: datetime,
    no_download: bool,
    write_note: bool,
    max_selected: int = 1,
    after: tuple | None = None,
    network: connectivity.Gate | None = None,
) -> dict:
    """Inspect one page of the queue read-only, without starting a session or provider.

    position continues a scan that found too little in this page. It is None at the end.
    """
    stamp = instant.isoformat(timespec="seconds")
    allow_new = window_open(config.watch.window, instant.astimezone())
    unattended_opt_in = bool(
        config.providers.allow_external and config.providers.allow_unattended_external
    )
    result = {
        "selected": [],
        "skipped": [],
        "next_eligible_at": None,
        "expired_leases": 0,
        "requires_owner_action": 0,
        "window_open": allow_new,
        "authorization": (
            "bounded_unattended_external" if unattended_opt_in else "manual_external_only"
        ),
        "inspection_complete": True,
        "position": None,
    }
    with database(config.database, readonly=True, timeout=0.25) as conn:
        if not queued(conn):
            return result
        unattended_auth = None
        if unattended_opt_in:
            unattended_auth, budget = scheduler.build_unattended_workload_auth(
                conn, config, now_iso=stamp
            )
            result["unattended_external"] = budget
            if not budget["enabled"]:
                result["authorization"] = "manual_external_only"
        next_time = conn.execute(
            """SELECT MIN(eligible_at) FROM processing_jobs
            WHERE state IN ('queued','deferred','retry_wait') AND eligible_at > ?""",
            (stamp,),
        ).fetchone()[0]
        result["next_eligible_at"] = next_time
        result["expired_leases"] = conn.execute(
            """SELECT COUNT(*) FROM processing_jobs
            WHERE state = 'running' AND lease_expires_at != '' AND lease_expires_at <= ?""",
            (stamp,),
        ).fetchone()[0]
        result["requires_owner_action"] = conn.execute(
            "SELECT COUNT(*) FROM processing_jobs WHERE state = 'blocked'"
        ).fetchone()[0]
        if not allow_new:
            return result
        page, result["position"] = scheduler.candidate_page(
            conn,
            config,
            after=after,
            workload_auth=unattended_auth,
            no_download=no_download,
            unattended=True,
            now_iso=stamp,
        )
        result["inspection_complete"] = result["position"] is None
        for ev in page:
            ev = admit(config, resources, ev, write_note=write_note, network=network)
            if ev["decision"] in scheduler.READY:
                result["selected"].append(ev)
                if len(result["selected"]) >= max_selected:
                    result["inspection_complete"] = False
                    break
            else:
                result["skipped"].append(ev)
                when = ev["next_eligible_at"]
                if when and when > stamp and (not next_time or when < next_time):
                    next_time = when
        result["next_eligible_at"] = next_time
    return result


def admit(
    config: Config,
    resources: ResourceObserver,
    ev: dict,
    *,
    write_note: bool,
    network: connectivity.Gate | None = None,
) -> dict:
    if ev["decision"] not in scheduler.READY:
        return ev
    if network is not None and network.blocked(config.workspace, ev):
        # The job stays queued and uses up no attempt. Jobs that need no network can go first.
        return {**ev, "decision": "deferred_network", "reason_code": "network_unavailable"}
    condition = resources.evaluate(config, ev["remaining_work"], write_note=write_note)
    result = {**ev, "resources": condition}
    if not condition["ready"]:
        result.update(decision="deferred_resources", reason_code=condition["reason_code"])
    return result


# Stages report themselves only when no cached result fits, so each entry is real work.
STAGE_RESOURCES = {
    "relevance review": "inference",
    "caption review": "inference",
    "visual evidence": "inference",
    "synthesis chunk": "inference",
    "media acquisition": "storage",
    "speech from cached audio": "video_media",
    "OCR": "visual_media",
}


def stage_work(stage: str) -> dict | None:
    """Return what one processing stage needs, instead of what the whole job needed."""
    need = STAGE_RESOURCES.get(re.sub(r" \d+$", "", stage))
    if need is None:
        return None
    return {name: name == need for name in ("inference", "visual_media", "video_media")}


# Earlier unsettled captures are checked again after this many seconds.
RECOVERY_SECONDS = 600
# Attempts to resolve one short link in a session while the network is unavailable.
LINK_ATTEMPTS = 3


def _prepare_link(config: Config, source_id: str, failures: dict[str, int]) -> tuple[str, bool]:
    """Resolve a queued short or share link before its job runs. Return a code and whether to hold.

    A job that runs without the address records it as unresolved, and AKB never rekeys a
    source that has results. So the job waits for pacing and for a brief network outage.
    """
    # Only an unresolved link has one of these IDs. Others need no lock or lookup.
    unresolved = source_id.startswith(("tiktok-short-", "instagram-share-"))
    if not unresolved or failures.get(source_id, 0) >= LINK_ATTEMPTS:
        return "", False
    result = acquisition.resolve_link(config, source_id)
    if result == "not_needed":
        return "", False
    if result == "resolved":
        return "link_resolved", False
    if result == "wait":
        return "", True
    if result == "network_unavailable" and connectivity.confirmed_outage(
        config.workspace, connectivity.source_host(source_id)
    ):
        return result, True
    failures[source_id] = (
        failures.get(source_id, 0) + 1 if result == "network_unavailable" else LINK_ATTEMPTS
    )
    return result, failures[source_id] < LINK_ATTEMPTS


def _waiting_state(plan: dict) -> str:
    if not plan["window_open"]:
        return "paused_by_schedule"
    decisions = {entry["decision"] for entry in plan["skipped"]}
    if "deferred_network" in decisions:
        return "waiting_for_network"
    if "deferred_resources" in decisions:
        return "waiting_for_resources"
    if "deferred_budget" in decisions:
        return "waiting_for_daily_budget"
    if "deferred_cooldown" in decisions:
        return "waiting_for_cooldown"
    if decisions & {"blocked_authorization", "blocked_experimental_supervision"}:
        return "waiting_for_authorization"
    if plan["skipped"] or plan["expired_leases"] or plan["requires_owner_action"]:
        return "waiting_for_owner"
    return "waiting_for_eligibility" if plan["next_eligible_at"] else "idle"


def watch(
    config: Config,
    *,
    config_file: Path | None = None,
    reload_config: Callable[[], Config] | None = None,
    stop: StopRequest | None = None,
    max_jobs: int | None = None,
    max_runtime_seconds: int | None = None,
    exit_when_idle: bool = False,
    no_download: bool | None = True,
    write_note: bool = False,
    on_event: Callable[[dict], None] | None = None,
    resources: ResourceObserver | None = None,
    utcnow: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    monotonic: Callable[[], float] = time.monotonic,
    wait: Callable[[float], None] | None = None,
    client_factory=None,
    network: connectivity.Gate | None = None,
) -> dict:
    """Watch one local workspace. Session budgets count claimed attempts, including retries.

    no_download None follows media.automatic_download on every scan. True or False is the
    session's explicit choice and overrides the setting.
    """
    for limit in (max_jobs, max_runtime_seconds):
        if limit is not None and (type(limit) is not int or limit < 1):
            raise RequestError("Queue watch session limits must be positive integers.")
    if write_note and config.vault is None:
        raise RequestError("Configure a vault before requesting --write-note.")
    if not config.workspace.is_absolute():
        raise RequestError("Queue watch requires a resolved workspace.")
    request = stop or StopRequest()
    wait = wait or request.wait
    observer = resources or ResourceObserver(monotonic=monotonic, utcnow=utcnow)
    workspace = config.workspace.resolve()
    vault = config.vault
    config_lock = threading.Lock()

    def current_config() -> Config:
        if reload_config is None:
            return config
        with config_lock:
            refreshed = reload_config()
        if refreshed.workspace.resolve() != workspace or refreshed.vault != vault:
            raise RequestError(
                "Workspace or vault changed. Restart the queue monitor.",
                "watch_restart_required",
            )
        return refreshed

    monitor_id = f"watch-{uuid.uuid4().hex[:16]}"
    started = monotonic()
    base = {
        "schema_version": 1,
        "monitor_id": monitor_id,
        "workspace_id": hashlib.sha256(str(workspace).encode()).hexdigest()[:16],
        "started_at": utcnow().isoformat(timespec="seconds"),
        "authorization": "manual_external_only",
    }
    counts = dict(attempted=0, completed=0, failed=0, canceled=0, polls=0)
    blocked: set[str] = set()
    deferred: set[str] = set()
    last_event = None
    backoff = config.watch.poll_seconds
    stop_reason = ""
    # A scan of a long queue continues page by page. A restart begins at the front again.
    position = None
    scan_started = utcnow()
    waits: dict[tuple[str, str], dict] = {}
    scan_next_at = None
    memory = capture.Memory()
    # Earlier unsettled captures are checked when download permission changes, then rarely.
    recovery = {"permitted": None, "next": 0.0}
    link_failures: dict[str, int] = {}
    remote_state: dict[str, dict] = {}
    remote_passes: dict[str, Future] = {}
    remote_results: dict[str, queue.SimpleQueue] = {}
    remote_off: dict[str, threading.Event] = {}
    remote_busy = threading.Event()
    remote_stop = threading.Event()
    network = network or connectivity.Gate(monotonic=monotonic, clock=lambda: utcnow().timestamp())
    offline: set[str] = set()
    status_lock = threading.Lock()
    reported: dict = {}
    beat_stop = threading.Event()

    def report(**changes) -> None:
        """Write the status file. The heartbeat shows that this process still runs."""
        with status_lock:
            reported.update(changes)
            reported["heartbeat_at"] = utcnow().isoformat(timespec="seconds")
            _write_monitor_status(workspace, reported)

    def beat() -> None:
        while not beat_stop.wait(HEARTBEAT_SECONDS):
            report()

    def emit(state: str, **details) -> dict:
        nonlocal last_event
        auth_mode = (
            "bounded_unattended_external"
            if config.providers.allow_external and config.providers.allow_unattended_external
            else "manual_external_only"
        )
        event = {
            **base,
            "authorization": auth_mode,
            "state": state,
            **counts,
            "blocked": len(blocked),
            "deferred": len(deferred),
            **details,
        }
        signature = {k: v for k, v in event.items() if k not in {"polls", "at", "resources"}}
        stamp = utcnow().isoformat(timespec="seconds")
        if signature != last_event:
            tg = (
                remote_state.get("telegram")
                if isinstance(remote_state.get("telegram"), dict)
                else {}
            )
            report(
                schema_version=1,
                monitor_id=monitor_id,
                pid=os.getpid(),
                state=state,
                paused=monitor_paused(workspace),
                **counts,
                blocked=len(blocked),
                deferred=len(deferred),
                waiting_for_network=len(offline),
                job_id=details.get("job_id", ""),
                stage=details.get("stage", ""),
                stop_reason=details.get("stop_reason", ""),
                telegram_reason_code=tg.get("reason_code", ""),
                updated_at=stamp,
            )
            if on_event is not None:
                on_event({**event, "at": stamp})
        last_event = signature
        return event

    stop_marker = managed_child(workspace, "watch.stop")

    def reason() -> str:
        if request.stop.is_set() or stop_marker.is_file():
            return "stop_requested"
        if max_jobs is not None and counts["attempted"] >= max_jobs:
            return "max_jobs"
        if max_runtime_seconds is not None and monotonic() - started >= max_runtime_seconds:
            return "max_runtime"
        return ""

    def collect() -> tuple[dict, bool]:
        """Move arrived captures into the inbox. Return their state, and whether more wait."""
        nonlocal backoff
        if config.capture.directory is None:
            return {}, False
        try:
            found = capture.scan(
                config,
                limit=capture.BATCH,
                memory=memory,
                stopping=lambda: bool(reason()),
                clock=monotonic,
            )
        except LockBusy:
            return {"captures": {"waiting": 0, "reason_codes": ["capture_busy"]}}, False
        except RequestError as exc:
            # A missing folder must not stop the processing of work that is already queued.
            return {"captures": {"waiting": 0, "reason_codes": [exc.code]}}, False
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode & 0xFF not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                raise
            return {"captures": {"waiting": 0, "reason_codes": ["database_busy"]}}, False
        results = found["results"]
        if any(
            r["state"] == "accepted" or r["state"] != "waiting" and "cleanup_pending" not in r
            for r in results
        ):
            emit(
                "captured",
                **{name: found[name] for name in ("accepted", "duplicate", "rejected")},
                reason_codes=sorted(
                    {r["reason_code"] for r in results if r["state"] == "rejected"}
                ),
            )
            backoff = config.watch.poll_seconds
        waiting = [r for r in results if r["state"] == "waiting"]
        codes = {r["reason_code"] for r in waiting}
        if any("cleanup_pending" in r for r in results):
            codes.add("capture_cleanup_pending")
        details = {"waiting": len(waiting), "reason_codes": sorted(codes)}
        return {"captures": details}, found["remaining"] > 0

    def remote_outcome(name, call):
        try:
            result = call()
            details = dict(result)
            if result.get("reason_code"):
                details["reason_code"] = result["reason_code"]
        except LockBusy:
            details = {"reason_code": f"{name}_busy"}
        except RequestError as exc:
            details = {"reason_code": exc.code}
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", 0) & 0xFF not in {
                sqlite3.SQLITE_BUSY,
                sqlite3.SQLITE_LOCKED,
            }:
                raise
            details = {"reason_code": "database_busy"}
        except (OSError, AKBError):
            details = {"reason_code": f"{name}_workspace_unavailable"}
        return details

    def collect_remote(executor, name, enabled, interval, run, *args, **options):
        loop = remote_passes.get(name)
        if loop is not None:
            # Passes keep running while a job is processed, so receipts and new messages never
            # wait for the job. Their outcomes are reported here, in order.
            while True:
                try:
                    kind, value = remote_results[name].get_nowait()
                except queue.Empty:
                    break
                if kind == "error":
                    raise value
                remote_state[name] = value
                if value:
                    emit(f"{name}_checked", **{name: value})
            if loop.done():
                loop.result()
                remote_passes.pop(name)
        if not enabled(config):
            if name in remote_off:
                remote_off[name].set()
            remote_state.pop(name, None)
        elif name not in remote_passes and not reason():
            off, results = threading.Event(), queue.SimpleQueue()
            remote_off[name], remote_results[name] = off, results

            def stopping():
                return remote_stop.is_set() or off.is_set() or bool(reason())

            def passes():
                while not stopping():
                    remote_busy.set()
                    try:
                        # Jobs can occupy the main loop while the receiver keeps polling.
                        refreshed = current_config()
                        if stopping() or not enabled(refreshed):
                            return
                        details = remote_outcome(
                            name,
                            lambda: run(
                                refreshed,
                                *args,
                                clock=lambda: utcnow().timestamp(),
                                stopping=stopping,
                                **options,
                            ),
                        )
                    except BaseException as exc:
                        results.put(("error", exc))
                        return
                    finally:
                        remote_busy.clear()
                    results.put(("result", details))
                    remote_stop.wait(interval)

            remote_passes[name] = executor.submit(passes)

    workspace.mkdir(parents=True, exist_ok=True)
    captures: dict = {}
    more_captures = False
    with (
        file_lock(managed_child(workspace, "watch.lock"), "A queue monitor is active."),
        ThreadPoolExecutor(max_workers=2) as remote_executor,
    ):
        stop_marker.unlink(missing_ok=True)
        emit("starting")
        heartbeat = threading.Thread(target=beat, name="akb-monitor-heartbeat", daemon=True)
        heartbeat.start()
        try:
            while not (stop_reason := reason()):
                config = current_config()
                if monitor_paused(workspace):
                    emit("paused_by_owner")
                    if exit_when_idle:
                        stop_reason = "paused_by_owner"
                        break
                    wait(min(config.watch.poll_seconds, 2))
                    continue
                # The owner's standing consent replaces the per-session --allow-download.
                downloads = config.automatic_download if no_download is None else not no_download
                held = False
                if position is None:
                    waits, scan_next_at = {}, None
                    offline.clear()
                    counts["polls"] += 1
                    captures, more_captures = collect()
                    if recovery["permitted"] != downloads or monotonic() >= recovery["next"]:
                        try:
                            found = acquisition.recover(config, permitted=downloads)
                        except sqlite3.OperationalError as exc:
                            if exc.sqlite_errorcode & 0xFF not in {
                                sqlite3.SQLITE_BUSY,
                                sqlite3.SQLITE_LOCKED,
                            }:
                                raise
                        else:
                            recovery.update(
                                permitted=downloads, next=monotonic() + RECOVERY_SECONDS
                            )
                            if found:
                                emit("acquisition_checked", acquisition=found)
                    collect_remote(
                        remote_executor,
                        "telegram",
                        lambda cfg: cfg.telegram_enabled and bool(cfg.telegram_user_id),
                        telegram_cli.POLL_SECONDS,
                        telegram_cli.run_sync,
                    )
                    captures.update(remote_state)
                    # Taken after the collection, so this scan already sees the jobs it created.
                    scan_started = utcnow()
                try:
                    plan = inspect_queue(
                        config,
                        observer,
                        instant=scan_started,
                        after=position,
                        no_download=not downloads,
                        write_note=write_note,
                        network=network,
                    )
                except sqlite3.OperationalError as exc:
                    if exc.sqlite_errorcode not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                        raise
                    plan = None
                candidate = plan["selected"][0] if plan and plan["selected"] else None
                if plan:
                    for skipped in plan["skipped"]:
                        seen = deferred if skipped["decision"].startswith("deferred_") else blocked
                        seen.add(skipped["job_id"])
                        if skipped["decision"] == "deferred_network":
                            offline.add(skipped["job_id"])
                        # One example of each condition explains the wait for any queue length.
                        waits.setdefault((skipped["decision"], skipped["reason_code"]), skipped)
                    when = plan["next_eligible_at"]
                    scan_next_at = min(filter(None, (scan_next_at, when)), default=None)
                    if candidate is None and plan["position"] is not None:
                        position = plan["position"]
                        continue
                    position = None
                    plan = {
                        **plan,
                        "skipped": list(waits.values()),
                        "next_eligible_at": scan_next_at,
                    }

                def progress(event):
                    details = dict(
                        job_id=event["job_id"],
                        source_id=event["source_id"],
                        stage=event["stage"],
                        stage_status=event["status"],
                    )
                    if event["status"] == "started":
                        details["resources"] = candidate["resources"]
                    emit("processing", **details)

                def check_stage(stage):
                    if (work := stage_work(stage)) is None:
                        return None
                    condition = observer.evaluate(config, work, write_note=write_note)
                    if not condition["ready"]:
                        retry_at = utcnow() + timedelta(seconds=config.watch.resource_seconds)
                        return condition["reason_code"], retry_at.isoformat(timespec="seconds")
                    return None

                def admit_current(ev):
                    current = utcnow().astimezone()
                    if not window_open(config.watch.window, current):
                        return {
                            **ev,
                            "decision": "deferred_schedule",
                            "reason_code": "processing_window_closed",
                        }
                    return admit(config, observer, ev, write_note=write_note, network=network)

                if candidate is not None and downloads and not reason():
                    link, hold = _prepare_link(config, candidate["source_id"], link_failures)
                    network.observe(link)
                    if link:
                        emit("link_checked", source_id=candidate["source_id"], reason_code=link)
                    if hold:
                        # The job runs once its address is known, so its media can be acquired.
                        candidate, held = None, True
                if candidate is not None and not reason():
                    job_auth = None
                    if (
                        config.providers.allow_external
                        and config.providers.allow_unattended_external
                    ):
                        with database(config.database, readonly=True, timeout=0.25) as conn:
                            job_auth, _ = scheduler.build_unattended_workload_auth(
                                conn, config, now_iso=utcnow().isoformat(timespec="seconds")
                            )
                    try:
                        run = queue_worker.run_queue(
                            config,
                            job_id=candidate["job_id"],
                            owner_id=monitor_id,
                            workload_auth=job_auth,
                            no_download=not downloads,
                            write_note=write_note,
                            unattended=True,
                            config_file=(
                                config_file
                                if config_file is not None and config_file.is_file()
                                else None
                            ),
                            admit=admit_current,
                            stopping=lambda: bool(reason()),
                            cancel=request.cancel,
                            before_stage=check_stage,
                            client_factory=client_factory,
                            on_progress=progress,
                        )
                    except LockBusy:
                        run = None
                    except RequestError as exc:
                        if exc.code not in {
                            "job_already_claimed",
                            "job_not_eligible",
                            "not_found",
                            "reconciliation_required",
                            "database_busy",
                        }:
                            raise
                        run = None
                    if run and run["results"]:
                        attempt = run["results"][0]
                        job = attempt["job"]
                        state = job["state"]
                        network.observe(attempt.get("error_code") or "")
                        counts["attempted"] += 1
                        if state in {"completed", "failed", "canceled"}:
                            counts[state] += 1
                        elif state == "blocked":
                            blocked.add(job["id"])
                        elif state == "retry_wait":
                            deferred.add(job["id"])
                        emit(
                            "settled",
                            job_id=job["id"],
                            source_id=job["source_id"],
                            job_state=state,
                            outcome=attempt["outcome"],
                            reused_stages=attempt["reused_stages"],
                        )
                        if attempt["outcome"] in queue_service.UNRESOLVED_OUTCOMES:
                            # Report at once a capture that now waits for download permission.
                            recovery["next"] = 0.0
                        backoff = config.watch.poll_seconds
                        continue

                if stop_reason := reason():
                    break
                if more_captures and candidate is None:
                    continue
                if (
                    exit_when_idle
                    and plan is not None
                    and candidate is None
                    and not remote_busy.is_set()
                    and not held
                ):
                    stop_reason = "no_runnable_work"
                    break
                next_at = plan["next_eligible_at"] if plan else None
                waiting = (
                    _waiting_state(plan)
                    if plan is not None and candidate is None
                    else "waiting_for_workspace"
                )
                emit(
                    waiting,
                    reason_codes=sorted({entry["reason_code"] for entry in plan["skipped"]})
                    if plan
                    else [],
                    next_eligible_at=next_at,
                    expired_leases=plan["expired_leases"] if plan else 0,
                    resources=[
                        entry["resources"] for entry in plan["skipped"] if "resources" in entry
                    ]
                    if plan
                    else [],
                    **captures,
                )
                delay = min(backoff, config.watch.idle_poll_seconds)
                if next_at:
                    seconds = (datetime.fromisoformat(next_at) - utcnow()).total_seconds()
                    delay = min(delay, max(0.25, seconds))
                if waiting == "waiting_for_resources":
                    delay = min(delay, config.watch.resource_seconds)
                if remote_passes:
                    delay = min(delay, config.watch.poll_seconds)
                if held:
                    delay = min(delay, config.pace_seconds)
                if max_runtime_seconds is not None:
                    delay = min(delay, max(0, max_runtime_seconds - (monotonic() - started)))
                wait(delay)
                backoff = min(backoff * 2, config.watch.idle_poll_seconds)
        except KeyboardInterrupt:
            stop_reason = "interrupted"
        except (AKBError, OSError, sqlite3.Error):
            emit("failed", stop_reason="workspace_or_configuration_error")
            raise
        finally:
            remote_stop.set()
            beat_stop.set()
            stop_marker.unlink(missing_ok=True)
        emit("stopping", stop_reason=stop_reason)
    return emit("stopped", stop_reason=stop_reason)
