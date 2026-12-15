class AKBError(Exception):
    """An error with a message suitable for CLI output."""


class ProcessingError(AKBError):
    def __init__(self, code: str, *, retryable: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable
