import hashlib
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from akb.config import OCRConfig
from akb.errors import AKBError
from akb.media import executable
from akb.paths import managed_child
from akb.process_control import run_child
from akb.storage import write_json


@dataclass(frozen=True)
class Frame:
    id: str
    seconds: float
    path: Path


def frames_from(media: Path) -> list[Frame]:
    index = json.loads(managed_child(media, "frames.json").read_text(encoding="utf-8"))
    if not isinstance(index, dict) or not isinstance(index.get("frames"), list):
        raise AKBError("Media has an invalid frame index.")
    directory = managed_child(media, "frames")
    frames = []
    for number, entry in enumerate(index["frames"]):
        name = f"frame_{number:06d}.png"
        seconds = entry.get("seconds") if isinstance(entry, dict) else None
        if not scalar(seconds) or seconds < 0 or entry.get("file") != f"frames/{name}":
            raise AKBError("Media has an invalid frame index.")
        frames.append(Frame(f"frame-{number:06d}", seconds, managed_child(directory, name)))
    return frames


def unique_frames(frames: list[Frame]) -> tuple[list[Frame], list[dict]]:
    seen: dict[str, str] = {}
    unique = []
    index = []
    for frame in frames:
        if not frame.path.is_file():
            raise AKBError("An indexed media frame is missing.")
        with frame.path.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        duplicate = seen.get(digest)
        index.append(
            {
                "id": frame.id,
                "seconds": frame.seconds,
                "sha256": digest,
                "same_image_as": duplicate,
            }
        )
        if duplicate is None:
            unique.append(frame)
            seen[digest] = frame.id
    return unique, index


def sample(frames: list[Frame], max_frames: int) -> list[Frame]:
    if len(frames) <= max_frames:
        return frames
    if max_frames == 1:
        return [frames[len(frames) // 2]]
    return [
        frames[round(number * (len(frames) - 1) / (max_frames - 1))] for number in range(max_frames)
    ]


def scalar(value: object) -> bool:
    return (type(value) is float and math.isfinite(value)) or (
        type(value) is int and abs(value) < 2**53
    )


def parse_lines(raw: dict) -> list[dict]:
    texts, scores, polygons = (raw.get(key) for key in ("rec_texts", "rec_scores", "rec_polys"))
    if not all(isinstance(values, list) for values in (texts, scores, polygons)) or not (
        len(texts) == len(scores) == len(polygons)
    ):
        raise AKBError("Invalid PaddleOCR result.")
    lines = []
    for text, score, polygon in zip(texts, scores, polygons, strict=True):
        if (
            not isinstance(text, str)
            or not scalar(score)
            or not 0 <= score <= 1
            or not isinstance(polygon, list)
            or len(polygon) != 4
            or not all(
                isinstance(point, list) and len(point) == 2 and all(scalar(n) for n in point)
                for point in polygon
            )
        ):
            raise AKBError("Invalid PaddleOCR line.")
        lines.append({"raw": text, "confidence": score, "polygon": polygon})
    return lines


def model_paths(config: OCRConfig) -> tuple[Path, Path]:
    cache = (config.cache_dir or Path.home() / ".paddlex") / "official_models"
    detection = config.detection_dir or managed_child(cache, config.detection_model)
    recognition = config.recognition_dir or managed_child(cache, config.recognition_model)
    for path in (detection, recognition):
        if not (path / "inference.yml").is_file() or not (path / "inference.pdiparams").is_file():
            raise AKBError(
                "Local PaddleOCR models are missing. Set ocr detection and recognition directories."
            )
    return detection, recognition


def invoke(config: OCRConfig, device: str, frames: list[Frame], *, check: bool = False) -> dict:
    detection, recognition = model_paths(config)
    python = executable(config.python or sys.executable)
    environment = dict(os.environ, PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK="True")
    if config.cache_dir:
        environment["PADDLE_PDX_CACHE_HOME"] = str(config.cache_dir)
    worker = Path(__file__).with_name("ocr_worker.py").resolve()
    with tempfile.TemporaryDirectory(prefix="akb-ocr-") as folder:
        request, output = Path(folder) / "request.json", Path(folder) / "result.json"
        write_json(
            request,
            {
                "device": device,
                "check": check,
                "enable_mkldnn": config.enable_mkldnn,
                "detection_dir": str(detection),
                "recognition_dir": str(recognition),
                "detection_model": config.detection_model,
                "recognition_model": config.recognition_model,
                "max_side": config.max_side,
                "frames": [str(frame.path) for frame in frames],
            },
        )
        try:
            completed = run_child(
                [python, "-I", "-B", str(worker), str(request), str(output)],
                cwd=folder,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=min(config.timeout, 20) if check else config.timeout,
            )
            if completed.returncode:
                raise AKBError(
                    "PaddleOCR worker failed. Check the interpreter, device, and local models."
                )
            result = json.loads(output.read_text(encoding="utf-8"))
        except subprocess.TimeoutExpired:
            raise AKBError(
                "PaddleOCR timed out. Reduce ocr.max_frames or increase ocr.timeout."
            ) from None
        except (OSError, ValueError):
            raise AKBError(
                "PaddleOCR worker could not start or returned malformed output."
            ) from None
    if not isinstance(result, dict) or not isinstance(result.get("versions"), dict):
        raise AKBError("Invalid PaddleOCR worker result.")
    return result


def recognize(config: OCRConfig, frames: list[Frame]) -> dict:
    attempts = []

    def collect(device: str, pending: list[Frame]) -> tuple[dict, list[dict]]:
        started = time.perf_counter()
        entry = {"device": device, "frames": len(pending), "status": "error"}
        attempts.append(entry)
        try:
            result = invoke(config, device, pending)
        finally:
            entry["worker_seconds"] = round(time.perf_counter() - started, 4)
        entry.update(result.get("timings", {}))
        output = result.get("frames")
        if not isinstance(output, list) or len(output) != len(pending):
            raise AKBError("PaddleOCR output did not match the frame batch.")
        parsed = []
        for frame, raw in zip(pending, output, strict=True):
            info = {"id": frame.id, "seconds": frame.seconds, "device": device}
            try:
                if not isinstance(raw, dict):
                    raise AKBError("Invalid PaddleOCR frame.")
                parsed.append(
                    {**info, "lines": parse_lines(raw), "timings": raw.get("timings", {})}
                )
            except AKBError:
                parsed.append({**info, "error": "frame_inference_failed", "lines": []})
        entry["status"] = "ok"
        return result["versions"], parsed

    device = config.device
    fallback = device != "cpu" and config.cpu_fallback
    try:
        versions, parsed = collect(device, frames)
    except AKBError:
        if not fallback:
            raise
        versions, parsed = collect("cpu", frames)
    else:
        failed = {frame["id"] for frame in parsed if frame.get("error")}
        if fallback and failed:
            try:
                _, repaired = collect("cpu", [frame for frame in frames if frame.id in failed])
            except AKBError:
                pass
            else:
                repairs = {frame["id"]: frame for frame in repaired if "error" not in frame}
                parsed = [repairs.get(frame["id"], frame) for frame in parsed]
    return {
        "backend": "paddleocr",
        "versions": versions,
        "requested_device": device,
        "detection_model": config.detection_model,
        "recognition_model": config.recognition_model,
        "frames": parsed,
        "worker_attempts": attempts,
    }
