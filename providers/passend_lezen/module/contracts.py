"""Shared result, effect and failure vocabulary for the Passend Lezen module.

Successful results are unwrapped objects (``status`` + fields). Failures are
``{"error": {code, message, retry}, operation_id, effects, revisions}``. Both
always carry the effect ledger, so a committed loan is never hidden behind a
later download or playback failure.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Json = dict[str, Any]

ErrorCode = Literal[
    "invalid_arguments",
    "authentication_required",
    "access_denied",
    "network_error",
    "source_error",
    "storage_error",
    "quota_exceeded",
    "synthesis_error",
    "output_unavailable",
    "state_changed",
    "outcome_unknown",
]
ERROR_CODES: frozenset[str] = frozenset(ErrorCode.__args__)

Retry = Literal["none", "after_user_action", "backoff", "reconcile"]

EffectState = Literal["committed", "not_committed", "unknown"]

ResultStatus = Literal[
    "ready", "partial", "accepted", "needs_clarification", "confirmation_required", "unavailable"
]

TTS_MODEL = "gemini-3.8-flash-tts"
"""The only narration model the module accepts; never an arbitrary fallback."""

TOOLS: tuple[str, ...] = (
    "pl_browse",
    "pl_inspect",
    "pl_listen",
    "pl_control",
    "pl_lending",
    "pl_library",
    "pl_history",
    "pl_status",
)


@dataclass(frozen=True, slots=True)
class Effect:
    """One remote or local state change attempted on behalf of a call."""

    kind: str
    target_ids: tuple[str, ...]
    state: EffectState
    detail: str = ""

    def to_json(self) -> Json:
        return {
            "kind": self.kind,
            "target_ids": list(self.target_ids),
            "state": self.state,
            "detail": self.detail,
        }


class PLError(Exception):
    """A sanitized failure suitable for returning to the conversational model.

    ``message`` is Dutch and never contains credentials, signed URLs, paths or
    licensed text; ``effects`` discloses what already happened.
    """

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        retry: Retry = "none",
        reason: str | None = None,
        effects: tuple[Effect, ...] = (),
        details: Json | None = None,
    ) -> None:
        super().__init__(message)
        self.code: ErrorCode = code
        self.retry: Retry = retry
        self.reason = reason
        self.effects = effects
        self.details: Json = dict(details or {})

    def envelope(
        self,
        *,
        operation_id: str | None = None,
        effects: list[Effect] | None = None,
        revisions: Json | None = None,
    ) -> Json:
        error: Json = {"code": self.code, "message": str(self), "retry": self.retry}
        if self.reason:
            error["reason"] = self.reason
        error.update(self.details)
        if self.code == "synthesis_error":
            error.update(source="gemini", model=TTS_MODEL)
        ledger = [*(effects or []), *self.effects]
        return {
            "error": error,
            "operation_id": operation_id,
            "effects": [effect.to_json() for effect in ledger],
            "revisions": dict(revisions or {}),
        }


def invalid(message: str) -> PLError:
    """An argument error detected before any effect."""
    return PLError("invalid_arguments", message, retry="after_user_action")


class Unavailable(Exception):  # noqa: N818 -- a successful capability outcome, not an error
    """A valid request whose resource or capability is not available.

    ``reason`` is one of the spec's explicit reasons (expired_reference,
    missing_context, end_of_scope, edition_absent, …).
    """

    def __init__(self, reason: str, **details: Any) -> None:
        super().__init__(reason)
        self.reason = reason
        self.details: Json = details


@dataclass(slots=True)
class Ledger:
    """Mutable per-operation effect ledger shared by a call and its job."""

    effects: list[Effect] = field(default_factory=list[Effect])

    def add(
        self, kind: str, target_ids: tuple[str, ...] | list[str], state: EffectState, detail: str = ""
    ) -> Effect:
        effect = Effect(kind, tuple(target_ids), state, detail)
        self.effects.append(effect)
        return effect

    def to_json(self) -> list[Json]:
        return [effect.to_json() for effect in self.effects]
