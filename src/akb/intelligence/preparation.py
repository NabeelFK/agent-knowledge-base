"""Derive contextual evidence and select technical frames without rewriting originals."""

import re
from collections import Counter

from akb.intelligence.candidates import CODE, SETTING, TOOL, URL
from akb.intelligence.evidence import Evidence
from akb.intelligence.ocr import Frame, sample
from akb.intelligence.spans import BULLET, display_text, match_key


def speech_evidence(transcript: str) -> list[Evidence]:
    lines = [
        Evidence(f"transcript-{n}", "transcript", line)
        for n, line in enumerate(transcript.splitlines(keepends=True), 1)
    ]
    groups = []
    pending: list[Evidence] = []
    length = 0

    def append_group() -> None:
        if pending:
            groups.append(
                Evidence(
                    f"speech-{len(groups) + 1}",
                    "speech_group",
                    "".join(line.raw for line in pending),
                    parents=tuple(line.id for line in pending),
                )
            )
            pending.clear()

    for line in lines:
        if not line.raw.strip():
            append_group()
            length = 0
            continue
        if pending and length + len(line.raw) > 1000:
            append_group()
            length = 0
        pending.append(line)
        length += len(line.raw)
        if re.search(r"[.!?][\"']?$", line.raw.strip()):
            append_group()
            length = 0
    append_group()
    return lines + groups


def ocr_evidence(frames: list[dict]) -> list[Evidence]:
    evidence = []
    for frame in frames:
        identifier = frame["id"]
        seconds = frame["seconds"]
        positioned = []
        for n, line in enumerate(frame["lines"], 1):
            item = Evidence(f"ocr-{identifier}-{n}", "ocr", line["raw"], seconds, identifier)
            evidence.append(item)
            x, y = zip(*line["polygon"], strict=True)
            positioned.append((min(y), min(x), max(y), max(x), item))
        # Stay inside one column and only group nearby code-shaped lines.
        last = None
        block: list[Evidence] = []

        def flush() -> None:
            if len(block) > 1:
                evidence.append(
                    Evidence(
                        f"block-{block[0].id}",
                        "ocr_block",
                        "\n".join(item.raw for item in block),
                        seconds,
                        identifier,
                        tuple(item.id for item in block),
                    )
                )
            block.clear()

        for top, left, bottom, right, item in sorted(positioned, key=lambda p: (p[0], p[1])):
            code = CODE.search(item.raw) or (
                block and re.match(r"^\s*[{}()[\]]|^\s{2,}\S", item.raw)
            )
            if not code:
                flush()
                last = None
                continue
            if last:
                old_top, old_left, old_bottom, old_right = last
                height = max(1, old_bottom - old_top, bottom - top)
                if (
                    top - old_bottom > height * 1.5
                    or top <= old_top
                    or (
                        min(old_right, right) <= max(old_left, left)
                        and abs(old_left - left) > height
                    )
                ):
                    flush()
            block.append(item)
            last = (top, left, bottom, right)
        flush()
    return evidence


def technical_score(text: str) -> int:
    return (
        6 * bool(CODE.search(text))
        + 4 * bool(SETTING.search(text))
        + 3 * bool(TOOL.search(text))
        + 4 * bool(URL.search(text))
        + 2 * bool(BULLET.match(text))
        + 2
        * bool(
            re.search(
                r"\b(?:interface|navigation|workflow|animation|component|menu|button|prompt|layout|diagram|dashboard|settings)\b",
                text,
                re.I,
            )
        )
    )


def visual_added_value(ocr: list[dict], captions: list[str]) -> bool:
    caption = match_key(" ".join(captions)).casefold()
    for frame in ocr:
        labels = {
            match_key(line["raw"]).casefold(): technical_score(line["raw"])
            for line in frame["lines"]
            if line["confidence"] >= 0.82
            and 1 <= len(line["raw"].split()) <= 7
            and match_key(line["raw"]).casefold() not in caption
        }
        if sum(value > 0 for value in labels.values()) >= 3 or len(labels) >= 18:
            return True
    return False


