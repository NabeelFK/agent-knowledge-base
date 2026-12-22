"""Render a reviewable note from validated knowledge and keep raw data separate."""

import html
import json
import re
from collections import Counter
from pathlib import Path

from akb.intelligence.candidates import CODE, gated
from akb.intelligence.evidence import content_words
from akb.intelligence.spans import BULLET, display_text, match_key, needs_context
from akb.paths import managed_child
from akb.records import attributed

CATEGORY_FOLDERS = {
    "design": ("01 - Knowledge", "UI and UX"),
    "ai": ("01 - Knowledge", "AI Engineering"),
    "development": ("01 - Knowledge", "Development"),
    "tools": ("06 - Resources", "Tools"),
    "other": ("01 - Knowledge",),
}
HEADERS = {
    "summary": "Overview",
    "concepts": "Key concepts",
    "claims": "Source observations",
    "recommendations": "Source-provided recommendations",
}
# Under a synthesized summary, the same excerpts are the evidence for it.
SUPPORT_HEADERS = {
    "summary": "Summary excerpts",
    "concepts": "Concept excerpts",
    "claims": "Source observations",
    "recommendations": "Source-provided recommendations",
}

NOTE_TEXT_LIMIT = 40000

TITLE_WORDS = set(
    "about and approach are basics best building concept concepts design effect effects example "
    "examples explained for from guide how idea ideas into list method methods notes overview "
    "pattern patterns practice practices principle principles reference strategies strategy "
    "technique techniques terms that the through tip tips tool tools using versus what when why "
    "with without workflow workflows your".split()
)


def inflected(word: str, other: str) -> bool:
    """Match simple forms such as app and apps or test and testing."""
    short, long = sorted((word, other), key=len)
    return (
        len(short) >= 3
        and short.isalpha()
        and long.removeprefix(short) in {"s", "es", "d", "ed", "er", "ers", "ing"}
    )


def grounded_title(title: str, evidence: str) -> bool:
    """Accept a proposed title only when its specific terms occur in the source."""
    words = re.findall(r"[^\W_]+", match_key(title).casefold())
    known = set(re.findall(r"[^\W_]+", match_key(evidence).casefold()))
    stems = {word[:5] for word in known if len(word) >= 5}
    specific = [word for word in words if word not in TITLE_WORDS and len(word) > 2]
    return (
        2 <= len(words) <= 14
        and bool(specific)
        and valid_title(title, minimum=2)
        and all(
            word in known
            or (len(word) >= 5 and word[:5] in stems)
            or any(inflected(word, other) for other in known)
            for word in words
            if word not in TITLE_WORDS and (len(word) > 2 or word.isdigit())
        )
    )


def descriptive_title(post: dict, knowledge: dict) -> str:
    if written := (knowledge.get("synthesis") or {}).get("title"):
        return shorten(written)
    if knowledge.get("title"):
        return shorten(knowledge["title"])
    captions = display_text("\n".join(post.get("captions_original", [])))
    written = re.split(r"[\r\n]+|(?<=[.!?])\s+", captions)
    excerpts = [
        BULLET.sub("", item["display"]).strip()
        for field in ("concepts", "recommendations", "claims", "summary")
        for item in knowledge.get(field, [])[:2]
    ]
    for text in (*written, *excerpts):
        if valid_title(text):
            return shorten(text)
    return {
        "design": "Interface design reference",
        "ai": "AI workflow reference",
        "tools": "Technical tool reference",
        "development": "Software development reference",
    }.get(knowledge.get("category", "other"), "Technical source reference")


def valid_title(text: str, minimum: int = 3) -> bool:
    return (
        len(text.split()) >= minimum
        and not text.rstrip().endswith(":")
        and not text.lstrip().startswith(("#", "http"))
        and not re.match(r"^\s*(?:follow|save this)\b", text, re.I)
        and not (gated(text) or needs_context(text) or CODE.search(text))
    )


