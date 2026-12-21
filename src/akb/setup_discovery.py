"""Bounded, offline suggestions for owner setup. Never execute a candidate interpreter."""

import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

from akb.errors import AKBError
from akb.intelligence.ollama import Ollama, loopback_endpoint, validate_model_name
from akb.media import check_tool
from akb.models import SMALL_EN, configured_model


def embedding_models(config):
    """Read only local metadata. No inference, pulls or cloud catalog requests."""
    try:
        loopback_endpoint(config.ollama.endpoint)
        client = Ollama(replace(config.ollama, timeout=2, retries=0))
        tags = client.request("/api/tags").get("models")
    except AKBError:
        return None
    if not isinstance(tags, list):
        return None
    names = {
        item["name"]
        for item in tags
        if isinstance(item, dict)
        and isinstance(item.get("name"), str)
        and item["name"]
        and type(item.get("size")) is int
        and item["size"] > 0
        and not item.get("remote_model")
        and not item.get("remote_host")
    }

    def supports(name):
        try:
            validate_model_name(name)
            info = client.request("/api/show", {"model": name})
        except AKBError:
            return False
        caps = info.get("capabilities")
        return (
            isinstance(caps, list)
            and "embedding" in caps
            and not (info.get("remote_host") or info.get("remote_model"))
        )

    candidates = sorted(
        names, key=lambda n: (n != config.search.embedding_model, "embed" not in n.lower(), n)
    )[:24]
    with ThreadPoolExecutor(max_workers=6) as pool:
        return [n for n, ok in zip(candidates, pool.map(supports, candidates), strict=True) if ok]


def processing_roots(workspace):
    roots = [workspace, workspace.parent / "AKB-Processing", Path.home() / "AKB-Processing"]
    if os.name == "nt":
        import ctypes

        # Only a single conventional folder on each fixed local volume.
        kernel = ctypes.windll.kernel32
        drives = kernel.GetLogicalDrives()
        for i in range(26):
            drive = f"{chr(65 + i)}:\\"
            if drives & (1 << i) and kernel.GetDriveTypeW(drive) == 3:
                roots.append(Path(drive) / "AKB-Processing")
    return tuple(dict.fromkeys(roots))


def paddle_build(interpreter):
    """Inspect package layout only. A GPU build still requires compatible drivers."""
    folder = Path(interpreter).parent
    root = folder.parent if folder.name.lower() == "scripts" else folder
    site = root / "Lib" / "site-packages"
    if not all((site / name / "__init__.py").is_file() for name in ("paddle", "paddleocr")):
        return ""
    if any(site.glob("paddlepaddle_gpu-*.dist-info/METADATA")):
        return "GPU"
    return "CPU"


def media_candidates(config, environment, *, roots=None):
    roots = processing_roots(config.workspace) if roots is None else roots
    result = []

    def offer(label, **updates):
        result.append({"label": label, "updates": updates})

    if not environment.get("whisper", {}).get("verified") and not config.multilingual:
        folders = [root / "models" for root in roots] + [Path.home() / ".cache" / "whisper"]
        for folder in folders:
            path = folder / SMALL_EN.filename
            try:
                if not path.is_file():
                    continue
                configured_model(replace(config, model=path, model_sha256=SMALL_EN.sha256))
            except (OSError, AKBError):
                continue
            offer(
                "Verified English Whisper model",
                **{"whisper.model": str(path), "whisper.sha256": SMALL_EN.sha256},
            )
            break
    for root in roots:
        for name in ("ocr-gpu-env", "ocr-env", ".venv"):
            interpreter = root / name / "Scripts" / "python.exe"
            if interpreter.is_file() and (build := paddle_build(interpreter)):
                offer(f"PaddleOCR {build} packages", **{"ocr.python": str(interpreter)})

    local = os.environ.get("LOCALAPPDATA")
    links = Path(local) / "Microsoft" / "WinGet" / "Links" if local else None
    for key, command, args in (
        ("ffmpeg", "ffmpeg", ["-version"]),
        ("ffprobe", "ffprobe", ["-version"]),
        ("yt_dlp", "yt-dlp", ["--ignore-config", "--no-plugin-dirs", "--version"]),
    ):
        if environment.get("tools", {}).get(key, {}).get("available"):
            continue
        paths = [shutil.which(command)]
        if links:
            paths.append(links / (command + ".exe"))
        if key in {"ffmpeg", "ffprobe"}:
            companion = config.ffmpeg if key == "ffprobe" else config.ffprobe
            resolved = shutil.which(companion)
            if resolved:
                paths.append(Path(resolved).with_name(command + ".exe"))
        for path in dict.fromkeys(paths):
            if not path or not Path(path).is_file() or str(path) == getattr(config, key):
                continue
            try:
                check_tool(str(path), args, None if key == "yt_dlp" else command + " version")
            except AKBError:
                continue
            offer(f"Verified {command}", **{"tools." + key: str(path)})
            break
    return result
