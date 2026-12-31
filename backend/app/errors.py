"""Sanitised application-level errors shared by HTTP routes and service code."""


class AppError(Exception):
    """An expected failure with a stable client-safe code and HTTP status."""

    def __init__(self, status_code: int, code: str, message: str, *, details: dict | None = None):
        if not 400 <= status_code <= 599 or not code or not message:
            raise ValueError("application error requires an HTTP error code and safe message")
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details
