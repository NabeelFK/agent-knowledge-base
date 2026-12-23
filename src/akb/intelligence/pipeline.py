import hashlib
import json
import re
import sqlite3
import tempfile
import time
import unicodedata
from collections import Counter
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import asdict
from pathlib import Path

from akb.config import Config
from akb.config_service import relevance_scope_fingerprint
from akb.errors import AKBError, ProcessingError
from akb.importers.instagram import DM_GATE
from akb.intelligence.candidates import (
    CODE,
    candidate_resources,
    extract_candidates,
    gated,
    merge_resources,
)
from akb.intelligence.evidence import (
    EXTRACT_PROMPT,
    INSIGHT_PROMPT,
    INSIGHT_SCHEMA,
    KNOWLEDGE_SCHEMA,
    OFF_TOPIC,
    ROUTE_PROMPT,
    ROUTE_SCHEMA,
    SYNTHESIS_SCHEMA,
    TOPIC_PROMPT,
    UNCLEAR_TOPIC,
    VISION_PROMPT,
    VISION_SCHEMA,
    Evidence,
    deduplicate,
    ground,
    polluted,
    routing_result,
    screen_sentence,
    shares_subject,
    text_payload,
    topic_schema,
    validate,
)
from akb.intelligence.ocr import Frame, frames_from, recognize, sample, unique_frames
from akb.intelligence.ollama import Ollama
from akb.intelligence.preparation import (
    ocr_evidence,
    speech_evidence,
    spelling_conflicts,
    synthesis_chunks,
    technical_frames,
    visual_added_value,
)
from akb.intelligence.presentation import descriptive_title, grounded_title, valid_title
from akb.intelligence.providers import ProviderRouter
from akb.intelligence.spans import BULLET, display_text, match_key
from akb.intelligence.visuals import choose, plain_words, retain
from akb.media import (
    PUBLISHED,
    check_tool,
    executable,
    fetch_published,
    published_metadata,
    scene_changes,
    transcribe_audio,
)
from akb.models import SMALL_EN, configured_model, configured_model_path
from akb.paths import (
    SOURCE_ID,
    expected_key,
    managed_child,
    managed_file,
    source_platform,
    supported_video,
)
from akb.process_control import cancellation_check
from akb.processing import (
    RATE_LIMIT_PAUSE,
    completed_artifact,
    defer_requests,
    media_tools,
    next_request,
    process_one,
    published,
    removed_media,
)
from akb.queue_service import held_sources, require_source_reconciled
from akb.records import (
    assessment,
    assessment_sql,
    attributed,
    automated,
    decision_for,
    decisions,
    job_path,
    read_record,
    save_record,
)
from akb.storage import json_text, now

SCHEMA_VERSION = 2
LABELED = re.compile(r"[^:\r\n]{2,65}:\s+\S")


def selected(
    conn: sqlite3.Connection,
    config: Config,
    limit: int,
    key: str | None,
    retry_errors: bool,
    *,
    processor_locked: bool = False,
) -> list[sqlite3.Row]:
    """Choose sources for a direct run. Work with an uncertain queue outcome waits for its owner."""
    if key is not None:
        job_path(config, key)
        require_source_reconciled(conn, key, processor_locked=processor_locked)
    held = held_sources(conn, processor_locked=processor_locked)
    fields, joins = assessment_sql(conn)
    rows = conn.execute(
        f"SELECT s.id, s.payload, {fields} FROM sources s {joins} "
        "WHERE (? IS NULL OR s.id = ?) ORDER BY s.rowid",
        (key, key),
    )
    chosen = decisions(conn)
    result = []
    for row in rows:
        job = job_path(config, row["id"])
        decision = chosen.get(row["id"], {}).get("decision")
        if key is None:
            choice = decision or row["reassessed"]
            if (
                row["id"].startswith("manual-")
                or row["id"] in held
                or choice in {"irrelevant", "review"}
            ):
                continue
            final = managed_child(job, "knowledge.json")
            if final.exists() and not (
                choice == "relevant" and read_record(final).get("status") == "irrelevant"
            ):
                continue
            if (
                not retry_errors
                and row["reassessed"] != "relevant"
                and any(
                    stopped(managed_child(job, name), decision)
                    for name in ("failure.json", "review.json")
                )
            ):
                continue
        result.append(row)
        if len(result) == limit:
            break
    if key is not None and not result:
        raise AKBError("No imported source matches that ID.")
    return result


def stopped(path: Path, decision: str | None) -> bool:
    """Skip unfinished work, unless the reader has since settled the question that stopped it."""
    if not path.exists():
        return False
    return not (
        decision == "relevant"
        and path.name == "review.json"
        and derived(path).get("status") == "needs_review"
    )


def derived(path: Path) -> dict:
    """Read a file that AKB can produce again. Damaged content counts as absent."""
    try:
        return read_record(path) if path.is_file() else {}
    except AKBError:
        return {}


def checkpoint(
    job: Path,
    name: str,
    signature: str | tuple[str, ...],
    build: Callable[[], dict],
    *,
    fresh: bool = False,
    provenance: list[dict] | None = None,
    usable: Callable[[dict], bool] | None = None,
) -> dict:
    """Reuse a stored result for the same input. The first fingerprint is the one to save.

    usable can refuse a stored result whose content or origin does not hold up.

    provenance collects the providers behind the result, including those of a reused one.
    """
    accepted = (signature,) if isinstance(signature, str) else signature
    path = managed_child(job, name)
    used = provenance if provenance is not None else []
    if not fresh:
        current = derived(path)
        if (
            current.get("fingerprint") in accepted
            and isinstance(current.get("data"), dict)
            and (usable is None or usable(current))
        ):
            used.extend(current.get("provenance") or ())
            return current["data"]
    before = len(used)
    data = build()
    saved = {"fingerprint": accepted[0], "data": data}
    if len(used) > before:
        saved["provenance"] = used[before:]
    save_record(path, saved)
    return data


def fingerprint(value: object) -> str:
    serial = json.dumps(value, sort_keys=True, default=str, ensure_ascii=True)
    return hashlib.sha256(serial.encode("utf-8")).hexdigest()


def obtain_media(
    config: Config,
    post: dict,
    job: Path,
    conn: sqlite3.Connection,
    *,
    offline: bool,
    progress: Callable[[str], None] = lambda _: None,
    acquiring: Callable[[], AbstractContextManager] = nullcontext,
    refresh_metadata: bool = True,
) -> Path | None:
    original = published(config.workspace, post["id"])
    cached = managed_child(job, "media")
    for directory in (cached, original):
        if directory.exists() and completed_artifact(directory, post["id"]):
            mode = read_record(managed_child(directory, "source.json"))["extraction"]["mode"]
            if mode != "captions-only":
                if not offline and refresh_metadata:
                    refresh_published(config, post, directory, conn)
                return directory
    if offline:
        return None
    if next_request(conn) - time.time() > config.pace_seconds + 1:
        raise ProcessingError("request_cooldown", retryable=True)
    # Check the speech tools before any request, but store the download before transcribing it.
    tools = media_tools(config, False)
    progress("media acquisition")
    try:
        with acquiring():
            media = process_one(config, post, "media", tools, conn, destination=cached)
    except ProcessingError as error:
        if error.code == "rate_limited":
            defer_requests(conn, time.time() + RATE_LIMIT_PAUSE)
        raise
    audio = managed_child(media, "audio.wav")
    if audio.is_file():
        cached_speech(config, job, audio, progress)
    return media


