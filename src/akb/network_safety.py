"""URL validation, tracking-parameter cleanup, and safe bounded public HTTP helpers."""

import ipaddress
import socket
from collections.abc import Callable
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import ProxyHandler, Request, build_opener

from akb.errors import RequestError
from akb.intelligence.ollama import NoRedirect

MAX_URL_LENGTH = 2048
MAX_REDIRECT_HOPS = 5
MAX_PUBLIC_FETCH_BYTES = 512 * 1024

TRACKING_PARAMS = frozenset(
    {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "utm_id",
        "fbclid",
        "gclid",
        "igshid",
        "igsh",
        "si",
        "is_from_webapp",
        "sender_device",
        "sender_web_id",
        "tt_from",
        "share_app_id",
        "share_item_id",
        "share_link_id",
        "u_code",
        "_r",
        "_t",
        "checksum",
        "sec_uid",
        "sec_user_id",
    }
)

_BLOCKED_METADATA_HOSTS = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata.google.internal",
        "metadata",
        "instance-data",
    }
)


@dataclass(frozen=True)
class ValidatedURL:
    original: str
    normalized: str
    scheme: str
    host: str
    path: str
    query: str


def _is_public_ip(ip_text: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_text)
    except ValueError:
        return False
    return bool(
        addr.is_global
        and not addr.is_private
        and not addr.is_loopback
        and not addr.is_link_local
        and not addr.is_multicast
        and not addr.is_reserved
        and not addr.is_unspecified
    )


def validate_public_url(
    url: str,
    *,
    allowed_hosts: frozenset[str] | None = None,
    allow_http: bool = True,
) -> ValidatedURL:
    """Validate and normalize a public HTTP(S) URL without making any network requests."""
    if not isinstance(url, str):
        raise RequestError("URL must be a string.", "invalid_url")
    raw = url.strip()
    if not raw or len(raw) > MAX_URL_LENGTH:
        raise RequestError("URL is empty or exceeds maximum length.", "invalid_url")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise RequestError("URL contains invalid whitespace or control characters.", "invalid_url")
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    allowed_schemes = {"https", "http"} if allow_http else {"https"}
    if scheme not in allowed_schemes:
        raise RequestError("Only public HTTP(S) URLs are supported.", "invalid_url")
    if parts.username is not None or parts.password is not None:
        raise RequestError("URLs containing embedded credentials are not allowed.", "invalid_url")
    try:
        port = parts.port
    except ValueError:
        raise RequestError("URL contains an invalid port.", "invalid_url") from None
    if port is not None and port not in {80, 443}:
        raise RequestError("Unexpected network port in URL.", "invalid_url")
    if (scheme == "http" and port == 443) or (scheme == "https" and port == 80):
        raise RequestError("Port does not match URL scheme.", "invalid_url")
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host or ".." in host or host in _BLOCKED_METADATA_HOSTS or host.endswith(".local"):
        raise RequestError("Unsafe or invalid hostname in URL.", "invalid_url")
    # Reject non-ASCII IDN hostnames unless punycode-normalized and safe; reject raw IP literals
    if any(ord(ch) > 127 for ch in host):
        raise RequestError(
            "Internationalized non-ASCII hostnames are not supported.", "invalid_url"
        )
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise RequestError("Direct IP literal URLs are not allowed.", "unsafe_network_destination")
    if "." not in host:
        raise RequestError("Hostname must be a fully qualified public domain.", "invalid_url")
    if allowed_hosts is not None and host not in allowed_hosts:
        raise RequestError(f"Hostname '{host}' is not allowed for this adapter.", "invalid_url")
    cleaned_pairs = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if k.lower() not in TRACKING_PARAMS and not k.lower().startswith("utm_")
    ]
    cleaned_query = urlencode(cleaned_pairs, doseq=True)
    path = parts.path or "/"
    normalized = urlunsplit(
        ("https" if scheme == "http" else scheme, host, path, cleaned_query, "")
    )
    return ValidatedURL(
        original=raw,
        normalized=normalized,
        scheme=scheme,
        host=host,
        path=path,
        query=cleaned_query,
    )


def verify_public_dns(host: str) -> list[str]:
    """Resolve host via system DNS and verify every address is globally routable.

    Note: DNS validation before a request does not eliminate OS/network-level DNS rebinding
    if a malicious DNS server changes records between lookup and connection.
    """
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError:
        raise RequestError(f"Could not resolve hostname '{host}'.", "network_unavailable") from None
    addresses = sorted({info[4][0] for info in infos if info[4]})
    if not addresses or any(not _is_public_ip(addr) for addr in addresses):
        raise RequestError(
            "Target hostname resolved to a private, loopback, or non-public IP address.",
            "unsafe_network_destination",
        )
    return addresses