def shorten(text: str) -> str:
    plain = re.sub(
        r"(?:https?://\S+|#[\w]+|[\x00-\x1f\x7f]|[\u202a-\u202e\u2066-\u2069])", " ", text
    )
    words = " ".join(plain.split()).strip(" .?!–—")
    if len(words) > 78:
        words = words[:78].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"
    return words or "Technical source reference"


def fence(text: str) -> str:
    marker = "\x60" * max(3, 1 + max((len(run) for run in re.findall(r"\x60+", text)), default=0))
    return f"{marker}\n{text}\n{marker}\n"


def markdown(text: str) -> str:
    # Prevent wiki links, embeds, HTML, and list/heading injection from source text.
    text = " ".join(text.split())
    plain = html.escape(text, quote=False)
    # Two percent signs open an Obsidian comment that would hide the rest of the note.
    return re.sub(r"([\\\x60*_\[\]#|{}$~]|%(?=%)|(?<=%)%)", r"\\\1", plain)


def creator_name(creator: dict | str) -> str | None:
    """Join the known names. Sources added by URL store one plain name."""
    if isinstance(creator, str):
        return creator or None
    for field in ("display_name", "username"):
        value = creator.get(field)
        names = [value] if isinstance(value, str) else value or []
        if names:
            return ", ".join(names)
    return None


def properties(meta: dict) -> str:
    lines = [f"{field}: {json.dumps(value, ensure_ascii=False)}" for field, value in meta.items()]
    return "\n".join(["---", *lines, "---", ""])


def literal(text: str, uri: str) -> list[str]:
    if len(text) <= NOTE_TEXT_LIMIT:
        return [fence(text)]
    return [
        fence(text[:NOTE_TEXT_LIMIT]),
        f"Shortened for display. [Open the complete file]({uri})",
    ]


def original_content(record: dict, original: dict | None) -> list[str]:
    """Show what the user imported, separately from anything derived from it."""
    imported = record["imported"]
    parts = ["", "## Imported content", ""]
    if imported["description"]:
        parts.extend([markdown(imported["description"]), ""])
    if imported["kind"] == "url":
        parts.extend([f"\x60{record['source_url']}\x60", "", "AKB has not opened this link."])
    elif original and original["embed"]:
        parts.append(original["embed"])
    elif original and original["text"] is not None:
        parts.extend(literal(original["text"], original["uri"]))
    else:
        parts.append("The stored original file is missing.")
    return parts


def registry_sections(registry: list[dict]) -> list[str]:
    """List the resources of one source with their state in the registry."""
    parts = []
    groups = (
        ("Tools and repositories", {"visible-link", "included", "local"}),
        ("Missing resources", {"gated", "missing"}),
    )
    for heading, states in groups:
        rows = []
        for item in registry:
            if item["availability"] not in states:
                continue
            details = [markdown(item["name"])]
            if item["type"] != item["name"]:
                details.append(item["type"].replace("-", " "))
            if item["url"]:
                details.append(f"\x60{item['url']}\x60")
            if "gated" in states:
                access = item["references"][0]["access"] if item["references"] else "missing"
                details.append(access.replace("-", " "))
                if keyword := next((r["keyword"] for r in item["references"] if r["keyword"]), ""):
                    details.append(f"keyword {markdown(keyword)}")
            details.append(item["acquisition"].replace("-", " "))
            details.append(
                "verified by you" if item["verification"] == "verified" else "not verified"
            )
            rows.append(f"- {' · '.join(details)} · \x60{item['id']}\x60")
        if rows:
            parts.extend(["", f"## {heading}", "", *rows])
    acquired = [(item, found) for item in registry for found in item["attachments"]]
    if acquired:
        parts.extend(
            [
                "",
                "## Acquired resources",
                "",
                "You supplied these. The source did not show them, and AKB has not verified them.",
            ]
        )
        for item, found in acquired:
            title = found["filename"] or item["name"]
            parts.extend(["", f"### {markdown(title)}", ""])
            parts.append(
                f"For {markdown(item['name'])} \x60{item['id']}\x60 · {markdown(found['method'])}"
                f" · added {found['added_at'][:10]}"
            )
            if found["description"]:
                parts.extend(["", markdown(found["description"])])
            content = found.get("content")
            parts.append("")
            if found["kind"] == "url":
                parts.append(f"\x60{found['value']}\x60")
            elif content and content["embed"]:
                parts.append(content["embed"])
            elif content and content["text"] is not None:
                parts.extend(literal(content["text"], content["uri"]))
            else:
                parts.append("The stored file is missing.")
    return parts


