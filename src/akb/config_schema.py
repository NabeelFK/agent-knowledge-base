import os
import re
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from akb.config import (
    DEFAULT_SCOPE,
    RETENTION,
    SHA256,
    Config,
    IntelligenceConfig,
    OCRConfig,
    OllamaConfig,
)
from akb.errors import AKBError, RequestError
from akb.intelligence.ollama import loopback_endpoint

NUMERIC = (int, float)
PRECEDENCE = ("default", "file", "environment", "runtime")


@dataclass(frozen=True)
class Setting:
    description: str
    default: Any
    types: tuple[type, ...]
    kind: str = ""
    bounds: tuple[int | float, int | float] | None = None
    optional: bool = False
    environment: str | None = None
    runtime: str | None = None
    external_access: bool = False
    filesystem: bool = False
    sensitive: bool = False
    affects_processing: bool = True
    affects_relevance: bool = False
    setup: str | None = None

    def describe(self, key: str) -> dict:
        constraints = {}
        if self.bounds is not None:
            constraints.update(minimum=self.bounds[0], maximum=self.bounds[1])
        constraints.update(CONSTRAINTS.get(self.kind, {}))
        if key == "retention.video":
            constraints["allowed"] = ["keep", "discard"]
        return {
            "key": key,
            "description": self.description,
            "default": list(self.default) if self.kind == "topics" else self.default,
            "types": [item.__name__ for item in self.types],
            "kind": self.kind or "scalar",
            "constraints": constraints,
            "optional": self.optional,
            "environment": self.environment,
            "runtime": self.runtime,
            "sensitive": self.sensitive,
            "requires_authorization": self.sensitive,
            "external_access": self.external_access,
            "filesystem_access": self.filesystem,
            "affects_processing": self.affects_processing,
            "affects_relevance": self.affects_relevance,
            "setup": self.setup,
        }


CONSTRAINTS = {
    "path": {"format": "Local path, absolute or relative"},
    "executable": {"format": "Native executable name or local path"},
    "endpoint": {"format": "Loopback HTTP origin without credentials, query or fragment"},
    "ollama_model": {"format": "Local Ollama model name", "max_length": 128},
    "topics": {
        "min_items": 1,
        "max_items": 20,
        "max_item_length": 100,
        "duplicates": "First spelling wins after trimming and case folding",
    },
    "digest": {"pattern": SHA256.pattern},
    "language": {"pattern": "[a-z]{2,3}|auto", "requires": "whisper.multilingual for non-English"},
    "device": {"pattern": "cpu|gpu:[0-9]{1,2}"},
    "duration": {"pattern": "0|[1-9][0-9]{0,3}(?:s|m|h)"},
    "retention": {"allowed": ["keep"], "pattern": "[0-9]{1,4}d"},
    "model_component": {"format": "One local directory name"},
}


def path(description, *, default=None, optional=True, **flags) -> Setting:
    return Setting(
        description,
        default,
        (str,),
        "path",
        optional=optional,
        filesystem=True,
        sensitive=True,
        **flags,
    )


def number(description, default, low, high, *, types=(int,), **flags) -> Setting:
    return Setting(description, default, types, bounds=(low, high), **flags)


def boolean(description, default, **flags) -> Setting:
    return Setting(description, default, (bool,), **flags)


def string(description, default, kind, **flags) -> Setting:
    return Setting(description, default, (str,), kind, **flags)


def tool(description, default, *, external_access=False) -> Setting:
    return string(
        description,
        default,
        "executable",
        filesystem=True,
        sensitive=True,
        external_access=external_access,
        setup="Install the optional tool to use it.",
    )


_core = Config(Path(".akb"))
_ollama = OllamaConfig()
_ocr = OCRConfig()
_intelligence = IntelligenceConfig()
_model_setup = "Verify the locally installed model with akb doctor when using intelligence."
_ocr_setup = "Configure local PaddleOCR and model files before enabling OCR."
SETTINGS = MappingProxyType(
    {
        "paths.workspace": path(
            "Processing workspace and parent of state.sqlite3.",
            default=".akb",
            optional=False,
            environment="AKB_WORKSPACE",
            runtime="--workspace",
        ),
        "paths.vault": path(
            "Optional Obsidian vault.", environment="AKB_VAULT", runtime="init --vault"
        ),
        "whisper.model": path(
            "Optional Whisper weights file.",
            environment="AKB_MODEL",
            setup="Verify local weights with akb model verify before transcription.",
        ),
        "whisper.sha256": string(
            "Trusted checksum for custom Whisper weights.",
            None,
            "digest",
            optional=True,
            sensitive=True,
        ),
        "whisper.language": string("Whisper transcription language.", _core.language, "language"),
        "whisper.multilingual": boolean("Enable multilingual Whisper weights.", _core.multilingual),
        "whisper.gpu": boolean("Enable GPU transcription.", _core.gpu),
        "media.frame_rate": number(
            "Sampled frames per second.", _core.frame_rate, 0.01, 10, types=NUMERIC
        ),
        "media.pace_seconds": number(
            "Minimum delay between downloader operations.",
            _core.pace_seconds,
            2,
            300,
            types=NUMERIC,
            external_access=True,
            sensitive=True,
        ),
        "tools.ffmpeg": tool("FFmpeg executable.", _core.ffmpeg),
        "tools.ffprobe": tool("FFprobe executable.", _core.ffprobe),
        "tools.yt_dlp": tool("yt-dlp executable.", _core.yt_dlp, external_access=True),
        "ollama.endpoint": string(
            "Loopback Ollama HTTP origin.",
            _ollama.endpoint,
            "endpoint",
            external_access=True,
            sensitive=True,
            affects_relevance=True,
            setup=_model_setup,
        ),
        "ollama.model": string(
            "Local text model.",
            _ollama.model,
            "ollama_model",
            affects_relevance=True,
            setup=_model_setup,
        ),
        "ollama.vision_model": string(
            "Optional separate local vision model.",
            _ollama.vision_model,
            "ollama_model",
            optional=True,
            setup=_model_setup,
        ),
        "ollama.context": number(
            "Ollama context size in tokens.", _ollama.context, 2048, 131072, affects_relevance=True
        ),
        "ollama.temperature": number(
            "Ollama sampling temperature.",
            _ollama.temperature,
            0,
            2,
            types=NUMERIC,
            affects_relevance=True,
        ),
        "ollama.output_tokens": number(
            "Ollama output token limit, below ollama.context.",
            _ollama.output_tokens,
            128,
            32768,
            affects_relevance=True,
        ),
        "ollama.timeout": number(
            "Ollama request timeout in seconds.",
            _ollama.timeout,
            1,
            1800,
            types=NUMERIC,
            affects_relevance=True,
        ),
        "ollama.retries": number(
            "Ollama request retries.", _ollama.retries, 0, 3, affects_relevance=True
        ),
        "ollama.keep_alive": string(
            "Time Ollama keeps a model loaded.", _ollama.keep_alive, "duration"
        ),
        "ollama.think": boolean("Enable model thinking.", _ollama.think, affects_relevance=True),
        "ocr.enabled": boolean("Enable optional PaddleOCR.", _ocr.enabled, setup=_ocr_setup),
        "ocr.python": path("Existing interpreter for the OCR worker.", setup=_ocr_setup),
        "ocr.device": string(
            "OCR compute device.", _ocr.device, "device", runtime="extract --ocr-device"
        ),
        "ocr.cpu_fallback": boolean("Retry GPU OCR on CPU if necessary.", _ocr.cpu_fallback),
        "ocr.enable_mkldnn": boolean("Enable oneDNN for CPU OCR.", _ocr.enable_mkldnn),
        "ocr.detection_dir": path("Local OCR detection weights directory.", setup=_ocr_setup),
        "ocr.recognition_dir": path("Local OCR recognition weights directory.", setup=_ocr_setup),
        "ocr.detection_model": string(
            "OCR detection model directory name.",
            _ocr.detection_model,
            "model_component",
            setup=_ocr_setup,
        ),
        "ocr.recognition_model": string(
            "OCR recognition model directory name.",
            _ocr.recognition_model,
            "model_component",
            setup=_ocr_setup,
        ),
        "ocr.cache_dir": path("Local PaddleX cache directory.", setup=_ocr_setup),
        "ocr.max_frames": number("Maximum frames passed to OCR.", _ocr.max_frames, 1, 240),
        "ocr.max_side": number("Maximum OCR input dimension.", _ocr.max_side, 640, 8192),
        "ocr.timeout": number("OCR timeout in seconds.", _ocr.timeout, 1, 14400, types=NUMERIC),
        "intelligence.vision": boolean("Enable vision inference.", _intelligence.vision),
        "intelligence.vision_frames": number(
            "Maximum frames sent to vision.", _intelligence.vision_frames, 1, 8
        ),
        "intelligence.evidence_chars": number(
            "Synthesis evidence character budget.", _intelligence.evidence_chars, 256, 100000
        ),
        "intelligence.chunk_chars": number(
            "Per-request evidence character budget.", _intelligence.chunk_chars, 256, 20000
        ),
        "intelligence.scope": Setting(
            "Subjects used for future relevance decisions.",
            DEFAULT_SCOPE,
            (list,),
            "topics",
            affects_relevance=True,
        ),
        "visuals.max_per_source": number(
            "Maximum selected visual references per source.", _core.visual_references, 0, 24
        ),
        **{
            f"retention.{name}": string(
                f"Retention period for {name}.",
                "discard" if name == "video" else "keep",
                "retention",
                sensitive=True,
                filesystem=True,
                affects_processing=name == "video",
            )
            for name in RETENTION
        },
    }
)


