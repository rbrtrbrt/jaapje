"""Value types shared by the memory interface: write provenance and results."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

type MemoryStatus = Literal[
    "ok",
    "not_found",
    "ambiguous",
    "invalid_input",
    "protected",
    "conflict",
    "unavailable",
    "partial_failure",
    "outcome_uncertain",
]
type JsonScalar = str | int | float | bool | None


@dataclass(frozen=True, kw_only=True)
class WriteContext:
    """Trusted provenance for one mutation, built by Python, never by the model.

    ``input_at`` is the originating input's UTC time; domain writers derive
    absolute dates from it, never from when the handler happens to run.
    """

    input_at: datetime
    run_id: str
    session_id: str
    turn_id: str
    call_id: str | None
    actor: Literal["user", "agent"]


@dataclass(frozen=True, kw_only=True)
class MemoryResult:
    """Structured tool result; ``message`` is the Dutch explanation for the model.

    Never claims success on storage failure: ``unavailable`` means nothing
    changed, ``outcome_uncertain`` means the change may or may not persist.
    """

    status: MemoryStatus
    message: str
    record: str | None = None
    revision: str | None = None
    data: Mapping[str, JsonScalar] = field(default_factory=dict[str, JsonScalar])
    choices: tuple[str, ...] = ()

    def to_json(self) -> dict[str, object]:
        result: dict[str, object] = {"status": self.status, "message": self.message}
        if self.record is not None:
            result["record"] = self.record
        if self.revision is not None:
            result["revision"] = self.revision
        if self.data:
            result["data"] = dict(self.data)
        if self.choices:
            result["choices"] = list(self.choices)
        return result


@dataclass(frozen=True, kw_only=True)
class MemoryContext:
    """Memory section of one connection's system instruction (never persisted).

    ``conflicts`` holds health-safe categories (fixed topic/key names only).
    """

    prompt: str
    conflicts: tuple[str, ...] = ()