def timestamp(seconds: float) -> str:
    minutes, rest = divmod(seconds, 60)
    return f"{int(minutes):02}:{rest:06.3f}".rstrip("0").rstrip(".")


def evidence_index(root: Path | None, name: str) -> dict:
    if root is None:
        return {}
    try:
        raw = json.loads(managed_child(root, name).read_bytes())
    except (OSError, ValueError, RecursionError):
        return {}
    rows = raw.get("text") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        return {}
    return {
        row["id"]: row for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str)
    }


class Citations:
    """Number sources on first use, keeping exact IDs in non-rendered comments."""

    def __init__(self, index: dict):
        self.index = index
        self.numbers: dict[str, int] = {}

    def __call__(self, *keys: str) -> str:
        return "".join(
            f"[^{self.numbers.setdefault(key, len(self.numbers) + 1)}]"
            for key in dict.fromkeys(keys)
        )

    def statement(self, entry: dict) -> str:
        for key, frame in zip(
            (key for key in entry.get("evidence", []) if key.startswith("visual-")),
            entry.get("frames", []),
        ):
            self.index[key] = {"kind": "visual", "seconds": frame["seconds"]}
        return self(*entry.get("evidence", []))

    def definitions(self) -> list[str]:
        rows = []
        for key, number in self.numbers.items():
            item = self.index.get(key, {})
            label = {
                "caption": "Source caption",
                "transcript": "Transcript",
                "speech_group": "Spoken passage",
                "ocr": "On-screen text (verify)",
                "visual": "Visual observation (unverified)",
            }.get(item.get("kind") or key.split("-")[0], "Source excerpt")
            if isinstance(seconds := item.get("seconds"), (int, float)):
                label += f" at {timestamp(seconds)}"
            elif key.rpartition("-")[2].isdigit():
                label += " " + key.rpartition("-")[2]
            if item.get("kind") == "ocr" and item.get("raw"):
                label += " (" + markdown(shorten(item["raw"])) + ")"
            suffix = f" <!-- {key} -->" if re.fullmatch(r"[\w.-]+", key) and "--" not in key else ""
            rows.append(f"[^{number}]: {label}{suffix}")
        return rows


READING_CUES = {
    "toggle": "Use the track as a reference when checking the shape and position of the toggle.",
    "button": "Check the space around the button to see where it could move without covering nearby controls.",
    "skeleton": "Compare placeholder and content dimensions to check for possible layout shifts.",
    "card": "Check the spacing inside the card to see which elements read as a group.",
    "menu": "Compare the spacing of menu items to check whether the choices are easy to distinguish.",
    "icon": "Use the edges of the control to check the alignment of its icon.",
}


