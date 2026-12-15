import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from akb.errors import AKBError

DEFAULT_CONFIG = Path("config.toml")
SHA256 = re.compile(r"[a-fA-F0-9]{64}")


@dataclass(frozen=True)
class Config:
    workspace: Path
    vault: Path | None = None
    model: Path | None = None
    model_sha256: str | None = None
    language: str = "en"
    multilingual: bool = False
    gpu: bool = False
    frame_rate: float = 1.0
    pace_seconds: float = 3.0
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    yt_dlp: str = "yt-dlp"

    @property
    def database(self) -> Path:
        return self.workspace / "state.sqlite3"


def load_config(path: Path | None = None) -> Config:
    explicit = path is not None
    path = (path or DEFAULT_CONFIG).expanduser().resolve()
    try:
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
    except FileNotFoundError:
        if explicit:
            raise AKBError("Configuration file does not exist.") from None
        raw = {}
    except (tomllib.TOMLDecodeError, UnicodeError):
        raise AKBError("Configuration must contain valid UTF-8 TOML.") from None

    def setting(section: str, key: str, default: object, *types: type) -> Any:
        table = raw.get(section, {})
        if not isinstance(table, dict):
            raise AKBError(f"Configuration section [{section}] must be a table.")
        value = table.get(key, default)
        if key in table and type(value) not in types:
            raise AKBError(f"Invalid type for {section}.{key}.")
        return value

    def local(value: str) -> Path:
        if not value.strip() or "\x00" in value:
            raise AKBError("Configured paths must be nonempty and cannot contain NUL.")
        return (path.parent / Path(value).expanduser()).resolve()

    def executable(key: str, default: str) -> str:
        value = setting("tools", key, default, str)
        if not value.strip() or "\x00" in value:
            raise AKBError(f"Invalid executable for tools.{key}.")
        return str(local(value)) if "/" in value or "\\" in value else value

    workspace_env = os.environ.get("AKB_WORKSPACE")
    vault_env = os.environ.get("AKB_VAULT")
    model_env = os.environ.get("AKB_MODEL")
    workspace = setting("paths", "workspace", ".akb", str)
    vault = setting("paths", "vault", None, str)
    model = setting("whisper", "model", None, str)
    digest = setting("whisper", "sha256", None, str)
    language = setting("whisper", "language", "en", str)
    multilingual = setting("whisper", "multilingual", False, bool)
    if digest is not None and not SHA256.fullmatch(digest):
        raise AKBError("whisper.sha256 must contain 64 hexadecimal digits.")
    if not re.fullmatch(r"[a-z]{2,3}|auto", language):
        raise AKBError("Use a lowercase Whisper language code or auto.")
    if not multilingual and language != "en":
        raise AKBError("Set whisper.multilingual for auto or non-English transcription.")

    frame_rate = setting("media", "frame_rate", 1.0, int, float)
    pace = setting("media", "pace_seconds", 3.0, int, float)
    if not 0.01 <= frame_rate <= 10 or not 2 <= pace <= 300:
        raise AKBError("Use frame_rate in [0.01, 10] and pace_seconds in [2, 300].")

    return Config(
        workspace=Path(workspace_env).expanduser().resolve() if workspace_env else local(workspace),
        vault=Path(vault_env).expanduser().resolve()
        if vault_env
        else local(vault)
        if vault is not None
        else None,
        model=Path(model_env).expanduser().resolve()
        if model_env
        else local(model)
        if model is not None
        else None,
        model_sha256=digest.lower() if digest else None,
        language=language,
        multilingual=multilingual,
        gpu=setting("whisper", "gpu", False, bool),
        frame_rate=float(frame_rate),
        pace_seconds=float(pace),
        ffmpeg=executable("ffmpeg", "ffmpeg"),
        ffprobe=executable("ffprobe", "ffprobe"),
        yt_dlp=executable("yt_dlp", "yt-dlp"),
    )
