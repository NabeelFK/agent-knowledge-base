"""Conservative display normalization and exact source-span recovery."""

import re
from difflib import SequenceMatcher

from akb.importers.instagram import normalize_text

BULLET = re.compile(
    r"^[ \t]*(?:[-*+•–—▪▫◦‣·●○■□◆◇★☆✦✧✩✶✷✸✓✔✅☑👉➤➜→▶►]\ufe0f?|\d{1,3}[.)]|\d\ufe0f?\u20e3)(?=[ \t]|$)[ \t]*"
)
PUNCTUATION = str.maketrans("‘’“”‐‑–—\u00a0", "''\"\"---- ")
FRAGMENT = re.compile(
    r"^(?:(?:and|or|but|so)\s+)?(?:it|this|that|they|he|she|these|those)\b"
    r"|^(?:because|although|while|which|where|without|instead of)\b"
    r"|^(?:for|with|from|after|before|to do)\s+(?:that|this|it)\s*(?:,|\b(?:i|we|you|they)\b)",
    re.I,
)


def display_text(raw: str) -> str:
    # Repair per line when a valid emoji elsewhere precludes a whole-caption reversal.
    text = normalize_text(raw.replace("\r\n", "\n").replace("\r", "\n"))
    if text == raw or any(c in text for c in ("Ã", "â", "ð", "\u0080")):
        text = "\n".join(normalize_text(line) for line in text.split("\n"))
    return text


def match_key(text: str) -> str:
    return " ".join(display_text(text).translate(PUNCTUATION).split())


def raw_lines(text: str) -> list[str]:
    # str.splitlines also breaks on control characters that occur inside mis-encoded emoji.
    return re.findall(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+$", text)


def unwrapped(quote: str) -> str:
    """Drop quotation marks that a model placed around an otherwise verbatim excerpt."""
    match = re.fullmatch(r"\s*(?:\"(.+)\"|“(.+)”|'(.+)')\s*", quote, re.S)
    return next(group for group in match.groups() if group) if match else quote


def source_span(quote: str, raw: str, *, exact: bool = False) -> tuple[int, int] | None:
    if not quote.strip():
        return None
    if (start := raw.find(quote)) >= 0:
        return start, start + len(quote)
    if exact:
        return None
    text = display_text(raw)
    desired = match_key(quote)
    if not desired:
        return None
    # Whitespace folding carries the source indices of each non-whitespace character.
    needle = re.compile(r"\s+".join(re.escape(token) for token in desired.split()))
    match = needle.search(text.translate(PUNCTUATION))
    if not match:
        return None
    if text == raw:
        return match.span()
    indices: dict[int, tuple[int, int]] = {}
    for tag, r1, r2, n1, n2 in SequenceMatcher(None, raw, text, autojunk=False).get_opcodes():
        for i in range(max(n1, match.start()), min(n2, match.end())):
            indices[i] = (r1 + i - n1, r1 + i - n1 + 1) if tag == "equal" else (r1, r2)
    if not indices:
        return None
    start = min(item[0] for item in indices.values())
    end = max(item[1] for item in indices.values())
    return (start, end) if match_key(raw[start:end]) == desired else None


def whole_statement(raw: str, start: int, end: int) -> bool:
    wording = BULLET.sub("", display_text(raw[start:end]).strip())
    if len(wording.split()) < 3:
        return False
    before = raw[:start].rstrip(" \t")
    prefix = re.split(r"[\r\n]", raw[:start])[-1]
    after = raw[end:].lstrip(" \t")
    at_start = not before or before.endswith((".", "!", "?", "\r", "\n"))
    at_start = at_start or bool(BULLET.fullmatch(display_text(prefix).strip()))
    at_end = not after or after.startswith((".", "!", "?", "\r", "\n"))
    at_end = at_end or wording.endswith((".", "!", "?"))
    if not at_start or not at_end:
        return False
    return not wording.endswith((",", ":", "…")) and not re.search(
        r"\b(?:to|and|or|the|for|as|which|when|if|that|of)$",
        wording,
        re.I,
    )


# Words of ordinary speech. A narrated list names things and has none of them.
SPOKEN = re.compile(
    r"\b(?:i|we|you|he|she|it|they|this|that|these|those|is|are|was|were|am|be|been|have|has|had"
    r"|do|does|did|will|would|can|could|should|so|well|like|okay|ok|yeah|um|uh|just|really"
    r"|actually|basically|literally|because|but|if|when|then|there|here|what|who)\b"
    r"|\w['’](?:s|re|ve|ll|m|d|t)\b",
    re.I,
)
MIN_LISTED = 5


def narrated_list(raw: str, start: int, end: int) -> bool:
    """Recognize a spoken list of short items, which a transcript often ends with a comma.

    The excerpt has to begin and end between two items, so that no item is cut.
    """
    before, after = raw[:start].rstrip(), raw[end:].lstrip(" \t")
    wording = raw[start:end].strip()
    if before and not before.endswith((",", ";", ".", "!", "?", ":")):
        return False
    if after.strip() and not (wording.endswith((",", ";")) or after.startswith((",", ";", "."))):
        return False
    items = [" ".join(item.split()) for item in re.split(r"[,;]", wording.rstrip(",;. \r\n"))]
    items[-1] = re.sub(r"^(?:and|or)\s+", "", items[-1], flags=re.I)
    return (
        len({item.casefold() for item in items}) >= MIN_LISTED
        and all(1 <= len(item.split()) <= 5 and re.search(r"[^\W\d_]{2}", item) for item in items)
        and not any(SPOKEN.search(item) or re.search(r"[.!?:]", item) for item in items)
    )


def needs_context(text: str) -> bool:
    return bool(FRAGMENT.match(BULLET.sub("", display_text(text)).strip()))


def preceding_statement(raw: str, start: int, *, wrapped: bool = False) -> tuple[int, int] | None:
    """Locate the sentence before a source offset. Transcript lines can wrap mid-sentence."""
    end = len(raw[:start].rstrip())
    if not end:
        return None
    boundary = r"[.!?][\"'’”]?\s+" if wrapped else r"[.!?][\"'’”]?\s+|[\r\n]+"
    breaks = [match.end() for match in re.finditer(boundary, raw[:end])]
    begin = breaks[-1] if breaks else 0
    return (begin, end) if raw[begin:end].strip() else None


def statement_spans(raw: str, start: int, end: int) -> list[tuple[int, int]]:
    """Split a long excerpt at blank lines and list items, keeping wrapped prose together."""
    spans: list[tuple[int, int]] = []
    previous_listed = False
    fresh = True
    offset = start
    for line in raw_lines(raw[start:end]):
        content = line.strip()
        left = offset + len(line) - len(line.lstrip())
        offset += len(line)
        if not content:
            fresh = True
            continue
        listed = bool(BULLET.match(display_text(line)))
        right = left + len(content)
        if spans and not (fresh or listed or previous_listed):
            spans[-1] = (spans[-1][0], right)
        else:
            spans.append((left, right))
        previous_listed, fresh = listed, False
    return [span for span in spans if not re.fullmatch(r"(?:#\w+\s*)+", raw[slice(*span)])]
