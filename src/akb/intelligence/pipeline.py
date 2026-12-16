import hashlib
import json
import re
import sqlite3
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

from akb.config import Config
from akb.config_service import relevance_scope_fingerprint
from akb.errors import AKBError, ProcessingError
from akb.intelligence.candidates import (
    candidate_resources,
    extract_candidates,
    gated,
    merge_resources,
)
from akb.intelligence.evidence import (
    EXTRACT_PROMPT,
    KNOWLEDGE_SCHEMA,
    OFF_TOPIC,
    ROUTE_PROMPT,
    ROUTE_SCHEMA,
    SYNTHESIS_SCHEMA,
    TOPIC_PROMPT,
    VISION_PROMPT,
    VISION_SCHEMA,
    Evidence,
    deduplicate,
    ground,
    polluted,
    routing_result,
    screen_sentence,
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
from akb.intelligence.presentation import descriptive_title, grounded_title
from akb.intelligence.providers import ProviderRouter
from akb.intelligence.spans import BULLET, display_text, match_key
from akb.intelligence.visuals import choose, plain_words, retain
from akb.media import check_tool, transcribe_audio
from akb.models import SMALL_EN, configured_model
from akb.paths import SOURCE_ID, managed_child, managed_file, source_key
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
from akb.records import (
    assessment,
    assessment_sql,
    automated,
    decision_for,
    decisions,
    job_path,
    read_record,
    save_record,
)

SCHEMA_VERSION = 2
LABELED = re.compile(r"[^:\r\n]{2,65}:\s+\S")


def selected(
    conn: sqlite3.Connection,
    config: Config,
    limit: int,
    key: str | None,
    retry_errors: bool,
) -> list[sqlite3.Row]:
    if key is not None:
        job_path(config, key)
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
            if row["id"].startswith("manual-") or choice in {"irrelevant", "review"}:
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
        and read_record(path).get("status") == "needs_review"
    )


def checkpoint(
    job: Path, name: str, fingerprint: str, build: Callable[[], dict], *, fresh: bool = False
) -> dict:
    path = managed_child(job, name)
    if path.is_file() and not fresh:
        current = read_record(path)
        if current.get("fingerprint") == fingerprint and isinstance(current.get("data"), dict):
            return current["data"]
    data = build()
    save_record(path, {"fingerprint": fingerprint, "data": data})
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
) -> Path | None:
    original = published(config.workspace, post["id"])
    cached = managed_child(job, "media")
    for directory in (cached, original):
        if directory.exists() and completed_artifact(directory, post["id"]):
            mode = read_record(managed_child(directory, "source.json"))["extraction"]["mode"]
            if mode != "captions-only":
                return directory
    if offline:
        return None
    if next_request(conn) - time.time() > config.pace_seconds + 1:
        raise ProcessingError("request_cooldown", retryable=True)
    try:
        return process_one(
            config,
            post,
            "media-and-transcript",
            media_tools(config, False),
            conn,
            destination=cached,
        )
    except ProcessingError as error:
        if error.code == "rate_limited":
            defer_requests(conn, time.time() + RATE_LIMIT_PAUSE)
        raise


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

    def measure(self, name: str, action: Callable):
        before = time.perf_counter()
        entry = {"stage": name, "status": "ok"}
        try:
            return action()
        except Exception:
            entry["status"] = "error"
            raise
        finally:
            entry["seconds"] = round(time.perf_counter() - before, 4)
            self.stages.append(entry)

    def cached(self, stage: str, name: str, signature: str, build: Callable[[], dict]) -> dict:
        hit = True

        def create():
            nonlocal hit
            hit = False
            self.progress(stage)
            return build()

        try:
            # A fresh run repeats model requests. OCR and speech results stay valid.
            fresh = self.fresh and name not in {"ocr.json", "speech.json"}
            return self.measure(
                stage, lambda: checkpoint(self.job, name, signature, create, fresh=fresh)
            )
        finally:
            self.stages[-1]["cache_hit"] = hit

    def request(self, stage: str, client: Ollama | ProviderRouter, *args, **kwargs) -> dict:
        op = kwargs.pop("operation", None)
        if op is not None and (
            isinstance(client, ProviderRouter) or getattr(client, "supports_operation", False)
        ):
            kwargs["operation"] = op
        try:
            return self.measure(stage, lambda: client.chat(*args, **kwargs))
        finally:
            metrics = getattr(client, "last_metrics", None)
            if isinstance(metrics, dict):
                self.stages[-1].update(metrics)

    def save(self):
        history = managed_child(self.job, "metrics.json")
        previous = read_record(history).get("attempts", []) if history.exists() else []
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
            fingerprint(
                [
                    SCHEMA_VERSION,
                    ROUTE_PROMPT,
                    metadata,
                    captions,
                    asdict(config.ollama),
                    info,
                    *_provider_cache_key(client, "relevance"),
                ]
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
    if topic["topic"] != OFF_TOPIC:
        return "relevant"
    words = re.findall(r"(?<![#@\w])[^\W\d_]{2,}", " ".join(captions.values()))
    return "irrelevant" if len(words) >= 12 else "review"


def review_topic(config, client, timings, captions, info, *, operation: str = "relevance"):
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
        "topic.json",
        fingerprint(
            [
                SCHEMA_VERSION,
                TOPIC_PROMPT,
                payload,
                asdict(config.ollama),
                info,
                *_provider_cache_key(client, operation),
            ]
        ),
        build,
    )