def refresh_published(config: Config, post: dict, media: Path, conn: sqlite3.Connection) -> None:
    """Ask once for the publisher's metadata of media that AKB downloaded before recording it."""
    target = managed_child(media, PUBLISHED)
    if target.exists() or (post.get("captions_original") and post.get("creator")):
        return
    if next_request(conn) > time.time():
        return
    try:
        tool, ffmpeg = executable(config.yt_dlp), executable(config.ffmpeg)
    except AKBError:
        return
    stage = managed_child(config.workspace, "staging")
    stage.mkdir(exist_ok=True)
    defer_requests(conn, time.time() + config.pace_seconds)
    with tempfile.TemporaryDirectory(prefix="item-", dir=stage) as folder:
        found = fetch_published(tool, ffmpeg, post["url"], Path(folder))
    defer_requests(conn, time.time() + config.pace_seconds)
    if found:
        save_record(target, found)


def apply_published(conn, post: dict, media: Path, evidence: list, flags: set) -> None:
    """Fill a missing creator, caption and hashtags from the publisher's metadata.

    The stored source keeps them, so search, notes and agents see the same values. Anything the
    source already had, such as an export's caption, takes priority.
    """
    found = published_metadata(managed_child(media, PUBLISHED))
    if not found:
        return
    fields = {}
    if found["caption"] and not any(text.strip() for text in post.get("captions_original", [])):
        fields["captions_original"] = [found["caption"]]
        fields["captions"] = [found["caption"]]
    if found["hashtags"] and not post.get("hashtags"):
        fields["hashtags"] = found["hashtags"]
    if found["creator"] and not post.get("creator"):
        fields["creator"] = found["creator"]
    if not fields:
        return
    post.update(fields)
    if "captions_original" in fields:
        evidence[:0] = caption_evidence(post)
        if DM_GATE.search(found["caption"]):
            flags.add("possible_dm_gate")
    row = conn.execute("SELECT payload FROM sources WHERE id = ?", (post["id"],)).fetchone()
    if row is None:
        return
    stored = json.loads(row["payload"])
    stored.update({key: value for key, value in fields.items() if not stored.get(key)})
    stored.setdefault("provenance", []).append(
        {"origin": "publisher_metadata", "fields": sorted(fields), "acquired_at": now()}
    )
    with conn:
        conn.execute("UPDATE sources SET payload = ? WHERE id = ?", (json_text(stored), post["id"]))


def caption_evidence(post: dict) -> list[Evidence]:
    prefix = "import" if post.get("platform") == "manual" else "caption"
    return [
        Evidence(f"{prefix}-{index}", "caption", text)
        for index, text in enumerate(post["captions_original"], 1)
        if text.strip()
    ]


def cached_speech(config: Config, job: Path, audio: Path, progress: Callable[[str], None]) -> str:
    model_path = config.model or config.workspace / "models" / SMALL_EN.filename
    audio_info, model_info = audio.stat(), model_path.stat()
    signature = fingerprint(
        [
            1,
            str(audio),
            audio_info.st_size,
            audio_info.st_mtime_ns,
            str(model_path),
            model_info.st_size,
            model_info.st_mtime_ns,
            config.model_sha256,
            config.language,
            config.gpu,
            config.ffmpeg,
        ]
    )

    def build() -> dict:
        progress("speech from cached audio")
        model, digest = configured_model(config)
        ffmpeg = check_tool(
            config.ffmpeg, ["-hide_banner", "-h", "filter=whisper"], "Filter whisper"
        )
        with tempfile.TemporaryDirectory(prefix="akb-speech-") as directory:
            raw = transcribe_audio(ffmpeg, audio, Path(directory) / "transcript.txt", config, model)
        return {"raw": raw, "model_sha256": digest, "language": config.language}

    return checkpoint(job, "speech.json", signature, build)["raw"]


def model_text(value: str) -> str:
    return value.encode("utf-8", "replace").decode("utf-8")


def ocr_signature(frame_index: list[dict], config: Config) -> str:
    # This fingerprint remains compatible with OCR checkpoints from earlier versions.
    return fingerprint([1, fingerprint(frame_index), asdict(config.ocr)])


class Timings:
    def __init__(self, job: Path, progress: Callable[[str], None], *, fresh: bool = False):
        self.job = job
        self.fresh = fresh
        self.progress = progress
        self.started = time.perf_counter()
        self.stages: list[dict] = []
        self.provenance: list[dict] = []
        self.client: object = None

    def measure(self, name: str, action: Callable):
        before = time.perf_counter()
        entry = {"stage": name, "status": "ok"}
        try:
            return action()
        except Exception as error:
            entry["status"] = "error"
            if isinstance(error, ProcessingError):
                entry["error"] = error.code
                if error.detail:
                    entry["detail"] = error.detail
            raise
        finally:
            entry["seconds"] = round(time.perf_counter() - before, 4)
            self.stages.append(entry)

    def cached(
        self,
        stage: str,
        name: str,
        signature: str | tuple,
        build: Callable[[], dict],
        *,
        usable: Callable[[dict], bool] | None = None,
    ) -> dict:
        hit = True

        def create():
            nonlocal hit
            hit = False
            self.progress(stage)
            try:
                return build()
            except AKBError:
                # The provider answered and AKB refused the answer, so that request is settled.
                self.settle()
                raise

        try:
            # A fresh run repeats model requests. OCR and speech results stay valid.
            fresh = self.fresh and name not in {"ocr.json", "speech.json"}
            result = self.measure(
                stage,
                lambda: checkpoint(
                    self.job,
                    name,
                    signature,
                    create,
                    fresh=fresh,
                    provenance=self.provenance,
                    usable=usable,
                ),
            )
            if not hit:
                self.settle()
            return result
        finally:
            self.stages[-1]["cache_hit"] = hit

    def settle(self) -> None:
        """Tell a managed client that its answers are on disk, before anything else can fail."""
        settle = getattr(self.client, "settle_saved", None)
        if settle is not None:
            settle()

    def request(self, stage: str, client: Ollama | ProviderRouter, *args, **kwargs) -> dict:
        self.client = client
        op = kwargs.pop("operation", None)
        if op is not None and (
            isinstance(client, ProviderRouter) or getattr(client, "supports_operation", False)
        ):
            kwargs["operation"] = op
        try:
            response = self.measure(stage, lambda: client.chat(*args, **kwargs))
            origin = getattr(client, "last_provenance", None)
            if isinstance(origin, dict) and origin:
                self.provenance.append(dict(origin))
            return response
        finally:
            metrics = getattr(client, "last_metrics", None)
            if isinstance(metrics, dict):
                self.stages[-1].update(metrics)

    def save(self):
        history = managed_child(self.job, "metrics.json")
        previous = derived(history).get("attempts", [])
        previous.append(
            {
                "wall_seconds": round(time.perf_counter() - self.started, 4),
                "stages": self.stages,
            }
        )
        save_record(history, {"attempts": previous[-12:]})


def _check_provider(
    client, model: str, *, vision: bool = False, operation: str = "default"
) -> dict:
    if isinstance(client, ProviderRouter) or getattr(client, "supports_operation", False):
        return client.check(model, vision=vision, operation=operation)
    return client.check(model, vision=vision)


# Earlier versions left these response schemas out of the fingerprint. Their results are accepted
# only while the schema is still the one that they were made with.
EARLIER_SCHEMAS = {
    "9df378be8b581b7424ca49b4eb73cf516740e5c38dfbf311a89872c6fa3c4c3b",  # route
    "500a9e123c63d2ccd15b88cff2c4c47179be20bd5cad6138b5705a5c6b2e163d",  # topic
    "d7bf17d60fc80ea02da88da417874a8bde0d2d5f1f8b959da5a64247167c72f5",  # vision
}


def inference_signatures(
    config: Config, info: dict, build: Callable[[dict], list], schema: dict | None = None
) -> tuple[str, ...]:
    """Fingerprint what shapes an answer, not how AKB reaches the local service.

    Earlier versions included every Ollama setting, so their results are still accepted.
    """
    everything = asdict(config.ollama)
    transport = {"endpoint", "timeout", "retries", "keep_alive"}
    settings = {name: value for name, value in everything.items() if name not in transport}
    if isinstance(info, dict) and not info.get("digest", "external"):
        # Without a digest, only the address tells one local service from another.
        settings["endpoint"] = everything["endpoint"]
    current = build(settings)
    if schema is None:
        return fingerprint(current), fingerprint(build(everything))
    complete = fingerprint([*current, schema])
    if fingerprint(schema) not in EARLIER_SCHEMAS:
        return (complete,)
    return complete, fingerprint(build(everything))


