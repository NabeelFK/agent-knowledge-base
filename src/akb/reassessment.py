"""Plan, persist and resume bounded topic reassessment of imported sources."""

import hashlib
import json
import re
import sqlite3
import time
from dataclasses import asdict, dataclass
from uuid import uuid4

from akb import collections, retrieval, search
from akb.config import Config
from akb.config_service import relevance_scope_fingerprint
from akb.errors import AKBError, RequestError
from akb.external_usage import DirectRequests, ExternalAllowanceReached
from akb.intelligence.evidence import TOPIC_PROMPT, polluted, text_payload
from akb.intelligence.ollama import Ollama
from akb.intelligence.pipeline import caption_evidence, model_text, review_topic, topic_decision
from akb.intelligence.providers import ProviderRouter, build_disclosure, model_for_provider
from akb.paths import SOURCE_ID, managed_child
from akb.queue_service import unreconciled_job
from akb.records import assessment_sql, decision_for, decisions, job_path, relevance
from akb.storage import database, json_text, now, organized, processor_lock, upgraded

MAX_BATCH = 100
TEXT_BUDGET = 4500
MAX_EVIDENCE_FILE = 16 * 1024 * 1024
EVIDENCE_NAME = re.compile(r"evidence(?:-[a-f0-9]{24})?\.json")


@dataclass(frozen=True)
class Selection:
    source_id: str | None = None
    relevance: str | None = None
    status: str | None = None
    platform: str | None = None
    collection: str | None = None
    stale_scope: bool = False
    include_overridden: bool = False
    include_current: bool = False

    def validate(self) -> None:
        if self.source_id is not None and not SOURCE_ID.fullmatch(self.source_id):
            raise RequestError("Use a valid imported source ID.")
        if self.relevance is not None and self.relevance not in retrieval.RELEVANCE:
            raise RequestError("Choose a supported relevance value.")
        if self.status is not None and self.status not in retrieval.STATUSES:
            raise RequestError("Choose a supported source status.")
        if self.platform is not None and not re.fullmatch(
            r"[a-zA-Z][a-zA-Z0-9_-]{0,29}", self.platform
        ):
            raise RequestError("Choose a valid platform name.")
        if self.stale_scope and self.include_current:
            raise RequestError("Choose either stale scopes or inclusion of current decisions.")


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def model_digest(info: dict) -> str | None:
    value = info.get("digest")
    if isinstance(value, str) and re.fullmatch(r"(?:sha256:)?[a-fA-F0-9]{64}", value):
        return value
    return None


def settings_fingerprint(config: Config) -> str:
    provider_id = config.providers.reassessment or config.providers.default
    if provider_id != "ollama":
        return digest(
            json_text(
                [
                    asdict(config.ollama),
                    provider_id,
                    model_for_provider(config, provider_id),
                    TOPIC_PROMPT,
                    TEXT_BUDGET,
                ]
            )
        )
    return digest(json_text([asdict(config.ollama), TOPIC_PROMPT, TEXT_BUDGET]))


def source_rows(conn: sqlite3.Connection, key: str | None):
    fields, joins = assessment_sql(conn)
    record_fields, record_join = (
        "NULL AS evidence, NULL AS automated, NULL AS status, NULL AS updated_at",
        "",
    )
    if upgraded(conn):
        record_fields = "r.evidence, r.automated, r.status, r.updated_at"
        record_join = "LEFT JOIN records r ON r.source_id = s.id"
    # A file digest from the existing registry detects replacement even within the same second.
    if conn.execute("PRAGMA user_version").fetchone()[0] >= 3:
        record_fields += ", f.digest AS record_digest"
        record_join += " LEFT JOIN record_files f ON f.source_id = s.id"
    else:
        record_fields += ", NULL AS record_digest"
    condition = (
        "s.id NOT LIKE 'manual-%'" if key is None else "s.id = ? AND s.id NOT LIKE 'manual-%'"
    )
    return conn.execute(
        f"SELECT s.id, s.state, {record_fields}, {fields} FROM sources s {record_join} {joins} "
        f"WHERE {condition} ORDER BY s.rowid",
        () if key is None else (key,),
    )


