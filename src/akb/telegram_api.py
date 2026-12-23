"""Gated HTTPS client for the hosted Telegram Bot API."""

import json
import re
import time
from contextlib import contextmanager
from http.client import HTTPException, HTTPSConnection

from akb.connectivity import offline_error
from akb.credentials import Secret, parse_telegram_token
from akb.errors import RequestError

HOST = "api.telegram.org"
POLL_TIMEOUT = 5
NETWORK_TIMEOUT = 8
READ_SECONDS = 15
MAX_RESPONSE = 1024 * 1024
MAX_FILE = 20_000_000
DEFAULT_RETRY = 30
PAGE = 50


class TelegramError(RequestError):
    def __init__(self, code, *, temporary=False, retry_after=None, answered=False, offline=False):
        super().__init__("Telegram could not complete the request.", code)
        self.temporary = temporary
        self.retry_after = retry_after
        # Whether Telegram answered at all, and whether this computer had no connection.
        self.answered = answered
        self.offline = offline


def require_enabled(config):
    """Refuse every token read and network request until the owner turns Telegram on."""
    if not config.telegram_enabled:
        raise RequestError(
            "Telegram capture is off. The owner can run 'akb config set telegram.enabled true'.",
            "telegram_disabled",
        )


def positive_id(value):
    return type(value) is int and 0 < value < 2**52


