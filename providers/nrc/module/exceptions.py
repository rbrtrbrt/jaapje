"""Typed exception hierarchy for the NRC Provider Module.

Each exception maps to a ``nrc.<category>`` code string defined in
``providers/nrc/RULES.md`` §"Exception Hierarchy".  The mental-model
operations (``mental-model/operations.md``) and the forbid-list tests
(``tests/test_forbid_list.py``) reference these by name.
"""

from __future__ import annotations


class NRCError(Exception):
    """Base for all NRC Provider Module errors.

    Attributes:
        code: the ``nrc.<category>`` string from ``RULES.md``.
        retry: the recovery strategy from ``RULES.md`` §"JSON Envelope".
    """

    code: str = "nrc.error"
    retry: str = "none"

    def __init__(self, message: str = "", *, retry: str | None = None) -> None:
        super().__init__(message)
        if retry is not None:
            self.retry = retry


class AuthError(NRCError):
    """The cached session is absent, expired, or rejected by the paywall."""

    code = "nrc.auth"
    retry = "reauthenticate"


class ArgumentError(NRCError):
    """A caller-supplied value is invalid before any network call."""

    code = "nrc.argument"
    retry = "none"


class NotFoundError(NRCError):
    """The named entity exists in the vocabulary but was not published."""

    code = "nrc.not_found"
    retry = "none"


class EmptyResultError(NRCError):
    """The operation completed but yielded no items (a legitimate empty answer)."""

    code = "nrc.empty_result"
    retry = "none"


class RateLimitError(NRCError):
    """The self-imposed courtesy rate limit was hit (raised client-side)."""

    code = "nrc.rate_limit"
    retry = "backoff"


class NetworkError(NRCError):
    """Transport failure with no provider response (DNS, TLS, timeout)."""

    code = "nrc.network"
    retry = "retry"


class ServerError(NRCError):
    """NRC returned an HTTP 5xx or an unexpected non-2xx."""

    code = "nrc.server"
    retry = "backoff"


class DriftError(NRCError):
    """A response arrived but its shape broke a documented contract."""

    code = "nrc.drift"
    retry = "recon"


_ERROR_BY_CODE: dict[str, type[NRCError]] = {
    cls.code: cls
    for cls in [
        AuthError,
        ArgumentError,
        NotFoundError,
        EmptyResultError,
        RateLimitError,
        NetworkError,
        ServerError,
        DriftError,
    ]
}


def error_class_for_code(code: str) -> type[NRCError] | None:
    """Return the exception class for a ``nrc.<category>`` code, or ``None``."""
    return _ERROR_BY_CODE.get(code)
