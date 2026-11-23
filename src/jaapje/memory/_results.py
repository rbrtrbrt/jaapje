"""Structured results shared by every memory domain."""

from collections.abc import Mapping
from dataclasses import dataclass, field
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
class MemoryResult:
    """Structured tool result; ``message`` is the Dutch explanation for the model.

    Never claims success on storage failure: ``unavailable`` means nothing
    changed, ``outcome_uncertain`` means the change may or may not persist.
    ``choices`` lists the valid options or the records needing repair.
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
    conflicts: frozenset[str] = frozenset()


_UNAVAILABLE = {
    "locked": "De beheerder is het geheugen aan het bewerken; er is niets opgeslagen. "
    "Probeer het straks opnieuw.",
    "storage_full": "Het geheugen is vol; er is niets opgeslagen.",
    "busy": "Een eerdere wijziging in het geheugen is nog niet afgerond; er is niets "
    "opgeslagen. Probeer het straks opnieuw.",
}


def unavailable(category: str) -> MemoryResult:
    return MemoryResult(
        status="unavailable",
        message=_UNAVAILABLE.get(
            category, "Het geheugen is nu niet beschikbaar; er is niets opgeslagen."
        ),
    )


def outcome_uncertain() -> MemoryResult:
    return MemoryResult(
        status="outcome_uncertain",
        message="Het opslaan is misschien gelukt, maar dat is niet zeker. Zeg de gebruiker "
        "eerlijk dat het mogelijk niet bewaard is.",
    )


def record_changed() -> MemoryResult:
    return MemoryResult(
        status="conflict",
        message="Het bestand werd net door iemand anders gewijzigd; er is niets veranderd. "
        "Probeer het opnieuw.",
    )


def read_unavailable() -> MemoryResult:
    """A failed lookup: never proof that the fact or record does not exist."""
    return MemoryResult(
        status="unavailable",
        message="Het geheugen kon nu niet gelezen worden. Zeg eerlijk dat je het nu niet kunt "
        "nakijken; dat betekent niet dat het gegeven niet bestaat.",
    )