def release_models(client, config):
    if config.ollama.keep_alive != "0" and cancellation_check.get() is None:
        for model in client.checked:
            client.unload(model)


def collect_media(conn, config, post, timings, client, route, flags, *, offline):
    job = timings.job
    reusable = any(
        path.is_dir()
        for path in (managed_child(job, "media"), published(config.workspace, post["id"]))
    )
    need_media = route["decision"] == "insufficient"
    if route["decision"] == "irrelevant" or not (need_media or reusable):
        return None
    platform = post.get("platform", "instagram")
    is_video = (platform == "instagram" and post.get("kind") == "reel") or (
        platform == "tiktok" and post.get("kind") == "video" and post.get("identity_resolved", True)
    )
    if not is_video:
        if need_media:
            flags.add("media_type_unsupported")
        return None

    def fetch():
        if need_media and not offline and not reusable and config.gpu:
            release_models(client, config)
        return obtain_media(config, post, job, conn, offline=offline or not need_media)

    try:
        media = timings.measure("media evidence", fetch)
    except ProcessingError as error:
        if error.code not in {"access_unavailable", "video_missing"}:
            raise
        flags.add(error.code)
        media = None
    if media is None and need_media:
        flags.add("media_evidence_unavailable")
    return media


def media_evidence(config, client, timings, media, evidence, flags, stored=None):
    removed = removed_media(media)
    transcript_path = managed_child(media, "transcript.txt")
    audio = managed_child(media, "audio.wav")
    transcript = None
    if transcript_path.is_file():
        transcript = timings.measure(
            "read cached transcript", lambda: transcript_path.read_bytes().decode("utf-8")
        )
    elif audio.is_file():
        try:
            if config.gpu:
                release_models(client, config)
            transcript = timings.measure(
                "Whisper", lambda: cached_speech(config, timings.job, audio, timings.progress)
            )
        except (AKBError, OSError):
            flags.add("speech_backend_unavailable")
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


