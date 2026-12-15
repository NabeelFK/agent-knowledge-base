"""Targeted configuration edits, verified with the standard TOML parser."""

import json
import re
import tomllib
from copy import deepcopy

from akb.errors import RequestError

RESET = object()
MAX_EDIT_BYTES = 256 * 1024


def toml_value(value: object) -> str:
    """Encode only the scalar and string-list types in the AKB schema."""
    if isinstance(value, str):
        # JSON escapes for these strings are TOML basic-string escapes too.
        return json.dumps(value, ensure_ascii=False).replace("\x7f", r"\u007f")
    if isinstance(value, list):
        return "[" + ", ".join(toml_value(item) for item in value) + "]"
    return json.dumps(value, allow_nan=False)


def same(left, right) -> bool:
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(same(left[key], right[key]) for key in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(same(a, b) for a, b in zip(left, right))
    if isinstance(left, float):
        return repr(left) == repr(right)
    return left == right


def parsed(text: str) -> dict | None:
    try:
        return tomllib.loads(text)
    except (tomllib.TOMLDecodeError, RecursionError):
        return None


def spelling(name: str) -> str:
    return rf"""(?:{name}|"{name}"|'{name}')"""


def assignments(lines: list[str], section: str, leaf: str):
    prefix = rf"(?:{spelling(section)}[ \t]*\.[ \t]*)?{spelling(leaf)}"
    pattern = re.compile(rf"^([ \t]*)({prefix}[ \t]*=[ \t]*)")
    for start, line in enumerate(lines):
        match = pattern.match(line)
        if not match:
            continue
        # Let TOML determine where a potentially multiline value ends. The
        # complete-document check also rejects matches inside unrelated values.
        prefix_text = ""
        for end in range(start, min(len(lines), start + 512)):
            tail = lines[end][match.end() :] if start == end else lines[end]
            tail = tail.rstrip("\r\n")
            breaks = [match_.start() for match_ in re.finditer("#", tail)] + [len(tail)]
            for boundary in breaks:
                value = tail[:boundary].rstrip(" \t")
                if parsed("value = " + prefix_text + value) is not None:
                    suffix = tail[len(value) :]
                    yield start, end, match[1], match[2], suffix
                    break
            else:
                prefix_text += tail + "\n"
                continue
            break


def edit(contents: bytes, raw: dict, key: str, value: object) -> bytes:
    if len(contents) > MAX_EDIT_BYTES:
        raise RequestError("Configuration is too large for targeted edits. Edit the TOML directly.")
    section, leaf = key.split(".")
    table = raw.get(section, {})
    if value is RESET and leaf not in table:
        return contents
    if value is not RESET and leaf in table and same(value, table[leaf]):
        return contents

    expected = deepcopy(raw)
    if value is RESET:
        del expected[section][leaf]
    else:
        expected.setdefault(section, {})[leaf] = value

    def valid(candidate: str) -> bool:
        result = parsed(candidate)
        if value is RESET and result is not None and not expected[section]:
            # Removing the last root-level dotted assignment drops its implicit table.
            result.setdefault(section, {})
        return same(result, expected)

    text = contents.decode("utf-8")
    lines = text.splitlines(keepends=True)
    newline = "\r\n" if "\r\n" in text else "\n"

    if leaf in table:
        for start, end, indent, prefix, suffix in assignments(lines, section, leaf):
            if value is RESET:
                replacement = indent + suffix.lstrip() + newline if "#" in suffix else ""
            else:
                ending = lines[end][len(lines[end].rstrip("\r\n")) :]
                replacement = indent + prefix + toml_value(value) + suffix + ending
            candidate = "".join(lines[:start]) + replacement + "".join(lines[end + 1 :])
            if valid(candidate):
                return candidate.encode("utf-8")
    else:
        assignment = f"{leaf} = {toml_value(value)}{newline}"
        header = re.compile(rf"^[ \t]*\[[ \t]*{spelling(section)}[ \t]*\][ \t]*(?:#.*)?$")
        for index, line in enumerate(lines):
            if header.fullmatch(line.rstrip("\r\n")):
                separator = "" if line.endswith("\n") else newline
                candidate = (
                    "".join(lines[: index + 1])
                    + separator
                    + assignment
                    + "".join(lines[index + 1 :])
                )
                if valid(candidate):
                    return candidate.encode("utf-8")
        # Root-level dotted assignments can extend an implicit table without
        # disturbing later explicit headers or their comments.
        for index in [0, *[i for i, line in enumerate(lines) if line.lstrip().startswith("[")][:1]]:
            candidate = "".join(lines[:index]) + section + "." + assignment + "".join(lines[index:])
            if section in raw and valid(candidate):
                return candidate.encode("utf-8")
        separator = newline if text and not text.endswith(newline) else ""
        candidate = (
            text + separator + (newline if text else "") + f"[{section}]{newline}" + assignment
        )
        if valid(candidate):
            return candidate.encode("utf-8")
    raise RequestError(
        f"The TOML layout for {key} cannot be edited safely. Edit the file directly.",
        "unsupported_config_layout",
    )
