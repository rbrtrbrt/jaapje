"""Typed values and failures of the Passend Lezen source adapter.

Nothing here performs I/O. Capability URLs, tokens and cookies only ever live inside
`Secret`, whose representation is redacted; returned models carry public catalogue
identities, source labels and dates, never a way to fetch private content.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from pathlib import Path
from typing import Literal, final


@final
class Secret:
    """A credential or capability value that never appears in reprs, logs or errors."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        if not value:
            raise ValueError("A secret value must be nonempty.")
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret(<redacted>)"

    __str__ = __repr__

    def __format__(self, format_spec: str) -> str:
        return repr(self)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Secret) and other._value == self._value

    def __hash__(self) -> int:
        return hash(self._value)

    def __reduce__(self) -> tuple[object, ...]:
        raise TypeError("Secrets are not serializable.")


class ErrorKind(StrEnum):
    AUTHENTICATION = "authentication"
    ACCESS = "access"
    NETWORK = "network"
    SOURCE = "source"
    STORAGE = "storage"
    QUOTA = "quota"
    UNKNOWN_OUTCOME = "unknown_outcome"


class PassendLezenError(Exception):
    """A sanitized failure: message and reason never contain URLs, tokens or account data."""

    kind: ErrorKind = ErrorKind.SOURCE

    def __init__(self, message: str, *, reason: str = "unspecified", retry: str = "none") -> None:
        super().__init__(message)
        self.reason = reason
        self.retry = retry

    def envelope(self) -> dict[str, str]:
        return {"kind": self.kind.value, "reason": self.reason, "message": str(self), "retry": self.retry}


class AuthenticationError(PassendLezenError):
    kind = ErrorKind.AUTHENTICATION


class AccessError(PassendLezenError):
    kind = ErrorKind.ACCESS


class NetworkError(PassendLezenError):
    kind = ErrorKind.NETWORK


class SourceError(PassendLezenError):
    kind = ErrorKind.SOURCE


class StorageError(PassendLezenError):
    kind = ErrorKind.STORAGE


class QuotaError(PassendLezenError):
    kind = ErrorKind.QUOTA


class UnknownOutcomeError(PassendLezenError):
    kind = ErrorKind.UNKNOWN_OUTCOME


# ---------------------------------------------------------------------------
# Catalogue


class SortOrder(StrEnum):
    """Catalogue orders the website offers; `RELEVANCE` is the source default."""

    RELEVANCE = "relevance"
    YEAR_DESC = "year_desc"
    YEAR_ASC = "year_asc"
    AUTHOR_ASC = "author_asc"
    AUTHOR_DESC = "author_desc"
    TITLE_ASC = "title_asc"
    TITLE_DESC = "title_desc"


@dataclass(frozen=True, slots=True)
class FacetOption:
    value: str
    label: str
    count: int


@dataclass(frozen=True, slots=True)
class Facet:
    """One source facet, e.g. `genres__book`; options and counts depend on the query."""

    field: str
    options: tuple[FacetOption, ...]


@dataclass(frozen=True, slots=True)
class BookSummary:
    record_id: str
    title: str
    author: str
    summary: str
    public_path: str
    product_forms: tuple[str, ...]
    category_codes: tuple[str, ...]
    item_ids: tuple[str, ...]
    genres: tuple[str, ...]
    archived: bool
    in_production: bool


@dataclass(frozen=True, slots=True)
class SearchPage:
    query: str
    filters: tuple[tuple[str, tuple[str, ...]], ...]
    order: SortOrder
    page: int
    items: tuple[BookSummary, ...]
    total: int | None
    page_size: int
    facets: tuple[Facet, ...]
    exhausted: bool


@dataclass(frozen=True, slots=True)
class BookVariant:
    """One product form of a catalogue record; `item_id` is what lending acts on."""

    item_id: str
    website_id: str
    form: str
    category_code: str
    digital: bool
    physical: bool
    playable: bool
    downloadable: bool
    returnable: bool
    available: bool
    in_production: bool
    voice: str
    narrator_gender: str
    duration_text: str
    duration_seconds: int | None
    annotation: str
    service_code: str


@dataclass(frozen=True, slots=True)
class BookDetail:
    record_id: str
    title: str
    author: str
    description: str
    properties: tuple[tuple[str, str], ...]
    variants: tuple[BookVariant, ...]


# ---------------------------------------------------------------------------
# Account collections