def observe_frames(config, client, timings, frames, index, ocr, flags):
    model = (
        client.model_for("vision", vision=True)
        if isinstance(client, ProviderRouter)
        else (config.ollama.vision_model or config.ollama.model)
    )
    observations = []
    try:
        info = _check_provider(client, model, vision=True, operation="vision")
    except AKBError:
        flags.add("vision_backend_unavailable")
        return observations
    chosen = timings.measure(
        "vision frame selection",
        lambda: technical_frames(
            frames, (ocr or {}).get("frames", []), config.intelligence.vision_frames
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

        try:
            observed = timings.cached(
                "visual evidence",
                f"vision-{frame.id}.json",
                fingerprint(
                    [
                        SCHEMA_VERSION,
                        VISION_PROMPT,
                        index,
                        info,
                        asdict(config.ollama),
                        *_provider_cache_key(client, "vision"),
                    ]
                ),
                observe,
            )
        except (AKBError, OSError):
            flags.add("vision_frame_failed")
            break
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
                    "model": model,
                    "model_digest": info["digest"],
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
    if path.exists() and read_record(path) != raw:
        path = managed_child(job, f"evidence-{fingerprint(raw)[:24]}.json")
    if not path.exists():
        save_record(path, raw)
    return path.name


def synthesis(config, client, timings, metadata, evidence, flags):
    settings = config.intelligence
    available = max(256, (config.ollama.context - config.ollama.output_tokens) * 2)
    chunks, limited = synthesis_chunks(
        evidence, min(settings.evidence_chars, available * 3), min(settings.chunk_chars, available)
    )
    if limited:
        flags.add("text_evidence_budget_limited")
    original = {entry.id: entry.raw for entry in evidence}
    knowledge = {key: [] for key in KNOWLEDGE_SCHEMA["properties"] if key != "category"}
    knowledge["category"] = "other"
    knowledge["screen_text"] = []
    knowledge["title"] = ""
    categories = Counter()
    vocabulary = " ".join(entry.normalized for entry in evidence)
    for index, chunk in enumerate(chunks, 1):
        chunk = {name: model_text(value) for name, value in chunk.items()}

        def draft():
            response = timings.request(
                "synthesis inference",
                client,
                EXTRACT_PROMPT,
                {"metadata": metadata, "text_evidence": chunk},
                SYNTHESIS_SCHEMA,
                operation="synthesis",
            )
            validate(response, SYNTHESIS_SCHEMA)
            return response

        try:
            synth_model = (
                client.model_for("synthesis")
                if isinstance(client, ProviderRouter)
                else config.ollama.model
            )
            result = timings.cached(
                f"synthesis chunk {index}",
                f"synthesis-{index}.json",
                fingerprint(
                    [
                        SCHEMA_VERSION,
                        EXTRACT_PROMPT,
                        SYNTHESIS_SCHEMA,
                        metadata,
                        chunk,
                        asdict(config.ollama),
                        _check_provider(client, synth_model, operation="synthesis"),
                        *_provider_cache_key(client, "synthesis"),
                    ]
                ),
                draft,
            )
            title = result["title"]
            result = {key: value for key, value in result.items() if key != "title"}
            grounded, rejected = ground(result, chunk, original)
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
) -> dict:
    key = post["id"]
    platform = post.get("platform", "instagram")
    if not SOURCE_ID.fullmatch(key) or (
        platform == "instagram" and source_key(post["shortcode"]) != key
    ):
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
    elif managed_child(job, "review.json").is_file():
        previous = read_record(managed_child(job, "review.json"))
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
):
    manual = post.get("platform") == "manual"
    confirmed = override is not None and override["decision"] == "relevant"
    reassessed = reassessed or {}
    scope = relevance_scope_fingerprint(config)
    previously_classified = (
        not override
        and reassessed.get("reassessed") == "relevant"
        and reassessed.get("assessment_scope") == scope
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
    if route["needs_review"]:
        flags.add("caption_routing_unconfirmed")
    if route.get("backend_failed"):
        flags.add("routing_backend_failed")
    media, stored = None, None
    transcript, frames, index, ocr = (None, [], [], None)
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
        media = collect_media(conn, config, post, timings, client, route, flags, offline=offline)
    if media is not None:
        earlier = managed_child(timings.job, prior["evidence"]) if prior else None
        if earlier is not None and earlier.is_file():
            stored = read_record(earlier)
        transcript, frames, index, ocr = media_evidence(
            config, client, timings, media, evidence, flags, stored
        )
    path = preserve_raw(
        timings.job,
        post,
        evidence,
        transcript,
        media.relative_to(config.workspace).as_posix() if media else None,
        index,
        ocr,
    )
    candidates = timings.measure(
        "candidate preservation", lambda: extract_candidates(evidence, polluted)
    )
    save_record(
        managed_child(timings.job, "candidates.json"),
        {"schema_version": SCHEMA_VERSION, "items": candidates},
    )
    decision = route["decision"]
    observations = []
    visuals = []
    knowledge = {key: [] for key in KNOWLEDGE_SCHEMA["properties"] if key != "category"}
    knowledge["category"] = "other"
    status = "irrelevant" if decision == "irrelevant" else "needs_review"
    if decision not in {"uncertain", "irrelevant"}:
        if fence is not None:
            fence()
        if (
            config.intelligence.vision
            and frames
            and (
                route["visual_needed"]
                or (decision == "insufficient" and not ocr)
                or visual_added_value((ocr or {}).get("frames", []), post["captions"])
            )
        ):
            observations = observe_frames(config, client, timings, frames, index, ocr, flags)
        if index and not frames and prior is not None:
            # Cleaned frames cannot be inspected again, so earlier observations still apply.
            observations = prior.get("visual_observations", [])
            visuals = prior.get("visual_references", [])
            flags.update(f for f in prior["review_flags"] if f.startswith(("ocr_", "visual_")))
        if fence is not None:
            fence()
        knowledge = synthesis(config, client, timings, metadata, evidence, flags)
        meaningful = complete_knowledge(knowledge, evidence, candidates, flags)
        if (
            decision == "resource_unavailable"
            and not meaningful
            and "synthesis_retry_required" not in flags
        ):
            flags.add("referenced_resource_unavailable")
        if "synthesis_retry_required" in flags:
            status = "incomplete"
        elif manual or (meaningful and (decision != "insufficient" or media is not None)):
            status = "complete"
            if frames and not manual:
                visuals = timings.measure(
                    "visual reference selection",
                    lambda: keep_visuals(config, post, frames, index, ocr, evidence, observations),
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
        providers=getattr(client, "provenance_history", ()),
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


def keep_visuals(config, post, frames, index, ocr, evidence, observations):
    recognized = (ocr or {}).get("frames", [])
    text = " ".join(
        entry.normalized for entry in evidence if entry.kind in {"caption", "transcript"}
    )
    chosen = choose(
        frames,
        recognized,
        text,
        {item["frame_id"] for item in observations},
        config.visual_references,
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
        "platform": post.get("platform", "instagram"),
        "source_url": post["url"],
        "creator": post.get("creator"),
        "tags": post["hashtags"][:20],
        "evidence": evidence,
        "extraction": extraction,
        "routing": route,
        "status": status,
        "review_status": "needs_review"
        if flags or conflicts or status in {"needs_review", "incomplete"}
        else "clear",
        "ollama_models": list(models),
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