def payload(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT payload FROM sources WHERE id = ?", (key,)).fetchone()
    return row["payload"] if row else None


def caption_input(raw: str, key: str) -> tuple[dict, dict[str, str]]:
    post = json.loads(raw)
    if not isinstance(post, dict) or post.get("id") != key:
        raise ValueError
    captions, _ = text_payload(caption_evidence(post), TEXT_BUDGET)
    return post, filtered(captions)


def filtered(evidence: dict[str, str]) -> dict[str, str]:
    return {
        key: model_text(value)
        for key, value in evidence.items()
        if len(re.sub(r"[\W_]", "", value)) >= 12 and not polluted(value)
    }


def cached_input(
    config: Config, key: str, evidence: str | None
) -> tuple[str | None, dict[str, str]]:
    name = evidence.rsplit("/", 1)[-1] if evidence else "evidence.json"
    if not EVIDENCE_NAME.fullmatch(name):
        return None, {}
    try:
        path = managed_child(job_path(config, key), name)
        if not path.is_file():
            return None, {}
        with path.open("rb") as handle:
            content = handle.read(MAX_EVIDENCE_FILE + 1)
        if len(content) > MAX_EVIDENCE_FILE:
            return None, {}
        raw = json.loads(content)
        if not isinstance(raw, dict) or raw.get("source_id") != key:
            return None, {}
        entries = {}
        remaining = TEXT_BUDGET
        # Prefer readable speech groups and blocks over duplicate transcript or individual OCR lines.
        texts = raw.get("text", [])
        for kinds in ({"speech_group", "ocr_block"}, {"transcript", "ocr"}):
            for item in texts:
                if not isinstance(item, dict) or item.get("kind") not in kinds:
                    continue
                identity, text = item.get("id"), item.get("normalized") or item.get("raw")
                if not isinstance(identity, str) or not isinstance(text, str) or len(identity) > 80:
                    continue
                clipped = text[: min(remaining, 3600)]
                if filtered({identity: clipped}):
                    entries[identity] = model_text(clipped)
                    remaining -= len(clipped) + 32
                if remaining <= 0:
                    break
            if entries:
                break
        return (name, entries) if entries else (None, {})
    except (AKBError, OSError, ValueError, TypeError, RecursionError):
        return None, {}


def planned_input(conn, config, row) -> dict:
    try:
        post, captions = caption_input(payload(conn, row["id"]), row["id"])
    except (ValueError, TypeError, KeyError, RecursionError):
        post, captions = {}, {}
    _, cached = cached_input(config, row["id"], row["evidence"])
    return {
        "source_id": row["id"],
        "caption_available": bool(captions),
        "metadata_available": bool(post.get("kind")),
        "cached_evidence_available": bool(cached),
        "requires_backend": bool(captions or cached),
        "scope_fingerprint": row["assessment_scope"],
    }


def plan(
    conn: sqlite3.Connection | None, config: Config, selection: Selection, limit: int = 20
) -> dict:
    """Read-only selection. Counts cover the filter, while evidence inspection is bounded."""
    selection.validate()
    if type(limit) is not int or not 1 <= limit <= MAX_BATCH:
        raise RequestError(f"Use a reassessment limit of 1 to {MAX_BATCH}.")
    scope = relevance_scope_fingerprint(config)
    criteria = asdict(selection)
    collection_key = (
        collections.resolve(conn, selection.collection)
        if selection.collection is not None
        else None
    )
    if collection_key:
        criteria["collection"] = collection_key
    counts = dict.fromkeys(
        (
            "matched",
            "eligible",
            "manual_overrides",
            "current_scope",
            "already_current",
            "unknown_scope",
            "never_assessed",
        ),
        0,
    )
    selected = []
    if conn is None and selection.source_id is not None:
        raise RequestError("No eligible imported source matches that ID.", "not_found")
    if conn is not None:
        rows = source_rows(conn, selection.source_id)
        found = False
        chosen = decisions(conn)
        failed = retrieval.failed_keys(config) if selection.status == "failed" else set()
        for row in rows:
            found = True
            key = row["id"]
            if selection.platform and key.split("-", 1)[0] != selection.platform.casefold():
                continue
            if (
                collection_key
                and not conn.execute(
                    "SELECT 1 FROM collection_members WHERE collection_id = ? AND kind = 'source' AND item_id = ?",
                    (collection_key, key),
                ).fetchone()
            ):
                continue
            manual = chosen.get(key)
            current = row["assessment_scope"] == scope
            previous = relevance(key, row, manual)
            if selection.relevance and previous["effective"] != selection.relevance:
                continue
            if (
                selection.status
                and retrieval.source_status(row, manual, key in failed) != selection.status
            ):
                continue
            counts["matched"] += 1
            counts["unknown_scope"] += row["assessment_scope"] is None
            counts["already_current"] += current
            if manual and not selection.include_overridden:
                counts["manual_overrides"] += 1
                continue
            if current and (selection.stale_scope or not selection.include_current):
                counts["current_scope"] += 1
                continue
            if (
                selection.stale_scope
                and row["assessment_scope"] is None
                and previous["automated"] is None
            ):
                counts["never_assessed"] += 1
                continue
            counts["eligible"] += 1
            if len(selected) < limit:
                selected.append(planned_input(conn, config, row))
        if selection.source_id is not None and not found:
            raise RequestError("No eligible imported source matches that ID.", "not_found")
    selected_provider = config.providers.reassessment or config.providers.default
    disclosure = build_disclosure(
        config,
        selected_provider,
        operation="reassessment",
        sources_count=sum(item["requires_backend"] for item in selected),
        evidence_categories=["caption", "cached_text"] if selected else [],
        includes_images=False,
        approx_payload_bytes=sum(item["requires_backend"] for item in selected) * TEXT_BUDGET,
    )
    return {
        "scope": list(config.intelligence.scope),
        "scope_fingerprint": scope,
        "criteria": criteria,
        "limit": limit,
        "maximum_limit": MAX_BATCH,
        "counts": counts,
        "selected": selected,
        "requires_backend": sum(item["requires_backend"] for item in selected),
        "insufficient_evidence": sum(not item["requires_backend"] for item in selected),
        "provider_disclosure": disclosure,
    }


def revision(row) -> str:
    return json_text([row["assessment_ns"], row["updated_at"], row["record_digest"]])


def _reassess_model(config: Config) -> str:
    pid = config.providers.reassessment or config.providers.default
    return model_for_provider(config, pid) or config.ollama.model


def _start(conn, config, prepared: dict) -> str:
    run_id = "reassess-" + uuid4().hex
    summary = {key: value for key, value in prepared.items() if key != "selected"}
    conn.execute(
        "INSERT INTO reassessment_runs VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            run_id,
            now(),
            json_text(prepared["scope"]),
            prepared["scope_fingerprint"],
            settings_fingerprint(config),
            _reassess_model(config),
            json_text(summary),
        ),
    )
    for ordinal, item in enumerate(prepared["selected"]):
        key = item["source_id"]
        row = source_rows(conn, key).fetchone()
        conn.execute(
            "INSERT INTO reassessment_items(run_id, source_id, ordinal, source_digest, baseline) "
            "VALUES (?, ?, ?, ?, ?)",
            (run_id, key, ordinal, digest(payload(conn, key)), revision(row)),
        )
    return run_id


