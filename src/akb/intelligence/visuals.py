"""Choose and keep the few source frames that a reader would want to see again."""

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
from collections import Counter
from pathlib import Path

from akb.errors import RequestError
from akb.intelligence.candidates import CODE, PROMPT, URL
from akb.intelligence.ocr import Frame
from akb.intelligence.preparation import technical_score
from akb.intelligence.spans import match_key
from akb.paths import managed_child, managed_file
from akb.storage import json_text, now

# Wording that describes change over time, which one still image cannot show.
INTERACTION = re.compile(
    r"\b(?:animat\w+|transitions?|gestures?|swip\w+|drag\w*|hover\w*|scroll\w*|morph\w*|reveal\w*"
    r"|micro-?interactions?|before[ -](?:and|&|vs\.?)[ -]after|step[ -]by[ -]step)\b",
    re.I,
)
MIN_LABELS = 5
MIN_WORDS = 12
SEQUENCE_FRAMES = 3


def plain_words(text: str) -> str:
    words = re.findall(r"[^\W_]+", match_key(text).casefold())
    return f" {' '.join(words)} "


def screen_labels(ocr: list[dict], spoken: str) -> dict[str, dict[str, str]]:
    """Collect on-screen text per frame, without subtitles and overlays."""
    labels = {}
    for frame in ocr:
        found = {}
        for line in frame["lines"]:
            words = plain_words(line["raw"])
            # Burned-in subtitles repeat the speech and say nothing about the interface.
            if line["confidence"] >= 0.8 and len(words) > 4 and words not in spoken:
                found.setdefault(words, line["raw"])
        labels[frame["id"]] = found
    if len(labels) >= 6:
        common = Counter(words for found in labels.values() for words in found)
        overlays = {words for words, count in common.items() if count > len(labels) / 2}
        labels = {
            key: {words: raw for words, raw in found.items() if words not in overlays}
            for key, found in labels.items()
        }
    return labels


def reasons_for(found: dict[str, str]) -> list[str]:
    """Explain why a frame is worth keeping. An empty list means that it is not."""
    raw = list(found.values())
    reasons = []
    if any(CODE.search(text) for text in raw):
        reasons.append("visible code")
    if any(PROMPT.match(text) for text in raw):
        reasons.append("visible prompt")
    if any(URL.search(text) for text in raw):
        reasons.append("visible link")
    if len(found) >= MIN_LABELS:
        reasons.append("interface text")
    elif sum(len(words.split()) for words in found) >= MIN_WORDS:
        reasons.append("slide text")
    return reasons


def overlap(left: dict[str, str], right: dict[str, str]) -> float:
    return len(left.keys() & right.keys()) / max(1, min(len(left), len(right)))


def repeats(left: dict[str, str], right: dict[str, str]) -> bool:
    """Match views of one screen, including filmed screens whose lines OCR reads differently."""
    first, second = (set(" ".join(found).split()) for found in (left, right))
    shared = len(first & second) / max(1, min(len(first), len(second)))
    return overlap(left, right) >= 0.6 or shared >= 0.6


def choose(
    frames: list[Frame],
    ocr: list[dict],
    text: str,
    observed: set[str],
    limit: int,
    *,
    similar: dict[str, str] | None = None,
) -> list[dict]:
    """Select distinct technical frames and at most one short interaction sequence."""
    if limit < 1:
        return []
    labels = screen_labels(ocr, plain_words(text))
    reasons = {}
    for frame in frames:
        found = labels.setdefault(frame.id, {})
        cues = reasons_for(found)
        if frame.id in observed:
            cues.append("visual observation")
        if cues:
            reasons[frame.id] = cues
    eligible = {frame.id: frame for frame in frames if frame.id in reasons}
    similar = similar or {}
    interactive = bool(INTERACTION.search(text)) and limit >= 3
    singles = limit - (SEQUENCE_FRAMES - 1) if interactive else limit

    def score(key: str) -> float:
        found = labels[key]
        fresh = [words for words in found if words not in seen]
        return (
            3 * len(set(reasons_for(found)) - {"interface text", "slide text"})
            + min(len(fresh), 12) * 0.5
            + min(sum(technical_score(found[words]) for words in fresh), 12) * 0.5
            + (key in observed)
        )

    seen: set[str] = set()
    chosen: list[str] = []
    remaining = dict(eligible)

    def fill(maximum: int, kept: list[str]) -> None:
        while remaining and len(chosen) < maximum:
            key = max(remaining, key=lambda name: (score(name), -remaining[name].seconds))
            del remaining[key]
            if any(
                repeats(labels[key], labels[other])
                or (
                    similar.get(key, key) == similar.get(other, other)
                    and labels[key].keys() == labels[other].keys()
                )
                for other in {*chosen, *kept}
            ):
                continue
            chosen.append(key)
            seen.update(labels[key])

    fill(singles, [])
    sequence = interaction(chosen, eligible, labels) if interactive else []
    # Use whatever the sequence left over.
    fill(limit - len(set(sequence) - set(chosen)), sequence)
    result = [
        {
            "frame": eligible[key],
            "reasons": reasons[key],
            "sequence": sequence.index(key) + 1 if key in sequence else None,
        }
        for key in {*chosen, *sequence}
    ]
    return sorted(result, key=lambda item: item["frame"].seconds)