def _provider_cache_key(client, operation: str) -> list:
    if isinstance(client, ProviderRouter) and client.selected_for(operation) != "ollama":
        return [
            client.selected_for(operation),
            client.model_for(operation, vision=operation == "vision"),
        ]
    return []


def classify_caption(config, client, timings, metadata, captions, *, confirmed=False):
    """Decide relevance and sufficiency. A confirmed source only needs the second decision."""
    uncertain = {
        "decision": "uncertain",
        "anchors": [],
        "needs_review": True,
        "visual_needed": False,
    }
    if not captions:
        if confirmed:
            return {
                "decision": "insufficient",
                "anchors": [],
                "needs_review": False,
                "visual_needed": False,
                "rule": "reader_override_captionless",
            }
        return uncertain
    try:
        model = (
            client.model_for("relevance")
            if isinstance(client, ProviderRouter)
            else config.ollama.model
        )
        info = timings.measure(
            "model availability", lambda: _check_provider(client, model, operation="relevance")
        )
        topic = None if confirmed else review_topic(config, client, timings, captions, info)
    except AKBError:
        return {**uncertain, "backend_failed": True}
    relevance = {"subject": topic["subject"], "topic": topic["topic"]} if topic else {}
    if topic and topic["topic"] == UNCLEAR_TOPIC:
        return {**uncertain, **relevance, "rule": "scope_evidence_unclear"}
    if topic and topic["topic"] == OFF_TOPIC:
        # A terse caption can hide its subject, so leave that decision to the reader.
        if topic_decision(topic, captions) == "review":
            return {**uncertain, **relevance}
        return {
            "decision": "irrelevant",
            "anchors": [],
            "visual_needed": False,
            "needs_review": False,
            "rule": "outside_knowledge_scope",
            **relevance,
        }
    lines = [(key, line) for key, text in captions.items() for line in text.splitlines()]
    gate = next(((key, line) for key, line in lines if gated(line) and not polluted(line)), None)
    labeled = [
        (key, line)
        for key, line in lines
        if BULLET.match(line) and LABELED.match(BULLET.sub("", line)) and not polluted(line)
    ]
    # Relevance is already settled. A written glossary is inspectable without the video.
    if len(labeled) >= 3:
        return {
            "decision": "resource_unavailable" if gate else "sufficient",
            "anchors": [{"evidence_id": labeled[0][0], "quote": labeled[0][1]}],
            "visual_needed": False,
            "needs_review": False,
            "rule": "labeled_caption_list",
            **relevance,
        }
    try:
        route = timings.cached(
            "caption review",
            "route.json",
            inference_signatures(
                config,
                info,
                lambda settings: [
                    SCHEMA_VERSION,
                    ROUTE_PROMPT,
                    metadata,
                    captions,
                    settings,
                    info,
                    *_provider_cache_key(client, "relevance"),
                ],
                ROUTE_SCHEMA,
            ),
            lambda: routing_result(
                timings.request(
                    "routing inference",
                    client,
                    ROUTE_PROMPT,
                    {"metadata": metadata, "caption_evidence": captions},
                    ROUTE_SCHEMA,
                    output_tokens=448,
                    operation="relevance",
                ),
                captions,
            ),
        )
    except AKBError:
        return {**uncertain, **relevance, "backend_failed": True}
    if "irrelevant" in (route["decision"], route.get("proposed")) and not confirmed:
        # The two checks disagree. Neither publish nor retrieve media on that basis.
        return {**uncertain, **relevance}
    if route["decision"] == "uncertain" and gate:
        route = {
            "decision": "resource_unavailable",
            "anchors": [{"evidence_id": gate[0], "quote": gate[1]}],
            "visual_needed": False,
            "needs_review": False,
            "rule": "gated_resource",
        }
    if confirmed and route["decision"] in {"uncertain", "irrelevant"}:
        # The reader settled relevance. Use the text at hand and never retrieve media on a guess.
        route = {
            "decision": "sufficient",
            "anchors": [],
            "visual_needed": False,
            "needs_review": False,
            "rule": "reader_override",
        }
    return {**route, **relevance}


def topic_decision(topic: dict, captions: dict[str, str]) -> str:
    if topic["topic"] == UNCLEAR_TOPIC:
        return "review"
    if topic["topic"] != OFF_TOPIC:
        return "relevant"
    words = re.findall(r"(?<![#@\w])[^\W\d_]{2,}", " ".join(captions.values()))
    return "irrelevant" if len(words) >= 12 else "review"


def review_topic(
    config,
    client,
    timings,
    captions,
    info,
    *,
    operation: str = "relevance",
    name: str = "topic.json",
):
    schema = topic_schema(config.intelligence.scope)
    payload = {"knowledge_scope": list(config.intelligence.scope), "caption_evidence": captions}

    def build():
        if timings is None:
            if isinstance(client, ProviderRouter) or getattr(client, "supports_operation", False):
                response = client.chat(
                    TOPIC_PROMPT, payload, schema, output_tokens=192, operation=operation
                )
            else:
                response = client.chat(TOPIC_PROMPT, payload, schema, output_tokens=192)
            validate(response, schema)
            return response
        response = timings.request(
            "relevance inference",
            client,
            TOPIC_PROMPT,
            payload,
            schema,
            output_tokens=192,
            operation=operation,
        )
        validate(response, schema)
        return response

    if timings is None:
        return build()
    return timings.cached(
        "relevance review",
        name,
        inference_signatures(
            config,
            info,
            lambda settings: [
                SCHEMA_VERSION,
                TOPIC_PROMPT,
                payload,
                settings,
                info,
                *_provider_cache_key(client, operation),
            ],
            # The payload already has the topics that fill this schema.
            topic_schema(()),
        ),
        build,
    )


def release_models(client, config):
    if config.ollama.keep_alive != "0" and cancellation_check.get() is None:
        for model in client.checked:
            client.unload(model)


def collect_media(
    conn,
    config,
    post,
    timings,
    client,
    route,
    flags,
    *,
    offline,
    acquiring=nullcontext,
    for_evidence=False,
    refresh_metadata=True,
):
    """Obtain the media of a video. for_evidence asks for it before relevance is known."""
    job = timings.job
    reusable = any(
        path.is_dir()
        for path in (managed_child(job, "media"), published(config.workspace, post["id"]))
    )
    need_media = for_evidence or route["decision"] == "insufficient"
    if route["decision"] == "irrelevant" or not (need_media or reusable):
        return None
    if not supported_video(post):
        if need_media:
            flags.add(
                "source_identity_unresolved"
                if not post.get("identity_resolved", True)
                else "media_type_unsupported"
            )
        return None

    def fetch():
        if need_media and not offline and not reusable and config.gpu:
            release_models(client, config)
        return obtain_media(
            config,
            post,
            job,
            conn,
            offline=offline or not need_media,
            progress=timings.progress,
            acquiring=acquiring,
            refresh_metadata=refresh_metadata,
        )

    try:
        media = timings.measure("media evidence", fetch)
    except ProcessingError as error:
        if error.code not in {"access_unavailable", "download_auth_required", "video_missing"}:
            raise
        flags.add(error.code)
        media = None
    if media is None and need_media:
        flags.add("media_evidence_unavailable")
        if offline and not reusable:
            # Recorded so that a later run with permission can supply the evidence.
            flags.add("media_download_not_permitted")
    return media


