"""Bounded read-only client for two Discord endpoints. It cannot connect in this version."""

import json
import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from akb.credentials import Secret
from akb.errors import RequestError
from akb.intelligence.ollama import NoRedirect
from akb.network_safety import verify_public_dns
from akb.queue_service import redact

HOST = "discord.com"
BASE = f"https://{HOST}/api/v10"
USER_AGENT = "DiscordBot (agent-knowledge-base, 0.1)"
PAGE = 100
MAX_RESPONSE = 8 * 1024 * 1024
TIMEOUT = 15
TOTAL_SECONDS = 60
# A longer wait than this ends the pass. The position is saved, so nothing is lost.
MAX_PAUSE = 5.0
DEFAULT_RETRY = 60.0
# An absurd value must not stop synchronization for good. Discord can repeat its request.
MAX_RETRY = 86_400.0
MAX_ID = (1 << 63) - 1
# Discord's developer terms are not verified yet. Nobody can switch this on with a setting.
RELEASED = False


class DiscordError(RequestError):
    """A failed request. `temporary` says whether waiting can help."""

    def __init__(
        self, message: str, code: str, *, temporary: bool = False, retry_after: float = 0.0
    ) -> None:
        super().__init__(message, code)
        self.temporary = temporary
        self.retry_after = retry_after


@dataclass(frozen=True)
class Response:
    status: int
    headers: Mapping[str, str]
    body: bytes = field(repr=False)


@dataclass(frozen=True)
class Message:
    id: int
    ordinary: bool
    sender_id: int
    sender_type: str | None
    content: str = field(repr=False)
    attachments: tuple[dict, ...] = field(repr=False)
    attachment_urls: dict[str, str] = field(default_factory=dict, repr=False, compare=False)


Transport = Callable[[str, Mapping[str, str]], Response]


def require_released() -> None:
    if not RELEASED:
        raise RequestError(
            "Capture through Discord is not available yet. AKB did not contact Discord.",
            "discord_not_released",
        )


def live_transport(url: str, headers: Mapping[str, str]) -> Response:
    """One HTTPS GET without proxy and redirects. An HTTP error status is a normal response."""
    require_released()
    if not url.startswith(BASE + "/"):
        raise RequestError("Unexpected Discord address.", "unsafe_network_destination")
    try:
        verify_public_dns(HOST)
    except RequestError as error:
        if error.code != "network_unavailable":
            raise
        raise offline() from None
    opener = build_opener(ProxyHandler({}), NoRedirect())
    deadline = time.monotonic() + TOTAL_SECONDS
    try:
        try:
            answer = opener.open(Request(url, headers=dict(headers)), timeout=TIMEOUT)
        except HTTPError as error:
            answer = error
        with answer:
            chunks, size = [], 0
            while chunk := answer.read1(65536):
                size += len(chunk)
                if size > MAX_RESPONSE:
                    raise invalid()
                if time.monotonic() > deadline:
                    raise offline()
                chunks.append(chunk)
            names = {name.lower(): value for name, value in answer.headers.items()}
            return Response(answer.status, names, b"".join(chunks))
    except (URLError, OSError, HTTPException):
        raise offline() from None


def offline() -> DiscordError:
    return DiscordError("Discord cannot be reached.", "network_unavailable", temporary=True)


def invalid() -> DiscordError:
    return DiscordError("Discord sent an unexpected answer.", "invalid_response", temporary=True)


def seconds(value: object) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def snowflake(value: object) -> int:
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 19:
        if 0 < int(value) <= MAX_ID:
            return int(value)
    raise invalid()


def message(raw: object) -> Message:
    """Keep the few fields that AKB needs. The rest of the answer is dropped."""
    if not isinstance(raw, dict) or not isinstance(author := raw.get("author"), dict):
        raise invalid()
    content, files = raw.get("content", ""), raw.get("attachments", [])
    if not isinstance(content, str) or not isinstance(files, list):
        raise invalid()
    attachments, urls = [], {}
    for index, item in enumerate(files, 1):
        try:
            if not isinstance(item, dict) or not isinstance(item.get("filename"), str):
                raise invalid()
            size, kind = item.get("size"), item.get("content_type")
            if type(size) is not int or size < 0:
                raise invalid()
            identity = str(snowflake(item.get("id")))
            if identity in urls:
                raise invalid()
        except DiscordError:
            attachments.append({"id": f"invalid-{index}", "error": "invalid_attachment"})
            continue
        url = item.get("url")
        urls[identity] = url if isinstance(url, str) else ""
        attachments.append(
            {
                "id": identity,
                "filename": item["filename"],
                "size": size,
                "content_type": kind if isinstance(kind, str) else None,
            }
        )
    webhook = raw.get("webhook_id")
    if webhook is not None:
        sender, sender_type = snowflake(webhook), "webhook"
    else:
        sender, sender_type = snowflake(author.get("id")), None if author.get("bot") else "user"
    return Message(
        id=snowflake(raw.get("id")),
        # Type 0 is a normal message and type 19 a reply. Others are written by Discord itself.
        ordinary=type(raw.get("type")) is int and raw["type"] in {0, 19},
        sender_id=sender,
        sender_type=sender_type,
        content=content,
        attachments=tuple(attachments),
        attachment_urls=urls,
    )


