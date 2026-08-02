"""NRC Provider Module — hand-written reference binding (Stage-1 style).

Implements the canonical CLI contract (``spec/cli-contract.md``) against the
NRC.nl website, using the print-edition mental model (``mental-model/``).

Public API (re-exported here for ``import providers.nrc.module``):

- Exception hierarchy: :class:`NRCError` and subclasses.
- :class:`NRCClient` — the binding client implementing ``list``/``get``/``play``/``search``.
- :func:`cli` — machine-readable CLI entrypoint emitting the JSON envelope.
"""

from providers.nrc.module.exceptions import (
    ArgumentError,
    AuthError,
    DriftError,
    EmptyResultError,
    NetworkError,
    NotFoundError,
    NRCError,
    RateLimitError,
    ServerError,
)
from providers.nrc.module.nrc import NRCClient, cli

__all__ = [
    "NRCClient",
    "cli",
    "NRCError",
    "AuthError",
    "ArgumentError",
    "NotFoundError",
    "EmptyResultError",
    "RateLimitError",
    "NetworkError",
    "ServerError",
    "DriftError",
]
