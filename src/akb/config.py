import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from akb.errors import AKBError

DEFAULT_CONFIG = Path("config.toml")
SHA256 = re.compile(r"[a-fA-F0-9]{64}")
DEFAULT_SCOPE = (
    "AI engineering",
    "software development",
    "developer tools",
    "UI/UX design",
    "digital product design",
    "web design",
    "mobile app design",
    "interaction design",
    "digital graphic design",
    "game development",
    "technical 3D and Blender workflows",
    "related technical knowledge",
)
RETENTION = ("video", "audio", "frames", "checkpoints", "visuals", "evidence", "knowledge")


@dataclass(frozen=True)
class OllamaConfig:
    endpoint: str = "http://localhost:11434"
    model: str = "qwen3.5:4b"
    vision_model: str | None = None
    context: int = 8192
    temperature: float = 0.1
    output_tokens: int = 2048
    timeout: float = 120
    retries: int = 1
    keep_alive: str = "0"
    think: bool = False


@dataclass(frozen=True)
class OCRConfig:
    enabled: bool = False
    python: str | None = None
    device: str = "cpu"
    cpu_fallback: bool = True
    enable_mkldnn: bool = False
    detection_dir: Path | None = None
    recognition_dir: Path | None = None
    detection_model: str = "PP-OCRv6_medium_det"
    recognition_model: str = "PP-OCRv6_medium_rec"
    cache_dir: Path | None = None
    max_frames: int = 24
    max_side: int = 4096
    timeout: float = 1800


@dataclass(frozen=True)
class IntelligenceConfig:
    vision: bool = True
    vision_frames: int = 2
    evidence_chars: int = 12000
    chunk_chars: int = 5200
    scope: tuple[str, ...] = DEFAULT_SCOPE


@dataclass(frozen=True)
class RetentionConfig:
    """Days to keep finished material. None keeps it until a cleanup names the category."""

    video: int | None = None
    audio: int | None = None
    frames: int | None = None
    checkpoints: int | None = None
    visuals: int | None = None
    evidence: int | None = None
    knowledge: int | None = None
    keep_video: bool = False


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
    ollama: OllamaConfig = OllamaConfig()
    ocr: OCRConfig = OCRConfig()
    intelligence: IntelligenceConfig = IntelligenceConfig()
    visual_references: int = 6
    retention: RetentionConfig = RetentionConfig()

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

    def optional_path(section: str, key: str) -> Path | None:
        value = setting(section, key, None, str)
        return local(value) if value is not None else None

    def bounded(section: str, key: str, default: Any, lower: int, upper: int, *types: type) -> Any:
        value = setting(section, key, default, *types)
        if not lower <= value <= upper:
            raise AKBError(f"Use {section}.{key} between {lower} and {upper}.")
        return value

    context = bounded("ollama", "context", 8192, 2048, 131072, int)
    output_tokens = bounded("ollama", "output_tokens", 2048, 128, 32768, int)
    if output_tokens >= context:
        raise AKBError("ollama.output_tokens must be smaller than ollama.context.")
    keep_alive = setting("ollama", "keep_alive", "0", str)
    if not re.fullmatch(r"0|[1-9][0-9]{0,3}(?:s|m|h)", keep_alive):
        raise AKBError('Use ollama.keep_alive = "0" or a positive duration such as "5m".')
    ocr_device = setting("ocr", "device", "cpu", str)
    if not re.fullmatch(r"cpu|gpu:[0-9]{1,2}", ocr_device):
        raise AKBError("Set ocr.device to cpu or gpu:<index>.")
    ocr_python = setting("ocr", "python", None, str)
    if ocr_python is not None:
        ocr_python = str(local(ocr_python))
    ollama = OllamaConfig(
        endpoint=setting("ollama", "endpoint", "http://localhost:11434", str),
        model=setting("ollama", "model", "qwen3.5:4b", str),
        vision_model=setting("ollama", "vision_model", None, str),
        context=context,
        temperature=bounded("ollama", "temperature", 0.1, 0, 2, int, float),
        output_tokens=output_tokens,
        timeout=bounded("ollama", "timeout", 120, 1, 1800, int, float),
        retries=bounded("ollama", "retries", 1, 0, 3, int),
        keep_alive=keep_alive,
        think=setting("ollama", "think", False, bool),
    )
    ocr = OCRConfig(
        enabled=setting("ocr", "enabled", False, bool),
        python=ocr_python,
        device=ocr_device,
        cpu_fallback=setting("ocr", "cpu_fallback", True, bool),
        enable_mkldnn=setting("ocr", "enable_mkldnn", False, bool),
        detection_dir=optional_path("ocr", "detection_dir"),
        recognition_dir=optional_path("ocr", "recognition_dir"),
        detection_model=setting("ocr", "detection_model", "PP-OCRv6_medium_det", str),
        recognition_model=setting("ocr", "recognition_model", "PP-OCRv6_medium_rec", str),
        cache_dir=optional_path("ocr", "cache_dir"),
        max_frames=bounded("ocr", "max_frames", 24, 1, 240, int),
        max_side=bounded("ocr", "max_side", 4096, 640, 8192, int),
        timeout=bounded("ocr", "timeout", 1800, 1, 14400, int, float),
    )
    scope = setting("intelligence", "scope", list(DEFAULT_SCOPE), list)
    if not 1 <= len(scope) <= 20 or any(
        not isinstance(topic, str) or not 1 <= len(topic.strip()) <= 100 for topic in scope
    ):
        raise AKBError("Provide 1 to 20 nonempty knowledge topics in intelligence.scope.")
    intelligence = IntelligenceConfig(
        vision=setting("intelligence", "vision", True, bool),
        vision_frames=bounded("intelligence", "vision_frames", 2, 1, 8, int),
        evidence_chars=bounded("intelligence", "evidence_chars", 12000, 256, 100000, int),
        chunk_chars=bounded("intelligence", "chunk_chars", 5200, 256, 20000, int),
        scope=tuple(topic.strip() for topic in scope),
    )

    def retained(name: str, default: str = "keep") -> int | None:
        value = setting("retention", name, default, str)
        if value in {"keep", default}:
            return None
        if not re.fullmatch(r"[0-9]{1,4}d", value):
            raise AKBError(
                f'Set retention.{name} to "{default}" or a number of days such as "30d".'
            )
        return int(value[:-1])

    periods = {name: retained(name) for name in RETENTION if name != "video"}
    retention = RetentionConfig(
        video=retained("video", "discard"),
        keep_video=setting("retention", "video", "discard", str) != "discard",
        **periods,
    )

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
        ollama=ollama,
        ocr=ocr,
        intelligence=intelligence,
        visual_references=bounded("visuals", "max_per_source", 6, 0, 24, int),
        retention=retention,
    )
