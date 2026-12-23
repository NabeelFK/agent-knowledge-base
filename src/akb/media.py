import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from akb.config import Config
from akb.errors import AKBError, ProcessingError
from akb.importers.instagram import TAG, distinct, normalize_text, normalize_url
from akb.importers.tiktok import normalize_tiktok_url
from akb.process_control import run_child
from akb.storage import write_json

INPUT_FORMATS = "mov,matroska,webm"
FRAME_PATTERN = re.compile(r"Parsed_showinfo.*?\bn:\s*(\d+)\s+pts:\s*(-?\d+)\s+pts_time:\s*(\S+)")
TIME_BASE = re.compile(r"Parsed_showinfo.*?config in time_base:\s*(\d+)/(\d+)")
# FFmpeg 9 refuses to convert a picture that names a reserved color value. The value carries no
# meaning, so "unknown" is the faithful replacement and changes no pixel.
RESERVED_COLOR = re.compile(r"Unsupported input\b[^\n]*?\bprim:(\w+) trc:(\w+) ->")
SCENE_SCORE = re.compile(r"lavfi\.scene_score=([0-9.]+)")
# The publisher's own description of the video, written by yt-dlp during the same request.
PUBLISHED = "published.json"
PUBLISHED_FIELDS = "%(.{uploader,uploader_id,channel,description,tags})j"
# Tool output can hold names, addresses and tokens, so AKB never stores it. These are the only
# reasons that a diagnostic can name, and the numbers in CODES are the only values it can copy.
CODES = (
    (r"http error (\d{3})\b", "HTTP"),
    (r"video not available, status code (\d{1,6})\b", "site status"),
    (r"curl:? \(?(\d{1,3})\b", "curl error"),
    (r"winerror (\d{1,5})\b", "Windows error"),
)
DOWNLOAD_REASONS = (
    (r"empty media response", "Instagram sent an empty media response"),
    (r"redirected to the login page|requiring login", "the site asked for sign-in"),
    (r"users who follow this account", "only followers can see the post"),
    (r"permission to view this post", "the post or account is not public"),
    (r"comfortable for some audiences", "the site shows this post only after sign-in"),
    (r"restricted video", "the site restricts this video"),
    (r"ip address is blocked", "the site refused access from this network address"),
    (r"\bprivate\b", "described as private"),
    (r"\bdeleted\b|been removed", "described as removed"),
    (r"no video in this post", "the post has no video"),
    (r"requested format is not available", "no usable video format was offered"),
    (r"js challenge|challenge data", "the site sent a browser check"),
    (r"unexpected response from webpage", "the site sent an unexpected page"),
    (r"unable to extract|failed to parse json", "yt-dlp could not read the page"),
    (r"certificate verify failed", "the secure connection could not be verified"),
    (r"no space left on device", "the disk is full"),
    (r"postprocessing:", "the downloaded parts could not be joined"),
)
MEDIA_REASONS = (
    (r"moov atom not found", "the video file is incomplete"),
    (r"unsupported input\b.*?\b(?:prim|trc):reserved\b", "the video names a reserved color value"),
    (r"invalid data found when processing input", "the file has invalid data"),
    (r"format not on whitelist", "the container format is not supported"),
    (r"(?:decoder|codec) \S+ .{0,40}not found|unknown decoder", "no decoder for this format"),
    (r"matches no streams|does not contain any stream", "a needed stream is missing"),
    (r"no space left on device", "the disk is full"),
    (r"cannot allocate memory", "not enough memory"),
    (r"permission denied", "access to a file was denied"),
)


