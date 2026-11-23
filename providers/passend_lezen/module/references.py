"""Module-issued opaque identities, frozen selections, spoken choice lists and confirmations.

Entity ids are deterministic digests of the exact source identity (so durable
history and bookmarks keep referring to the same object after a restart, and a
fragment id repeated in another edition gets another id). Selections, lists,
cursors and confirmations are ephemeral, immutable and expire; an expired one
yields ``expired_reference`` and is never silently re-resolved.
"""

from __future__ import annotations

import hashlib
import json
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from .contracts import Json, Unavailable
from .jobs import new_id
from .ports import Clock, SourceEntity, SourceKey

ID_PREFIX: Mapping[str, str] = {
    "book": "pl_book",
    "publication": "pl_pub",
    "publication_form": "pl_form",
    "edition": "pl_ed",
    "group": "pl_grp",
    "article": "pl_art",
    "node": "pl_node",
    "loan": "pl_loan",
    "subscription": "pl_sub",
}


def entity_id(key: SourceKey) -> str:
    digest = hashlib.sha256("\x1f".join((key.type, *key.parts)).encode()).hexdigest()[:24]
    return f"{ID_PREFIX[key.type]}_{digest}"


def content_kind(entity: SourceEntity) -> Literal["book", "newspaper"]:
    return "book" if entity.key.type in {"book", "node", "loan"} else "newspaper"


def describe(entity: SourceEntity) -> Json:
    """Model-facing projection of a source entity (metadata is untrusted data)."""
    row: Json = {
        "id": entity_id(entity.key),
        "type": entity.key.type,
        "label": entity.label,
        "metadata": dict(entity.metadata),
    }
    if entity.publication:
        row["publication"] = entity.publication
    if entity.format:
        row["format"] = entity.format
    if entity.edition_date:
        row["edition_date"] = entity.edition_date.isoformat()
    if entity.version:
        row["version_id"] = entity.version
    if entity.duration_seconds is not None:
        row["duration_source_seconds"] = entity.duration_seconds
    if entity.parent is not None:
        row["parent_id"] = entity_id(entity.parent)
    if entity.capabilities:
        row["capabilities"] = sorted(entity.capabilities)
    return row


@dataclass(frozen=True, slots=True)
class Coverage:
    examined: int
    matched: int
    unknown: int = 0
    inaccessible: int = 0
    membership_complete: bool = True
    text_complete: bool | None = None
    as_of: str | None = None
    scope: str = "source"

    def to_json(self) -> Json:
        return {
            "membership_complete": self.membership_complete,
            "examined": self.examined,
            "matched": self.matched,
            "unknown": self.unknown,
            "inaccessible": self.inaccessible,
            "text_complete": self.text_complete,
            "as_of": self.as_of,
            "scope": self.scope,
        }


@dataclass(frozen=True, slots=True)
class Selection:
    """Immutable ordered membership with coverage and per-member provenance."""

    selection_id: str
    members: tuple[str, ...]
    coverage: Coverage
    root_type: str
    scope: Json = field(default_factory=dict[str, object])
    navigation_scope: Mapping[str, str] = field(default_factory=dict[str, str])
    """member id -> id of the frozen container used for neighbor/source order (edition, book)."""
    position: Json | None = None
    """A bookmark's stored position, when the selection came from a bookmark."""

    def to_json(self) -> Json:
        return {
            "selection_id": self.selection_id,
            "member_ids": list(self.members),
            "count": len(self.members),
            "root_type": self.root_type,
            "coverage": self.coverage.to_json(),
        }


@dataclass(frozen=True, slots=True)
class ChoiceList:
    """One spoken window of a selection, with stable 1-based ordinals."""

    list_id: str
    selection_id: str
    offset: int
    items: tuple[str, ...]
    view: str
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class Cursor:
    cursor_id: str
    kind: str
    signature: str
    offset: int
    payload: Json


@dataclass(frozen=True, slots=True)
class Confirmation:
    confirmation_id: str
    tool: str
    action: str
    binding: str
    """Canonical JSON of exact ids/versions/revisions/count/bytes/effects."""
    plan: Json
    expires_at: float


def canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


