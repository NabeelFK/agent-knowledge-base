"""Validate and stream simulated Discord CDN responses into bounded temporary storage."""

import hashlib
import re
import tempfile
import time
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from http.client import HTTPException
from pathlib import Path
from typing import Protocol
from urllib.error import URLError
from urllib.parse import unquote, urlsplit

from akb.discord_api import DEFAULT_RETRY, MAX_RETRY, TOTAL_SECONDS, DiscordError, seconds
from akb.errors import RequestError

HOST = "cdn.discordapp.com"
CHUNK = 64 * 1024


class Stream(Protocol):
    status: int
    headers: Mapping[str, str]

    def read1(self, size: int) -> bytes: ...


Transport = Callable[[str], AbstractContextManager[Stream]]


def disabled(_url: str) -> AbstractContextManager[Stream]:
    raise RequestError("Discord attachment access is unavailable.", "discord_not_released")


def validate(url: str, channel: int, attachment: str) -> None:
    """Accept only the HTTPS CDN route for the recorded attachment."""
    error = RequestError("Unexpected Discord attachment address.", "attachment_unsafe_url")
    if len(url) > 4096 or not url.isascii() or re.search(r"[\x00-\x20\x7f\\#]", url):
        raise error
    if re.search(r"%(?![a-fA-F0-9]{2})", url):
        raise error
    try:
        parts = urlsplit(url)
        prefix = f"/attachments/{channel}/{attachment}/"
        name = unquote(parts.path.removeprefix(prefix), errors="strict")
    except ValueError:
        raise error from None
    if (
        parts.scheme != "https"
        or parts.netloc != HOST
        or not parts.path.startswith(prefix)
        or name in {"", ".", ".."}
        or re.search(r"[/\\%:\x00-\x1f\x7f]", name)
    ):
        raise error
    if parts.query:
        fields = [part.split("=", 1) for part in parts.query.split("&")]
        if (
            len(fields) != 3
            or {part[0] for part in fields} != {"ex", "is", "hm"}
            or any(
                len(part) != 2 or not re.fullmatch(r"[a-fA-F0-9]{1,128}", part[1])
                for part in fields
            )
        ):
            raise error


def check_status(status: int, headers: Mapping[str, str]) -> None:
    if status == 200:
        return
    if 300 <= status < 400:
        raise RequestError("The attachment redirected.", "attachment_redirect")
    if status == 429:
        delay = seconds(headers.get("retry-after"))
        raise DiscordError(
            "The attachment CDN asked AKB to wait.",
            "attachment_rate_limited",
            temporary=True,
            retry_after=min(MAX_RETRY, DEFAULT_RETRY if delay is None else delay),
        )
    if status in {401, 403, 404, 410}:
        raise DiscordError(
            "The attachment is unavailable or its link expired.",
            "attachment_expired_or_unavailable",
            temporary=True,
        )
    if status >= 500:
        raise interrupted()
    raise RequestError("Unexpected attachment response.", "attachment_invalid_response")


def interrupted() -> DiscordError:
    return DiscordError(
        "The attachment download did not complete.", "attachment_incomplete", temporary=True
    )


def acquire(
    transport: Transport,
    url: str,
    *,
    channel: int,
    attachment: str,
    expected: int,
    limit: int,
    workspace: Path,
    stopping: Callable[[], bool],
    contains_secret: Callable[[bytes], bool],
) -> tuple[bytes, str] | None:
    if expected > limit:
        raise RequestError("The attachment is too large.", "attachment_too_large")
    if expected < 1:
        raise RequestError("The attachment is empty.", "invalid_submission")
    validate(url, channel, attachment)
    if contains_secret(unquote(url).encode("utf-8")):
        raise RequestError("Unexpected Discord attachment address.", "attachment_unsafe_url")
    if stopping():
        return None
    deadline = time.monotonic() + TOTAL_SECONDS
    digest, size = hashlib.sha256(), 0
    # TemporaryFile is removed on close, including when its process exits.
    with tempfile.TemporaryFile(dir=workspace) as temp:
        try:
            # The transport receives only a URL and supplies a single response. No API headers
            # or redirect targets are passed to it.
            with transport(url) as answer:
                headers = {key.lower(): value for key, value in answer.headers.items()}
                check_status(answer.status, headers)
                length = headers.get("content-length")
                if length is not None:
                    if not re.fullmatch(r"[0-9]{1,20}", length):
                        raise RequestError(
                            "Invalid attachment length.", "attachment_invalid_response"
                        )
                    if int(length) > limit:
                        raise RequestError("The attachment is too large.", "attachment_too_large")
                    if int(length) != expected:
                        raise interrupted()
                if headers.get("content-encoding", "identity").lower() != "identity":
                    raise RequestError(
                        "Unexpected attachment encoding.", "attachment_invalid_response"
                    )
                while not stopping():
                    if time.monotonic() >= deadline:
                        raise interrupted()
                    chunk = answer.read1(min(CHUNK, expected - size + 1))
                    if time.monotonic() >= deadline:
                        raise interrupted()
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > limit:
                        raise RequestError("The attachment is too large.", "attachment_too_large")
                    if size > expected:
                        raise interrupted()
                    temp.write(chunk)
                    digest.update(chunk)
        except (ConnectionError, TimeoutError, HTTPException, URLError):
            raise interrupted() from None
        if stopping():
            return None
        if size != expected:
            raise interrupted()
        temp.seek(0)
        return temp.read(expected), digest.hexdigest()
