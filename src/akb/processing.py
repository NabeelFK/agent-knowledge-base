import json
import re
import shutil
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from akb.config import Config
from akb.errors import AKBError, ProcessingError
from akb.importers.instagram import normalize_url
from akb.importers.tiktok import normalize_tiktok_url
from akb.media import PUBLISHED, check_tool, download, extract_path, published_metadata
from akb.models import configured_model
from akb.paths import SOURCE_ID, managed_child, source_key
from akb.queue_service import held_sources
from akb.storage import candidates, processor_lock, write_json

STAGING = re.compile(r"item-[a-z0-9_]{8}")
STAGING_MARKER = ".akb-stage"
MAX_ATTEMPTS = 3
RATE_LIMIT_PAUSE = 15 * 60


@dataclass(frozen=True)
class MediaTools:
    ffmpeg: str
    ffprobe: str
    yt_dlp: str
    model: Path | None
    model_sha256: str | None


def media_tools(config: Config, no_transcript: bool) -> MediaTools:
    model, digest = None, None
    if not no_transcript:
        check_tool(config.ffmpeg, ["-hide_banner", "-h", "filter=whisper"], "Filter whisper")
        model, digest = configured_model(config)
    return MediaTools(
        check_tool(config.ffmpeg, ["-version"]),
        check_tool(config.ffprobe, ["-version"]),
        check_tool(config.yt_dlp, ["--ignore-config", "--no-plugin-dirs", "--version"]),
        model,
        digest,
    )


def extraction_mode(post: dict, captions_only: bool, no_transcript: bool) -> str:
    platform = post.get("platform", "instagram")
    is_video = (platform == "instagram" and post.get("kind") == "reel") or (
        platform == "tiktok" and post.get("kind") == "video" and post.get("identity_resolved", True)
    )
    if captions_only or not is_video:
        return "captions-only"
    return "media" if no_transcript else "media-and-transcript"


def next_request(connection: sqlite3.Connection) -> float:
    return connection.execute("SELECT next_request FROM processor").fetchone()[0]


def defer_requests(connection: sqlite3.Connection, timestamp: float) -> None:
    with connection:
        connection.execute("UPDATE processor SET next_request = max(next_request, ?)", (timestamp,))


def published(workspace: Path, key: str) -> Path:
    return managed_child(managed_child(workspace, "artifacts"), key)


def removed_media(directory: Path) -> set[str]:
    """Return the media categories that a retention cleanup removed on purpose."""
    path = managed_child(directory, "retention.json")
    if not path.is_file():
        return set()
    try:
        removed = json.loads(path.read_text(encoding="utf-8"))["removed"]
        return set(removed) & {"frames", "audio", "video"}
    except (ValueError, KeyError, TypeError):
        return set()


def completed_artifact(path: Path, key: str) -> bool:
    try:
        record = json.loads(managed_child(path, "source.json").read_text(encoding="utf-8"))
        if record["source"]["id"] != key or record["schema_version"] != 1:
            return False
        extraction = record["extraction"]
        if extraction["mode"] == "captions-only":
            return True
        if extraction["mode"] not in {"media", "media-and-transcript"}:
            return False
        removed = removed_media(path)
        index = json.loads(managed_child(path, "frames.json").read_text(encoding="utf-8"))
        frames = managed_child(path, "frames")
        count = extraction["frames"]
        if type(count) is not int or count < 1 or count != len(index["frames"]):
            return False
        for number, entry in enumerate(index["frames"]):
            name = f"frame_{number:06d}.png"
            if entry["file"] != f"frames/{name}" or not (
                "frames" in removed or managed_child(frames, name).is_file()
            ):
                return False
        if extraction["audio"] == "missing":
            return extraction["transcription"] == "no_audio"
        if extraction["audio"] != "extracted" or not (
            "audio" in removed or managed_child(path, "audio.wav").is_file()
        ):
            return False
        if extraction["mode"] == "media":
            return extraction["transcription"] == "disabled"
        return (
            extraction["transcription"] == "complete"
            and managed_child(path, "transcript.txt").is_file()
        )
    except (AKBError, OSError, ValueError, KeyError, TypeError):
        return False