def classify_media(config, client, timings, evidence, observe=None):
    """Decide relevance from a video whose caption is missing or does not say enough.

    The topic check is the one that captions get. Acquiring the video made nothing relevant.
    Speech and on-screen text come first. observe describes frames when those stay unclear.
    """
    result = media_topic(config, client, timings, evidence, {})
    if result["decision"] != "uncertain" or result.get("backend_failed") or observe is None:
        return result
    seen = {f"visual-{n}": item["text"] for n, item in enumerate(observe(), 1)}
    return media_topic(config, client, timings, evidence, seen) if seen else result


def media_topic(config, client, timings, evidence, seen):
    # Each question keeps its own answer, so an interrupted run repeats none of them.
    captioned = any(item.kind == "caption" for item in evidence)
    name = "visual-topic.json" if seen else "media-topic.json" if captioned else "topic.json"
    found, _ = text_payload([item for item in evidence if item.kind != "caption"], 4500)
    found = {key: model_text(value) for key, value in {**found, **seen}.items()}
    undecided = {
        "decision": "uncertain",
        "anchors": [],
        "needs_review": True,
        "visual_needed": False,
        "rule": "media_evidence_unclear",
    }
    if not found:
        return {**undecided, "rule": "media_evidence_empty"}
    try:
        model = (
            client.model_for("relevance")
            if isinstance(client, ProviderRouter)
            else config.ollama.model
        )
        info = timings.measure(
            "model availability", lambda: _check_provider(client, model, operation="relevance")
        )
        topic = review_topic(config, client, timings, found, info, name=name)
    except AKBError:
        return {**undecided, "backend_failed": True}
    relevance = {"subject": topic["subject"], "topic": topic["topic"]}
    outcome = topic_decision(topic, found)
    if outcome == "relevant":
        # Everything this source teaches is in its media, which is already at hand.
        return {
            "decision": "insufficient",
            "anchors": [],
            "needs_review": False,
            "visual_needed": False,
            "rule": "media_evidence_relevant",
            **relevance,
        }
    if outcome == "review":
        return {**undecided, **relevance}
    return {
        "decision": "irrelevant",
        "anchors": [],
        "needs_review": False,
        "visual_needed": False,
        "rule": "media_evidence_outside_scope",
        **relevance,
    }


def transcript_outdated(config: Config, media: Path) -> bool:
    """Compare a stored transcript with the speech settings that it was made with."""
    made = read_record(managed_child(media, "source.json"))["extraction"]
    model = config.model_sha256
    if model is None and configured_model_path(config).name == SMALL_EN.filename:
        model = SMALL_EN.sha256
    return any(
        name in made and wanted is not None and made[name] != wanted
        for name, wanted in (("language", config.language), ("model_sha256", model))
    )


def media_evidence(config, client, timings, media, evidence, flags, stored=None):
    removed = removed_media(media)
    transcript_path = managed_child(media, "transcript.txt")
    audio = managed_child(media, "audio.wav")
    transcript = None
    if transcript_path.is_file():
        transcript = timings.measure(
            "read cached transcript", lambda: transcript_path.read_bytes().decode("utf-8")
        )
    if audio.is_file() and (transcript is None or transcript_outdated(config, media)):
        try:
            if config.gpu:
                release_models(client, config)
            transcript = timings.measure(
                "Whisper", lambda: cached_speech(config, timings.job, audio, timings.progress)
            )
        except (AKBError, OSError):
            flags.add("speech_backend_unavailable")
    elif transcript is not None:
        pass
    elif "audio" in removed and stored:
        transcript = stored["transcript_raw"]
    else:
        flags.add("audio_unavailable")
    if transcript is not None:
        evidence.extend(speech_evidence(transcript))
    if "frames" in removed:
        # The preserved evidence still holds the recognized text after a cleanup.
        if not stored:
            flags.add("frames_unavailable")
            return transcript, [], [], None
        if stored["ocr"]:
            evidence.extend(ocr_evidence(stored["ocr"]["frames"]))
        return transcript, [], stored["frames"], stored["ocr"]
    return transcript, *frame_evidence(config, client, timings, frames_from(media), evidence, flags)


def frame_evidence(config, client, timings, found, evidence, flags):
    frames, index = timings.measure("frame hashing and deduplication", lambda: unique_frames(found))
    ocr_frames = sample(frames, config.ocr.max_frames)
    result = None
    if config.ocr.enabled and ocr_frames:

        def ocr():
            if config.ocr.device != "cpu":
                release_models(client, config)
            return recognize(config.ocr, ocr_frames)

        try:
            result = timings.cached("OCR", "ocr.json", ocr_signature(index, config), ocr)
            if len(ocr_frames) < len(frames):
                flags.add("ocr_frame_sample_limited")
            for frame in result["frames"]:
                if frame.get("error"):
                    flags.add("ocr_frame_failed")
                if frame["device"] != config.ocr.device:
                    flags.add("ocr_cpu_fallback")
            evidence.extend(ocr_evidence(result["frames"]))
        except AKBError:
            flags.add("ocr_backend_unavailable")
    elif not config.ocr.enabled:
        flags.add("ocr_disabled")
    return frames, index, result


def picture_changes(config, frames, index) -> dict[str, float] | None:
    """Score how much each sampled video frame differs from the previous one."""
    if not frames or not all(frame.id.startswith("frame-") for frame in frames):
        return None
    try:
        ffmpeg = executable(config.ffmpeg)
    except AKBError:
        return None
    scores = scene_changes(ffmpeg, frames[0].path.parent, len(index))
    return None if scores is None else {item["id"]: s for item, s in zip(index, scores)}


def stored_observation(client, stored: dict) -> bool:
    """Whether a saved vision answer is well formed and came from the configured provider.

    A local fallback for that provider also counts. Answers saved without an origin are from
    versions that did not record one, and their fingerprint already names the provider.
    """
    try:
        validate(stored["data"], VISION_SCHEMA)
    except AKBError:
        return False
    origins = stored.get("provenance")
    if not origins or not hasattr(client, "selected_for"):
        return True
    selected = client.selected_for("vision")
    return isinstance(origins, list) and all(
        isinstance(origin, dict)
        and selected in (origin.get("provider"), origin.get("fallback_from"))
        for origin in origins
    )


def observation_source(origins: list[dict], info: dict, model: str) -> dict:
    """Name the provider and model that answered. The configured route can differ from both."""
    if origins:
        provider, answered = origins[-1].get("provider"), origins[-1].get("model")
    elif info.get("locality") == "external":
        # An answer saved without its origin. The provider is known, its model is not.
        provider, answered = info.get("provider"), None
    else:
        provider, answered = "ollama", model
    # Only a local model has a digest, and it belongs to the model that was checked.
    local = provider == "ollama" and answered == info.get("name")
    return {
        "provider": provider,
        "model": answered or None,
        "model_digest": info.get("digest") if local else None,
    }


