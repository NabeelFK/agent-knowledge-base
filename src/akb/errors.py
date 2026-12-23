class AKBError(Exception):
    """An error with a message suitable for CLI output."""


class LocalServiceError(AKBError):
    """A local service did not answer. The same request can succeed later."""


class RequestError(AKBError):
    """A request that cannot be answered as written, such as an unknown ID or an empty query."""

    def __init__(self, message: str, code: str = "invalid_request") -> None:
        super().__init__(message)
        self.code = code


DOWNLOAD_HELP = {
    "download_dns": "yt-dlp could not resolve the host. Check DNS and network access for yt-dlp.",
    "download_network": "yt-dlp could not connect. Check connectivity and proxy settings.",
    "download_timeout": "The download timed out. Check connectivity before retrying.",
    "download_read_timeout": "The server did not respond in time. Check connectivity and retry later.",
    "download_transient": "The service may be temporarily unavailable. Retry later.",
    "download_auth_required": "The site requires sign-in. Provide a permitted local copy.",
    "access_unavailable": "Media is unavailable or restricted. Check the link and public access.",
    "download_failed": "yt-dlp failed. Check the link, supported site and downloader version.",
    "downloader_unavailable": "Check the configured yt-dlp executable and its permissions.",
}


class ProcessingError(AKBError):
    """A failed step. detail holds only AKB's own words, never the output of a tool."""

    def __init__(self, code: str, *, retryable: bool = False, detail: str = "") -> None:
        message = DOWNLOAD_HELP.get(code, code)
        super().__init__(f"{message} Reported: {detail}." if detail else message)
        self.code = code
        self.detail = detail
        self.retryable = retryable
