"""Preserve source artifacts independently of model synthesis."""

import re
from urllib.parse import urlsplit

from akb.intelligence.spans import BULLET, display_text, match_key, raw_lines

URL = re.compile(r"https?://[^\s<>\"'\x60]+")
CODE = re.compile(
    # Keywords alone also occur in prose, so each alternative requires code punctuation or layout.
    r"\b(?:static\s+)?func\s+\w+\s*[(<]|\bdef\s+\w+\s*\("
    r"|\b(?:class|interface|struct|enum)\s+\w+\s*(?:[({<]|:\s*(?:$|[\w<>, ]+\{)|extends\s|implements\s)"
    r"|\b(?:const|let|var)\s+\w+\s*[:=]|\#include\s*[<\"]"
    r"|^\s*(?:\d+\s+)?import\s+(?:[\w.]+(?:\s+as\s+\w+)?|[^\n]*\bfrom\s+[\"'][^\n]*)\s*;?\s*$"
    r"|^\s*(?:\d+\s+)?from\s+[\w.]+\s+import\s+[\w(*]"
    r"|^\s*(?:\d+\s+)?return\b\s*[\w.]*[({\[.;]\w*|=>|(?:\w+\.)+\w+\([^)]*\)\s*;",
    re.M,
)
# Only a quoted, announced or capitalized word is a keyword. "Comment for a link" names none.
KEYWORD = re.compile(
    r"\b(?i:comment|dm)\s+(?:"
    r"(?i:(?:the\s+)?(?:word|keyword))\s+[\"'“‘]?([A-Za-z][\w-]{1,30})"
    r"|[\"'“‘]([A-Za-z][\w-]{1,30})"
    r"|((?!(?:ME|US|FOR|AND|TO|THE|IF|OR|IN|BELOW)\b)[A-Z][A-Z0-9_-]{1,30})"
    r")\b"
)
COMMAND = re.compile(
    r"^(?:[$>]\s+|PS[^\r\n>]*>\s+)(?:git|npm|pnpm|npx|python3?|pip|docker|uv|cargo|curl|ffmpeg|ollama)\s+[\w-]"
    r"|^(?:git (?:add|checkout|clone|commit|diff|log|merge|pull|push|rebase|switch|worktree)"
    r"|(?:npm|pnpm|pip|uv|cargo) (?:add|build|create|exec|i|init|install|run|sync|test)"
    r"|docker (?:build|compose|exec|pull|push|run)|ollama (?:create|list|pull|run|serve))\b(?![^\n]*[.!?]$)"
    r"|^(?:npx|python3?|curl|ffmpeg)\s+(?:-|\S*[./@:])\S*",
)
SETTING = re.compile(
    r"\b(?:under\s+|over\s+|at\s+|less\s+than\s+)?\d+(?:\.\d+)?\s*(?:ms|milliseconds?|seconds?|px|fps|rem|%)(?!\w)"
    r"|\b(?:temperature|timeout|duration|frame rate|context size)\s*[:=]\s*\d+",
    re.I,
)
TOOL = re.compile(
    r"\b(?:SwiftUI|React Native|React|Expo|Figma|FFmpeg|PaddleOCR|Ollama|Python|Claude Code|GitHub Actions|TypeScript|JavaScript|Blender|Docker|Flutter|Tailwind|Whisper|Qwen)\b",
    re.I,
)
PROMPT = re.compile(r"^\s*(?:(?:exact|system|user|example|copy this)\s+)?prompt\s*:\s*(\S.+)", re.I)
BIO = re.compile(
    r"\b(?:\bin\s+(?:(?:my|our|the|their)\s+)?(?:profile\s+)?bio\b|bio\s+link\b|(?:linked|link)\s+in\s+[^.!?\r\n]{0,35}\bprofile\b)",
    re.I,
)
# Require an invitation to contact the creator. Error, commit, and queue messages are ordinary prose.
CONTACT = re.compile(
    r"(?:^|[^\w\s]\s*|\b(?:just|and|or|please|then|simply)\s+)comment\s+(?!(?:your|the|out)\s+code\b)\S"
    r"|\b(?:dm|direct message)\b|\bmessage\s+(?:me|us)\b|\bin the comments\b",
    re.I,
)
DELIVERY = re.compile(r"\b(?:send|sent|receive|get|access|share|reply|for|link)\b", re.I)
# A named artifact says more than a general word such as guide or tool in the same invitation.
ARTIFACT = re.compile(
    r"\b(?:(?P<mcp>mcps?(?P<server>[\s-]+servers?)?|model context protocol servers?)"
    r"|(?P<prompt>prompts?)|(?P<skill>skills?)|(?P<template>templates?)"
    r"|(?P<repository>repos?|repositor(?:y|ies)|github\s+(?:link|page|project|url)))\b",
    re.I,
)
GENERAL = re.compile(
    r"\b(?:source code|(?P<word>workflow|download|guide|resource|tool|example|checklist|playbook"
    r"|cheat\s?sheet|tutorial|course)s?)\b",
    re.I,
)
# In "prompt engineering guide" the offer is a guide.
HEAD = re.compile(
    r"[\s-]+(?:(?:building|creation|engineering|writing)\s+)?"
    r"(guide|course|tutorial|checklist|playbook|workflow|cheat\s?sheet)s?\b",
    re.I,
)
AGENT_SKILL = re.compile(r"\b(?:agent|claude|claude code|codex|cursor|gemini)\s+$", re.I)
# Abilities of a person, as in "improve your design skills" or "skill level".
ABILITY_BEFORE = re.compile(
    r"\b(?:your|our|their|his|her|soft|improve|sharpen|boost|grow|master|learn(?:ing)?"
    r"|level(?:ing|led)? up|build(?:ing)?)\s+(?:[\w-]+\s+){0,2}$",
    re.I,
)
ABILITY_AFTER = re.compile(r"[\s-]*(?:levels?|sets?|gaps?|issue|building)\b", re.I)
PROMPTING = re.compile(r"\s+(?:you|it|claude|chatgpt|the\s+(?:ai|model)|engineering)\b", re.I)
# The protocol itself is not a server: "MCP support", "connect any MCP client".
MCP_OFFER = re.compile(
    r"(?:\b(?:the|this|these|my|all|an?|free|\d+)\s+(?:[\w.-]+\s+){0,2}|[\"'“‘])$", re.I
)
MCP_PROTOCOL = re.compile(
    r"[\s-]+(?:apps?|clients?|config\w*|connections?|ecosystem|explained|integrations?|is|protocol"
    r"|setup|spec\w*|standard|support\w*)\b",
    re.I,
)
FENCES = re.compile(
    r"(?m)^[ \t]*(?P<fence>\x60{3,}|~{3,})[ \t]*(?P<lang>[\w+-]*)[ \t]*\r?\n(?P<body>[\s\S]*?)^[ \t]*(?P=fence)[ \t]*$"
)


def urls(text: str) -> list[tuple[int, str]]:
    output = []
    for match in URL.finditer(text):
        value = match.group().rstrip(".,;:!?)\u005d")
        try:
            parsed = urlsplit(value)
            if not parsed.hostname or parsed.username is not None or parsed.password is not None:
                continue
        except ValueError:
            continue
        output.append((match.start(), value))
    return output


UNNAMED = "referenced resource"


def gated(text: str) -> str | None:
    wording = display_text(text)
    if BIO.search(wording):
        return "profile_bio"
    if CONTACT.search(wording) and (
        DELIVERY.search(wording) or re.match(r"\s*dm\s+\S+", wording, re.I)
    ):
        return "comment_dm"
    return None


def resource_name(text: str) -> str:
    """Name the kind of artifact that a line offers, from its own wording only."""
    wording = display_text(text)
    keyword = KEYWORD.search(wording)
    trigger = next((n for n in (1, 2, 3) if keyword and keyword[n]), 0)
    for match in ARTIFACT.finditer(wording):
        before, after = wording[: match.start()], wording[match.end() :]
        if head := HEAD.match(after):
            return " ".join(head[1].casefold().split())
        # A word that the creator asks viewers to send names the offer.
        chosen = trigger and keyword.span(trigger) == match.span()
        if match["skill"] and not chosen and not AGENT_SKILL.search(before):
            if ABILITY_BEFORE.search(before) or ABILITY_AFTER.match(after):
                continue
        if match["prompt"] and not chosen:
            if PROMPTING.match(after) or re.search(r"\bto\s+$", before, re.I):
                continue
        if match["mcp"]:
            named = match["server"] or " " in match["mcp"] or match["mcp"].casefold() == "mcps"
            if not (named or chosen) and (
                MCP_PROTOCOL.match(after) or not MCP_OFFER.search(before)
            ):
                continue
            return "mcp server"
        return match.lastgroup
    if match := GENERAL.search(wording):
        return " ".join((match["word"] or match.group()).casefold().split())
    return UNNAMED