def observe_frames(config, client, timings, frames, index, ocr, flags, *, changes=None):
    model = (
        client.model_for("vision", vision=True)
        if isinstance(client, ProviderRouter)
        else (config.ollama.vision_model or config.ollama.model)
    )
    observations = []
    try:
        # A managed queue client passes the local model name here even for another provider. The
        # name is part of the fingerprints of saved answers, so it stays as it is.
        info = _check_provider(client, model, vision=True, operation="vision")
    except AKBError:
        flags.add("vision_backend_unavailable")
        return observations
    chosen = timings.measure(
        "vision frame selection",
        lambda: technical_frames(
            frames,
            (ocr or {}).get("frames", []),
            config.intelligence.vision_frames,
            changes,
        ),
    )
    for frame in chosen:

        def observe():
            result = timings.request(
                "vision inference",
                client,
                VISION_PROMPT,
                {"frame_id": frame.id, "seconds": frame.seconds},
                VISION_SCHEMA,
                image=frame.path,
                output_tokens=600,
                operation="vision",
            )
            validate(result, VISION_SCHEMA)
            return result

        earlier = len(timings.provenance)
        try:
            observed = timings.cached(
                "visual evidence",
                f"vision-{frame.id}.json",
                inference_signatures(
                    config,
                    info,
                    lambda settings: [
                        SCHEMA_VERSION,
                        VISION_PROMPT,
                        index,
                        info,
                        settings,
                        *_provider_cache_key(client, "vision"),
                    ],
                    VISION_SCHEMA,
                ),
                observe,
                usable=lambda stored: stored_observation(client, stored),
            )
        except (AKBError, OSError):
            flags.add("vision_frame_failed")
            break
        source = observation_source(timings.provenance[earlier:], info, model)
        for text in observed["observations"]:
            if polluted(text) or re.search(
                r"https?://|www\.|\x60{3}|^\s*(?:click|run|set|use|install|open|press|type)\b"
                r"|\b(?:clothing|shirt|furniture|background scenery|wearing)\b",
                text,
                re.I,
            ):
                continue
            observations.append(
                {
                    "frame_id": frame.id,
                    "seconds": frame.seconds,
                    "text": text,
                    **source,
                    "review": "unverified_visual_observation",
                }
            )
    if observations:
        flags.add("visual_observations_need_review")
    return observations


def preserve_raw(job, post, evidence, transcript, media_relative, index, ocr):
    raw = {
        "schema_version": SCHEMA_VERSION,
        "source_id": post["id"],
        "source_url": post["url"],
        "captions_original": post["captions_original"],
        "captions_normalized": post["captions"],
        "transcript_raw": transcript,
        "media_artifact": media_relative,
        "text": [item.record() for item in evidence],
        "frames": index,
        "ocr": ocr,
    }
    path = managed_child(job, "evidence.json")
    if path.exists() and derived(path) != raw:
        path = managed_child(job, f"evidence-{fingerprint(raw)[:24]}.json")
    if derived(path) != raw:
        save_record(path, raw)
    return path.name


def synthesis(config, client, timings, metadata, evidence, flags, *, stage="synthesis"):
    settings = config.intelligence
    categories_allowed = list(dict.fromkeys([*settings.categories, "other"]))
    category = {"type": "string", "enum": categories_allowed}
    schema = {
        **SYNTHESIS_SCHEMA,
        "properties": {**SYNTHESIS_SCHEMA["properties"], "category": category},
    }
    grounded_schema = {
        **KNOWLEDGE_SCHEMA,
        "properties": {**KNOWLEDGE_SCHEMA["properties"], "category": category},
    }
    available = max(256, (config.ollama.context - config.ollama.output_tokens) * 2)
    chunks = synthesis_chunks(
        evidence, min(settings.evidence_chars, available * 3), min(settings.chunk_chars, available)
    )
    if chunks.limited:
        flags.add("text_evidence_budget_limited")
    if chunks.line_divided:
        flags.add("long_line_divided")
    original = {entry.id: entry.raw for entry in evidence}
    knowledge = {key: [] for key in KNOWLEDGE_SCHEMA["properties"] if key != "category"}
    knowledge["category"] = "other"
    knowledge["screen_text"] = []
    knowledge["title"] = ""
    categories = Counter()
    vocabulary = " ".join(entry.normalized for entry in evidence)
    for index, (chunk, spans) in enumerate(zip(chunks.texts, chunks.spans, strict=True), 1):
        chunk = {name: model_text(value) for name, value in chunk.items()}

        def draft():
            response = timings.request(
                "synthesis inference",
                client,
                EXTRACT_PROMPT,
                {"metadata": metadata, "text_evidence": chunk},
                schema,
                operation="synthesis",
            )
            validate(response, schema)
            return response

        try:
            synth_model = (
                client.model_for("synthesis")
                if isinstance(client, ProviderRouter)
                else config.ollama.model
            )
            info = _check_provider(client, synth_model, operation="synthesis")

            def parts(settings):
                return [
                    SCHEMA_VERSION,
                    EXTRACT_PROMPT,
                    schema,
                    metadata,
                    chunk,
                    settings,
                    info,
                    *_provider_cache_key(client, "synthesis"),
                ]

            result = timings.cached(
                f"synthesis chunk {index}",
                f"{stage}-{index}.json",
                inference_signatures(config, info, parts),
                draft,
            )
            title = result["title"]
            result = {key: value for key, value in result.items() if key != "title"}
            grounded, rejected = ground(result, chunk, original, spans, schema=grounded_schema)
        except AKBError:
            flags.add("synthesis_retry_required")
            break
        flags.update(rejected)
        if not knowledge["title"] and not polluted(title) and grounded_title(title, vocabulary):
            knowledge["title"] = title.strip()
        categories[grounded["category"]] += 1
        for key, values in grounded.items():
            if key != "category":
                knowledge[key].extend(values)
    if categories:
        knowledge["category"] = categories.most_common(1)[0][0]
    knowledge["missing"] = list(dict.fromkeys(knowledge["missing"]))
    deduplicate(knowledge)
    # Burned-in subtitles repeat the transcript and caption in short fragments.
    spoken = plain_words(
        " ".join(entry.normalized for entry in evidence if entry.kind in {"caption", "transcript"})
    )
    labels: dict[str, dict] = {}
    for item in knowledge["screen_text"]:
        words = plain_words(item["display"])
        if words.strip() and words not in spoken:
            labels.setdefault(words, item)
    knowledge["screen_text"] = list(labels.values())
    return knowledge


TAG_TEXT = re.compile(r"[^a-z0-9]+")
WEB_ADDRESS = re.compile(r"https?://\S+|\bwww\.\S+", re.I)


def topic_tags(values: list[str]) -> list[str]:
    """Make short Obsidian tags, such as ui-ux-design, from a topic and proposed labels."""
    tags: list[str] = []
    for value in values:
        plain = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
        tag = TAG_TEXT.sub("-", plain.casefold()).strip("-")[:40].strip("-")
        if len(tag) >= 2 and not tag.isdigit() and tag != "none-of-these" and tag not in tags:
            tags.append(tag)
    return tags[:6]


