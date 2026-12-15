import hashlib
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from akb.config import SHA256, Config
from akb.errors import AKBError


@dataclass(frozen=True)
class Model:
    filename: str
    revision: str
    sha256: str
    size: int

    @property
    def url(self) -> str:
        return (
            f"https://huggingface.co/ggerganov/whisper.cpp/resolve/{self.revision}/{self.filename}"
        )


SMALL_EN = Model(
    "ggml-small.en.bin",
    "c521a4b02f422512d734391fdf08bb08c0862f68",
    "c6138d6d58ecc8322097e0f987c32f1be8bb0a18532a3f88f734d1bbf9c41e5d",
    487614201,
)


def verify_model(path: Path, expected: str, size: int | None = None) -> str:
    if not SHA256.fullmatch(expected):
        raise AKBError("Expected a trusted SHA-256 checksum.")
    if not path.is_file():
        raise AKBError("Whisper model file is missing.")
    with path.open("rb") as handle:
        if handle.read(4) != b"lmgg" or (size is not None and path.stat().st_size != size):
            raise AKBError("Whisper model has an unexpected format or size.")
        handle.seek(0)
        actual = hashlib.file_digest(handle, "sha256").hexdigest()
    if actual != expected.lower():
        raise AKBError("Whisper model SHA-256 verification failed.")
    return actual


def configured_model_path(config: Config) -> Path:
    return config.model or (config.workspace / "models" / SMALL_EN.filename)


def configured_model(config: Config) -> tuple[Path, str]:
    path = configured_model_path(config)
    expected = config.model_sha256
    if expected is None and path.name == SMALL_EN.filename:
        expected = SMALL_EN.sha256
    if expected is None:
        raise AKBError("Set whisper.sha256 for the configured model using a trusted checksum.")
    if config.multilingual and (expected == SMALL_EN.sha256 or ".en." in path.name):
        raise AKBError("The configured model is English-only. Select a multilingual model.")
    return path, verify_model(
        path, expected, SMALL_EN.size if expected == SMALL_EN.sha256 else None
    )


class ModelRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        hostname = urlsplit(newurl).netloc.lower()
        if urlsplit(newurl).scheme != "https" or hostname not in {
            "huggingface.co",
            "cdn-lfs.huggingface.co",
            "cdn-lfs.hf.co",
            "cdn-lfs-us-1.hf.co",
            "cdn-lfs-eu-1.hf.co",
            "cas-bridge.xethub.hf.co",
        }:
            raise AKBError("Model download attempted an untrusted redirect.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download_model(destination: Path) -> None:
    model = SMALL_EN
    if destination.exists() or destination.is_symlink():
        verify_model(destination, model.sha256, model.size)
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    opener = build_opener(ModelRedirects())
    with tempfile.TemporaryDirectory(prefix=".akb-model-", dir=destination.parent) as temporary:
        staged = Path(temporary) / "model.bin"
        try:
            with opener.open(Request(model.url), timeout=30) as response, staged.open("xb") as out:
                remaining = model.size
                while chunk := response.read(1024 * 1024):
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise AKBError("Model download exceeded the pinned size.")
                    out.write(chunk)
        except (URLError, OSError):
            raise AKBError("Model download failed. Check connectivity and free space.") from None
        verify_model(staged, model.sha256, model.size)
        # Publishing with a hard link atomically refuses an existing destination.
        try:
            destination.hardlink_to(staged)
        except FileExistsError:
            verify_model(destination, model.sha256, model.size)
        except OSError:
            raise AKBError(
                "Model destination must support atomic publication via hard links."
            ) from None
