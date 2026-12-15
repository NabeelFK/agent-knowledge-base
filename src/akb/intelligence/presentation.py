"""Render a reviewable note from validated knowledge and keep raw data separate."""

import html
import json
import re
import tempfile
import unicodedata
from pathlib import Path

from akb.errors import AKBError
from akb.intelligence.candidates import CODE, gated
from akb.intelligence.spans import BULLET, display_text, match_key, needs_context
from akb.paths import managed_child

SOURCE_ID = re.compile(r"instagram-(?:[a-f0-9]{2}){1,64}")
CATEGORY_FOLDERS = {
    "design": ("01 - Knowledge", "UI and UX"),
    "ai": ("01 - Knowledge", "AI Engineering"),
    "development": ("01 - Knowledge",),
    "tools": ("06 - Tools and Resources",),
    "other": ("01 - Knowledge",),
}
HEADERS = {
    "summary": "Overview",
    "concepts": "Key concepts",
    "claims": "Source observations",
    "recommendations": "Source-provided recommendations",
}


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
    return re.sub(r"([\\\x60*_\[\]#|{}$~])", r"\\\1", plain)


def creator_name(creator: dict) -> str | None:
    for field in ("display_name", "username"):
        value = creator.get(field)
        names = [value] if isinstance(value, str) else value or []
        if names:
            return ", ".join(names)
    return None


def write_note(vault: Path, record: dict, *, evidence_root: Path | None = None) -> bool:
    key = record["source_id"]
    if not SOURCE_ID.fullmatch(key):
        raise AKBError("Cannot write a note for an invalid source ID.")
    if record.get("status") != "complete":
        return False
    category = record["knowledge"]["category"]
    legacy = managed_child(managed_child(vault, "01 - Knowledge"), f"AKB-{key}.md")
    if legacy.exists():
        return False
    folder = vault
    for component in CATEGORY_FOLDERS.get(category, CATEGORY_FOLDERS["other"]):
        folder = managed_child(folder, component)
    folder.mkdir(parents=True, exist_ok=True)
    title = record["title"]
    slug = re.sub(
        r"[^a-z0-9]+",
        "-",
        unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode().lower(),
    ).strip("-")
    note = managed_child(
        folder, f"{slug[:68] or 'technical-reference'}--{key.removeprefix('instagram-')}.md"
    )
    creator = record.get("creator") or {}
    meta = {
        "title": title,
        "platform": record.get("platform", "instagram"),
        "source_url": record["source_url"],
        "creator": creator_name(creator),
        "category": category,
        "tags": record.get("tags", []),
        "extraction_status": record["status"],
        "review_status": record["review_status"],
        "source_id": key,
        "evidence": record["evidence"],
    }
    parts = [
        "---",
        *(f"{field}: {json.dumps(value, ensure_ascii=False)}" for field, value in meta.items()),
        "---",
        "",
        f"# {markdown(title)}",
    ]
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
            parts.extend(["", f"## {HEADERS.get(field, 'Source technical list')}", "", *rows])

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
    with tempfile.TemporaryDirectory(prefix=".akb-note-", dir=folder) as directory:
        staged = Path(directory) / "note.md"
        staged.write_text(
            "\n".join(parts) + "\n", encoding="utf-8", errors="backslashreplace", newline="\n"
        )
        try:
            note.hardlink_to(staged)
        except FileExistsError:
            return False
    return True
