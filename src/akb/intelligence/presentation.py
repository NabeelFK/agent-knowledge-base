"""Render a reviewable note from validated knowledge and keep raw data separate."""

import html
import json
import re
from pathlib import Path

from akb.intelligence.candidates import CODE, gated
from akb.intelligence.spans import BULLET, display_text, match_key, needs_context
from akb.paths import managed_child

CATEGORY_FOLDERS = {
    "design": ("01 - Knowledge", "UI and UX"),
    "ai": ("01 - Knowledge", "AI Engineering"),
    "development": ("01 - Knowledge",),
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


def visual_sections(visuals: list[dict]) -> list[str]:
    if not visuals:
        return []
    parts = [
        "",
        "## Visual references",
        "",
        "Still frames from the source. Each one shows a single moment, not timing or motion.",
    ]
    ordered = [item for item in visuals if item["sequence"] is None]
    sequence = sorted(
        (item for item in visuals if item["sequence"] is not None),
        key=lambda item: item["seconds"],
    )
    for heading, items in ((None, ordered), ("### Interaction sequence", sequence)):
        if items and heading:
            parts.extend(["", heading, "", "These frames are in chronological order."])
        for item in items:
            state = "verified by you" if item["review"] == "verified" else "selected automatically"
            parts.extend(
                [
                    "",
                    item["embed"],
                    "",
                    f"{item['seconds']:g}s · {', '.join(item['reasons'])} · {state} · "
                    f"{item['frame_id']} · \x60{item['id']}\x60",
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
    parts = [f"# {markdown(title)}"]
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
        parts.extend(synthesis_sections(written))
        parts.extend(artifact_sections(record))
    elif inferred:
        parts.extend(knowledge_sections(record))
    parts.extend(visual_sections(visuals or []))
    parts.extend(
        registry_sections(registry)
        if registry is not None
        else resource_sections(record["knowledge"])
    )
    if written:
        quotes = statement_sections(record, SUPPORT_HEADERS, level=3)
        if quotes:
            parts.extend(
                ["", "## Supporting evidence", "", "Exact excerpts from the source.", *quotes]
            )
    parts.extend(review_sections(record))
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
    return meta, "\n".join(parts)


def cited(entry: dict) -> str:
    """Name the evidence behind a synthesized statement. Frames are marked as unverified."""
    names = [key for key in entry.get("evidence", []) if not key.startswith("visual-")]
    names += [f"frame at {item['seconds']:g}s, unverified" for item in entry.get("frames", [])]
    return f" · {markdown(', '.join(names))}" if names else ""


def synthesis_sections(written: dict) -> list[str]:
    parts: list[str] = []
    if overview := written.get("overview"):
        parts.extend(["", "## Overview", "", markdown(overview["text"]) + cited(overview)])
        if overview["basis"] == "inferred":
            parts.extend(["", "> [!note] AKB could not link this overview to specific evidence."])
    for field, heading in (("takeaways", "Key takeaways"), ("applications", "How to apply it")):
        if rows := written.get(field):
            parts.extend(["", f"## {heading}", ""])
            parts.extend(f"- {markdown(entry['text'])}{cited(entry)}" for entry in rows)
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


def statement_sections(record: dict, headers: dict, level: int = 2) -> list[str]:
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
                rows.append(f"- {markdown(wording)} · {markdown(item['evidence_id'])}")
        if rows:
            heading = headers.get(field, "Source technical list")
            parts.extend(["", f"{'#' * level} {heading}", "", *rows])
    return parts


def knowledge_sections(record: dict) -> list[str]:
    return [*statement_sections(record, HEADERS), *artifact_sections(record)]


def artifact_sections(record: dict) -> list[str]:
    parts: list[str] = []
    knowledge = record["knowledge"]
    for field, heading in (("prompts", "Exact prompts"), ("code", "Code and commands")):
        items = knowledge.get(field, [])
        if items:
            parts.extend(["", f"## {heading}", ""])
            for item in items:
                parts.extend(
                    [fence(item["quote"]), f"Evidence: {markdown(item['evidence_id'])}", ""]
                )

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
                    f"Evidence: {markdown(item['references'][0]['evidence_id'])}",
                    "",
                ]
            )
        if len(reviewable_code) > 4:
            parts.append(f"{len(reviewable_code) - 4} more excerpts are in candidates.json.")
    return parts


def resource_sections(knowledge: dict) -> list[str]:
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
                + f" · {markdown(item['evidence_id'])}"
                for item in items
            )
    return parts


def review_sections(record: dict) -> list[str]:
    parts: list[str] = []
    knowledge = record["knowledge"]
    labels = knowledge.get("screen_text", [])
    if labels:
        parts.extend(["", "## On-screen text to verify", ""])
        parts.extend(
            f"- {markdown(item['display'])} · {markdown(item['evidence_id'])}"
            for item in labels[:10]
        )
    observations = record.get("visual_observations", [])
    if observations:
        parts.extend(["", "## Visual observations to verify", ""])
        parts.extend(f"- {item['seconds']:g}s · {markdown(item['text'])}" for item in observations)
    if record.get("review_flags") or record.get("spelling_conflicts"):
        parts.extend(["", "## Review", ""])
        parts.extend(
            f"- {markdown(flag.replace('_', ' '))}" for flag in record.get("review_flags", [])
        )
        for item in record.get("spelling_conflicts", []):
            parts.append(
                f"- Caption or screen: {markdown(item['written'])} · transcript: {markdown(item['transcript'])}"
            )
    return parts