def technical_frames(frames: list[Frame], ocr: list[dict], limit: int) -> list[Frame]:
    if not frames:
        return []
    words = {
        frame["id"]: {
            match_key(line["raw"]): technical_score(line["raw"])
            for line in frame["lines"]
            if line["confidence"] >= 0.60 and len(line["raw"].strip()) >= 4
        }
        for frame in ocr
    }
    frequency = Counter(word for frame in words.values() for word in frame)
    if not any(score for frame in words.values() for score in frame.values()):
        # Interior samples avoid common title cards and calls to action.
        interior = frames[1:-1] if len(frames) > 2 else frames
        return sample(interior, limit)
    span = max(1, frames[-1].seconds - frames[0].seconds)
    seen: set[str] = set()
    chosen: list[Frame] = []

    def score(frame: Frame) -> float:
        text = words.get(frame.id, {})
        weighted = sorted(
            (
                (1 + value) / (1 + frequency[word] / 3)
                for word, value in text.items()
                if word not in seen
            ),
            reverse=True,
        )
        diversity = min((abs(frame.seconds - other.seconds) / span for other in chosen), default=0)
        return sum(weighted[:12]) + 2 * diversity - (0.7 if frame in (frames[0], frames[-1]) else 0)

    available = list(frames)
    while available and len(chosen) < limit:
        frame = max(available, key=score)
        available.remove(frame)
        chosen.append(frame)
        seen.update(words.get(frame.id, {}))
    return sorted(chosen, key=lambda frame: frame.seconds)


def synthesis_chunks(
    evidence: list[Evidence], total: int, chunk_limit: int
) -> tuple[list[dict], bool]:
    # Keep captions and contextual speech ahead of highly repetitive OCR subtitles.
    ranked = [item for item in evidence if item.kind in {"caption", "speech_group"}]
    ranked.extend(
        sorted(
            (item for item in evidence if item.kind == "ocr"),
            key=lambda item: -technical_score(item.raw),
        )
    )
    seen = set()
    chunks: list[dict] = []
    chunk: dict[str, str] = {}
    used = limited = 0
    for item in ranked:
        text = item.normalized
        key = match_key(text).casefold()
        if not key or key in seen or (item.kind == "ocr" and len(key) < 8):
            continue
        seen.add(key)
        # Never supply a clipped line as if it were complete evidence.
        overhead = len(item.id) + 12
        if len(text) + overhead > chunk_limit:
            lines = text.splitlines(keepends=True)
            text = ""
            for line in lines:
                if len(text) + len(line) + overhead > chunk_limit:
                    break
                text += line
            limited = 1
        size = len(text) + overhead
        if not text or size > total:
            limited = 1
            continue
        if chunk and used + size > chunk_limit:
            chunks.append(chunk)
            chunk = {}
            used = 0
        chunk[item.id] = text
        used += size
        total -= size
    if chunk:
        chunks.append(chunk)
    return chunks, bool(limited)


def spelling_conflicts(evidence: list[Evidence]) -> list[dict]:
    # Compare repeated named concepts across channels, without changing either spelling.
    from difflib import SequenceMatcher

    phrase = re.compile(r"\b([A-Z][a-z]{2,}['’]s (?:[Ll]aw|[Rr]ule|[Tt]heorem))\b")
    written: dict[str, str] = {}
    speech: dict[str, str] = {}
    for item in evidence:
        target = (
            speech
            if item.kind == "transcript"
            else written
            if item.kind in {"caption", "ocr"}
            else None
        )
        if target is not None:
            for match in phrase.findall(display_text(item.raw)):
                target.setdefault(match, item.id)
    return [
        {"written": a, "transcript": b, "evidence_ids": [written[a], speech[b]]}
        for a in written
        for b in speech
        if match_key(a).lower() != match_key(b).lower()
        and SequenceMatcher(None, match_key(a).lower(), match_key(b).lower()).ratio() >= 0.82
    ]
