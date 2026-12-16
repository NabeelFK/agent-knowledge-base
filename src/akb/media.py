import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from akb.config import Config
from akb.errors import AKBError, ProcessingError
from akb.importers.instagram import normalize_url
from akb.importers.tiktok import normalize_tiktok_url
from akb.process_control import run_child
from akb.storage import write_json

INPUT_FORMATS = "mov,matroska,webm"
FRAME_PATTERN = re.compile(r"Parsed_showinfo.*?\bn:\s*(\d+)\s+pts:\s*(-?\d+)\s+pts_time:\s*(\S+)")
TIME_BASE = re.compile(r"Parsed_showinfo.*?config in time_base:\s*(\d+)/(\d+)")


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


def download_command(tool: str, ffmpeg: str, url: str) -> list[str]:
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
        "--",
        canonical,
    ]


def download(tool: str, ffmpeg: str, url: str, directory: Path) -> Path:
    try:
        result = run(download_command(tool, ffmpeg, url), directory, timeout=300)
    except subprocess.TimeoutExpired:
        raise ProcessingError("download_timeout", retryable=True) from None
    except OSError:
        raise ProcessingError("downloader_unavailable") from None
    if result.returncode:
        diagnostic = result.stderr.lower()
        if re.search(r"\b429\b|rate.limit|too many requests", diagnostic):
            raise ProcessingError("rate_limited", retryable=True)
        if re.search(r"login|private|deleted|not available|unavailable|\b40[134]\b", diagnostic):
            raise ProcessingError("access_unavailable")
        if re.search(r"timed? ?out|temporar|connection|network|\b50[0-4]\b", diagnostic):
            raise ProcessingError("download_transient", retryable=True)
        raise ProcessingError("download_failed")
    media = [path for path in directory.glob("input.*") if path.suffix in {".mp4", ".webm", ".mkv"}]
    if len(media) != 1 or not media[0].is_file() or media[0].is_symlink():
        raise ProcessingError("video_missing")
    return media[0]


def media_command(args: list[str], cwd: Path, failure: str, timeout: int = 300) -> str:
    try:
        result = run(args, cwd, timeout)
    except (OSError, subprocess.TimeoutExpired):
        raise ProcessingError(failure) from None
    if result.returncode:
        raise ProcessingError(failure)
    return result.stderr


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
    try:
        probe = run(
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
        )
        stream_types = {stream["codec_type"] for stream in json.loads(probe.stdout)["streams"]}
    except (KeyError, TypeError, ValueError, OSError, subprocess.TimeoutExpired):
        raise ProcessingError("media_probe_failed") from None
    if probe.returncode:
        raise ProcessingError("media_probe_failed")
    if "video" not in stream_types:
        raise ProcessingError("video_missing")
    stage_seconds["probe"] = round(time.perf_counter() - started, 4)

    started = time.perf_counter()
    base = [ffmpeg, "-hide_banner", "-nostdin", "-n"]
    video_input = [*base, *common_input, "-i", media.name]
    frames = assets / "frames"
    frames.mkdir()
    # PTS are on the sampled video timeline, relative to its first decoded frame.
    vf = f"setpts=PTS-STARTPTS,fps={config.frame_rate}:eof_action=pass,showinfo"
    frame_output = str(frames).replace("%", "%%") + os.sep + "frame_%06d.png"
    report = media_command(
        [
            *video_input,
            "-map",
            "0:v:0",
            "-an",
            "-sn",
            "-dn",
            "-vf",
            vf,
            "-fps_mode",
            "passthrough",
            "-start_number",
            "0",
            frame_output,
        ],
        media.parent,
        "frame_extraction_failed",
    )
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