def insight(config, client, timings, metadata, evidence, observations, flags):
    """Write AKB's own account of what a source teaches, naming the evidence behind each part.

    The extractive record keeps the exact quotes. A statement here needs supporting evidence
    keys, not verbatim wording. One without valid keys is kept only as AKB's own suggestion.
    """
    available = max(256, (config.ollama.context - config.ollama.output_tokens) * 2)
    texts, limited = text_payload(evidence, min(config.intelligence.evidence_chars, available))
    texts = {name: model_text(value) for name, value in texts.items()}
    frames = {f"visual-{n}": item for n, item in enumerate(observations, 1)}
    visual = {key: f"{item['seconds']:g}s: {item['text']}" for key, item in frames.items()}
    if not texts and not visual:
        return None
    allowed = getattr(client, "optional_request_allowed", None)
    if allowed is not None and not allowed("synthesis"):
        # The owner's request budget covers the required steps. Synthesis waits for a new one.
        flags.add("insight_budget_exhausted")
        return None
    payload = {"metadata": metadata, "text_evidence": texts, "visual_observations": visual}

    def draft():
        response = timings.request(
            "insight inference",
            client,
            INSIGHT_PROMPT,
            payload,
            INSIGHT_SCHEMA,
            operation="synthesis",
        )
        validate(response, INSIGHT_SCHEMA)
        return response

    try:
        model = (
            client.model_for("synthesis")
            if isinstance(client, ProviderRouter)
            else config.ollama.model
        )
        info = _check_provider(client, model, operation="synthesis")

        def parts(settings):
            return [
                SCHEMA_VERSION,
                INSIGHT_PROMPT,
                INSIGHT_SCHEMA,
                payload,
                settings,
                info,
                *_provider_cache_key(client, "synthesis"),
            ]

        result = timings.cached(
            "knowledge synthesis",
            "insight.json",
            inference_signatures(config, info, parts),
            draft,
        )
    except AKBError:
        flags.add("insight_unavailable")
        return None
    known = " ".join([*texts.values(), *visual.values()]).casefold()

    def clean(text: str) -> str | None:
        text = " ".join(text.split())
        invented = any(address.casefold() not in known for address in WEB_ADDRESS.findall(text))
        return None if not text or invented or polluted(text) else text

    known_keys = [*texts, *frames]

    def named(cited: str) -> list[str]:
        """Find the evidence keys in one citation, such as text_evidence.caption-1: 'quote'."""
        if cited in texts or cited in frames:
            return [cited]
        return [
            key for key in known_keys if re.search(rf"(?<![\w-]){re.escape(key)}(?![\w-])", cited)
        ]

    def cite(item: dict) -> dict | None:
        text = clean(item["text"])
        if text is None:
            return None
        keys = list(dict.fromkeys(key for cited in item["evidence"] for key in named(cited)))
        if not shares_subject(text, " ".join(texts.get(key) or visual[key] for key in keys)):
            keys = []
        entry = {"text": text, "evidence": keys, "basis": "source" if keys else "inferred"}
        if seen := [frames[key] for key in keys if key in frames]:
            entry["frames"] = [{"frame_id": f["frame_id"], "seconds": f["seconds"]} for f in seen]
            entry["verification"] = "visual_needs_review"
        return entry

    supported: dict[str, list[dict]] = {}
    suggestions = [
        {"text": text, "evidence": [], "basis": "inferred"}
        for item in result["suggestions"]
        if (text := clean(item["text"]))
    ]
    for field in ("takeaways", "applications"):
        entries = [entry for item in result[field] if (entry := cite(item))]
        supported[field] = [entry for entry in entries if entry["basis"] == "source"]
        # A statement without valid evidence is AKB's own idea, so it is shown as one.
        suggestions.extend(entry for entry in entries if entry["basis"] == "inferred")
    title = clean(result["title"]) or ""
    written = {
        "title": title if valid_title(title, minimum=2) and len(title.split()) <= 12 else "",
        "overview": cite(result["overview"]),
        **supported,
        "suggestions": suggestions[:5],
        "tags": topic_tags(result["tags"]),
    }
    if not any(written[key] for key in written if key != "tags"):
        return None
    # The quotes cover all the text. The synthesis saw only what fitted in one request.
    return {**written, "evidence_limited": True} if limited else written


NUMBERED = re.compile(r"^\s*(\d{1,2})[.)]\s+(\S.*)$")
MIN_NUMBERED = 5


def numbered_screen_list(evidence) -> list[dict]:
    """Return a numbered list that the video shows, or nothing.

    Loose interface text never qualifies. The numbers have to run from 1 without a gap, and two
    frames have to show each item in the same words, so that one misread line cannot become one.
    """
    seen: dict[int, dict[str, list]] = {}
    for item in evidence:
        match = NUMBERED.match(item.raw) if item.kind == "ocr" else None
        if match is None:
            continue
        text = match[2]
        if (
            not re.search(r"[^\W\d_]{3}", text)
            or re.search(r"\d[.)]\s*$", text)
            or CODE.search(text)
            or gated(item.raw)
            or polluted(item.raw)
        ):
            continue
        seen.setdefault(int(match[1]), {}).setdefault(plain_words(text), []).append(item)
    result = []
    for number in range(1, len(seen) + 1):
        readings = seen.get(number, {}).values()
        shown = max(readings, key=lambda found: len({i.frame_id for i in found}), default=[])
        if len({item.frame_id for item in shown}) < 2:
            break
        first = shown[0]
        result.append(
            {
                "evidence_id": first.id,
                "offset": 0,
                "length": len(first.raw),
                "quote": first.raw,
                "display": display_text(first.raw),
                "scope": "source",
            }
        )
    distinct = {plain_words(NUMBERED.match(item["quote"])[2]) for item in result}
    return result if len(distinct) >= MIN_NUMBERED else []


def complete_knowledge(knowledge, evidence, candidates, flags):
    def artifact(item):
        ref = item["references"][0]
        return {
            **ref,
            "quote": item["text"],
            "display": display_text(item["text"]),
            "scope": "source",
        }

    knowledge["resources"] = merge_resources(
        candidate_resources(evidence, candidates, polluted), knowledge["resources"]
    )
    glossary = [
        artifact(item)
        for item in candidates
        if item["kind"] == "list_item"
        and item["status"] == "confirmed_source"
        and not gated(item["text"])
    ]
    if len(glossary) < 3:
        glossary = numbered_screen_list(evidence)
    knowledge["technical_list"] = glossary if len(glossary) >= 3 else []
    if knowledge["technical_list"]:
        listed = [match_key(item["display"]).casefold() for item in glossary]
        for field in ("summary", "recommendations", "concepts", "claims"):
            knowledge[field] = [
                item
                for item in knowledge[field]
                if not any(match_key(item["display"]).casefold() in line for line in listed)
            ]
    for kind, field in (("code", "code"), ("prompt", "prompts")):
        knowledge[field] = [
            artifact(item)
            for item in candidates
            if item["kind"] == kind and item["status"] == "confirmed_source"
        ]
    if any(item["availability"] != "visible_link" for item in knowledge["resources"]):
        knowledge["missing"].append("resource_url")
    if (
        any(
            item["name"] == "prompt" and item["availability"] != "visible_link"
            for item in knowledge["resources"]
        )
        and not knowledge["prompts"]
    ):
        knowledge["missing"].append("prompt")
    knowledge["missing"] = list(dict.fromkeys(knowledge["missing"]))
    if any(item["kind"] == "code" and item["status"] == "review_required" for item in candidates):
        flags.add("code_candidates_need_review")
    # Screen text alone needs several full sentences, as in a slide deck.
    slides = [item for item in knowledge["screen_text"] if screen_sentence(item["display"])]
    if len(slides) >= 3:
        return True
    return any(
        knowledge[key]
        for key in ("summary", "recommendations", "claims", "technical_list", "code", "prompts")
    ) or any(item["availability"] == "visible_link" for item in knowledge["resources"])


def run_source(
    conn: sqlite3.Connection,
    config: Config,
    post: dict,
    client: Ollama,
    *,
    offline: bool,
    progress: Callable[[str], None],
    reprocess: bool = False,
    fresh: bool = False,
    fence: Callable[[], None] | None = None,
    acquiring: Callable[[], AbstractContextManager] = nullcontext,
    scoped_download: bool = False,
) -> dict:
    key = post["id"]
    if not SOURCE_ID.fullmatch(key) or expected_key(post) != key:
        raise AKBError("An imported source has an inconsistent ID.")
    decision = decision_for(conn, key)
    if decision and decision["decision"] == "irrelevant":
        raise AKBError("This source is marked irrelevant. Change or clear that decision first.")
    previous = None
    reassessed = assessment(conn, key)
    job = job_path(config, key)
    final = managed_child(job, "knowledge.json")
    if final.exists():
        previous = read_record(final)
        if previous.get("source_id") != key or previous.get("schema_version") not in (
            1,
            SCHEMA_VERSION,
        ):
            raise AKBError("Existing knowledge does not match this source or schema.")
        newly_relevant = (
            decision["decision"] if decision else reassessed.get("reassessed")
        ) == "relevant" and previous.get("status") == "irrelevant"
        if not (reprocess or newly_relevant or previous.get("extraction") == "import"):
            return previous
    else:
        previous = derived(managed_child(job, "review.json")) or None
    job.mkdir(parents=True, exist_ok=True)
    timings = Timings(job, progress, fresh=fresh)
    try:
        return extract_source(
            conn,
            config,
            post,
            client,
            timings,
            offline=offline,
            override=decision,
            prior=previous,
            reassessed=reassessed,
            fence=fence,
            acquiring=acquiring,
            scoped_download=scoped_download,
        )
    finally:
        timings.save()


def extract_source(
    conn,
    config,
    post,
    client,
    timings,
    *,
    offline,
    override=None,
    prior=None,
    reassessed=None,
    fence: Callable[[], None] | None = None,
    acquiring: Callable[[], AbstractContextManager] = nullcontext,
    scoped_download: bool = False,
):
    platform = source_platform(post)
    manual = platform == "manual"
    confirmed = override is not None and override["decision"] == "relevant"
    reassessed = reassessed or {}
    scope = relevance_scope_fingerprint(config)
    previously_classified = (
        not override
        and reassessed.get("reassessed") == "relevant"
        and reassessed.get("assessment_scope") == scope
    )
    # The same question was asked about this caption before, and only the video can add to it.
    already_unclear = (
        not override
        and reassessed.get("reassessed") == "review"
        and reassessed.get("assessment_scope") == scope
        and supported_video(post)
        and not offline
    )
    evidence = caption_evidence(post)
    metadata = {
        "kind": post["kind"],
        "hashtags": post["hashtags"][:20],
        "knowledge_scope": config.intelligence.scope,
    }
    captions, _ = text_payload(evidence, 4500)
    attached_images = post.get("attached_images") or []
    if manual:
        # Importing something by hand already states that it is relevant.
        route = {**IMPORTED_ROUTE, "visual_needed": post["kind"] == "image"}
    elif attached_images and (confirmed or not captions):
        route = {
            **IMPORTED_ROUTE,
            "visual_needed": True,
            "rule": "user_supplied_images",
        }
    elif already_unclear and captions:
        route = {
            "decision": "uncertain",
            "anchors": [],
            "needs_review": True,
            "visual_needed": False,
            "rule": "earlier_assessment_unclear",
        }
    else:
        route = classify_caption(
            config,
            client,
            timings,
            metadata,
            {k: model_text(v) for k, v in captions.items()},
            confirmed=confirmed or previously_classified,
        )
    flags = set(post.get("follow_up", []))
    # A caption that is missing, short or vague leaves relevance open. The video can answer it.
    # Only a permitted download reaches the video, and nothing here marks the source relevant.
    undecided = (
        not manual
        and not attached_images
        and route["decision"] == "uncertain"
        and not route.get("backend_failed")
        and platform in {"instagram", "tiktok"}
        and post.get("kind") in {"reel", "video", "short_unresolved"}
    )
    if route["needs_review"] and not undecided:
        flags.add("caption_routing_unconfirmed")
    if route.get("backend_failed"):
        flags.add("routing_backend_failed")
    media = None
    transcript, frames, index, ocr = (None, [], [], None)
    observations: list[dict] = []
    looked = False
    changes = None

    def acquire(*, for_evidence: bool) -> Path | None:
        return collect_media(
            conn,
            config,
            post,
            timings,
            client,
            route,
            flags,
            offline=offline,
            acquiring=acquiring,
            for_evidence=for_evidence,
            refresh_metadata=not scoped_download,
        )

    def read_media(folder: Path):
        apply_published(conn, post, folder, evidence, flags)
        metadata["hashtags"] = post["hashtags"][:20]
        earlier = managed_child(timings.job, prior["evidence"]) if prior else None
        stored = None
        if earlier is not None and earlier.is_file():
            # Earlier evidence replaces only the media that a cleanup removed.
            stored = read_record(earlier) if removed_media(folder) else None
        return media_evidence(config, client, timings, folder, evidence, flags, stored)

    def look() -> list[dict]:
        """Describe the most useful frames. Later steps reuse the answer."""
        nonlocal looked, changes, observations
        if not looked:
            looked = True
            if len(frames) > 1 and not manual:
                changes = picture_changes(config, frames, index)
            observations = observe_frames(
                config, client, timings, frames, index, ocr, flags, changes=changes
            )
        return observations

    def keep_evidence():
        name = preserve_raw(
            timings.job,
            post,
            evidence,
            transcript,
            media.relative_to(config.workspace).as_posix() if media else None,
            index,
            ocr,
        )
        found = timings.measure(
            "candidate preservation", lambda: extract_candidates(evidence, polluted)
        )
        save_record(
            managed_child(timings.job, "candidates.json"),
            {"schema_version": SCHEMA_VERSION, "items": found},
        )
        return name, found

    if fence is not None:
        fence()
    if manual and post["kind"] == "image":
        picture = Frame("image-1", 0.0, managed_file(config.workspace, post["file"]["path"]))
        frames, index, ocr = frame_evidence(config, client, timings, [picture], evidence, flags)
    elif attached_images:
        pictures = [
            Frame(
                f"image-{item['ordinal']}",
                float(item["ordinal"]),
                managed_file(config.workspace, item["relative_path"]),
            )
            for item in sorted(attached_images, key=lambda x: x["ordinal"])
        ]
        frames, index, ocr = frame_evidence(config, client, timings, pictures, evidence, flags)
    elif not manual:
        media = acquire(for_evidence=undecided or scoped_download)
    if media is not None:
        transcript, frames, index, ocr = read_media(media)
        if undecided:
            if fence is not None:
                fence()
            permitted = getattr(client, "optional_request_allowed", None)
            visible = (
                config.intelligence.vision
                and bool(frames)
                and (permitted is None or permitted("vision"))
            )
            route = classify_media(
                config, client, timings, evidence, observe=look if visible else None
            )
            if route.get("backend_failed"):
                flags.add("routing_backend_failed")
            elif route["needs_review"]:
                flags.add("media_relevance_unconfirmed")
    elif undecided:
        flags.add("caption_routing_unconfirmed" if captions else "caption_missing")
    path, candidates = keep_evidence()
    decision = route["decision"]
    visuals = []
    knowledge = {key: [] for key in KNOWLEDGE_SCHEMA["properties"] if key != "category"}
    knowledge["category"] = "other"
    status = "irrelevant" if decision == "irrelevant" else "needs_review"
    if decision not in {"uncertain", "irrelevant"}:
        if fence is not None:
            fence()

        def look_if_useful():
            nonlocal changes
            if changes is None and not manual and len(frames) > 1:
                if config.intelligence.vision or config.visual_references:
                    changes = picture_changes(config, frames, index)
            if (
                config.intelligence.vision
                and frames
                and (
                    route["visual_needed"]
                    or (decision == "insufficient" and not ocr)
                    or visual_added_value((ocr or {}).get("frames", []), post["captions"])
                )
            ):
                look()

        look_if_useful()
        if index and not frames and prior is not None:
            # Cleaned frames cannot be inspected again, so earlier observations still apply.
            observations = attributed(prior)
            visuals = prior.get("visual_references", [])
            flags.update(f for f in prior["review_flags"] if f.startswith(("ocr_", "visual_")))
        if fence is not None:
            fence()
        knowledge = synthesis(config, client, timings, metadata, evidence, flags)
        meaningful = complete_knowledge(knowledge, evidence, candidates, flags)
        if (
            decision == "sufficient"
            and not meaningful
            and media is None
            and not manual
            and not attached_images
            and supported_video(post)
            and "synthesis_retry_required" not in flags
        ):
            # The caption was called sufficient, but no quote from it teaches anything. Such a
            # caption announces what the video shows, so the video is the evidence.
            route = {
                **route,
                "decision": "insufficient",
                "rule": "caption_without_grounded_detail",
            }
            decision = "insufficient"
            if fence is not None:
                fence()
            media = acquire(for_evidence=False)
            if media is not None:
                transcript, frames, index, ocr = read_media(media)
                path, candidates = keep_evidence()
                look_if_useful()
                if fence is not None:
                    fence()
                # A separate name keeps both answers, so a later run repeats neither request.
                knowledge = synthesis(
                    config, client, timings, metadata, evidence, flags, stage="media-synthesis"
                )
                meaningful = complete_knowledge(knowledge, evidence, candidates, flags)
        # The account of a source rests on extracted evidence. It never replaces it, so its
        # takeaways do not make a source complete, and a bare announcement gets none.
        grounds = meaningful or media is not None or manual or bool(attached_images)
        if grounds and "synthesis_retry_required" not in flags:
            written = insight(config, client, timings, metadata, evidence, observations, flags)
            if written is not None:
                knowledge["synthesis"] = written
        if (
            decision == "resource_unavailable"
            and not meaningful
            and "synthesis_retry_required" not in flags
        ):
            flags.add("referenced_resource_unavailable")
        unread = "ocr_backend_unavailable" in flags and not (evidence or observations)
        if "synthesis_retry_required" in flags or unread:
            # An image that no step could read holds no knowledge yet.
            status = "incomplete"
        elif manual or (meaningful and (decision != "insufficient" or media is not None)):
            status = "complete"
            if frames and not manual:
                visuals = timings.measure(
                    "visual reference selection",
                    lambda: keep_visuals(
                        config, post, frames, index, ocr, evidence, observations, changes=changes
                    ),
                )
        else:
            flags.add("no_sufficient_grounded_knowledge")
            knowledge["missing"] = list(dict.fromkeys([*knowledge["missing"], "context"]))
            status = "incomplete"
    elif decision == "uncertain":
        # An unanswered model request is an outage, not a judgment for the reader to review.
        if route.get("backend_failed"):
            status = "incomplete"
        knowledge["resources"] = candidate_resources(evidence, candidates, polluted)
        if any(item["availability"] != "visible_link" for item in knowledge["resources"]):
            knowledge["missing"] = ["resource_url"]
    record = assemble(
        post,
        knowledge,
        route=route,
        status=status,
        flags=flags,
        evidence=path,
        candidates=candidates,
        conflicts=spelling_conflicts(evidence),
        observations=observations,
        visuals=visuals,
        models=list(client.checked.values()),
        providers=timings.provenance,
        extraction="inference",
    )
    if confirmed and not manual:
        record["relevance_override"] = override
        # An outage says nothing about relevance, so it is not kept as the automated outcome.
        earlier = automated(prior) if prior else {}
        record["automated_relevance"] = {
            key: earlier[key]
            for key in ("decision", "subject", "topic", "rule")
            if key in earlier and not earlier.get("backend_failed")
        }
    elif (
        not manual
        and not previously_classified
        and route.get("topic")
        and not route.get("backend_failed")
    ):
        previous_scope = (prior or {}).get("relevance_assessment")
        if (
            previous_scope
            and previous_scope["scope_fingerprint"] == scope
            and route == automated(prior)
            and not reassessed.get("reassessment_run")
        ):
            record["relevance_assessment"] = previous_scope
        else:
            record["relevance_assessment"] = {
                "scope_fingerprint": scope,
                "assessed_ns": time.time_ns(),
            }
    if fence is not None:
        fence()
    store_record(timings.job, record)
    return record