def classify(
    config: Config, client: Ollama | ProviderRouter, key: str, raw: str, evidence: str | None
) -> dict:
    """Use only bounded caption text and already stored text evidence."""
    _, captions = caption_input(raw, key)
    routed = isinstance(client, ProviderRouter) or getattr(client, "supports_operation", False)
    backend = client.selected_for("reassessment") if routed else "ollama"
    model = client.model_for("reassessment") if routed else config.ollama.model

    def _check():
        if routed:
            return client.check(model, operation="reassessment")
        return client.check(model)

    def _provenance_fields() -> dict:
        prov = getattr(client, "last_provenance", None)
        return {"provider_provenance": prov} if isinstance(prov, dict) and prov else {}

    result = {}
    if captions:
        info = _check()
        result = review_topic(config, client, None, captions, info, operation="reassessment")
        result = {
            **result,
            "decision": topic_decision(result, captions),
            "evidence_used": [{"kind": "caption", "ids": list(captions)}],
        }
        if result["decision"] != "review":
            return {
                **result,
                "backend": backend,
                "model_digest": model_digest(info),
                "rule": "caption_topic",
                **_provenance_fields(),
            }
    name, cached = cached_input(config, key, evidence)
    if cached:
        info = _check()
        combined = dict(cached)
        remaining = TEXT_BUDGET - sum(len(text) + 32 for text in cached.values())
        for identity, caption in captions.items():
            if remaining <= 32:
                break
            combined[identity] = caption[: remaining - 32]
            remaining -= len(combined[identity]) + 32
        topic = review_topic(config, client, None, combined, info, operation="reassessment")
        evidence_used = [{"kind": "cached_text", "file": name, "ids": list(cached)}]
        if caption_ids := list(captions.keys() & combined.keys()):
            evidence_used.append({"kind": "caption", "ids": sorted(caption_ids)})
        return {
            **topic,
            "decision": topic_decision(topic, combined),
            "backend": backend,
            "model_digest": model_digest(info),
            "rule": "cached_topic",
            "evidence_used": evidence_used,
            **_provenance_fields(),
        }
    if result:
        return {
            **result,
            "backend": backend,
            "model_digest": model_digest(info),
            "rule": "caption_needs_review",
            **_provenance_fields(),
        }
    return {"rule": "insufficient_evidence", "evidence_used": []}