@contextmanager
def live_request(method, path, body):
    # Callers check telegram.enabled before they read the token or build a client.
    # http.client uses the specified TLS host directly and does not follow redirects or proxies.
    connection = HTTPSConnection(HOST, timeout=NETWORK_TIMEOUT)
    try:
        try:
            connection.connect()
        except (OSError, HTTPException) as error:
            # Nothing was sent, so repeating the request cannot repeat its effect.
            raise TelegramError(
                "telegram_unreachable", temporary=True, offline=offline_error(error)
            ) from None
        headers = {"Accept-Encoding": "identity"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        connection.request(method, path, body=body, headers=headers)
        with connection.getresponse() as response:
            yield response
    finally:
        connection.close()


def rate_limit(value, header):
    waits = [DEFAULT_RETRY] if not (type(value) is int and 0 < value <= 2**31) else [value]
    if isinstance(header, str) and re.fullmatch(r"[0-9]{1,10}", header):
        waits.append(int(header))
    return TelegramError("telegram_rate_limited", temporary=True, retry_after=max(waits))


def response_rate_limit(response, stopping):
    header = response.getheader("Retry-After")
    try:
        envelope = json.loads(read_body(response, MAX_RESPONSE, stopping))
    except (TelegramError, OSError, HTTPException, ValueError, RecursionError):
        return rate_limit(None, header)
    return envelope_rate_limit(envelope, header)


def envelope_rate_limit(envelope, header):
    parameters = envelope.get("parameters") if isinstance(envelope, dict) else None
    value = parameters.get("retry_after") if isinstance(parameters, dict) else None
    return rate_limit(value, header)


def status_error(status, *, file=False):
    if status >= 500:
        return TelegramError("telegram_unavailable", temporary=True, answered=True)
    if status == 401:
        return TelegramError("telegram_authentication_failed")
    if status == 403 and not file:
        return TelegramError("telegram_forbidden")
    if status == 409:
        return TelegramError("telegram_poll_conflict")
    if file and status in {403, 404, 410}:
        return TelegramError("telegram_file_unavailable", temporary=True)
    return TelegramError("telegram_unexpected_response")


def read_body(response, maximum, stopping, sink=None):
    """Return the body, or with sink pass each chunk on and return only the length."""
    if response.getheader("Content-Encoding", "identity").lower() != "identity":
        raise TelegramError("telegram_invalid_response")
    length = response.getheader("Content-Length")
    if length is not None and not re.fullmatch(r"[0-9]{1,20}", length):
        raise TelegramError("telegram_invalid_response")
    if length is not None and int(length) > maximum:
        raise TelegramError("telegram_response_too_large")
    deadline = time.monotonic() + READ_SECONDS
    data, size = bytearray(), 0
    while not stopping():
        if time.monotonic() >= deadline:
            raise TelegramError("telegram_unavailable", temporary=True)
        chunk = response.read1(min(65536, maximum - size + 1))
        if not chunk:
            if length is not None and size != int(length):
                raise TelegramError("telegram_incomplete_response", temporary=True)
            return size if sink is not None else bytes(data)
        size += len(chunk)
        if size > maximum:
            raise TelegramError("telegram_response_too_large")
        if sink is None:
            data.extend(chunk)
        else:
            sink(chunk)
    raise TelegramError("telegram_stopping", temporary=True)


class Client:
    def __init__(self, token: Secret, request=live_request, *, stopping=lambda: False):
        self.token = parse_telegram_token(token.reveal())
        self.request = request
        self.stopping = stopping

    def _call(self, method, fields):
        if self.stopping():
            raise TelegramError("telegram_stopping", temporary=True)
        body = json.dumps(fields).encode("utf-8")
        path = f"/bot{self.token.reveal()}/{method}"
        try:
            with self.request("POST", path, body) as response:
                status = response.status
                header = response.getheader("Retry-After")
                if status == 429:
                    raise response_rate_limit(response, self.stopping)
                if status >= 500 or 300 <= status < 400 or status in {401, 403, 409}:
                    raise status_error(status)
                try:
                    envelope = json.loads(read_body(response, MAX_RESPONSE, self.stopping))
                except (UnicodeError, ValueError, RecursionError):
                    raise TelegramError("telegram_invalid_response", temporary=True) from None
        except (OSError, HTTPException):
            raise TelegramError("telegram_unavailable", temporary=True) from None
        error_code = envelope.get("error_code") if isinstance(envelope, dict) else None
        if error_code == 429:
            raise envelope_rate_limit(envelope, header)
        if status != 200 or not isinstance(envelope, dict) or envelope.get("ok") is not True:
            if type(error_code) is int and error_code >= 400:
                raise status_error(error_code)
            raise TelegramError("telegram_invalid_response", temporary=True)
        return envelope.get("result")

    def bot_id(self):
        bot = self._call("getMe", {})
        key_id = int(self.token.reveal().split(":", 1)[0])
        if (
            not isinstance(bot, dict)
            or bot.get("is_bot") is not True
            or not positive_id(bot.get("id"))
            or bot.get("id") != key_id
        ):
            raise TelegramError("telegram_invalid_identity")
        return key_id

    def updates(self, offset):
        fields = {"limit": PAGE, "timeout": POLL_TIMEOUT, "allowed_updates": ["message"]}
        if offset is not None:
            fields["offset"] = offset
        while True:
            try:
                found = self._call("getUpdates", fields)
                break
            except TelegramError as error:
                if error.code != "telegram_response_too_large" or fields["limit"] == 1:
                    raise
                # The existing offset confirms only committed work. Retrying at the same
                # offset with a smaller limit leaves every unrecorded update pending.
                fields["limit"] //= 2
        if (
            not isinstance(found, list)
            or len(found) > fields["limit"]
            or any(
                not isinstance(item, dict) or not positive_id(item.get("update_id"))
                for item in found
            )
        ):
            raise TelegramError("telegram_invalid_updates", temporary=True)
        if offset is not None and any(item["update_id"] < offset for item in found):
            raise TelegramError("telegram_invalid_updates", temporary=True)
        return sorted(found, key=lambda item: item["update_id"])

    def download(self, file_id, *, limit, expected, sink=None):
        limit = min(limit, MAX_FILE)
        if expected is not None and expected > limit:
            raise TelegramError("attachment_too_large")
        info = self._call("getFile", {"file_id": file_id})
        if not isinstance(info, dict):
            raise TelegramError("telegram_invalid_file")
        file_path = info.get("file_path")
        if (
            not isinstance(file_path, str)
            or len(file_path) > 512
            or any(
                not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", part)
                for part in file_path.split("/")
            )
        ):
            raise TelegramError("attachment_unsafe_url")
        size = info.get("file_size", expected)
        if size is not None and not positive_id(size):
            raise TelegramError("telegram_invalid_file")
        if size is not None and size > limit:
            raise TelegramError("attachment_too_large")
        if expected is not None and size != expected:
            raise TelegramError("attachment_changed")
        if self.stopping():
            raise TelegramError("telegram_stopping", temporary=True)
        path = f"/file/bot{self.token.reveal()}/{file_path}"
        try:
            with self.request("GET", path, None) as response:
                if response.status == 429:
                    raise response_rate_limit(response, self.stopping)
                if response.status != 200:
                    raise status_error(response.status, file=True)
                data = read_body(response, limit, self.stopping, sink)
        except (OSError, HTTPException):
            raise TelegramError("telegram_unavailable", temporary=True) from None
        received = data if sink is not None else len(data)
        if size is not None and size != received:
            raise TelegramError("telegram_incomplete_response", temporary=True)
        return data

    def receipt(self, user_id, message_id, text=None):
        """Reply to one message. Without text, confirm acceptance; otherwise explain a failure."""
        self._send(
            {
                "chat_id": user_id,
                "text": text or "Received by AKB.",
                "reply_parameters": {"message_id": message_id},
            }
        )

    def notice(self, user_id, text):
        """Tell the paired owner something that answers no particular message."""
        self._send({"chat_id": user_id, "text": text})

    def _send(self, fields):
        result = self._call("sendMessage", fields)
        if not isinstance(result, dict) or not positive_id(result.get("message_id")):
            raise TelegramError("telegram_invalid_receipt", temporary=True)