def safe_resolve_redirect(
    url: str,
    *,
    allowed_hosts: frozenset[str],
    timeout: int = 15,
    max_hops: int = MAX_REDIRECT_HOPS,
    found: Callable[[str], bool] = lambda url: False,
) -> tuple[str, list[str]]:
    """Resolve HTTP redirects one hop at a time, validating every destination host and IP.

    An address that satisfies found is returned without requesting it.
    """
    current = validate_public_url(url, allowed_hosts=allowed_hosts).original
    hops = [current]
    opener = build_opener(ProxyHandler({}), NoRedirect())
    for _ in range(max_hops):
        parsed = validate_public_url(current, allowed_hosts=allowed_hosts)
        verify_public_dns(parsed.host)
        req = Request(
            current,
            method="HEAD",
            headers={"User-Agent": "agent-knowledge-base/0.1 (+local-first)"},
        )
        try:
            with opener.open(req, timeout=timeout) as resp:
                return resp.geturl(), hops
        except HTTPError as err:
            if err.code in {301, 302, 303, 307, 308}:
                location = err.headers.get("Location", "").strip()
                if not location:
                    raise RequestError(
                        "Redirect response lacked Location header.", "invalid_response"
                    ) from None
                location = urljoin(current, location)
                validate_public_url(location, allowed_hosts=allowed_hosts)
                current = location
                hops.append(current)
                if found(current):
                    return current, hops
                continue
            if err.code == 405:
                # Some shorteners reject HEAD; try bounded GET without reading body
                req_get = Request(
                    current,
                    method="GET",
                    headers={"User-Agent": "agent-knowledge-base/0.1 (+local-first)"},
                )
                try:
                    with opener.open(req_get, timeout=timeout) as resp:
                        return resp.geturl(), hops
                except HTTPError as gerr:
                    if gerr.code in {301, 302, 303, 307, 308}:
                        location = gerr.headers.get("Location", "").strip()
                        if not location:
                            raise RequestError(
                                "Redirect lacked Location header.", "invalid_response"
                            ) from None
                        location = urljoin(current, location)
                        validate_public_url(location, allowed_hosts=allowed_hosts)
                        current = location
                        hops.append(current)
                        if found(current):
                            return current, hops
                        continue
                    raise RequestError(
                        f"Remote host returned HTTP {gerr.code}.", "source_unavailable"
                    ) from None
            raise RequestError(
                f"Remote host returned HTTP {err.code}.", "source_unavailable"
            ) from None
        except (URLError, TimeoutError, OSError):
            raise RequestError(
                "Remote host unreachable or timed out.", "network_unavailable"
            ) from None
    raise RequestError("Exceeded maximum redirect hops.", "invalid_response")


def safe_fetch_public_bytes(
    url: str,
    *,
    allowed_hosts: frozenset[str],
    allowed_content_types: tuple[str, ...] = ("application/json", "text/plain", "text/markdown"),
    max_bytes: int = MAX_PUBLIC_FETCH_BYTES,
    timeout: int = 15,
    extra_headers: dict[str, str] | None = None,
) -> tuple[bytes, str]:
    """Bounded HTTPS GET with pinned host check, DNS public-IP check, no proxies, no redirects."""
    parsed = validate_public_url(url, allowed_hosts=allowed_hosts, allow_http=False)
    verify_public_dns(parsed.host)
    headers = {"User-Agent": "agent-knowledge-base/0.1 (+local-first)", **(extra_headers or {})}
    req = Request(parsed.original, headers=headers)
    opener = build_opener(ProxyHandler({}), NoRedirect())
    try:
        with opener.open(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if allowed_content_types and ctype not in allowed_content_types:
                raise RequestError(
                    f"Unexpected content type '{ctype or 'unknown'}'.", "invalid_response"
                )
            data = resp.read(max_bytes + 1)
    except HTTPError as err:
        if err.code in {401, 403}:
            raise RequestError(
                "Source requires authentication or is restricted.", "authentication_required"
            ) from None
        if err.code == 404:
            raise RequestError("Source was not found.", "source_unavailable") from None
        if err.code == 429:
            raise RequestError("Remote host rate-limited the request.", "rate_limited") from None
        raise RequestError(f"Remote host returned HTTP {err.code}.", "source_unavailable") from None
    except (URLError, TimeoutError, OSError):
        raise RequestError("Remote host unreachable or timed out.", "network_unavailable") from None
    if len(data) > max_bytes:
        raise RequestError("Remote response exceeded maximum size limit.", "invalid_response")
    return data, ctype