def run_row(conn: sqlite3.Connection | None, run_id: str):
    row = None
    if organized(conn):
        row = conn.execute("SELECT * FROM reassessment_runs WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        raise RequestError("No reassessment run matches that ID.", "not_found")
    return row


def _current(conn, item):
    key = item["source_id"]
    row = source_rows(conn, key).fetchone()
    raw = payload(conn, key)
    changed = (
        row is None
        or raw is None
        or digest(raw) != item["source_digest"]
        or revision(row) != item["baseline"]
    )
    return row, raw, changed


def _persist(conn, item, options, state, result, *, fence=None) -> None:
    key = item["source_id"]
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if fence is not None:
            fence()
        row, _, changed = _current(conn, item)
        manual = decision_for(conn, key)
        if changed:
            state, result = "changed", {"rule": "source_or_decision_changed"}
        elif manual and not options["include_overridden"]:
            state, result = "skipped", {"rule": "manual_override"}
        former = relevance(key, row, manual)
        decision = result.get("decision") if state == "classified" else None
        after = manual["decision"] if manual else decision or former["effective"]
        old_assessment = row["reassessed"] if row is not None else None
        unfinished = row is not None and row["status"] != "complete"
        was_eligible = (
            unfinished and old_assessment == "relevant" and former["effective"] == "relevant"
        )
        eligible = unfinished and (decision or old_assessment) == "relevant" and after == "relevant"
        result = {
            **result,
            "before": former,
            "previous_scope_fingerprint": row["assessment_scope"] if row else None,
            "automated": decision or former["automated"],
            "effective": after,
            "automated_changed": decision is not None and decision != former["automated"],
            "effective_changed": after != former["effective"],
            "manual_override": manual,
            "processing_eligible": eligible,
            "newly_eligible": eligible and not was_eligible,
            "classified_at": now() if decision else None,
        }
        stamp = max(time.time_ns(), (row["assessment_ns"] or 0) + 1) if decision else None
        conn.execute(
            "UPDATE reassessment_items SET state = ?, decision = ?, assessed_ns = ?, result = ? "
            "WHERE run_id = ? AND source_id = ? AND state = 'pending'",
            (state, decision, stamp, json_text(result), item["run_id"], key),
        )


def _work(conn, config, run_id: str, *, client=None, fence=None) -> dict:
    run = run_row(conn, run_id)
    if (
        relevance_scope_fingerprint(config) != run["scope_fingerprint"]
        or settings_fingerprint(config) != run["settings_fingerprint"]
    ):
        raise RequestError(
            "Scope or classifier settings changed. Start a new reassessment.", "scope_changed"
        )
    options = json.loads(run["plan"])["criteria"]
    pending = conn.execute(
        "SELECT * FROM reassessment_items WHERE run_id = ? AND state = 'pending' ORDER BY ordinal",
        (run_id,),
    ).fetchall()
    index_errors = []
    stopped: dict = {}
    try:
        for item in pending:
            key = item["source_id"]
            row, raw, changed = _current(conn, item)
            if changed or (decision_for(conn, key) and not options["include_overridden"]):
                _persist(conn, item, options, "skipped", {}, fence=fence)
                continue
            # A direct run has no fence. It cannot process a source that the queue holds back.
            if fence is None and (held := unreconciled_job(conn, key, processor_locked=True)):
                _persist(
                    conn,
                    item,
                    options,
                    "skipped",
                    {"rule": "reconciliation_required", "job_id": held},
                )
                continue
            try:
                # Validated configuration supplies the router. Its constructor does not contact any provider.
                if client is None:
                    selected = config.providers.reassessment or config.providers.default
                    ollama_client = Ollama(config.ollama) if selected == "ollama" else None
                    client = ProviderRouter(
                        config,
                        ollama_client=ollama_client,
                        accounting=DirectRequests(conn, config, "reassess"),
                    )
                result = classify(config, client, key, raw, row["evidence"])
                state = "classified" if "decision" in result else "insufficient"
            except ExternalAllowanceReached as error:
                # Pending items keep their place. 'akb reassess resume' continues with them.
                stopped = {"stopped": error.code, "message": str(error)}
                break
            except AKBError:
                unavailable = not getattr(client, "checked", {})
                _persist(
                    conn,
                    item,
                    options,
                    "failed",
                    {"rule": "backend_unavailable" if unavailable else "backend_failure"},
                    fence=fence,
                )
                # A failed availability probe indicates an outage for all remaining sources.
                if unavailable:
                    break
                continue
            except (KeyError, ValueError, TypeError, OSError, RecursionError):
                state, result = "failed", {"rule": "source_read_failed"}
            _persist(conn, item, options, state, result, fence=fence)
    finally:
        if (
            search.created(conn)
            and conn.execute(
                "SELECT 1 FROM reassessment_items WHERE run_id = ? AND state = 'classified' LIMIT 1",
                (run_id,),
            ).fetchone()
        ):
            index_errors = search.update(conn, config)
    return {**status(conn, run_id), "index_errors": len(index_errors), **stopped}


def execute_source_in_tx(
    conn: sqlite3.Connection,
    config: Config,
    source_id: str,
    *,
    client=None,
    fence=None,
) -> dict:
    """Run queued reassessment with short transactions around preparation and publication."""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if fence is not None:
            fence()
        planned = plan(conn, config, Selection(source_id=source_id, include_current=True), limit=1)
        if not planned["selected"]:
            manual = decision_for(conn, source_id)
            return {
                "run_id": None,
                "outcome": "skipped_manual_override" if manual else "no_eligible_source",
                "manual_override": manual,
                "counts": planned["counts"],
            }
        run_id = _start(conn, config, {**planned, "queued": True})
    work = _work(conn, config, run_id, client=client, fence=fence)
    item = work["outcomes"][0]
    return {
        "run_id": run_id,
        "outcome": item["state"],
        "decision": item.get("decision"),
        "result": {key: value for key, value in item.items() if key not in {"source_id", "state"}},
        "index_errors": work.get("index_errors", 0),
    }


def execute(config: Config, selection: Selection, limit: int) -> dict:
    """Explicitly create and execute a bounded run under the existing workspace lock."""
    with processor_lock(config.workspace), database(config.database) as conn:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            prepared = plan(conn, config, selection, limit)
            if not prepared["selected"]:
                return {**prepared, "run_id": None, "outcomes": [], "remaining_pending": 0}
            run_id = _start(conn, config, prepared)
        return _work(conn, config, run_id)


def resume(config: Config, run_id: str) -> dict:
    """Use the same scope and settings. Process the pending items in the original worklist."""
    with database(config.database, readonly=True) as conn:
        if json.loads(run_row(conn, run_id)["plan"]).get("queued"):
            raise RequestError(
                "Queued reassessment must be recovered through the queue.",
                "queued_reassessment",
            )
    with processor_lock(config.workspace), database(config.database) as conn:
        return _work(conn, config, run_id)


def status(conn: sqlite3.Connection | None, run_id: str) -> dict:
    run = run_row(conn, run_id)
    summary = json.loads(run["plan"])
    outcomes = []
    totals = dict.fromkeys(
        (
            "selected",
            "examined",
            "unchanged",
            "newly_relevant",
            "newly_irrelevant",
            "review",
            "insufficient",
            "failed",
            "skipped",
            "changed",
            "remaining_pending",
            "newly_eligible",
        ),
        0,
    )
    for row in conn.execute(
        "SELECT source_id, state, result FROM reassessment_items WHERE run_id = ? ORDER BY ordinal",
        (run_id,),
    ):
        outcome = json.loads(row["result"]) if row["result"] else {}
        state = row["state"]
        outcomes.append({"source_id": row["source_id"], "state": state, **outcome})
        totals["selected"] += 1
        if state == "pending":
            totals["remaining_pending"] += 1
        elif state != "classified":
            totals[state] += 1
            totals["examined"] += state in {"insufficient", "failed"}
        else:
            totals["examined"] += 1
            previous, current = outcome["before"]["effective"], outcome["effective"]
            totals["unchanged"] += previous == current
            totals["newly_relevant"] += previous != "relevant" and current == "relevant"
            totals["newly_irrelevant"] += previous != "irrelevant" and current == "irrelevant"
            totals["review"] += outcome["decision"] == "review"
            totals["newly_eligible"] += outcome["newly_eligible"]
    return {
        **summary,
        "run_id": run_id,
        "created_at": run["created_at"],
        "model": run["model"],
        "totals": totals,
        "outcomes": outcomes,
        "remaining_pending": totals["remaining_pending"],
        "complete": not totals["remaining_pending"],
    }


def history(conn: sqlite3.Connection | None, *, limit=20, offset=0) -> dict:
    collections.bounds(limit, offset)
    if not organized(conn):
        return {"runs": [], "page": collections.pagination(limit, offset, 0, 0)}
    rows = conn.execute(
        """SELECT r.id AS run_id, r.created_at, r.scope_fingerprint, r.model,
        (SELECT count(*) FROM reassessment_items i WHERE i.run_id = r.id) AS selected,
        (SELECT count(*) FROM reassessment_items i WHERE i.run_id = r.id AND state = 'pending') AS remaining_pending,
        (SELECT count(*) FROM reassessment_items i WHERE i.run_id = r.id AND state = 'failed') AS failed
        FROM reassessment_runs r ORDER BY r.rowid DESC LIMIT ? OFFSET ?""",
        (limit, offset),
    ).fetchall()
    total = conn.execute("SELECT count(*) FROM reassessment_runs").fetchone()[0]
    return {
        "runs": [dict(row) for row in rows],
        "page": collections.pagination(limit, offset, total, len(rows)),
    }