def executable(name: str) -> str:
    requested = Path(name)
    if not requested.name:
        raise AKBError("Tool unavailable or not a native executable.")
    if os.name == "nt":
        if not requested.suffix:
            requested = requested.with_suffix(".exe")
        if requested.suffix.lower() != ".exe":
            raise AKBError("Tool unavailable or not a native executable.")
    choices = []
    if requested.is_absolute():
        choices.append(requested)
    elif Path(name).name == name:
        for entry in os.get_exec_path():
            directory = Path(entry.strip('"') if os.name == "nt" else entry)
            if directory.is_absolute():
                choices.append(directory / requested)
    # Passing an absolute candidate prevents Windows from inserting the current directory.
    for choice in choices:
        found = shutil.which(str(choice))
        if found is not None and (os.name != "nt" or Path(found).suffix.lower() == ".exe"):
            return found
    raise AKBError("Tool unavailable or not a native executable.")


def run(args: list[str], cwd: Path | None = None, timeout: int = 30) -> subprocess.CompletedProcess:
    return run_child(
        args,
        cwd=cwd,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
    )


def check_tool(name: str, args: list[str], expected: str | None = None) -> str:
    path = executable(name)
    try:
        result = run([path, *args])
    except (OSError, subprocess.TimeoutExpired):
        raise AKBError("Tool could not be started or did not respond.") from None
    if result.returncode or (expected is not None and expected not in result.stdout):
        raise AKBError("Tool does not expose the required capability.")
    return path


def escape_filter_value(value: str) -> str:
    def escape(text: str, special: str) -> str:
        return "".join("\\" + char if char in special else char for char in text)

    return escape(escape(value, "\\':"), "\\'[],; \t\r\n")


def whisper_filter(model: Path, config: Config, destination: Path) -> str:
    model_value = escape_filter_value(model.as_posix())
    output_value = escape_filter_value(destination.as_posix())
    gpu = "true" if config.gpu else "false"
    return (
        f"whisper=model={model_value}:language={config.language}:"
        f"queue=30:use_gpu={gpu}:destination={output_value}:format=text"
    )


def download_command(tool: str, ffmpeg: str, url: str, *, metadata_only: bool = False) -> list[str]:
    extractor = "Instagram"
    try:
        location = normalize_url(url)
        if location.kind != "reel":
            raise ProcessingError("invalid_source_url")
        canonical = location.canonical
    except ValueError:
        try:
            tt = normalize_tiktok_url(url)
        except Exception:
            raise ProcessingError("invalid_source_url") from None
        if not tt.resolved or tt.kind != "video":
            raise ProcessingError("invalid_source_url")
        canonical = tt.canonical
        extractor = "TikTok"
    return [
        tool,
        "--ignore-config",
        "--no-plugin-dirs",
        "--no-playlist",
        "--playlist-items",
        "1",
        "--use-extractors",
        extractor,
        "--no-progress",
        "--no-cache-dir",
        "--no-cookies",
        "--no-cookies-from-browser",
        "--retries",
        "0",
        "--extractor-retries",
        "0",
        "--fragment-retries",
        "0",
        "--socket-timeout",
        "20",
        "--ffmpeg-location",
        ffmpeg,
        "--format",
        "bv[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv+ba/b",
        "--merge-output-format",
        "mp4",
        "--output",
        "input.%(ext)s",
        "--print-to-file",
        PUBLISHED_FIELDS,
        PUBLISHED,
        "--skip-download" if metadata_only else "--no-simulate",
        "--",
        canonical,
    ]


def diagnose(tool: str, returncode: int, output: str, reasons: tuple) -> str:
    """Describe a failed tool in fixed words. An unknown reason is reported as unknown."""
    text = output.lower()
    # Warnings can name problems that yt-dlp got past.
    errors = [line for line in text.splitlines() if line.startswith("error:")]
    text = "\n".join(errors) or text
    found = [f"{name} {match[1]}" for code, name in CODES if (match := re.search(code, text))]
    found += [reason for pattern, reason in reasons if re.search(pattern, text)]
    known = ", ".join(found[:3]) or "no recognized reason"
    return f"{known} ({tool} exit code {returncode})"