# Text about the overlay or the speaker says nothing about the demonstrated screen.
OVERLAY = re.compile(
    r"\b(?:captions?|subtitles?|overla(?:y|ys|id)|headline|title (?:card|text)|on-screen (?:text|title))\b"
    r"|\b(?:person|man|woman|presenter|speaker|face|desk|shel(?:f|ves)|background)\b",
    re.I,
)
# A still cannot show motion, so a heading never repeats a claim about it.
MOTION = re.compile(
    r"\b(?:slid(?:es|ing) (?:in|into|out|up|down|open|over|across)|animat\w+|mov(?:es|ing)"
    r"|transition(?:s|ing) (?:to|into|from)|expand(?:s|ing)|collaps(?:es|ing)|fad(?:es|ing)"
    r"|appears?|disappears?|morph\w*|bounc(?:es|ing)|scroll(?:s|ing)|chang(?:es|ing))\b",
    re.I,
)
DEPENDENT = re.compile(
    r"(?:both|it|its|they|each|these|this|those|that|below|above|beside|inside|under|only)\b", re.I
)
STILL_KINDS = (
    ("visible code", "Screen with code"),
    ("visible prompt", "Screen with a prompt"),
    ("visible link", "Screen with a link"),
    ("interface text", "Interface screen"),
    ("slide text", "Slide with text"),
)


def balanced(text: str) -> bool:
    """Whether a shortened description still closes each quotation and bracket that it opens."""
    return (
        text.count('"') % 2 == 0
        and text.count("“") == text.count("”")
        and text.count("(") == text.count(")")
        and len(re.findall(r"(?<!\w)['‘]", text))
        == len(re.findall(r"(?<=[\w.!?…])['’](?!\w)", text))
    )


def described_title(observation: str) -> str:
    """Take the first statement about the screen from one frame description, or nothing."""
    text = " ".join(observation.split())
    # The number of a list item is not the end of a sentence.
    ends = re.finditer(r"(?<!\d)[.!?][\"'”’)]?(?=\s+[A-Z]|$)", text)
    position = 0
    for end in [*(match.end() for match in ends), len(text)]:
        sentence, before, position = text[position:end], text[:position], end
        if not balanced(before):
            # This part belongs to a quotation that began earlier.
            continue
        sentence = sentence.strip().rstrip(".")
        sentence = re.sub(r"\s*\([^()]*\)$", "", sentence)
        # A later sentence can depend on an earlier one, as in "Both show the same list".
        if OVERLAY.search(sentence) or DEPENDENT.match(sentence) or len(sentence.split()) < 3:
            continue
        if motion := MOTION.search(sentence):
            subject = re.sub(r"^(?:an?|the)\s+", "", sentence[: motion.start()].strip(), flags=re.I)
            words = subject.split()
            if 1 <= len(words) <= 4 and words[-1].lower().rstrip("s") in READING_CUES:
                return subject[0].upper() + subject[1:]
            continue
        if len(sentence) <= 78 and balanced(sentence):
            return sentence
        for mark in reversed(
            list(
                re.finditer(
                    r"\s*[,;:(–—]\s|\s+(?:with|and|where|then|(?:at|in|on) the)\s", sentence
                )
            )
        ):
            part = re.sub(r"\s*\([^()]*\)$", "", sentence[: mark.start()].rstrip(" ,;:"))
            if len(part) <= 78 and len(part.split()) >= 4 and balanced(part):
                return part
    return ""


def readable_title(words: str, subject: set[str]) -> str:
    """Accept recognized text only when nearly all of it belongs to what the source teaches."""
    text = re.sub(r"^\s*\d+\s*(?:/\s*\d+|[.)])\s*", "", words).strip()
    terms = content_words(text)
    if (
        not 2 <= len(text.split()) <= 10
        or len(terms) < 2
        or len(terms & subject) < max(2, 0.75 * len(terms))
        or re.search(r"\d[.)]|[|\\_]|https?:|www\.", text)
        or not balanced(text)
    ):
        return ""
    return text


def taught_words(knowledge: dict) -> set[str]:
    """Collect the terms of the knowledge itself, without the on-screen text under review."""
    written = knowledge.get("synthesis") or {}
    texts = [written.get("title"), (written.get("overview") or {}).get("text")]
    texts += [item["text"] for item in written.get("takeaways") or ()]
    for field in ("summary", "recommendations", "concepts", "claims", "technical_list"):
        texts += [item.get("display", item["quote"]) for item in knowledge.get(field) or ()]
    return content_words(" ".join(text for text in texts if text))