def extract_candidates(evidence: list, polluted) -> list[dict]:
    found: dict[tuple, dict] = {}

    def add(kind, item, start, text, confirmed=False):
        if not text.strip() or polluted(text):
            return
        key = (
            kind,
            text
            if kind in {"url", "repository", "code", "prompt", "command"}
            else match_key(text).casefold(),
        )
        ref = {"evidence_id": item.id, "offset": start, "length": len(text)}
        result = found.setdefault(
            key,
            {
                "kind": kind,
                "text": text,
                "status": "confirmed_source" if confirmed else "review_required",
                "references": [],
            },
        )
        if confirmed:
            result["status"] = "confirmed_source"
        if ref not in result["references"]:
            result["references"].append(ref)

    for item in evidence:
        if item.kind in {"ocr_block", "speech_group"}:
            if item.kind == "ocr_block":
                add("code", item, 0, item.raw)
            continue
        raw = item.raw
        explicit = item.kind == "caption"
        for match in FENCES.finditer(raw) if explicit else ():
            body = match["body"]
            language = match["lang"].lower()
            if language == "prompt" and not gated(body):
                add("prompt", item, match.start("body"), body, True)
            elif language and language not in {"text", "plain", "markdown", "md", "prompt"}:
                add("code", item, match.start("body"), body, True)
            elif CODE.search(body):
                add("code", item, match.start("body"), body, True)
        offset = 0
        for line in raw_lines(raw):
            body = line.rstrip("\r\n")
            if (
                (explicit or item.kind == "ocr")
                and (match := PROMPT.match(body))
                and not gated(body)
            ):
                add("prompt", item, offset + match.start(1), match[1], explicit)
            if CODE.search(body):
                add("code", item, offset, body)
            elif COMMAND.match(body) and len(body.split()) >= 3:
                add("command", item, offset, body)
            shown = display_text(body)
            marker = BULLET.match(shown)
            if marker and len(shown[marker.end() :].split()) >= 2:
                add("list_item", item, offset, body, explicit)
            if SETTING.search(body):
                add("setting", item, offset, body)
            for match in TOOL.finditer(body):
                add("tool", item, offset + match.start(), match.group(), explicit)
            for start, literal in urls(body):
                host = urlsplit(literal).hostname
                kind = (
                    "repository"
                    if host in {"github.com", "gitlab.com", "codeberg.org"}
                    and len(urlsplit(literal).path.strip("/").split("/")) >= 2
                    else "url"
                )
                add(kind, item, offset + start, literal, explicit)
            offset += len(line)
    return list(found.values())


def merge_resources(*groups: list[dict]) -> list[dict]:
    resources: dict[tuple[str, ...], dict] = {}
    for group in groups:
        for item in group:
            if item["url"]:
                key = ("url", item["url"])
            else:
                key = (
                    item["availability"],
                    item["name"].casefold(),
                    item.get("keyword", "").casefold(),
                )
                # Source channels often spell the same trigger with different punctuation.
                if item["availability"] in {"comment_dm", "profile_bio"}:
                    known = next(
                        (k for k in resources if k[:2] == key[:2] and (not k[2] or not key[2])),
                        None,
                    )
                    if known is not None:
                        key = known
            entry = resources.setdefault(key, {**item, "references": []})
            if not entry.get("keyword") and item.get("keyword"):
                entry["keyword"] = item["keyword"]
            refs = item.get("references") or [
                {
                    "evidence_id": item["evidence_id"],
                    "offset": item["offset"],
                    "length": len(item["quote"]),
                }
            ]
            for ref in refs:
                if ref not in entry["references"]:
                    entry["references"].append(ref)
    return list(resources.values())


def candidate_resources(evidence: list, candidates: list[dict], polluted) -> list[dict]:
    result = []
    for item in evidence:
        if item.kind not in {"caption", "speech_group"}:
            continue
        for line in re.finditer(r"[^\r\n]+", item.raw):
            # Keep raw offsets and the entire short line that establishes the access condition.
            text = line.group()
            if polluted(text) or not (status := gated(text)):
                continue
            name = resource_name(text)
            wording = display_text(text)
            keyword = KEYWORD.search(wording)
            result.append(
                {
                    "evidence_id": item.id,
                    "quote": text,
                    "offset": line.start(),
                    "kind": name,
                    "name": name,
                    "availability": status,
                    "access": status,
                    "keyword": next(filter(None, keyword.groups()), "") if keyword else "",
                    "url": "",
                    "scope": "source",
                }
            )
    raw = {item.id: item.raw for item in evidence}
    for candidate in candidates:
        if (
            candidate["kind"] not in {"repository", "url"}
            or candidate["status"] != "confirmed_source"
        ):
            continue
        ref = candidate["references"][0]
        literal = candidate["text"]
        if raw[ref["evidence_id"]][ref["offset"] : ref["offset"] + len(literal)] != literal:
            continue
        name = (
            urlsplit(literal).path.strip("/")
            if candidate["kind"] == "repository"
            else urlsplit(literal).hostname
        )
        result.append(
            {
                "evidence_id": ref["evidence_id"],
                "offset": ref["offset"],
                "quote": literal,
                "kind": candidate["kind"],
                "name": name,
                "availability": "visible_link",
                "access": "literal_url",
                "url": literal,
                "scope": "source",
                "references": candidate["references"],
            }
        )
    return merge_resources(result)