class _Expiring[T]:
    def __init__(self, clock: Clock, ttl: float, capacity: int) -> None:
        self._clock = clock
        self._ttl = ttl
        self._capacity = capacity
        self._rows: OrderedDict[str, tuple[float, T]] = OrderedDict()

    def put(self, key: str, value: T) -> T:
        self._rows[key] = (self._clock.monotonic() + self._ttl, value)
        while len(self._rows) > self._capacity:
            self._rows.popitem(last=False)
        return value

    def get(self, key: str) -> T:
        row = self._rows.get(key)
        if row is None or row[0] < self._clock.monotonic():
            self._rows.pop(key, None)
            raise Unavailable("expired_reference", reference=key)
        return row[1]

    def pop(self, key: str) -> T:
        value = self.get(key)
        self._rows.pop(key, None)
        return value


class References:
    """Session registry of entities and ephemeral references."""

    def __init__(self, clock: Clock, *, ttl_seconds: float = 2 * 3600) -> None:
        self._clock = clock
        self.entities: dict[str, SourceEntity] = {}
        self.selections = _Expiring[Selection](clock, ttl_seconds, 500)
        self.lists = _Expiring[ChoiceList](clock, ttl_seconds, 500)
        self.cursors = _Expiring[Cursor](clock, ttl_seconds, 500)
        self.confirmations = _Expiring[Confirmation](clock, 300.0, 100)

    # entities -------------------------------------------------------------------------
    def remember(self, entity: SourceEntity) -> str:
        identifier = entity_id(entity.key)
        self.entities[identifier] = entity
        return identifier

    def entity(self, identifier: str) -> SourceEntity:
        try:
            return self.entities[identifier]
        except KeyError:
            raise Unavailable("expired_reference", reference=identifier) from None

    def known(self, identifier: str) -> bool:
        return identifier in self.entities

    # selections and lists -------------------------------------------------------------
    def select(
        self,
        members: Sequence[str],
        coverage: Coverage,
        *,
        root_type: str,
        scope: Json | None = None,
        navigation_scope: Mapping[str, str] | None = None,
        position: Json | None = None,
    ) -> Selection:
        unique = tuple(dict.fromkeys(members))
        selection = Selection(
            selection_id=new_id("sel"),
            members=unique,
            coverage=coverage,
            root_type=root_type,
            scope=dict(scope or {}),
            navigation_scope=dict(navigation_scope or {}),
            position=position,
        )
        return self.selections.put(selection.selection_id, selection)

    def window(self, selection: Selection, *, offset: int, limit: int, view: str) -> ChoiceList:
        items = selection.members[offset : offset + limit]
        next_cursor = None
        if offset + limit < len(selection.members):
            next_cursor = self.cursor(
                "browse",
                {"selection_id": selection.selection_id, "view": view},
                offset + limit,
                {"selection_id": selection.selection_id, "view": view},
            ).cursor_id
        choice = ChoiceList(
            list_id=new_id("list"),
            selection_id=selection.selection_id,
            offset=offset,
            items=items,
            view=view,
            next_cursor=next_cursor,
        )
        return self.lists.put(choice.list_id, choice)

    def ordinals(self, list_id: str, ordinals: Sequence[int]) -> tuple[ChoiceList, list[str]]:
        choice = self.lists.get(list_id)
        picked: list[str] = []
        for ordinal in ordinals:
            index = ordinal - 1 - choice.offset
            if not 0 <= index < len(choice.items):
                raise Unavailable("expired_reference", reference=list_id, ordinal=ordinal)
            picked.append(choice.items[index])
        return choice, picked

    def cursor(self, kind: str, signature: object, offset: int, payload: Json) -> Cursor:
        row = Cursor(new_id("cur"), kind, canonical(signature), offset, payload)
        return self.cursors.put(row.cursor_id, row)

    # confirmations --------------------------------------------------------------------
    def confirm(self, tool: str, action: str, binding: object, plan: Json) -> Confirmation:
        row = Confirmation(
            confirmation_id=new_id("confirm"),
            tool=tool,
            action=action,
            binding=canonical(binding),
            plan=plan,
            expires_at=self._clock.monotonic() + 300.0,
        )
        return self.confirmations.put(row.confirmation_id, row)

    def consume(self, tool: str, confirmation_id: str) -> Confirmation:
        """Single use: the confirmation is removed whether or not it still applies."""
        row = self.confirmations.pop(confirmation_id)
        if row.tool != tool:
            raise Unavailable("expired_reference", reference=confirmation_id, detail="other_tool")
        return row