def definition(key: str) -> Setting:
    try:
        return SETTINGS[key]
    except KeyError:
        raise RequestError(
            "Unsupported configuration key. Use config show to list keys.", "unknown_setting"
        ) from None


def topic_identity(topic: str) -> str:
    return topic.strip().casefold()


def local_path(value: str, base: Path, *, resolve: bool = True) -> Path:
    if not value.strip() or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError
    if re.match(r"^[a-z][a-z0-9+.-]*://", value, re.I):
        raise ValueError
    if os.name == "nt" and (
        value.replace("\\", "/").startswith("//")
        or ":" in value[2:]
        or (":" in value and not re.match(r"^[a-z]:[/\\]", value, re.I))
        or any(
            re.search(r'[<>|?*"]', part) or part.rstrip(" .") != part
            for part in re.split(r"[/\\]", value[2:] if ":" in value else value)
            if part not in {".", ".."}
        )
        or any(
            re.match(r"^(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)", part, re.I)
            for part in re.split(r"[/\\]", value)
        )
    ):
        raise ValueError
    path = base / Path(value).expanduser()
    return path.resolve() if resolve else path


def validate_value(key: str, value: Any, base: Path) -> Any:
    """Validate one file-shaped value and return its runtime representation."""
    spec = definition(key)
    if value is None and spec.optional:
        return None
    if type(value) not in spec.types:
        raise RequestError(f"Invalid type for {key}.", "invalid_configuration")
    if spec.bounds is not None:
        lo, hi = spec.bounds
        if not lo <= value <= hi:
            raise RequestError(f"Use {key} between {lo} and {hi}.", "invalid_configuration")
        return float(value) if spec.types == NUMERIC else value

    try:
        match spec.kind:
            case "path":
                path = local_path(value, base)
                expects_file = key in {"whisper.model", "ocr.python"}
                matches = path.is_file() if expects_file else path.is_dir()
                if not matches and path.exists():
                    raise RequestError(
                        f"{key} requires a {'file' if expects_file else 'directory'} path.",
                        "invalid_configuration",
                    )
                return path
            case "executable":
                if "/" in value or "\\" in value:
                    return str(local_path(value, base))
                if not re.fullmatch(r"[^\x00-\x1f\x7f]+", value) or not value.strip():
                    raise ValueError
                local_path(value, base)
            case "endpoint":
                loopback_endpoint(value)
            case "ollama_model":
                from akb.intelligence.ollama import validate_model_name

                validate_model_name(value)
            case "topics":
                if not 1 <= len(value) <= 20:
                    raise ValueError
                topics = {}
                for topic in value:
                    if not isinstance(topic, str) or not 1 <= len(topic.strip()) <= 100:
                        raise ValueError
                    if any(ord(char) < 32 or ord(char) == 127 for char in topic.strip()):
                        raise ValueError
                    topic.encode("utf-8")
                    topics.setdefault(topic_identity(topic), topic.strip())
                return tuple(topics.values())
            case "model_component":
                if value in {"", ".", ".."} or not re.fullmatch(r"[A-Za-z0-9_.-]+", value):
                    raise ValueError
                local_path(value, base)
            case "retention":
                if value == "keep" or (key == "retention.video" and value == "discard"):
                    return value
                if not re.fullmatch(CONSTRAINTS[spec.kind]["pattern"], value):
                    raise ValueError
            case "digest" | "language" | "device" | "duration":
                if not re.fullmatch(CONSTRAINTS[spec.kind]["pattern"], value):
                    raise ValueError
                if spec.kind == "digest":
                    return value.lower()
    except RequestError:
        raise
    except (AKBError, ValueError, RuntimeError, OSError):
        constraint = CONSTRAINTS.get(spec.kind, {})
        detail = constraint.get("format") or constraint.get("pattern")
        if spec.kind == "topics":
            detail = "1 to 20 nonempty topics, up to 100 characters each"
        raise RequestError(
            f"Invalid value for {key}" + (f". Expected {detail}." if detail else "."),
            "invalid_configuration",
        ) from None
    return value


