class AKBError(Exception):
    """An error with a message suitable for CLI output."""


class LocalServiceError(AKBError):
    """A local service did not answer. The same request can succeed later."""


class RequestError(AKBError):
    """A request that cannot be answered as written, such as an unknown ID or an empty query."""

    def __init__(self, message: str, code: str = "invalid_request") -> None:
        super().__init__(message)
        self.code = code


class ProcessingError(AKBError):
    def __init__(self, code: str, *, retryable: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable
