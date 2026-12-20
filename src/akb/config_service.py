"""Local configuration service shared by noninteractive and future guided clients."""

import hashlib
import json
import re
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from akb.config import (
    DEFAULT_CONFIG,
    Config,
    config_from_settings,
    config_path,
    parse_config,
    read_config,
)
from akb.config_edit import RESET, edit
from akb.config_file import Revision, conflict, publish, snapshot, writable_target
from akb.config_schema import (
    PRECEDENCE,
    SETTINGS,
    Resolution,
    definition,
    require_valid,
    resolve_settings,
    topic_identity,
    validate_value,
)
from akb.errors import AKBError, RequestError
from akb.intelligence.ocr import model_paths
from akb.media import executable
from akb.models import SMALL_EN, configured_model_path

SCOPE = "intelligence.scope"


def json_value(value):
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, tuple):
        return list(value)
    return value


def describe(key: str) -> dict:
    return definition(key).describe(key)


def inspect_setting(key: str, resolved: Resolution) -> dict:
    details = describe(key)
    return {
        **details,
        "configured": resolved.configured.get(key),
        "effective": json_value(resolved.effective[key]),
        "origin": resolved.origins[key],
    }


def parse_cli_value(key: str, text: str):
    """Parse lists as JSON, other settings as literal strings or typed scalars."""
    spec = definition(key)
    try:
        if str in spec.types:
            return text
        if spec.kind == "topics":
            return json.loads(text)
        if spec.types == (bool,) and text in {"true", "false"}:
            return text == "true"
        if re.fullmatch(r"[+-]?[0-9]+", text) and int in spec.types:
            return int(text)
        if float in spec.types and re.fullmatch(
            r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", text
        ):
            return float(text)
    except (ValueError, RecursionError):
        pass
    raise RequestError(f"Invalid input for {key}. See config describe.", "invalid_configuration")


def relevance_scope_fingerprint(config: Config) -> str:
    """Identify an effective ordered scope independent of its configuration source."""
    data = json.dumps(config.intelligence.scope, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("ascii")).hexdigest()


def diagnostics(config: Config) -> list[dict]:
    """Report optional local setup without starting a tool or contacting a daemon."""
    warnings = []

    def warn(code, key, message):
        warnings.append({"code": code, "key": key, "message": message})

    for key, label, name in (
        ("tools.ffmpeg", "FFmpeg", config.ffmpeg),
        ("tools.ffprobe", "FFprobe", config.ffprobe),
        ("tools.yt_dlp", "yt-dlp", config.yt_dlp),
    ):
        try:
            executable(name)
        except AKBError:
            warn(
                "optional_dependency_unavailable", key, f"{label} was not found. Media is optional."
            )
    model = configured_model_path(config)
    if not model.is_file():
        warn("optional_model_missing", "whisper.model", "Optional Whisper weights were not found.")
    if config.model_sha256 is None and model.name != SMALL_EN.filename:
        warn("setup_required", "whisper.sha256", "A custom Whisper model needs a trusted checksum.")
    if config.multilingual and (config.model_sha256 == SMALL_EN.sha256 or ".en." in model.name):
        warn(
            "setup_required", "whisper.model", "Select multilingual Whisper weights for this mode."
        )
    if config.ocr.enabled:
        try:
            executable(config.ocr.python or sys.executable)
        except AKBError:
            warn(
                "optional_dependency_unavailable",
                "ocr.python",
                "The OCR interpreter was not found.",
            )
        try:
            model_paths(config.ocr)
        except AKBError:
            warn("optional_model_missing", "ocr.enabled", "Local PaddleOCR weights were not found.")
        warn("unverified", "ocr.enabled", "Run akb doctor --intelligence to check PaddleOCR.")
    from akb.intelligence.providers import PROVIDER_SPECS, intelligence_mode

    mode_info = intelligence_mode(config)
    if mode_info["requires_ollama"]:
        warn(
            "unverified",
            "ollama.model",
            "Run akb doctor --intelligence to check the local Ollama service and models.",
        )
    if mode_info["external_operations"]:
        vision_pid = mode_info["operations"].get("vision")
        if (
            config.intelligence.vision
            and vision_pid
            and vision_pid != "ollama"
            and not PROVIDER_SPECS[vision_pid].capabilities.vision
        ):
            warn(
                "unsupported_modality",
                "providers.vision",
                f"Configured vision provider '{vision_pid}' does not support image inputs. "
                "Select a vision-capable provider or set intelligence.vision = false.",
            )
    for key, path in (("paths.workspace", config.workspace), ("paths.vault", config.vault)):
        if path is not None and not path.is_dir():
            warn("setup_required", key, f"The directory for {key} does not exist yet.")
    if config.ollama.context > 32768 or config.ocr.max_frames > 120:
        warn(
            "unusual_setting",
            "ollama.context" if config.ollama.context > 32768 else "ocr.max_frames",
            "The configured limit may require substantial memory.",
        )
    for category in ("evidence", "knowledge"):
        if getattr(config.retention, category) is not None:
            warn(
                "destructive_retention",
                f"retention.{category}",
                "An authorized cleanup using the retention policy can remove this material.",
            )
    return warnings


@dataclass(frozen=True)
class PreparedChange:
    path: Path
    revision: Revision | None
    _contents: bytes = field(repr=False)
    _candidate: bytes = field(repr=False)
    _runtime: tuple = field(repr=False)
    _report: str = field(repr=False)

    @property
    def report(self) -> dict:
        """Return an independent preview suitable for display or approval."""
        return json.loads(self._report)


class ConfigurationService:
    def __init__(self, path: Path | None = None, *, environ=None, overrides=None) -> None:
        self._path = path if path is not None else Path.cwd() / DEFAULT_CONFIG
        self._explicit = path is not None
        self._environ = environ
        self._overrides = dict(overrides or {})

    def _resolve(self, raw: dict, target: Path, *, persistent_only=False) -> Resolution:
        return resolve_settings(
            raw,
            target.parent,
            environ={} if persistent_only else self._environ,
            overrides={} if persistent_only else self._overrides,
        )

    def effective(self) -> Config:
        target = config_path(self._path)
        contents = read_config(target, allow_missing=not self._explicit)
        resolved = self._resolve(parse_config(contents or b""), target)
        require_valid(resolved)
        return config_from_settings(resolved.effective)

    def projected(self, change: PreparedChange) -> Config:
        """Resolve what a reviewed change would actually use, without publishing it."""
        resolved = self._resolve(parse_config(change._candidate), change.path)
        require_valid(resolved)
        return config_from_settings(resolved.effective)

    def inspect(self, key: str | None = None) -> dict:
        if key is not None:
            definition(key)
        target = config_path(self._path)
        contents = read_config(target, allow_missing=not self._explicit)
        resolved = self._resolve(parse_config(contents or b""), target)
        require_valid(resolved)
        config = config_from_settings(resolved.effective)
        output = {
            "file": str(target),
            "file_exists": contents is not None,
            "precedence": list(PRECEDENCE),
            "warnings": resolved.warnings,
        }
        if key is None:
            output["settings"] = [inspect_setting(name, resolved) for name in SETTINGS]
            output["derived"] = {
                "database": str(config.database),
                "whisper_model": str(configured_model_path(config)),
                "ollama_vision_model": config.ollama.vision_model or config.ollama.model,
                "relevance_scope_fingerprint": relevance_scope_fingerprint(config),
            }
        else:
            output["setting"] = inspect_setting(key, resolved)
        return output

    def validate(self) -> dict:
        target = config_path(self._path)
        output = {"file": str(target), "valid": False, "errors": [], "warnings": []}
        try:
            contents = read_config(target, allow_missing=not self._explicit)
            resolved = self._resolve(parse_config(contents or b""), target)
            output.update(
                file_exists=contents is not None, errors=resolved.errors, warnings=resolved.warnings
            )
            if not resolved.errors:
                output["valid"] = True
                output["warnings"] += diagnostics(config_from_settings(resolved.effective))
        except RequestError as error:
            output["errors"].append({"message": str(error)})
        return output

    def _source(self):
        target = writable_target(self._path)
        revision, contents = snapshot(target)
        return target, revision, contents, parse_config(contents)

    def prepare(
        self, *, updates: Mapping | None = None, resets: Iterable[str] = ()
    ) -> PreparedChange:
        """Prepare an atomic batch using file-shaped values and/or key resets."""
        updates = dict(updates or {})
        resets = tuple(resets)
        if updates.keys() & set(resets):
            raise RequestError("A key cannot be set and reset in the same request.")
        return self._prepare(self._source(), {**updates, **dict.fromkeys(resets, RESET)})

    def prepare_topics(
        self, *, add: Iterable[str] = (), remove: Iterable[str] = ()
    ) -> PreparedChange:
        source = self._source()
        target, _, _, raw = source
        resolved = self._resolve(raw, target, persistent_only=True)
        require_valid(resolved)
        topics = list(resolved.effective[SCOPE])
        added, removed = list(add), list(remove)
        for topic in added + removed:
            validate_value(SCOPE, [topic], target.parent)
        remove_ids = {topic_identity(topic) for topic in removed}
        previous = set(map(topic_identity, topics))
        result = [topic for topic in topics if topic_identity(topic) not in remove_ids]
        for topic in added:
            identity = topic_identity(topic)
            if identity not in previous or identity in remove_ids:
                result.append(topic.strip())
                previous.add(identity)
                remove_ids.discard(identity)
        return self._prepare(source, {SCOPE: result} if result != topics else {})

    def _prepare(self, source, changes: dict) -> PreparedChange:
        target, revision, contents, raw = source
        before = self._resolve(raw, target)
        require_valid(before)
        candidate = contents
        after_raw = raw
        for key, value in changes.items():
            definition(key)
            if value is None:
                raise RequestError("Use reset to remove an optional setting.")
            if value is not RESET:
                normalized = validate_value(key, value, target.parent)
                if key == SCOPE:
                    value = list(normalized)
                try:
                    json.dumps(value, ensure_ascii=False).encode("utf-8")
                except UnicodeError:
                    raise RequestError(f"Invalid Unicode for {key}.") from None
            candidate = edit(candidate, after_raw, key, value)
            after_raw = parse_config(candidate)
        after = self._resolve(after_raw, target)
        require_valid(after)
        config = config_from_settings(after.effective)
        report = {
            "file": str(target),
            "file_exists": revision is not None,
            "would_write": candidate != contents,
            "changes": [],
            "warnings": after.warnings + diagnostics(config),
            "relevance_scope_fingerprint": relevance_scope_fingerprint(config),
        }
        if candidate != contents and revision is not None and revision.read_only:
            report["warnings"].append(
                {
                    "code": "read_only",
                    "message": "The configuration file is read-only.",
                }
            )
        for key in changes:
            old = inspect_setting(key, before)
            new = inspect_setting(key, after)
            if (
                type(old["configured"]) is type(new["configured"])
                and old["configured"] == new["configured"]
            ):
                continue
            report["changes"].append(
                {
                    "key": key,
                    "before": {name: old[name] for name in ("configured", "effective", "origin")},
                    "after": {name: new[name] for name in ("configured", "effective", "origin")},
                    "overridden": new["origin"] in {"environment", "runtime"},
                    "affects_relevance": new["affects_relevance"]
                    and old["effective"] != new["effective"],
                    "affects_processing": new["affects_processing"],
                    "filesystem_access": new["filesystem_access"],
                    "external_access": new["external_access"],
                    "requires_authorization": new["requires_authorization"],
                    "setup": new["setup"],
                }
            )
        return PreparedChange(
            target,
            revision,
            contents,
            candidate,
            self._layers(before, after),
            json.dumps(report, allow_nan=False),
        )

    @staticmethod
    def _layers(before: Resolution, after: Resolution) -> tuple:
        return tuple(
            (
                key,
                before.origins[key],
                before.effective[key],
                after.origins[key],
                after.effective[key],
            )
            for key in SETTINGS
        )

    def apply(self, change: PreparedChange) -> dict:
        """Recheck the preview against disk and publish it. Authorization belongs to the caller."""
        target = writable_target(self._path)
        if target != change.path or snapshot(target)[0] != change.revision:
            raise conflict()
        before = self._resolve(parse_config(change._contents), target)
        after = self._resolve(parse_config(change._candidate), target)
        require_valid(before)
        require_valid(after)
        if self._layers(before, after) != change._runtime:
            raise RequestError(
                "Runtime configuration changed. Prepare a new preview.", "configuration_conflict"
            )
        applied = change._candidate != change._contents
        if applied:
            publish(target, change.revision, change._candidate)
        return {**change.report, "applied": applied}