@dataclass(frozen=True, slots=True)
class Loan:
    item_id: str
    website_id: str
    title: str
    author: str
    category_code: str
    product_type: str
    loaned_on: date | None
    due_on: date | None
    returnable: bool
    downloadable: bool
    playable: bool
    public_path: str


@dataclass(frozen=True, slots=True)
class ListedTitle:
    """A wish or reservation; the source's list shape is only partly observed."""

    item_id: str
    website_id: str
    title: str
    author: str
    category_code: str


class EditionFormat(StrEnum):
    EKT = "ekt"
    SPOKEN = "spoken"
    OTHER = "other"


@dataclass(frozen=True, slots=True)
class EditionRef:
    """A provider-listed issue: publication + format + real source item identity."""

    publication: str
    format: EditionFormat
    item_id: str
    label: str
    edition_date: date | None


@dataclass(frozen=True, slots=True)
class Subscription:
    service_id: str
    label: str
    format: EditionFormat
    category_code: str
    started_on: date | None
    due_on: date | None
    editions: tuple[EditionRef, ...]


@dataclass(frozen=True, slots=True)
class AccountState:
    """Membership snapshot from the combined loans/reservations read."""

    shelf: tuple[tuple[str, str], ...]
    wishes: tuple[str, ...]
    reservations: tuple[str, ...]
    subscriptions: tuple[tuple[str, str], ...]


# ---------------------------------------------------------------------------
# Newspapers


@dataclass(frozen=True, slots=True)
class Publication:
    """A known newspaper offer; codes are public catalogue identities."""

    key: str
    name: str
    record_id: str
    item_id: str
    service_code: str
    category_code: str
    format: EditionFormat


DiscoveryStatus = Literal["found", "absent", "unknown"]


@dataclass(frozen=True, slots=True)
class EditionDiscovery:
    """Outcome of an authoritative index read; failures raise instead of returning."""

    publication: str
    format: EditionFormat
    mode: Literal["latest", "exact"]
    requested_date: date | None
    status: DiscoveryStatus
    edition: EditionRef | None
    listed: tuple[EditionRef, ...]
    reason: str
    as_of: datetime


@dataclass(frozen=True, slots=True)
class ArticleRef:
    anchor: str
    title: str
    content_file: str
    fragment: str


@dataclass(frozen=True, slots=True)
class EditionGroup:
    """A level-1 navigation group; `page_label` is a label suffix, not a page marker."""

    anchor: str
    label: str
    section: str
    page_label: str | None
    colophon: bool
    articles: tuple[ArticleRef, ...]


@dataclass(frozen=True, slots=True)
class EditionContents:
    edition: EditionRef
    source_identifier: str
    title: str
    declared_date: date
    multimedia_type: str
    groups: tuple[EditionGroup, ...]

    @property
    def articles(self) -> tuple[ArticleRef, ...]:
        return tuple(a for g in self.groups if not g.colophon for a in g.articles)


BlockKind = Literal[
    "headline",
    "subheadline",
    "byline",
    "dateline",
    "lead",
    "heading",
    "paragraph",
    "caption",
    "credit",
    "other",
]


@dataclass(frozen=True, slots=True)
class TextBlock:
    block_id: str
    kind: BlockKind
    source_role: str
    text: str


@dataclass(frozen=True, slots=True)
class ArticleText:
    publication: str
    edition_item_id: str
    edition_date: date
    group_label: str
    anchor: str
    blocks: tuple[TextBlock, ...]
    version_id: str
    unknown_roles: tuple[str, ...] = field(default=())


# ---------------------------------------------------------------------------
# Mutations and artifacts


MutationKind = Literal[
    "borrow",
    "return",
    "renew",
    "wish_add",
    "wish_remove",
    "reserve",
    "cancel_reservation",
    "subscribe",
    "unsubscribe",
]
Outcome = Literal["committed", "not_committed", "unknown"]


@dataclass(frozen=True, slots=True)
class MutationResult:
    """A remote write reconciled by re-reading remote state, never by HTTP status alone."""

    kind: MutationKind
    target: str
    outcome: Outcome
    present_before: bool | None
    present_after: bool | None
    detail: str


@dataclass(frozen=True, slots=True)
class DaisyArtifact:
    path: Path
    size: int
    sha256: str
    entries: int
    mp3_files: int
    smil_files: int
    smil_references: int
    title: str
    total_time: str
