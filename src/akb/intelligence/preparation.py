"""Derive contextual evidence and select technical frames without rewriting originals."""

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field

from akb.intelligence.candidates import CODE, SETTING, TOOL, URL
from akb.intelligence.evidence import Evidence
from akb.intelligence.ocr import Frame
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


def settled_frames(
    frames: list[Frame], changes: dict[str, float] | None, limit: int
) -> list[Frame]:
    """Choose frames that show a new screen state, away from the opening hook and closing call."""
    if len(frames) <= limit:
        return list(frames)
    edge = max(1, round(len(frames) * 0.1))
    interior = frames[edge:-edge] if len(frames) - 2 * edge >= limit else frames[1:-1] or frames
    scores = [changes.get(frame.id) for frame in interior] if changes else []
    if not scores or None in scores or not any(scores):
        # Without a picture change to follow, the middle of equal parts covers the video.
        return [interior[int((n + 0.5) * len(interior) / limit)] for n in range(limit)]
    # A shot begins where the picture changes. Its middle shows the settled state.
    threshold = max(0.06, sorted(scores)[int(len(scores) * 0.75)])
    shots: list[list[int]] = [[0]]
    for position, score in enumerate(scores[1:], 1):
        if score >= threshold:
            shots.append([])
        shots[-1].append(position)
    span = max(1.0, interior[-1].seconds - interior[0].seconds)
    weighted = [
        (interior[shot[len(shot) // 2]], scores[shot[0]] + 0.02 * min(len(shot), 5))
        for shot in shots
    ]
    chosen: list[Frame] = []
    while weighted and len(chosen) < limit:

        def value(item: tuple[Frame, float]) -> float:
            frame, weight = item
            distance = min(
                (abs(frame.seconds - other.seconds) / span for other in chosen), default=0
            )
            return weight + 0.3 * distance

        best = max(weighted, key=value)
        weighted.remove(best)
        chosen.append(best[0])
    return sorted(chosen, key=lambda frame: frame.seconds)


def technical_frames(
    frames: list[Frame], ocr: list[dict], limit: int, changes: dict[str, float] | None = None
) -> list[Frame]:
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
        return settled_frames(frames, changes, limit)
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
        if len(chosen) == limit - 1 and chosen and changes:
            # Reserve one view for a distinct shot with little OCR, such as a diagram.
            graphical = [frame for frame in available if not words.get(frame.id)]
            if graphical:
                candidates = settled_frames(frames, changes, min(len(frames), limit + 1))
                fresh_shots = [frame for frame in candidates if frame in graphical]
                if fresh_shots:
                    available = fresh_shots
        frame = max(available, key=score)
        available.remove(frame)
        chosen.append(frame)
        seen.update(words.get(frame.id, {}))
    return sorted(chosen, key=lambda frame: frame.seconds)


MIN_PART = 64
LINE_BREAKS = (
    re.compile(r"[.!?][\"'”’)]?\s+"),
    re.compile(r"\s+"),
    re.compile(r"[;,}\])>|]"),
)


def breaks_character(text: str, at: int) -> bool:
    """Tell whether a cut here separates code points that only mean something together."""
    before, after = text[at - 1], text[at]
    if before.isascii() and after.isascii():
        return before == "\r" and after == "\n"
    if not before.isascii():
        # In wrongly decoded text, one character is a sequence that such bytes continue.
        for encoding in ("latin-1", "cp1252"):
            byte = after.encode(encoding, "ignore")
            if byte and 0x80 <= byte[0] <= 0xBF:
                return True
    return (
        unicodedata.category(after).startswith("M")
        or "\u200d" in (before, after)
        or "\u1160" <= after <= "\u11ff"
        or "\U0001f3fb" <= after <= "\U0001f3ff"
        or ("\U0001f1e6" <= before <= "\U0001f1ff" and "\U0001f1e6" <= after <= "\U0001f1ff")
    )


def part_end(text: str, start: int, room: int) -> int:
    """End a part after the last whole line that fits, or inside a line that is too long itself."""
    end = start + room
    if end >= len(text):
        return len(text)
    for mark in ("\n", "\r"):
        at = text.rfind(mark, start, end) + 1
        if at > start and not breaks_character(text, at):
            return at
    middle = start + room // 2
    for pattern in LINE_BREAKS:
        found = [match.end() for match in pattern.finditer(text, middle, end)]
        for at in reversed(found):
            if not breaks_character(text, at):
                return at
    return next((at for at in range(end, middle, -1) if not breaks_character(text, at)), end)


@dataclass
class Chunks:
    """Bounded model input. spans holds the raw position of each part of a divided text."""

    texts: list[dict[str, str]] = field(default_factory=list)
    spans: list[dict[str, tuple[int, int]]] = field(default_factory=list)
    limited: bool = False
    line_divided: bool = False


def synthesis_chunks(evidence: list[Evidence], total: int, chunk_limit: int) -> Chunks:
    """Divide evidence into requests of at most chunk_limit characters, and total for all of them."""
    # Keep captions and contextual speech ahead of highly repetitive OCR subtitles.
    ranked = [item for item in evidence if item.kind in {"caption", "speech_group"}]
    ranked.extend(
        sorted(
            (item for item in evidence if item.kind == "ocr"),
            key=lambda item: -technical_score(item.raw),
        )
    )
    result = Chunks()
    seen = set()
    used = 0

    def add(item: Evidence, text: str, span: tuple[int, int] | None = None) -> bool:
        nonlocal total, used
        size = len(text) + len(item.id) + 12
        if size > total:
            return False
        if not result.texts or used + size > chunk_limit or item.id in result.texts[-1]:
            result.texts.append({})
            result.spans.append({})
            used = 0
        result.texts[-1][item.id] = text
        if span is not None:
            result.spans[-1][item.id] = span
        used += size
        total -= size
        return True

    def part(item: Evidence, start: int, room: int) -> tuple[int, str]:
        """Return the end of the next part and its display text, which must fit as well."""
        size = room
        while True:
            end = part_end(item.raw, start, size)
            raw = item.raw[start:end]
            text = raw if item.kind == "ocr" else display_text(raw)
            if len(text) <= room:
                return end, text
            size = max(1, size * room // len(text) - 1)

    long: list[tuple[Evidence, int]] = []
    for item in ranked:
        text = item.normalized
        key = match_key(text).casefold()
        if not key or key in seen or (item.kind == "ocr" and len(key) < 8):
            continue
        seen.add(key)
        room = chunk_limit - len(item.id) - 12
        if len(text) <= room:
            if not add(item, text):
                result.limited = True
            continue
        end, text = part(item, 0, room)
        long.append((item, end if add(item, text, (0, end)) else 0))
    # The rest of a long text comes last, so it cannot displace shorter evidence.
    for item, start in long:
        while start < len(item.raw):
            room = min(chunk_limit, total) - len(item.id) - 12
            if room < MIN_PART:
                result.limited = True
                break
            end, text = part(item, start, room)
            if text.strip():
                add(item, text, (start, end))
            start = end
    result.line_divided = any(
        end < len(item.raw) and item.raw[end - 1] not in "\r\n"
        for item, _ in long
        for spans in result.spans
        if item.id in spans
        for end in (spans[item.id][1],)
    )
    return result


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