def interaction(
    chosen: list[str], eligible: dict[str, Frame], labels: dict[str, dict[str, str]]
) -> list[str]:
    """Find nearby frames of one screen whose text changes, in chronological order."""
    ordered = sorted(eligible, key=lambda key: eligible[key].seconds)
    best: list[str] = []
    for key in chosen:
        run = [key]
        position = ordered.index(key)
        for other in ordered[position + 1 :]:
            close = eligible[other].seconds - eligible[run[-1]].seconds <= 4
            same_screen = 0.35 <= overlap(labels[run[-1]], labels[other])
            if not close or not same_screen or len(run) == SEQUENCE_FRAMES:
                break
            if labels[other].keys() != labels[run[-1]].keys():
                run.append(other)
        if len(run) > len(best):
            best = run
    return best if len(best) > 1 else []


def visual_id(source: str, digest: str) -> str:
    return f"visual-{hashlib.sha256(f'{source}:{digest}'.encode()).hexdigest()[:24]}"


def share_file(source: Path, target: Path, *, link: bool = True) -> None:
    """Publish a file under a second name, copying only when the volume requires it."""
    if target.exists():
        return
    if link:
        try:
            os.link(source, target)
            return
        except FileExistsError:
            return
        except OSError:
            pass
    with tempfile.TemporaryDirectory(prefix=".akb-copy-", dir=target.parent) as directory:
        staged = Path(directory) / target.name
        shutil.copyfile(source, staged)
        if not target.exists():
            staged.rename(target)


def retain(workspace: Path, source: str, chosen: list[dict], index: list[dict], ocr: list[dict]):
    """Keep full-quality files for the chosen frames and describe where each one came from."""
    if not chosen:
        return []
    folder = managed_child(managed_child(workspace, "visuals"), source)
    folder.mkdir(parents=True, exist_ok=True)
    entries = {entry["id"]: entry for entry in index}
    lines = {frame["id"]: frame["lines"] for frame in ocr}
    result = []
    for item in chosen:
        frame = item["frame"]
        digest = entries[frame.id]["sha256"]
        identifier = visual_id(source, digest)
        name = f"{identifier}{frame.path.suffix.lower()}"
        share_file(frame.path, managed_child(folder, name))
        result.append(
            {
                "id": identifier,
                "file": f"visuals/{source}/{name}",
                "sha256": digest,
                "seconds": frame.seconds,
                "frame_id": frame.id,
                "also_at": [
                    entry["seconds"] for entry in index if entry["same_image_as"] == frame.id
                ],
                "evidence_ids": [
                    f"ocr-{frame.id}-{number}"
                    for number, _ in enumerate(lines.get(frame.id, []), 1)
                ],
                "reasons": item["reasons"],
                "sequence": item["sequence"],
                "selection": "automatic",
            }
        )
    return result


def save_visuals(conn: sqlite3.Connection, record: dict) -> None:
    """Index retained frames. The reader's review survives a new selection."""
    source = record["source_id"]
    current = {item["id"]: item for item in record.get("visual_references", [])}
    stamp = now()
    with conn:
        stored = {
            row["id"]: row
            for row in conn.execute("SELECT * FROM visuals WHERE source_id = ?", (source,))
        }
        for key, item in current.items():
            payload = json_text(item)
            old = stored.get(key)
            if old is None:
                conn.execute(
                    "INSERT INTO visuals(id, source_id, file, sha256, seconds, payload, "
                    "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (key, source, item["file"], item["sha256"], item["seconds"], payload)
                    + (stamp, stamp),
                )
            elif not old["selected"] or old["payload"] != payload:
                conn.execute(
                    "UPDATE visuals SET selected = 1, payload = ?, updated_at = ? WHERE id = ?",
                    (payload, stamp, key),
                )
        for key in stored.keys() - current.keys():
            if stored[key]["selected"] and stored[key]["review"] != "verified":
                conn.execute(
                    "UPDATE visuals SET selected = 0, updated_at = ? WHERE id = ?", (stamp, key)
                )


def review_visual(conn: sqlite3.Connection, key: str, review: str) -> str:
    """Record a reader's decision and return the source ID for the caller."""
    if review not in {"verified", "rejected", "automatic"}:
        raise RequestError("Choose verified, rejected or automatic.")
    with conn:
        row = conn.execute("SELECT source_id, review FROM visuals WHERE id = ?", (key,)).fetchone()
        if row is None:
            raise RequestError("No visual reference matches that ID.", "not_found")
        if row["review"] != review:
            conn.execute(
                "UPDATE visuals SET review = ?, updated_at = ? WHERE id = ?", (review, now(), key)
            )
    return row["source_id"]


def visuals_for(conn: sqlite3.Connection, workspace: Path, source: str) -> list[dict]:
    """List the retained frames to show, in source order."""
    result = []
    for row in conn.execute(
        "SELECT * FROM visuals WHERE source_id = ? AND selected = 1 AND review != 'rejected' "
        "ORDER BY seconds, id",
        (source,),
    ):
        path = managed_file(workspace, row["file"])
        if path.is_file():
            result.append({**json.loads(row["payload"]), "review": row["review"], "path": path})
    return result
