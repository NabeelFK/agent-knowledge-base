"""Find, verify and hand over official AKB releases.

Only the public GitHub repository is asked, without credentials or any detail about the workspace.
A check never changes AKB. An installer starts only after the owner approves it, and AKB neither
raises its privileges nor stops work that is still running.
"""

import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import tomllib
import uuid
from contextlib import contextmanager
from http.client import HTTPException, HTTPSConnection
from importlib import metadata
from pathlib import Path
from urllib.parse import urlsplit

from akb import queue_watch, upgrade_backup
from akb.config import Config
from akb.errors import RequestError
from akb.paths import LockBusy, file_lock, managed_child
from akb.storage import processor_lock

DISTRIBUTION = "agent-knowledge-base"
REPOSITORY = "NabeelFK/agent-knowledge-base"
API_HOST = "api.github.com"
RELEASES = f"/repos/{REPOSITORY}/releases?per_page=30"
PAGE = f"https://github.com/{REPOSITORY}/releases"
CHECKSUMS = "SHA256SUMS.txt"
AGENT = "AKB-update-check"
TIMEOUT = 10
MAX_METADATA = 4 * 1024 * 1024
MAX_CHECKSUMS = 64 * 1024
MIN_INSTALLER, MAX_INSTALLER = 1024 * 1024, 500 * 1024 * 1024
MAX_NOTES = 20_000
# A person can ask again at any time, but not more often than this.
MANUAL_SECONDS = 60
RETRY_SECONDS = (900, 21600)
# An idle monitor needs this long to end its last Telegram poll.
STOP_SECONDS = 30
# A monitor that an update stopped starts again within a day. Later it stays as the owner left it.
RESUME_SECONDS = 86400
STABLE = re.compile(r"v?(\d{1,6})\.(\d{1,6})\.(\d{1,6})", re.ASCII)
DIGEST = re.compile(r"[0-9a-f]{64}")
CHECKSUM_LINE = re.compile(r"([0-9A-Fa-f]{64}) [ *](\S.*)")
SIGNATURE = (
    "A matching SHA-256 checksum shows that the file is the one published in the GitHub release. "
    "It is not a code signature. AKB installers are currently unsigned, so Windows cannot confirm "
    "the publisher and may show a warning."
)


class UpdateError(RequestError):
    def __init__(self, message, code, *, retry_at=None):
        super().__init__(message, code)
        self.retry_at = retry_at


# Versions


def release_key(tag: object) -> tuple[int, int, int] | None:
    """Return the version of a stable tag. Prereleases and unknown forms have none."""
    match = STABLE.fullmatch(tag) if isinstance(tag, str) else None
    return tuple(map(int, match.groups())) if match else None


def checkout_version() -> str | None:
    """Return the version of a source checkout, whose package metadata can be out of date."""
    try:
        text = Path(__file__).resolve().parents[2].joinpath("pyproject.toml").read_text("utf-8")
        project = tomllib.loads(text)["project"]
        return project["version"] if project["name"] == DISTRIBUTION else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def installed_version() -> str:
    if isinstance(version := checkout_version(), str):
        return version
    try:
        return metadata.version(DISTRIBUTION)
    except metadata.PackageNotFoundError:
        return ""


def newer(candidate: str, installed: str) -> bool:
    """Compare versions as numbers. A prerelease is older than its own release."""
    found, current = release_key(candidate), STABLE.match(installed)
    if found is None or current is None:
        return False
    base = tuple(map(int, current.groups()))
    unfinished = re.match(
        r"[-_.]?(?:a|b|c|rc|alpha|beta|dev|pre)", installed[current.end() :], re.I
    )
    return found > base or (found == base and unfinished is not None)


def install_kind() -> str:
    """Tell the Windows installer apart from a checkout and an ordinary Python package."""
    runtime = Path(sys.executable).parent
    if (
        sys.platform == "win32"
        and runtime.name == "runtime"
        and (runtime.parent / "akb-install.marker").is_file()
    ):
        return "windows-installer"
    if checkout_version() is not None:
        return "source"
    try:
        origin = json.loads(
            metadata.distribution(DISTRIBUTION).read_text("direct_url.json") or "{}"
        )
    except (metadata.PackageNotFoundError, OSError, ValueError):
        origin = {}
    return "source" if isinstance(origin, dict) and "dir_info" in origin else "python-package"


def instructions(kind: str, version: str) -> str:
    if kind == "windows-installer":
        return "Run 'akb update download', then 'akb update install'. AKB Setup offers the same."
    if kind == "source":
        return (
            f"This copy was installed from a source folder. Update that folder to the tag v{version}, "
            "then install it again with the same command and extras as before."
        )
    wheel = f"agent_knowledge_base-{version}-py3-none-any.whl"
    return (
        "Stop the monitor and the tray, then run this in the same Python environment. Name the "
        "extras you use, such as [mcp,telegram]:\n"
        f'python -m pip install --upgrade "{DISTRIBUTION} @ {PAGE}/download/v{version}/{wheel}"'
    )


# GitHub


@contextmanager
def live_request(url: str, headers: dict):
    """Open one HTTPS request. Redirects are returned to the caller, never followed here."""
    parts = urlsplit(url)
    connection = HTTPSConnection(parts.hostname, timeout=TIMEOUT)
    try:
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        connection.request("GET", path, headers={"User-Agent": AGENT, **headers})
        with connection.getresponse() as response:
            yield response
    finally:
        connection.close()


def read_limited(response, limit: int) -> bytes:
    data = response.read(limit + 1)
    if len(data) > limit:
        raise UpdateError("The release data is larger than expected.", "update_invalid_metadata")
    return data


def limited_until(response, now: float) -> float | None:
    """Return when GitHub accepts another request, if it refused this one for its rate limit."""
    if response.status not in {403, 429}:
        return None
    after, reset = response.getheader("Retry-After"), response.getheader("X-RateLimit-Reset")
    if after and re.fullmatch(r"\d{1,6}", after):
        return now + int(after)
    if response.getheader("X-RateLimit-Remaining") == "0" and reset:
        if re.fullmatch(r"\d{1,12}", reset):
            return min(max(now + 60, float(reset)), now + 86400)
    return now + 60 if response.status == 429 else None


def newest(releases: object) -> dict | None:
    """Pick the highest stable release. A malformed entry is skipped, a malformed list refused."""
    if not isinstance(releases, list):
        raise UpdateError("GitHub returned unexpected data.", "update_invalid_metadata")
    best = None
    for entry in releases:
        if not isinstance(entry, dict):
            continue
        key = release_key(entry.get("tag_name"))
        if key is None or entry.get("draft") is not False or entry.get("prerelease") is not False:
            continue
        if best is None or key > best[0]:
            best = key, entry
    if best is None:
        return None
    key, entry = best
    version = ".".join(map(str, key))
    notes, published = entry.get("body"), entry.get("published_at")
    assets = []
    listed = entry.get("assets")
    for item in listed if isinstance(listed, list) else []:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            assets.append(
                {
                    name: item.get(name)
                    for name in ("name", "size", "digest", "state", "browser_download_url")
                }
            )
    return {
        "version": version,
        "tag": entry["tag_name"],
        "published_at": published if isinstance(published, str) else "",
        "notes": notes[:MAX_NOTES] if isinstance(notes, str) else "",
        "url": f"{PAGE}/tag/{entry['tag_name']}",
        "assets": assets,
    }


# Cache


def folder(config: Config) -> Path:
    return managed_child(config.workspace, "updates")


def read_file(config: Config, name: str) -> dict:
    try:
        data = json.loads(managed_child(folder(config), name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_file(config: Config, name: str, data: dict) -> None:
    root = folder(config)
    root.mkdir(parents=True, exist_ok=True)
    temporary = managed_child(root, f".{name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(data, ensure_ascii=True), encoding="utf-8")
        os.replace(temporary, managed_child(root, name))
    finally:
        temporary.unlink(missing_ok=True)


def stamp(value: object) -> float:
    return float(value) if type(value) in {int, float} else 0.0


def status(config: Config, *, installed: str | None = None) -> dict:
    """Describe the last known release without any request."""
    cache = read_file(config, "check.json")
    installed = installed_version() if installed is None else installed
    latest = cache.get("latest") if isinstance(cache.get("latest"), dict) else None
    if latest is not None and release_key(latest.get("version")) is None:
        latest = None
    kind = install_kind()
    available = bool(latest and newer(latest["version"], installed))
    checked = stamp(cache.get("checked_at"))
    return {
        "installed": installed or "unknown",
        "latest": latest["version"] if latest else None,
        "update_available": available,
        "install_kind": kind,
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(checked))
        if checked
        else None,
        "error": cache.get("error") or "",
        "retry_at": cache.get("retry_at"),
        "automatic": config.updates.automatic,
        "release_url": latest["url"] if available else PAGE,
        "published_at": latest["published_at"] if available else "",
        "notes": latest["notes"] if available else "",
        "instructions": instructions(kind, latest["version"]) if available else "",
    }


def due(config: Config, now: float) -> bool:
    cache = read_file(config, "check.json")
    tried = max(stamp(cache.get("checked_at")), stamp(cache.get("tried_at")))
    if tried > now + 60:
        tried = 0.0  # The clock was moved back.
    if now < stamp(cache.get("retry_at")) <= now + 86400:
        return False
    return now - tried >= config.updates.interval_hours * 3600 or bool(cache.get("error"))


def check(
    config: Config,
    *,
    automatic: bool = False,
    request=live_request,
    clock=time.time,
    installed: str | None = None,
) -> dict:
    """Ask GitHub for the newest stable release and remember the answer.

    A failure keeps the last answer and is reported in the result. It never raises, because an
    update check must not disturb anything else.
    """
    now = clock()
    cache = read_file(config, "check.json")
    if automatic and (not config.updates.automatic or not due(config, now)):
        return status(config, installed=installed)
    if 0 <= now - stamp(cache.get("tried_at")) < MANUAL_SECONDS or (
        now < stamp(cache.get("retry_at")) <= now + 86400
        and cache.get("error") == "update_rate_limited"
    ):
        return status(config, installed=installed)
    cache["tried_at"] = now
    try:
        found = fetch(cache, request, now)
    except UpdateError as error:
        failures = min(int(stamp(cache.get("failures"))) + 1, 10)
        first, most = RETRY_SECONDS
        cache.update(
            error=error.code,
            failures=failures,
            retry_at=error.retry_at or now + min(first * 2 ** (failures - 1), most),
        )
    else:
        cache.update(found, checked_at=now, error="", failures=0, retry_at=None)
    try:
        write_file(config, "check.json", cache)
    except OSError:
        pass
    return status(config, installed=installed)


def fetch(cache: dict, request, now: float) -> dict:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    etag = cache.get("etag")
    if isinstance(etag, str) and cache.get("latest") and re.fullmatch(r"[\x21-\x7e]{1,200}", etag):
        headers["If-None-Match"] = etag
    try:
        with request(f"https://{API_HOST}{RELEASES}", headers) as response:
            if response.status == 304 and "If-None-Match" in headers:
                return {}
            if (until := limited_until(response, now)) is not None:
                raise UpdateError(
                    "GitHub asks AKB to wait before the next check.",
                    "update_rate_limited",
                    retry_at=until,
                )
            if response.status != 200:
                raise UpdateError("GitHub did not answer the update check.", "update_unavailable")
            body, etag = read_limited(response, MAX_METADATA), response.getheader("ETag")
    except (OSError, HTTPException):
        raise UpdateError("AKB could not reach GitHub.", "update_offline") from None
    try:
        latest = newest(json.loads(body))
    except (ValueError, RecursionError):
        raise UpdateError("GitHub returned unexpected data.", "update_invalid_metadata") from None
    return {"latest": latest, "etag": etag if isinstance(etag, str) else ""}


# Download


def official_url(tag: str, name: str) -> str:
    return f"{PAGE}/download/{tag}/{name}"


def pick_asset(latest: dict, name: str, low: int, high: int) -> dict | None:
    """Return the one asset with this exact name and official address."""
    found = [item for item in latest["assets"] if item.get("name") == name]
    if not found:
        return None
    item = found[0]
    if (
        len(found) != 1
        or item.get("state") != "uploaded"
        or item.get("browser_download_url") != official_url(latest["tag"], name)
        or type(item.get("size")) is not int
        or not low <= item["size"] <= high
    ):
        raise UpdateError(
            f"The release file {name} does not look like an official one, so AKB refused it.",
            "update_asset_refused",
        )
    return item


@contextmanager
def open_asset(url: str, request):
    """Follow GitHub's redirect to its own file hosts and to nothing else."""
    for _ in range(4):
        parts = urlsplit(url)
        host = parts.hostname or ""
        if (
            parts.scheme != "https"
            or parts.username is not None
            or parts.port not in {None, 443}
            or not (host == "github.com" or host.endswith(".githubusercontent.com"))
        ):
            break
        with request(url, {"Accept": "application/octet-stream"}) as response:
            if response.status in {301, 302, 303, 307, 308}:
                url = response.getheader("Location") or ""
                continue
            if response.status != 200:
                raise UpdateError("GitHub did not provide the file.", "update_unavailable")
            yield response
            return
    raise UpdateError(
        "The download led away from GitHub, so AKB refused it.", "update_asset_refused"
    )


def published_checksum(latest: dict, name: str, request) -> str | None:
    """Read the checksum file of the release. A file that omits or repeats the name is refused."""
    item = pick_asset(latest, CHECKSUMS, 1, MAX_CHECKSUMS)
    if item is None:
        return None
    with open_asset(item["browser_download_url"], request) as response:
        text = read_limited(response, MAX_CHECKSUMS).decode("utf-8", "replace")
    rows = [CHECKSUM_LINE.fullmatch(line.strip()) for line in text.splitlines() if line.strip()]
    found = [row[1].lower() for row in rows if row and row[2] == name]
    if None in rows or len(found) != 1:
        raise UpdateError("The published checksums are malformed.", "update_checksum_invalid")
    return found[0]


def expected_checksum(latest: dict, item: dict, request) -> tuple[str, list[str]]:
    """Return the published digest. Two sources that disagree are as bad as none."""
    known = {}
    digest = item.get("digest")
    if digest is not None:
        algorithm, _, value = str(digest).partition(":")
        if algorithm != "sha256" or not DIGEST.fullmatch(value):
            raise UpdateError("The release checksum is malformed.", "update_checksum_invalid")
        known["GitHub release metadata"] = value
    if (value := published_checksum(latest, item["name"], request)) is not None:
        known[CHECKSUMS] = value
    if not known:
        raise UpdateError("The release has no checksum to verify.", "update_checksum_missing")
    if len(set(known.values())) != 1:
        raise UpdateError("The published checksums disagree.", "update_checksum_mismatch")
    return next(iter(known.values())), sorted(known)


def installer_name(version: str) -> str:
    return f"AKB-{version}-win-x64.exe"


def download(config: Config, *, request=live_request, installed=None, kind=None) -> dict:
    """Download the installer of the newest stable release and keep it only if it verifies."""
    state = status(config, installed=installed)
    if (kind or state["install_kind"]) != "windows-installer":
        raise UpdateError(
            state["instructions"] or "This copy is not updated with the Windows installer.",
            "update_not_installer",
        )
    if not state["update_available"]:
        raise UpdateError("No newer stable release is known.", "update_not_available")
    latest = read_file(config, "check.json")["latest"]
    name = installer_name(latest["version"])
    item = pick_asset(latest, name, MIN_INSTALLER, MAX_INSTALLER)
    if item is None:
        raise UpdateError(
            "The release has no Windows installer for this computer.", "update_asset_missing"
        )
    digest, sources = expected_checksum(latest, item, request)
    root = folder(config)
    root.mkdir(parents=True, exist_ok=True)
    target = managed_child(root, name)
    if not (target.is_file() and upgrade_backup.checksum(target) == digest):
        partial = managed_child(root, f".{name}.{uuid.uuid4().hex}.partial")
        try:
            with open_asset(item["browser_download_url"], request) as response:
                receive(response, partial, item["size"], digest)
            mark_downloaded(partial, latest["url"])
            os.replace(partial, target)
        except (OSError, HTTPException):
            raise UpdateError(
                "The download did not finish. Try again later.", "update_offline"
            ) from None
        finally:
            partial.unlink(missing_ok=True)
    record = {
        "version": latest["version"],
        "file": name,
        "sha256": digest,
        "verified_by": sources,
    }
    write_file(config, "download.json", record)
    return {**record, "path": str(target), "signature": SIGNATURE}


def receive(response, partial: Path, size: int, digest: str) -> None:
    found, total = hashlib.sha256(), 0
    with partial.open("xb") as handle:
        while chunk := response.read(1024 * 1024):
            if not total and not chunk.startswith(b"MZ"):
                raise UpdateError("The file is not a Windows program.", "update_asset_refused")
            total += len(chunk)
            if total > size:
                break
            found.update(chunk)
            handle.write(chunk)
        handle.flush()
        os.fsync(handle.fileno())
    if total != size or found.hexdigest() != digest:
        raise UpdateError(
            "The download does not match its published checksum, so AKB deleted it.",
            "update_checksum_mismatch",
        )


def mark_downloaded(path: Path, origin: str) -> None:
    """Mark the file as downloaded, as a browser does, so that Windows applies its own checks."""
    if sys.platform != "win32":
        return
    try:
        with open(f"{path}:Zone.Identifier", "w", encoding="ascii") as handle:
            handle.write(f"[ZoneTransfer]\nZoneId=3\nHostUrl={origin}\n")
    except OSError:
        pass  # Not every file system keeps this mark.


def verified_installer(config: Config, *, installed=None) -> tuple[Path, dict]:
    """Verify the stored installer again, directly before it is used."""
    record = read_file(config, "download.json")
    version, digest = record.get("version"), record.get("sha256")
    if release_key(version) is None or not DIGEST.fullmatch(str(digest)):
        raise UpdateError("Download the update first.", "update_not_downloaded")
    if not newer(version, installed_version() if installed is None else installed):
        raise UpdateError(
            "The downloaded release is not newer than this one.", "update_not_available"
        )
    path = managed_child(folder(config), installer_name(version))
    if not path.is_file():
        raise UpdateError("Download the update first.", "update_not_downloaded")
    if upgrade_backup.checksum(path) != digest:
        raise UpdateError(
            "The downloaded installer has changed since AKB verified it.",
            "update_checksum_mismatch",
        )
    return path, record


# Handoff


def tray_running(workspace: Path) -> bool:
    try:
        with file_lock(managed_child(workspace, "tray.lock"), "Tray running.", create=False):
            return False
    except FileNotFoundError:
        return False
    except LockBusy:
        return True


def request_tray_stop(workspace: Path) -> None:
    managed_child(workspace, "tray.stop").write_text("stop\n", encoding="utf-8")


def wait_until(condition, seconds: float, sleep, monotonic) -> bool:
    end = monotonic() + seconds
    while not condition():
        if monotonic() >= end:
            return False
        sleep(0.5)
    return True


def back_up(config: Config) -> str | None:
    """Save the verified copy that a schema upgrade also makes, whether or not one follows."""
    if not config.database.is_file():
        return None
    connection = sqlite3.connect(config.database, timeout=30, isolation_level=None)
    try:
        connection.execute("BEGIN IMMEDIATE")
        try:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            return upgrade_backup.save(config.database, version).name
        finally:
            connection.rollback()
    finally:
        connection.close()


def start_installer(path: Path) -> None:
    # The ordinary Windows launch. It shows the installer and never asks for higher privileges.
    os.startfile(str(path))


def install(
    config: Config,
    config_file: Path,
    *,
    approved: bool,
    wait_seconds: float = 0,
    launch=start_installer,
    spawn=None,
    installed: str | None = None,
    sleep=time.sleep,
    monotonic=time.monotonic,
) -> dict:
    """Let running work finish, close the monitor and tray, and open the verified installer.

    Nothing is interrupted. If work is still running after wait_seconds, everything stays as it was.
    """
    if not approved:
        raise UpdateError("Confirm the installation first.", "update_not_approved")
    path, record = verified_installer(config, installed=installed)
    workspace = config.workspace

    def monitor():
        return queue_watch.monitor_status(workspace)["active"]

    active, tray = monitor(), tray_running(workspace)
    pending = {
        "from": installed_version() if installed is None else installed,
        "to": record["version"],
        "monitor": active,
        "tray": tray,
        "at": time.time(),
    }

    def undo():
        # A monitor that is still busy only has to forget the request. One that ended restarts,
        # also if it had just begun to stop.
        managed_child(workspace, "watch.stop").unlink(missing_ok=True)

        def settled():
            state = (queue_watch.read_monitor_status(workspace) or {}).get("state")
            return not monitor() or state != "stopping"

        wait_until(settled, 60, sleep, monotonic)
        if active and wait_until(lambda: not monitor(), 3, sleep, monotonic):
            restart_monitor(config, config_file, spawn)

    if active:
        queue_watch.request_monitor_stop(workspace)
        if not wait_until(lambda: not monitor(), max(STOP_SECONDS, wait_seconds), sleep, monotonic):
            undo()
            raise UpdateError(
                "A job is still running. AKB did not interrupt it. Try again when it has finished.",
                "update_waiting_for_job",
            )
    try:
        with processor_lock(workspace):
            backup = back_up(config)
    except LockBusy:
        undo()
        raise UpdateError(
            "Another AKB command is still working. Try again when it has finished.",
            "update_waiting_for_job",
        ) from None
    except BaseException:
        undo()
        raise
    if tray:
        request_tray_stop(workspace)
        if not wait_until(lambda: not tray_running(workspace), 75, sleep, monotonic):
            managed_child(workspace, "tray.stop").unlink(missing_ok=True)
            undo()
            raise UpdateError("Quit AKB Tray, then try again.", "update_tray_open")
    write_file(config, "pending.json", pending)
    try:
        launch(path)
    except OSError:
        resume(config, config_file, spawn=spawn, installed=installed)
        raise UpdateError(
            "Windows did not start the installer. Nothing was changed.", "update_launch_failed"
        ) from None
    return {
        "started": True,
        "version": record["version"],
        "backup": backup,
        "monitor_stopped": active,
        "tray_closed": tray,
    }


def restart_monitor(config: Config, config_file: Path, spawn=None) -> None:
    from akb.tray_state import spawn_background_monitor

    (spawn or spawn_background_monitor)(config_file, config.workspace)


def resume(config: Config, config_file: Path, *, spawn=None, installed: str | None = None) -> dict:
    """Restore the monitor after an update, or after an update that was not completed."""
    pending = read_file(config, "pending.json")
    if not pending:
        return {"resumed": False, "updated": False, "monitor_started": False}
    managed_child(folder(config), "pending.json").unlink(missing_ok=True)
    current = installed_version() if installed is None else installed
    start = (
        pending.get("monitor") is True
        and 0 <= time.time() - stamp(pending.get("at")) <= RESUME_SECONDS
        and not queue_watch.monitor_status(config.workspace)["active"]
    )
    if start:
        restart_monitor(config, config_file, spawn)
    return {
        "resumed": True,
        "updated": current == pending.get("to"),
        "version": current,
        "monitor_started": start,
        "tray_was_open": pending.get("tray") is True,
    }