IMPORTED_ROUTE = {
    "decision": "sufficient",
    "anchors": [],
    "visual_needed": False,
    "needs_review": False,
    "rule": "user_import",
}


def keep_visuals(config, post, frames, index, ocr, evidence, observations, *, changes=None):
    recognized = (ocr or {}).get("frames", [])
    text = " ".join(
        entry.normalized for entry in evidence if entry.kind in {"caption", "transcript"}
    )
    similar = {}
    if changes:
        timestamp = {frame["id"]: frame["seconds"] for frame in index}
        for previous, frame in zip(index, index[1:]):
            left, right = previous["id"], frame["id"]
            representative = similar.get(left, left)
            if changes.get(right, 1) <= 0.01 and frame["seconds"] - timestamp[representative] <= 4:
                similar[right] = representative
    chosen = choose(
        frames,
        recognized,
        text,
        {item["frame_id"] for item in observations},
        config.visual_references,
        similar=similar,
    )
    return retain(config.workspace, post["id"], chosen, index, recognized)


def assemble(
    post,
    knowledge,
    *,
    route,
    status,
    flags,
    evidence,
    candidates,
    extraction,
    conflicts=(),
    observations=(),
    visuals=(),
    models=(),
    providers=(),
):
    record = {
        "schema_version": SCHEMA_VERSION,
        "source_id": post["id"],
        "platform": source_platform(post) or "unknown",
        "source_url": post["url"],
        "creator": post.get("creator"),
        "tags": post["hashtags"][:20]
        or topic_tags(
            [route.get("topic") or "", *(knowledge.get("synthesis") or {}).get("tags", [])]
        ),
        "evidence": evidence,
        "extraction": extraction,
        "routing": route,
        "status": status,
        "review_status": "needs_review"
        if flags or conflicts or status in {"needs_review", "incomplete"}
        else "clear",
        # The providers entry names every other model.
        "ollama_models": [item for item in models if item.get("locality") != "external"],
        "knowledge": knowledge,
        "candidates": candidates,
        "visual_observations": list(observations),
        "visual_references": list(visuals),
        "spelling_conflicts": list(conflicts),
        "review_flags": sorted(flags),
    }
    if providers:
        record["providers"] = list(providers)
    if post.get("platform") == "manual":
        return describe_import(record, post)
    return {**record, "title": descriptive_title(post, knowledge)}


def describe_import(record: dict, post: dict) -> dict:
    """Apply the metadata that the user supplied. It takes priority over derived values."""
    knowledge = record["knowledge"]
    fields = ("kind", "type", "title", "description", "origin_url", "file", "provenance")
    return {
        **record,
        "title": post["title"] or post["proposed_title"],
        "tags": post["hashtags"],
        "source_url": post["url"],
        "creator": post["creator"],
        "knowledge": {**knowledge, "category": post["category"] or knowledge["category"]},
        "imported": {name: post[name] for name in fields},
    }


def store_record(job: Path, record: dict) -> None:
    """Save the result. A finished record replaces an earlier one, which moves to history."""
    final = managed_child(job, "knowledge.json")
    review = managed_child(job, "review.json")
    if record["status"] not in {"complete", "irrelevant"}:
        save_record(review, record)
        return
    if final.exists() and (earlier := read_record(final)) != record:
        history = managed_child(job, "history")
        history.mkdir(exist_ok=True)
        copy = managed_child(history, f"knowledge-{fingerprint(earlier)[:24]}.json")
        if not copy.exists():
            save_record(copy, earlier)
    save_record(final, record)
    review.unlink(missing_ok=True)


def import_record(config: Config, post: dict) -> dict:
    """Build the record of a manual import without any model, OCR or media tool."""
    job = job_path(config, post["id"])
    job.mkdir(parents=True, exist_ok=True)
    final = managed_child(job, "knowledge.json")
    if final.exists():
        stored = read_record(final)
        record = describe_import(stored, post)
        if record != stored:
            save_record(final, record)
        return record
    evidence = caption_evidence(post)
    flags: set[str] = set()
    if any(polluted(item.raw) for item in evidence):
        flags.add("instruction_like_source_text")
    candidates = extract_candidates(evidence, polluted)
    knowledge = {key: [] for key in KNOWLEDGE_SCHEMA["properties"] if key != "category"}
    knowledge["category"] = "other"
    knowledge["screen_text"] = []
    complete_knowledge(knowledge, evidence, candidates, flags)
    path = preserve_raw(job, post, evidence, None, None, [], None)
    save_record(
        managed_child(job, "candidates.json"),
        {"schema_version": SCHEMA_VERSION, "items": candidates},
    )
    record = assemble(
        post,
        knowledge,
        route=IMPORTED_ROUTE,
        status="complete",
        flags=flags,
        evidence=path,
        candidates=candidates,
        extraction="import",
    )
    store_record(job, record)
    return record
