"""Shared result and failure vocabulary for the NRC reading module."""

from typing import Any

Json = dict[str, Any]


class NRCError(Exception):
    """A sanitized failure suitable for returning to the conversational model."""

    def __init__(
        self, code: str, message: str, retry: str = "none", reason: str | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retry = retry
        self.reason = reason

    def envelope(self) -> Json:
        error: Json = {"code": self.code, "message": str(self), "retry": self.retry}
        if self.reason:
            error["reason"] = self.reason
        if self.code == "nrc.synthesis":
            error.update(source="gemini", model="gemini-3.8-flash-tts")
        return {"error": error}


class Unavailable(Exception):  # noqa: N818 -- a successful capability outcome, not an error
    """A valid request for a resource or capability that is not available."""

    def __init__(self, reason: str, **details: Any) -> None:
        super().__init__(reason)
        self.reason = reason
        self.details: Json = details

    def result(self) -> Json:
        return {"status": "unavailable", "reason": self.reason, **self.details}
