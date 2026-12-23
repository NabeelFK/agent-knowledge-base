import re
import stat
import tomllib
from dataclasses import dataclass
from pathlib import Path

from akb.errors import AKBError, RequestError

DEFAULT_CONFIG = Path("config.toml")
MAX_CONFIG_BYTES = 1024 * 1024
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
DEFAULT_CATEGORIES = ("development", "design", "ai", "tools", "other")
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
    categories: tuple[str, ...] = DEFAULT_CATEGORIES


@dataclass(frozen=True)
class ProvidersConfig:
    default: str = "ollama"
    relevance: str | None = None
    vision: str | None = None
    synthesis: str | None = None
    reassessment: str | None = None
    relevance_model: str | None = None
    vision_model: str | None = None
    synthesis_model: str | None = None
    reassessment_model: str | None = None
    allow_external: bool = False
    allow_external_images: bool = False
    allow_external_reassessment: bool = False
    allowed_external: tuple[str, ...] = ()
    allow_unattended_external: bool = False
    unattended_max_requests_per_day: int = 50
    unattended_max_failures_per_hour: int = 3
    allow_experimental: bool = False
    allowed_experimental: tuple[str, ...] = ()
    acknowledged_experimental: tuple[str, ...] = ()
    allow_experimental_text: bool = False
    allow_experimental_images: bool = False
    allow_experimental_reassessment: bool = False
    allow_experimental_fallback: bool = False
    allow_experimental_bulk: bool = False
    allow_experimental_unattended: bool = False
    fallback: str = "none"
    claude_model: str = "sonnet"
    codex_model: str = ""
    antigravity_model: str = ""
    openai_model: str = "gpt-4o-mini"
    anthropic_model: str = "claude-sonnet-4-20250514"
    gemini_model: str = "gemini-2.5-flash"
    timeout: float = 120
    retries: int = 1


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
class InboxConfig:
    """Durable inbox, processing queue, and scheduler defaults."""

    default_priority: int = 50
    max_submission_bytes: int = 10 * 1024 * 1024
    default_max_attempts: int = 3
    default_list_limit: int = 50
    lease_seconds: int = 300
    default_run_limit: int = 3
    lease_renew_seconds: int = 60
    retry_backoff_seconds: int = 60
    max_retry_backoff_seconds: int = 1800
    unknown_reset_defer_seconds: int = 900
    max_schedule_inspect: int = 50


@dataclass(frozen=True)
class WatchConfig:
    poll_seconds: int = 2
    idle_poll_seconds: int = 15
    resource_seconds: int = 10
    min_memory_mib: int = 0
    min_disk_mib: int = 256
    min_gpu_mib: int = 0
    window: str = ""


# The highest daily allowance that an owner can choose. The default is far lower.
MAX_DAILY_REQUESTS = 5000

SEARCH_SCOPES = ("effective", "completed")
CONSULTATION_POLICIES = ("explicit", "context_aware", "always")


@dataclass(frozen=True)
class AgentsConfig:
    """Owner-controlled guidance for when connected agents should consult AKB."""

    consultation_policy: str = "explicit"


@dataclass(frozen=True)
class SearchConfig:
    """Result limits, and search by meaning, which is off until the owner chooses a model."""

    results: int = 10
    semantic: bool = False
    embedding_model: str | None = None
    dimensions: int = 256
    gpu: bool = False
    keep_alive: str = "1m"
    timeout: float = 20
    candidates: int = 50
    min_similarity: float = 0.4
    passages: int = 24
    scope: str = "effective"


@dataclass(frozen=True)
class CaptureConfig:
    """Folder that receives capture files. Capture is off while it is unset."""

    directory: Path | None = None


@dataclass(frozen=True)
class ServiceConfig:
    """Optional user-login background monitor settings."""

    write_note: bool = False
    log_max_bytes: int = 1024 * 1024
    log_backups: int = 3


@dataclass(frozen=True)
class TrayConfig:
    """Optional lightweight system tray or menu bar utility settings."""

    notifications: bool = False
    poll_seconds: int = 5