def download(tool: str, ffmpeg: str, url: str, directory: Path) -> Path:
    try:
        result = run(download_command(tool, ffmpeg, url), directory, timeout=300)
    except subprocess.TimeoutExpired:
        raise ProcessingError("download_timeout", retryable=True) from None
    except OSError:
        raise ProcessingError("downloader_unavailable") from None
    if result.returncode:
        diagnostic = result.stderr.lower()
        detail = diagnose("yt-dlp", result.returncode, result.stderr, DOWNLOAD_REASONS)
        if re.search(r"\b429\b|rate.limit|too many requests", diagnostic):
            raise ProcessingError("rate_limited", retryable=True, detail=detail)
        if re.search(
            r"could not resolve|failed to resolve|name resolution|getaddrinfo|"
            r"name or service not known|nodename nor servname|curl:\s*\(?6\b|c-ares.*timeout|"
            r"dns (?:lookup|resolution|timeout)|winerror 11001",
            diagnostic,
        ):
            raise ProcessingError("download_dns", retryable=True, detail=detail)
        if re.search(r"timed? ?out|curl:\s*\(?28\b|winerror 10060", diagnostic):
            raise ProcessingError("download_read_timeout", retryable=True, detail=detail)
        if re.search(
            r"winerror 100(?:51|54|61|65)|connection (?:refused|reset|aborted)|"
            r"network is unreachable|no route to host|failed to connect|curl:\s*\(?7\b",
            diagnostic,
        ):
            raise ProcessingError("download_network", retryable=True, detail=detail)
        if "there is no video in this post" in diagnostic:
            raise ProcessingError("video_missing", detail=detail)
        if "requested format is not available" in diagnostic:
            raise ProcessingError("download_failed", detail=detail)
        if re.search(
            r"(?:login|authentication) required|requiring login|sign in to|log in (?:to|for)\b|"
            r"log into an account|for registered users|restricted video|\b401\b",
            diagnostic,
        ):
            raise ProcessingError("download_auth_required", detail=detail)
        if re.search(
            r"login|private|deleted|been removed|not available|isn.t available|unavailable|"
            r"\b40[134]\b",
            diagnostic,
        ):
            raise ProcessingError("access_unavailable", detail=detail)
        if re.search(r"temporar|connection|network|\b50[0-4]\b", diagnostic):
            raise ProcessingError("download_transient", retryable=True, detail=detail)
        raise ProcessingError("download_failed", detail=detail)
    media = [path for path in directory.glob("input.*") if path.suffix in {".mp4", ".webm", ".mkv"}]
    if len(media) != 1 or not media[0].is_file() or media[0].is_symlink():
        raise ProcessingError("video_missing", detail="yt-dlp finished without one video file")
    return media[0]


def published_metadata(path: Path) -> dict | None:
    """Read the creator, caption and hashtags that yt-dlp reported. Other fields are ignored."""
    try:
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 262144:
            return None
        line = path.read_text(encoding="utf-8", errors="replace").splitlines()[0]
        data = json.loads(line)
    except (OSError, IndexError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if isinstance(data.get("creator"), dict) or "caption" in data:
        # AKB stores the checked form. Reading it again checks it again.
        creator = data.get("creator") if isinstance(data.get("creator"), dict) else {}

        def first(name: str) -> object:
            values = creator.get(name)
            return values[0] if isinstance(values, list) and values else None

        data = {
            "description": data.get("caption"),
            "uploader": first("display_name"),
            "channel": first("username"),
            "tags": data.get("hashtags"),
        }

    def text(name: str, limit: int) -> str:
        value = data.get(name)
        return normalize_text(value.strip())[:limit] if isinstance(value, str) else ""

    caption = text("description", 5000)
    names = {"display_name": text("uploader", 200), "username": text("channel", 100)}
    tags = data.get("tags") if isinstance(data.get("tags"), list) else []
    hashtags = distinct(
        [normalize_text(tag).lstrip("#")[:80] for tag in tags if isinstance(tag, str)]
        + TAG.findall(caption)
    )
    published = {
        "creator": {key: [value] for key, value in names.items() if value},
        "caption": caption,
        "hashtags": [tag for tag in hashtags if tag][:30],
    }
    return published if any(published.values()) else None


def fetch_published(tool: str, ffmpeg: str, url: str, directory: Path) -> dict | None:
    """Ask for the publisher's metadata of media that AKB downloaded before it kept that."""
    try:
        result = run(download_command(tool, ffmpeg, url, metadata_only=True), directory, 60)
    except (OSError, subprocess.TimeoutExpired, ProcessingError):
        return None
    return published_metadata(directory / PUBLISHED) if result.returncode == 0 else None


def scene_changes(ffmpeg: str, frames: Path, count: int) -> list[float] | None:
    """Measure how much each sampled frame differs from the one before it, from 0 to 1."""
    pattern = str(frames).replace("%", "%%") + os.sep + "frame_%06d.png"
    try:
        report = media_command(
            [
                ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-framerate",
                "1",
                "-start_number",
                "0",
                "-i",
                pattern,
                "-vf",
                "select='gte(scene,0)',metadata=print",
                "-f",
                "null",
                "-",
            ],
            frames,
            "scene_detection_failed",
            timeout=120,
        )
    except ProcessingError:
        return None
    scores = [float(value) for value in SCENE_SCORE.findall(report)]
    return scores if len(scores) == count else None


class ReservedColor(ProcessingError):
    """FFmpeg refused a reserved color value. fields names the setparams options to replace."""

    fields: tuple[str, ...] = ()


def reserved_color(report: str) -> tuple[str, ...]:
    """Name the color values that made FFmpeg refuse a video, if that was the reason."""
    found = RESERVED_COLOR.search(report)
    names = ("color_primaries", "color_trc")
    values = found.groups() if found else ()
    return tuple(name for name, value in zip(names, values, strict=False) if value == "reserved")


def media_command(args: list[str], cwd: Path, failure: str, timeout: int = 300) -> str:
    return media_tool("ffmpeg", args, cwd, failure, timeout).stderr


def media_tool(
    name: str, args: list[str], cwd: Path, failure: str, timeout: int
) -> subprocess.CompletedProcess:
    try:
        result = run(args, cwd, timeout)
    except subprocess.TimeoutExpired:
        detail = f"{name} did not finish within {timeout} seconds"
        raise ProcessingError(failure, detail=detail) from None
    except OSError:
        raise ProcessingError(failure, detail=f"{name} could not be started") from None
    if result.returncode:
        detail = diagnose(name, result.returncode, result.stderr or "", MEDIA_REASONS)
        if fields := reserved_color(result.stderr or ""):
            error = ReservedColor(failure, detail=detail)
            error.fields = fields
            raise error
        raise ProcessingError(failure, detail=detail)
    return result


def extract_path(
    ffmpeg: str,
    ffprobe: str,
    media: Path,
    assets: Path,
    config: Config,
    model: Path | None,
) -> dict:
    # Constrain demuxing to expected containers and local file I/O.
    started = time.perf_counter()
    stage_seconds: dict[str, float] = {}
    common_input = ["-protocol_whitelist", "file", "-format_whitelist", INPUT_FORMATS]
    probe = media_tool(
        "ffprobe",
        [
            ffprobe,
            "-v",
            "error",
            *common_input,
            "-show_entries",
            "stream=codec_type",
            "-of",
            "json",
            "-i",
            media.name,
        ],
        media.parent,
        "media_probe_failed",
        30,
    )
    try:
        stream_types = {stream["codec_type"] for stream in json.loads(probe.stdout)["streams"]}
    except (KeyError, TypeError, ValueError):
        detail = "ffprobe gave no readable description of the file"
        raise ProcessingError("media_probe_failed", detail=detail) from None
    if "video" not in stream_types:
        raise ProcessingError("video_missing", detail="the downloaded file has no video stream")
    stage_seconds["probe"] = round(time.perf_counter() - started, 4)

    started = time.perf_counter()
    base = [ffmpeg, "-hide_banner", "-nostdin", "-n"]
    video_input = [*base, *common_input, "-i", media.name]
    frames = assets / "frames"
    frames.mkdir()
    # PTS are on the sampled video timeline, relative to its first decoded frame.
    vf = f"setpts=PTS-STARTPTS,fps={config.frame_rate}:eof_action=pass,showinfo"
    frame_output = str(frames).replace("%", "%%") + os.sep + "frame_%06d.png"

    def sample(filters: str) -> str:
        return media_command(
            [
                *video_input,
                "-map",
                "0:v:0",
                "-an",
                "-sn",
                "-dn",
                "-vf",
                filters,
                "-fps_mode",
                "passthrough",
                "-start_number",
                "0",
                frame_output,
            ],
            media.parent,
            "frame_extraction_failed",
        )

    replaced: tuple[str, ...] = ()
    try:
        report = sample(vf)
    except ReservedColor as error:
        # Try once more. The downloaded file itself stays as it is.
        replaced = error.fields
        for partial in frames.glob("frame_*.png"):
            partial.unlink()
        report = sample("setparams=" + ":".join(f"{x}=unknown" for x in replaced) + "," + vf)
    time_base = TIME_BASE.search(report)
    samples = FRAME_PATTERN.findall(report)
    files = sorted(frames.glob("frame_*.png"))
    if not time_base or not samples or len(samples) != len(files):
        raise ProcessingError("frame_timestamps_missing")
    numerator, denominator = map(int, time_base.groups())
    metadata = []
    for (index, pts, _), image in zip(samples, files, strict=True):
        if image.name != f"frame_{int(index):06d}.png":
            raise ProcessingError("frame_timestamps_missing")
        metadata.append(
            {
                "file": f"frames/{image.name}",
                "pts": int(pts),
                "seconds": int(pts) * numerator / denominator,
            }
        )
    write_json(
        assets / "frames.json",
        {
            "rate": config.frame_rate,
            "time_base": [numerator, denominator],
            "frames": metadata,
        },
    )
    stage_seconds["frames"] = round(time.perf_counter() - started, 4)
    details = {"frames": len(metadata), "stage_seconds": stage_seconds}
    if replaced:
        details["reserved_color_replaced"] = list(replaced)

    if "audio" not in stream_types:
        return {**details, "audio": "missing", "transcription": "no_audio"}
    started = time.perf_counter()
    audio = assets / "audio.wav"
    media_command(
        [
            *video_input,
            "-map",
            "0:a:0",
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            str(audio),
        ],
        media.parent,
        "audio_extraction_failed",
    )
    stage_seconds["audio"] = round(time.perf_counter() - started, 4)
    if model is None:
        return {**details, "audio": "extracted", "transcription": "disabled"}
    started = time.perf_counter()
    transcribe_audio(ffmpeg, audio, assets / "transcript.txt", config, model)
    stage_seconds["whisper"] = round(time.perf_counter() - started, 4)
    return {**details, "audio": "extracted", "transcription": "complete"}


def transcribe_audio(
    ffmpeg: str, audio: Path, transcript: Path, config: Config, model: Path
) -> str:
    media_command(
        [
            ffmpeg,
            "-hide_banner",
            "-nostdin",
            "-n",
            "-v",
            "error",
            "-i",
            str(audio),
            "-af",
            whisper_filter(model, config, transcript),
            "-f",
            "null",
            "-",
        ],
        audio.parent,
        "transcription_failed",
        timeout=1200,
    )
    try:
        # A successful run can produce an empty transcript for silent audio.
        return transcript.read_bytes().decode("utf-8")
    except (OSError, UnicodeError):
        raise ProcessingError("transcript_missing_or_invalid_utf8") from None