class Client:
    def __init__(
        self, token: Secret, transport: Transport, *, sleep: Callable[[float], None] = time.sleep
    ) -> None:
        self._token = token
        self._transport = transport
        self._sleep = sleep
        self._pause = 0.0
        self._reset_at = 0.0

    def pending_wait(self) -> float:
        return max(0.0, self._reset_at - time.monotonic())

    def contains_secret(self, data: bytes) -> bool:
        text = data.decode("utf-8", errors="replace")
        return self._redacted(text) != text

    def _redacted(self, text: str) -> str:
        return redact(text.replace(self._token.reveal(), "[redacted]"))

    def _get(self, path: str) -> object:
        if self._pause:
            if self._pause > MAX_PAUSE:
                raise self._limited(self._pause)
            self._sleep(self._pause)
            self._pause = 0.0
        response = self._transport(
            BASE + path,
            {
                "Authorization": f"Bot {self._token.reveal()}",
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
            },
        )
        headers, status = response.headers, response.status
        if headers.get("x-ratelimit-remaining") == "0":
            self._pause = min(MAX_RETRY, seconds(headers.get("x-ratelimit-reset-after")) or 0)
        self._reset_at = time.monotonic() + self._pause
        if status == 429:
            try:
                body = json.loads(response.body)
            except (ValueError, RecursionError):
                body = None
            waits = [
                self._pause or None,
                seconds(headers.get("retry-after")),
                seconds(body.get("retry_after")) if isinstance(body, dict) else None,
            ]
            raise self._limited(max((w for w in waits if w is not None), default=DEFAULT_RETRY))
        if status == 401:
            raise DiscordError(
                "Discord refused the bot token. Run 'akb discord setup --new-token'.",
                "token_rejected",
            )
        if status in {403, 404}:
            raise DiscordError(
                "The bot cannot open this channel or message. Check discord.channel_id and the "
                "permissions View Channel and Read Message History.",
                "not_found" if status == 404 else "access_denied",
            )
        if status >= 500:
            raise DiscordError(
                "Discord has a temporary problem.", "service_unavailable", temporary=True
            )
        if status != 200:
            raise invalid()
        try:
            return json.loads(response.body)
        except (ValueError, RecursionError):
            raise invalid() from None

    @staticmethod
    def _limited(wait: float) -> DiscordError:
        return DiscordError(
            "Discord asked AKB to wait.",
            "rate_limited",
            temporary=True,
            retry_after=min(wait, MAX_RETRY),
        )

    def _message(self, raw: object) -> Message:
        found = message(raw)
        return Message(
            id=found.id,
            ordinary=found.ordinary,
            sender_id=found.sender_id,
            sender_type=found.sender_type,
            content=self._redacted(found.content),
            attachments=tuple(
                {
                    **item,
                    "filename": self._redacted(item["filename"]),
                    "content_type": self._redacted(item["content_type"])
                    if item["content_type"]
                    else None,
                }
                if "filename" in item
                else item
                for item in found.attachments
            ),
            attachment_urls=found.attachment_urls,
        )

    def page(self, channel: int, before: int | None = None) -> list[Message]:
        """Return up to 100 messages, newest first. `before` continues with older ones."""
        path = f"/channels/{channel}/messages?limit={PAGE}"
        raw = self._get(path + (f"&before={before}" if before is not None else ""))
        if not isinstance(raw, list) or len(raw) > PAGE:
            raise invalid()
        found = sorted(map(self._message, raw), key=lambda item: item.id, reverse=True)
        if len({item.id for item in found}) != len(found):
            raise invalid()
        if found and before is not None and found[0].id >= before:
            raise invalid()
        return found

    def message(self, channel: int, identity: int) -> Message | None:
        """Read one message again. None means that Discord no longer has it."""
        try:
            found = self._message(self._get(f"/channels/{channel}/messages/{identity}"))
        except DiscordError as error:
            if error.code == "not_found":
                return None
            raise
        if found.id != identity:
            raise invalid()
        return found