@dataclass(frozen=True)
class UpdatesConfig:
    """Checks for new stable releases in the official public repository."""

    automatic: bool = True
    interval_hours: int = 24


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
    # The owner's standing consent for the queue monitor to download supported videos.
    automatic_download: bool = False
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    yt_dlp: str = "yt-dlp"
    ollama: OllamaConfig = OllamaConfig()
    providers: ProvidersConfig = ProvidersConfig()
    ocr: OCRConfig = OCRConfig()
    intelligence: IntelligenceConfig = IntelligenceConfig()
    visual_references: int = 6
    retention: RetentionConfig = RetentionConfig()
    inbox: InboxConfig = InboxConfig()
    watch: WatchConfig = WatchConfig()
    search: SearchConfig = SearchConfig()
    capture: CaptureConfig = CaptureConfig()
    service: ServiceConfig = ServiceConfig()
    tray: TrayConfig = TrayConfig()
    updates: UpdatesConfig = UpdatesConfig()
    agents: AgentsConfig = AgentsConfig()
    telegram_user_id: str = ""
    telegram_enabled: bool = False

    @property
    def database(self) -> Path:
        return self.workspace / "state.sqlite3"


def config_path(path: Path | None = None) -> Path:
    from akb.config_schema import local_path

    try:
        return local_path(str(path if path is not None else DEFAULT_CONFIG), Path.cwd())
    except (OSError, RuntimeError, ValueError):
        raise RequestError("Use a safe local configuration file path.") from None


def parse_config(contents: bytes) -> dict:
    try:
        return tomllib.loads(contents.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeError, RecursionError):
        # The parser's diagnostic can contain private configuration text.
        raise RequestError(
            "Configuration must contain valid UTF-8 TOML.", "invalid_configuration"
        ) from None


def read_config(path: Path, *, allow_missing: bool = False) -> bytes | None:
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise RequestError("Configuration must be a regular file.", "invalid_configuration")
        with path.open("rb") as handle:
            contents = handle.read(MAX_CONFIG_BYTES + 1)
        if len(contents) > MAX_CONFIG_BYTES:
            raise RequestError("Configuration exceeds 1 MiB.", "invalid_configuration")
        return contents
    except FileNotFoundError:
        if not allow_missing:
            raise AKBError("Configuration file does not exist.") from None
        return None


def config_from_settings(values: dict) -> Config:
    """Build the same typed configuration used by processing and retrieval."""

    def section(name: str) -> dict:
        prefix = name + "."
        return {
            key[len(prefix) :]: value for key, value in values.items() if key.startswith(prefix)
        }

    def days(period: str) -> int | None:
        return None if period in {"keep", "discard"} else int(period[:-1])

    ocr = section("ocr")
    if ocr["python"] is not None:
        ocr["python"] = str(ocr["python"])
    periods = section("retention")
    retention = RetentionConfig(
        **{name: days(period) for name, period in periods.items()},
        keep_video=periods["video"] != "discard",
    )
    return Config(
        **section("paths"),
        **section("tools"),
        **section("media"),
        model=values["whisper.model"],
        model_sha256=values["whisper.sha256"],
        language=values["whisper.language"],
        multilingual=values["whisper.multilingual"],
        gpu=values["whisper.gpu"],
        ollama=OllamaConfig(**section("ollama")),
        providers=ProvidersConfig(**section("providers")),
        ocr=OCRConfig(**ocr),
        intelligence=IntelligenceConfig(**section("intelligence")),
        visual_references=values["visuals.max_per_source"],
        retention=retention,
        inbox=InboxConfig(**section("inbox")),
        watch=WatchConfig(**section("watch")),
        search=SearchConfig(**section("search")),
        capture=CaptureConfig(**section("capture")),
        service=ServiceConfig(**section("service")),
        tray=TrayConfig(**section("tray")),
        updates=UpdatesConfig(**section("updates")),
        agents=AgentsConfig(**section("agents")),
        telegram_user_id=values["telegram.user_id"],
        telegram_enabled=values["telegram.enabled"],
    )


def load_config(path: Path | None = None, *, environ=None, overrides=None) -> Config:
    # The schema uses the runtime dataclasses as the source of existing defaults.
    from akb.config_schema import require_valid, resolve_settings

    target = config_path(path)
    contents = read_config(target, allow_missing=path is None)
    resolved = resolve_settings(
        parse_config(contents or b""), target.parent, environ=environ, overrides=overrides
    )
    require_valid(resolved)
    return config_from_settings(resolved.effective)