def visual_sections(
    visuals: list[dict],
    observations: list[dict],
    cite: Citations,
    *,
    knowledge: dict | None = None,
    creator: str | None = None,
) -> list[str]:
    """Show the retained stills in source order. A heading states only what its frame supports."""
    if not visuals:
        return []
    models = {
        f"{item['model']} ({item['provider']})" if item.get("provider") else item["model"]
        for item in observations
        if item.get("model")
    }
    parts = [
        "",
        "## Visual references",
        "",
        "These stills were selected automatically. Each shows a single moment, not timing or motion. "
        "Use the headings as viewing cues and verify the readings against each image.",
    ]
    if models:
        parts[-1] += f" Automatic frame descriptions: {markdown(', '.join(sorted(models)))}."
    described: dict[str, list[str]] = {}
    for item in observations:
        described.setdefault(item.get("frame_id"), []).append(item["text"])
    readings: dict[str, list[tuple[str, str]]] = {}
    for item in visuals:
        for key in item.get("evidence_ids", []):
            row = cite.index.get(key, {})
            if row.get("frame_id") == item["frame_id"] and row.get("kind") == "ocr":
                words = " ".join(str(row.get("raw", "")).split())
                if len(words) <= 72:
                    readings.setdefault(item["frame_id"], []).append((words, key))
    # Text that several stills share is a fixed overlay or navigation, not what one of them shows.
    shared = Counter(
        words
        for rows in readings.values()
        for words in {match_key(text).casefold() for text, _ in rows}
    )
    # Burned-in subtitles repeat the speech in fragments and describe nothing on the screen.
    spoken = " ".join(
        match_key(str(row.get("raw", ""))).casefold()
        for row in cite.index.values()
        if row.get("kind") == "transcript"
    )
    spoken = " ".join(re.findall(r"[^\W_]+", spoken))
    subject = taught_words(knowledge or {})
    names = match_key(creator or "").casefold()
    for item in sorted(visuals, key=lambda row: row["seconds"]):
        frame = item["frame_id"]
        title, detail = "", ""
        for text in described.get(frame, []):
            if title := described_title(text):
                element = next(
                    (name for name in READING_CUES if re.search(rf"\b{name}s?\b", title, re.I)),
                    None,
                )
                cue = READING_CUES.get(element, "Compare the image with this description.")
                detail = f"Unverified visual detail. {cue}"
                break
        if not title:
            for words, key in readings.get(frame, []):
                plain = match_key(words).casefold()
                bare = " ".join(re.findall(r"[^\W_]+", plain))
                if shared[plain] > 1 or (names and plain in names) or bare in spoken:
                    continue
                if text := readable_title(words, subject):
                    title = f"On-screen text: “{text}”"
                    detail = (
                        "Use the still to check the wording and context of the on-screen text."
                        + cite(key)
                    )
                    break
        if not title:
            reasons = item.get("reasons") or ()
            title = next(
                (name for reason, name in STILL_KINDS if reason in reasons), "Source still"
            )
            detail = "No reliable description was available. Check the image before using it."
        state = "Verified by you." if item["review"] == "verified" else ""
        parts.extend(
            [
                "",
                f"### {markdown(title)} ({timestamp(item['seconds'])})",
                "",
                item["embed"],
                "",
                f"{detail} {state}".strip(),
            ]
        )
    return parts