@dataclass
class Resolution:
    configured: dict
    effective: dict
    origins: dict[str, str]
    warnings: list[dict]
    errors: list[dict]


def resolve_settings(raw: dict, folder: Path, *, environ=None, overrides=None) -> Resolution:
    """Resolve only supported keys, retaining safe provenance for each value."""
    environ = os.environ if environ is None else environ
    overrides = {} if overrides is None else overrides
    resolved = Resolution({}, {}, {}, [], [])
    known = {}
    unknown = 0
    for key in SETTINGS:
        section, leaf = key.split(".")
        known.setdefault(section, set()).add(leaf)
    for section, table in raw.items():
        if section not in known:
            unknown += 1
        elif not isinstance(table, dict):
            resolved.errors.append({"key": section, "message": f"[{section}] must be a table."})
        else:
            unknown += len(table.keys() - known[section])
    if unknown:
        resolved.warnings.append(
            {
                "code": "unsupported_keys",
                "count": unknown,
                "message": "Unsupported fields are ignored and preserved. Check TOML for typos.",
            }
        )
    for key, spec in SETTINGS.items():
        section, leaf = key.split(".")
        table = raw.get(section, {})
        if not isinstance(table, dict):
            continue
        default = list(spec.default) if spec.kind == "topics" else spec.default
        origin = "file" if leaf in table else "default"
        value = table.get(leaf, default)
        try:
            normalized = validate_value(key, value, folder)
            if origin == "file":
                resolved.configured[key] = value
            if key in overrides:
                if spec.runtime is None:
                    raise RequestError(f"{key} does not support a runtime override.")
                origin = "runtime"
                value = overrides[key]
                if isinstance(value, Path):
                    value = os.fspath(value)
                normalized = validate_value(key, value, Path.cwd())
            elif spec.environment and environ.get(spec.environment):
                origin = "environment"
                normalized = validate_value(key, environ[spec.environment], Path.cwd())
            resolved.effective[key] = normalized
            resolved.origins[key] = origin
        except RequestError as error:
            resolved.errors.append({"key": key, "origin": origin, "message": str(error)})
    if overrides.keys() - SETTINGS.keys():
        resolved.errors.append({"message": "Unsupported runtime override."})
    values = resolved.effective
    if {"ollama.output_tokens", "ollama.context"} <= values.keys() and (
        values["ollama.output_tokens"] >= values["ollama.context"]
    ):
        resolved.errors.append(
            {
                "key": "ollama.output_tokens",
                "message": "ollama.output_tokens must be smaller than ollama.context.",
            }
        )
    if {"whisper.multilingual", "whisper.language"} <= values.keys() and (
        not values["whisper.multilingual"] and values["whisper.language"] != "en"
    ):
        resolved.errors.append(
            {
                "key": "whisper.language",
                "message": "Set whisper.multilingual for auto or non-English transcription.",
            }
        )
    return resolved


class InvalidConfiguration(RequestError):
    def __init__(self, issues: list[dict]) -> None:
        super().__init__(issues[0]["message"], "invalid_configuration")
        self.issues = issues


def require_valid(resolution: Resolution) -> None:
    if resolution.errors:
        raise InvalidConfiguration(resolution.errors)