def process_one(
    config: Config,
    post: dict,
    mode: str,
    tools: MediaTools | None,
    conn: sqlite3.Connection,
    *,
    destination: Path | None = None,
) -> Path:
    platform = post.get("platform", "instagram")
    if platform == "instagram":
        key = source_key(post["shortcode"])
    else:
        key = post.get("id", "")
        if not SOURCE_ID.fullmatch(key):
            raise ProcessingError("invalid_source_url")
    path = destination if destination is not None else published(config.workspace, key)
    if path.exists():
        if completed_artifact(path, key):
            return path
        raise ProcessingError("artifact_conflict")
    stage = managed_child(config.workspace, "staging")
    stage.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="item-", dir=stage) as staging:
        working = Path(staging)
        (working / STAGING_MARKER).write_bytes(working.name.encode("ascii"))
        assets = working / "output"
        assets.mkdir()
        extraction: dict = {"mode": mode}
        if tools is not None and mode != "captions-only":
            if platform == "instagram":
                url = normalize_url(post["url"])
                if url.shortcode != post["shortcode"] or url.kind != "reel":
                    raise ProcessingError("invalid_source_url")
                canonical_media_url = url.canonical
            elif platform == "tiktok":
                tt_url = normalize_tiktok_url(post["url"])
                if not tt_url.resolved or tt_url.kind != "video" or tt_url.source_id != key:
                    raise ProcessingError("invalid_source_url")
                canonical_media_url = tt_url.canonical
            else:
                raise ProcessingError("invalid_source_url")
            # The plain media mode stores the download first. The caller transcribes it afterwards.
            model = tools.model if mode == "media-and-transcript" else None
            delay = next_request(conn) - time.time()
            if delay > config.pace_seconds + 1:
                raise ProcessingError("request_cooldown", retryable=True)
            if delay > 0:
                time.sleep(delay)
            defer_requests(conn, time.time() + config.pace_seconds)
            started = time.perf_counter()
            try:
                video = download(tools.yt_dlp, tools.ffmpeg, canonical_media_url, working)
            finally:
                defer_requests(conn, time.time() + config.pace_seconds)
            download_seconds = round(time.perf_counter() - started, 4)
            if found := published_metadata(working / PUBLISHED):
                write_json(assets / PUBLISHED, found)
            extraction.update(
                extract_path(tools.ffmpeg, tools.ffprobe, video, assets, config, model)
            )
            extraction.setdefault("stage_seconds", {})["download"] = download_seconds
            if config.retention.keep_video:
                video.replace(assets / f"video{video.suffix}")
            if model is not None:
                extraction.update(
                    {
                        "model_sha256": tools.model_sha256,
                        "language": config.language,
                        "gpu": config.gpu,
                    }
                )
        write_json(
            assets / "source.json",
            {
                "schema_version": 1,
                "source": post,
                "extraction": extraction,
            },
        )
        path.parent.mkdir(exist_ok=True)
        assets.rename(path)
    return path


def run_batch(
    connection: sqlite3.Connection,
    config: Config,
    limit: int,
    *,
    captions_only: bool = False,
    no_transcript: bool = False,
) -> list[tuple[str, str]]:
    held = held_sources(connection, processor_locked=True)
    rows = candidates(connection, limit, time.time(), held=held)
    tools = None
    outcomes = []
    for row in rows:
        post = json.loads(row["payload"])
        key = row["id"]
        # Only Instagram IDs are derived from a shortcode.
        instagram = post.get("platform", "instagram") == "instagram"
        if key != (source_key(post["shortcode"]) if instagram else post.get("id")):
            raise AKBError("Stored source identifier is invalid.")
        mode = extraction_mode(post, captions_only, no_transcript)
        if mode != "captions-only" and not published(config.workspace, key).exists():
            if next_request(connection) - time.time() > config.pace_seconds + 1:
                outcomes.append((key, "request_cooldown"))
                break
            if tools is None:
                try:
                    tools = media_tools(config, no_transcript)
                except AKBError as error:
                    raise AKBError(f"Media preflight failed. Run akb doctor. {error}") from None

        # An interrupted claim resumes the same attempt.
        attempt = row["attempts"] + (row["state"] != "running")
        with connection:
            connection.execute(
                "UPDATE sources SET state = 'running', attempts = ?, error = NULL WHERE id = ?",
                (attempt, key),
            )
        try:
            path = process_one(config, post, mode, tools, connection)
        except (OSError, ValueError, ProcessingError) as error:
            code = error.code if isinstance(error, ProcessingError) else "local_artifact_failure"
            retryable = isinstance(error, ProcessingError) and error.retryable
            cooldown = (
                RATE_LIMIT_PAUSE if code == "rate_limited" else min(300, 30 * 2 ** (attempt - 1))
            )
            retry = retryable and attempt < MAX_ATTEMPTS
            with connection:
                if code == "rate_limited":
                    connection.execute(
                        "UPDATE processor SET next_request = max(next_request, ?)",
                        (time.time() + cooldown,),
                    )
                connection.execute(
                    "UPDATE sources SET state = ?, eligible_at = ?, error = ? WHERE id = ?",
                    (
                        "retry" if retry else "failed",
                        time.time() + cooldown if retry else 0,
                        code,
                        key,
                    ),
                )
            outcomes.append((key, code))
            if code in {"rate_limited", "request_cooldown"}:
                break
        else:
            with connection:
                connection.execute(
                    "UPDATE sources SET state = 'done', eligible_at = 0, artifact = ? WHERE id = ?",
                    (path.relative_to(config.workspace).as_posix(), key),
                )
            outcomes.append((key, "done"))
    return outcomes


def cleanup(workspace: Path, *, dry_run: bool = False) -> int:
    removed = 0
    with processor_lock(workspace):
        stage = managed_child(workspace, "staging")
        if stage.is_dir():
            for child in stage.iterdir():
                if not STAGING.fullmatch(child.name):
                    continue
                try:
                    safe = managed_child(stage, child.name)
                    if not safe.is_dir():
                        continue
                    marker = managed_child(safe, STAGING_MARKER)
                except AKBError:
                    continue
                if not marker.is_file() or marker.stat().st_size != len(child.name):
                    continue
                if marker.read_bytes() == child.name.encode("ascii"):
                    if not dry_run:
                        shutil.rmtree(safe)
                    removed += 1
    return removed