def render(
    record: dict,
    *,
    evidence_root: Path | None = None,
    status: str | None = None,
    decision: dict | None = None,
    visuals: list[dict] | None = None,
    registry: list[dict] | None = None,
    original: dict | None = None,
) -> tuple[dict, str]:
    """Return the note properties and the generated body for one record."""
    key = record["source_id"]
    title = record["title"]
    imported = record.get("imported")
    meta = {
        "title": title,
        "platform": record.get("platform", "instagram"),
        "source_url": record["source_url"],
        "creator": creator_name(record.get("creator") or {}),
        "category": record["knowledge"]["category"],
        "tags": record.get("tags", []),
        "extraction_status": status or record["status"],
        "review_status": record["review_status"],
        "relevance": f"marked {decision['decision']} by you"
        if decision
        else ("imported by you" if record.get("imported") else "automatic"),
        "source_id": key,
        "evidence": record["evidence"],
    }
    cite = Citations(evidence_index(evidence_root, record["evidence"]))
    parts: list[str] = []
    if status in {"irrelevant", "needs_review"} and decision:
        wording = "irrelevant" if status == "irrelevant" else "for review"
        parts.extend(
            [
                "",
                f"> [!warning] You marked this source {wording} on {decision['created_at'][:10]}.",
                "> AKB keeps the note and its evidence. Delete the note yourself if you do not "
                "want it.",
            ]
        )
    if imported:
        parts.extend(original_content(record, original))
    inferred = not imported or record.get("extraction") == "inference"
    written = record["knowledge"].get("synthesis") if inferred else None
    if written:
        parts.extend(synthesis_sections(written, cite))
        parts.extend(artifact_sections(record, cite))
    elif inferred:
        parts.extend(knowledge_sections(record, cite))
    parts.extend(
        visual_sections(
            visuals or [],
            attributed(record),
            cite,
            knowledge=record["knowledge"],
            creator=meta["creator"],
        )
    )
    parts.extend(
        registry_sections(registry)
        if registry is not None
        else resource_sections(record["knowledge"], cite)
    )
    if written:
        quotes = statement_sections(record, SUPPORT_HEADERS, cite, level=3)
        if quotes:
            parts.extend(
                ["", "## Supporting evidence", "", "Exact excerpts from the source.", *quotes]
            )
    parts.extend(review_sections(record, cite, visuals or []))
    parts.extend(["", "## Source evidence", ""])
    if evidence_root is not None:
        for name, label in (
            (record["evidence"], "Raw source evidence"),
            ("knowledge.json", "Structured knowledge"),
        ):
            target = managed_child(evidence_root, name)
            parts.append(f"- [{label}]({target.resolve().as_uri()})")
    else:
        parts.append(f"- Evidence file: {markdown(record['evidence'])}")
    return meta, "\n".join([*parts, "", *cite.definitions()]).strip()


def synthesis_sections(written: dict, cite: Citations) -> list[str]:
    parts: list[str] = []
    if overview := written.get("overview"):
        parts.extend(["", "## Overview", "", markdown(overview["text"]) + cite.statement(overview)])
        if overview["basis"] == "inferred":
            parts.extend(["", "> [!note] AKB could not link this overview to specific evidence."])
    for field, heading in (("takeaways", "Key takeaways"), ("applications", "How to apply it")):
        if rows := written.get(field):
            parts.extend(["", f"## {heading}", ""])
            parts.extend(f"- {markdown(entry['text'])}{cite.statement(entry)}" for entry in rows)
    if rows := written.get("suggestions"):
        parts.extend(
            [
                "",
                "## Suggestions from AKB",
                "",
                "> [!note] AKB wrote these. The source does not state them.",
                "",
            ]
        )
        parts.extend(f"- {markdown(entry['text'])}" for entry in rows)
    return parts


def statement_sections(record: dict, headers: dict, cite: Citations, level: int = 2) -> list[str]:
    parts: list[str] = []
    knowledge = record["knowledge"]
    displayed: set[str] = set()
    for field in ("summary", "recommendations", "concepts", "technical_list", "claims"):
        rows = []
        for item in knowledge.get(field, []):
            wording = BULLET.sub("", item.get("display", item["quote"])).strip()
            canonical = match_key(wording).casefold()
            if canonical and canonical not in displayed:
                displayed.add(canonical)
                if context := item.get("context"):
                    # Lead with the sentence that a pronoun refers to.
                    wording = f"{context['display'].strip()} {wording}"
                rows.append(f"- {markdown(wording)}{cite(item['evidence_id'])}")
        if rows:
            heading = headers.get(field, "Source technical list")
            parts.extend(["", f"{'#' * level} {heading}", "", *rows])
    return parts


def knowledge_sections(record: dict, cite: Citations) -> list[str]:
    return [*statement_sections(record, HEADERS, cite), *artifact_sections(record, cite)]


def artifact_sections(record: dict, cite: Citations) -> list[str]:
    parts: list[str] = []
    knowledge = record["knowledge"]
    for field, heading in (("prompts", "Exact prompts"), ("code", "Code and commands")):
        items = knowledge.get(field, [])
        if items:
            parts.extend(["", f"## {heading}", ""])
            for item in items:
                parts.extend([fence(item["quote"]), f"Source{cite(item['evidence_id'])}", ""])

    reviewable_code = [
        item
        for item in record.get("candidates", [])
        if item["kind"] in {"code", "command"} and item["status"] == "review_required"
    ]
    if reviewable_code:
        parts.extend(
            [
                "",
                "## Code evidence to verify",
                "",
                "These excerpts need source review before use.",
                "",
            ]
        )
        for item in reviewable_code[:4]:
            parts.extend(
                [
                    fence(item["text"]),
                    f"Source{cite(item['references'][0]['evidence_id'])}",
                    "",
                ]
            )
        if len(reviewable_code) > 4:
            parts.append(f"{len(reviewable_code) - 4} more excerpts are in candidates.json.")
    return parts


def resource_sections(knowledge: dict, cite: Citations) -> list[str]:
    parts: list[str] = []
    for visible, heading in ((True, "Tools and repositories"), (False, "Missing resources")):
        items = [
            item
            for item in knowledge.get("resources", [])
            if (item["availability"] == "visible_link") == visible
        ]
        if items:
            parts.extend(["", f"## {heading}", ""])
            parts.extend(
                f"- {markdown(item['name'])} · "
                + (
                    f"\x60{item['url']}\x60"
                    if visible
                    else markdown(item["availability"].replace("_", " "))
                )
                + f"{cite(item['evidence_id'])}"
                for item in items
            )
    return parts


def review_sections(record: dict, cite: Citations, visuals: list[dict]) -> list[str]:
    parts: list[str] = []
    knowledge = record["knowledge"]
    labels = knowledge.get("screen_text", [])
    if labels:
        parts.extend(["", "## On-screen text to verify", ""])
        parts.extend(
            f"- {markdown(item['display'])}{cite(item['evidence_id'])}" for item in labels[:10]
        )
    shown = {item["frame_id"] for item in visuals}
    observations = [
        item for item in record.get("visual_observations", []) if item.get("frame_id") not in shown
    ]
    if observations:
        parts.extend(["", "## Visual observations to verify", ""])
        parts.extend(f"- {item['seconds']:g}s · {markdown(item['text'])}" for item in observations)
    if record.get("review_flags") or record.get("spelling_conflicts"):
        parts.extend(["", "## Review", ""])
        reasons = {
            "ocr_frame_sample_limited": "Only a sample of frames was checked for text.",
            "unlinked_resource_omitted": "A resource was omitted because it had no link.",
            "visual_observations_need_review": "Check visual observations against the source.",
        }
        parts.extend(
            f"- {reasons.get(flag) or markdown(flag.replace('_', ' '))}"
            for flag in record.get("review_flags", [])
        )
        for item in record.get("spelling_conflicts", []):
            parts.append(
                f"- Caption or screen: {markdown(item['written'])} · transcript: {markdown(item['transcript'])}"
            )
    return parts
