"""Ports between the Passend Lezen service and its environment.

The service owns resolution, state transitions, history and evidence; these
protocols are its only view of the website (``SourcePort``), the exact
``gemini-3.8-flash-tts`` narrator (``NarrationPort``), local audio output
(``PlayerPort``), time (``Clock``) and the host's exclusive-content arbitration
(``HostLink``). Every value crossing a port is immutable and JSON-safe except
private paths and in-process validation gates, which never reach model-facing results.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal, Protocol

from .contracts import EffectState

EntityType = Literal[
    "book",
    "publication",
    "publication_form",
    "edition",
    "group",
    "article",
    "node",
    "loan",
    "subscription",
]
NewspaperFormat = Literal["ekt", "spoken"]
BookCollection = Literal["catalogue", "shelf", "wishes", "reservations", "loan_history"]
NewspaperCollection = Literal["catalogue", "subscriptions"]
LendingAction = Literal[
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


# --------------------------------------------------------------------------- source data


@dataclass(frozen=True, slots=True)
class SourceKey:
    """Exact source identity. Articles include publication, format, edition and anchor.

    A raw Dedicon fragment id repeats across issues, so it is never a key by itself;
    adapters must put the real edition identity in ``parts`` before the anchor.
    """

    type: EntityType
    parts: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SourceEntity:
    """One source object. ``metadata`` is untrusted, JSON-safe display data."""

    key: SourceKey
    label: str
    metadata: Mapping[str, object] = field(default_factory=dict[str, object])
    parent: SourceKey | None = None
    publication: str | None = None
    format: NewspaperFormat | None = None
    edition_date: date | None = None
    version: str | None = None
    duration_seconds: float | None = None
    capabilities: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class SourceCoverage:
    """What the source actually examined, never a claim of complete membership by default."""

    examined: int
    matched: int
    unknown: int = 0
    inaccessible: int = 0
    exhausted: bool = False
    as_of: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True, slots=True)
class SourcePage:
    entities: tuple[SourceEntity, ...]
    coverage: SourceCoverage
    next_token: str | None = None


@dataclass(frozen=True, slots=True)
class BookQuery:
    """A validated book query handed to the source; unsupported fields raise ``Unavailable``."""

    collection: BookCollection
    search: Mapping[str, str] = field(default_factory=dict[str, str])
    filters: Mapping[str, object] = field(default_factory=dict[str, object])
    order: str = "source"


EditionMode = Literal[
    "latest", "latest_saturday", "exact", "previous", "next", "before", "range", "all_available"
]


@dataclass(frozen=True, slots=True)
class EditionRequest:
    """Concrete edition selector; today/yesterday were already resolved to exact dates."""

    mode: EditionMode
    dates: tuple[date, ...] = ()
    anchor_date: date | None = None
    through: date | None = None
    local_today: date | None = None


@dataclass(frozen=True, slots=True)
class EditionDiscovery:
    """Absent (source says no issue) is distinct from failed (could not determine)."""

    outcome: Literal["found", "absent", "failed"]
    editions: tuple[SourceEntity, ...] = ()
    as_of: datetime = field(default_factory=lambda: datetime.now(UTC))
    detail: str = ""


@dataclass(frozen=True, slots=True)
class EditionContents:
    """Source-ordered groups and articles; article ``parent`` is its group key when known."""

    edition: SourceEntity
    groups: tuple[SourceEntity, ...]
    articles: tuple[SourceEntity, ...]
    complete: bool = True


BlockKind = Literal["headline", "byline", "lead", "body", "heading", "caption", "credit"]


@dataclass(frozen=True, slots=True)
class TextBlock:
    block_id: str
    kind: BlockKind
    text: str


@dataclass(frozen=True, slots=True)
class ArticleText:
    """An authorized, versioned, ordered text snapshot of one article."""

    article: SourceKey
    version_id: str
    blocks: tuple[TextBlock, ...]
    complete: bool = True


@dataclass(frozen=True, slots=True)
class NodeAnchor:
    """A real navigation node with its known source-time start."""

    node_key: str
    label: str
    kind: Literal["part", "chapter", "page", "section"]
    path: tuple[str, ...]
    start_seconds: float


class BookValidation(Protocol):
    """One preparation job validates the files; playback can only wait for them."""

    async def check_first(self, directory: Path, seconds: float) -> None: ...

    async def finish(self, directory: Path, progress: Callable[[int, int], None]) -> None: ...

    async def wait_for(self, filename: str) -> None: ...


@dataclass(frozen=True, slots=True)
class BookPackage:
    """A structurally complete download. A pending gate bars offline publication."""

    source_version: str
    duration_seconds: float
    nodes: tuple[NodeAnchor, ...]
    files: tuple[str, ...]
    restrictions: Mapping[str, object] = field(default_factory=dict[str, object])
    validation: BookValidation | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class LendingOutcome:
    """Result of one remote write after the adapter re-read remote state.

    ``unknown`` means the write may or may not have happened; it must be
    reconciled, never repeated.
    """

    state: EffectState
    before: str | None
    after: str | None
    detail: str = ""
    affected: tuple[SourceEntity, ...] = ()


@dataclass(frozen=True, slots=True)
class RemoteState:
    """A fresh read of one remote loan/subscription/wish/reservation state."""

    key: SourceKey
    state: str
    as_of: datetime
    details: Mapping[str, object] = field(default_factory=dict[str, object])


RemoteAspect = Literal["loan", "wish", "reservation", "subscription"]
DESIRED_STATE: Mapping[str, tuple[RemoteAspect, str]] = {
    "borrow": ("loan", "borrowed"),
    "return": ("loan", "not_borrowed"),
    "wish_add": ("wish", "wished"),
    "wish_remove": ("wish", "not_wished"),
    "reserve": ("reservation", "reserved"),
    "cancel_reservation": ("reservation", "not_reserved"),
    "subscribe": ("subscription", "subscribed"),
    "unsubscribe": ("subscription", "not_subscribed"),
}
"""Remote state each write aims for; ``renew`` has none and needs the renew capability."""


@dataclass(frozen=True, slots=True)
class AccessReport:
    """An actual source access check for one book/edition/article.

    ``entitled`` None means unknown. When not entitled, ``acquisition`` names the
    ordinary authorized write (borrow a book, subscribe to a publication form) and
    ``acquisition_target`` the exact object it applies to.
    """

    entitled: bool | None
    as_of: datetime
    acquisition: Literal["borrow", "subscribe"] | None = None
    acquisition_target: SourceEntity | None = None
    details: Mapping[str, object] = field(default_factory=dict[str, object])


class SourcePort(Protocol):
    """Authenticated Passend Lezen access. All methods may do network I/O."""

    async def authenticate(self) -> None: ...

    async def search_books(self, query: BookQuery, page_token: str | None) -> SourcePage: ...

    async def newspapers(
        self,
        collection: NewspaperCollection,
        publications: tuple[str, ...],
        format: NewspaperFormat | None,
    ) -> SourcePage: ...

    async def facets(self, kind: Literal["books", "newspapers"]) -> Mapping[str, object]: ...

    async def book_detail(self, book: SourceKey) -> SourceEntity: ...

    async def book_contents(self, book: SourceKey) -> tuple[SourceEntity, ...]: ...

    async def discover_editions(
        self, publication: str, format: NewspaperFormat, request: EditionRequest
    ) -> EditionDiscovery: ...

    async def edition_contents(self, edition: SourceKey) -> EditionContents: ...

    async def article_text(self, article: SourceKey) -> ArticleText: ...

    async def access(self, key: SourceKey) -> AccessReport: ...

    async def lending(self, action: LendingAction, key: SourceKey) -> LendingOutcome: ...

    async def remote_state(self, key: SourceKey, aspect: RemoteAspect) -> RemoteState: ...

    async def download_book(self, book: SourceKey, staging: Path) -> BookPackage: ...

    async def book_preview(self, book: SourceKey, staging: Path) -> BookPackage: ...


# --------------------------------------------------------------------------- narration


@dataclass(frozen=True, slots=True)
class NarrationRequest:
    article: SourceKey
    version_id: str
    blocks: tuple[TextBlock, ...]
    voice_id: str
    profile_id: str


@dataclass(frozen=True, slots=True)
class NarrationOutput:
    """Complete synthesized audio of one article in ``files`` with known block starts."""

    files: tuple[str, ...]
    duration_seconds: float
    alignment: tuple[tuple[str, float], ...] = ()


class NarrationPort(Protocol):
    """Exact ``gemini-3.8-flash-tts`` per-article synthesis into a staging directory."""

    @property
    def model(self) -> str: ...

    @property
    def voices(self) -> tuple[str, ...]: ...

    @property
    def profiles(self) -> tuple[str, ...]: ...

    async def synthesize(self, request: NarrationRequest, staging: Path) -> NarrationOutput: ...


# --------------------------------------------------------------------------- player


@dataclass(frozen=True, slots=True)
class PlayableMedia:
    """A validated local artifact as the player sees it. ``path`` is private."""

    artifact_id: str
    path: Path
    files: tuple[str, ...]
    duration_seconds: float
    kind: Literal["book", "newspaper"]
    end_seconds: float | None = None
    """Exclusive selected-range end; the local decoder must not render audio beyond it."""
    validation: BookValidation | None = None


class PlayerListener(Protocol):
    def progress(self, seconds: float) -> None: ...

    def ended(self) -> None: ...

    def failed(self, reason: str) -> None: ...


class PlayerPort(Protocol):
    """Local paced playback of one artifact at a time; positions are source seconds."""

    def bind(self, listener: PlayerListener) -> None: ...

    def start(self, media: PlayableMedia, *, seconds: float, speed: float, volume: float) -> None: ...

    def pause(self) -> None: ...

    def resume(self) -> None: ...

    def stop(self) -> None: ...

    def seek(self, seconds: float) -> None: ...

    def set_speed(self, speed: float) -> None: ...

    def set_volume(self, volume: float) -> None: ...

    def position(self) -> float: ...

    def is_playing(self) -> bool: ...

    def snapshot(self) -> Mapping[str, object]: ...


# --------------------------------------------------------------------------- clock and host


class Clock(Protocol):
    def now(self) -> datetime:
        """Aware UTC wall time."""
        ...

    def monotonic(self) -> float: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)

    def monotonic(self) -> float:
        return time.monotonic()


StartOutcome = Literal["deferred", "started", "stale", "suspended"]


class StartTicketPort(Protocol):
    """The host's generation-fenced permission to start content for one activation."""

    @property
    def valid(self) -> bool: ...

    def commit(self, start: Callable[[], None]) -> str: ...

    def cancel(self) -> None: ...


class HostLink(Protocol):
    """The host's exclusive-content seam (``ContentHost`` adapted by the integrator)."""

    def request_start(self, kind: str, activation: object | None) -> StartTicketPort: ...

    def pause(self, kind: str) -> None: ...

    def record_background(self, kind: str, message: str) -> None: ...


class _ImmediateTicket:
    def __init__(self) -> None:
        self._valid = True

    @property
    def valid(self) -> bool:
        return self._valid

    def commit(self, start: Callable[[], None]) -> str:
        if not self._valid:
            return "stale"
        self._valid = False
        start()
        return "started"

    def cancel(self) -> None:
        self._valid = False


class StandaloneHost:
    """Host used by the CLI and by hermetic tests: starts run immediately.

    Pause is a no-op because the service already silenced its own player; the
    real ``ContentHost`` additionally fences tickets of other content kinds.
    """

    def __init__(self) -> None:
        self.background: list[tuple[str, str]] = []
        self.tickets: list[_ImmediateTicket] = []

    def request_start(self, kind: str, activation: object | None) -> StartTicketPort:
        for ticket in self.tickets:
            ticket.cancel()
        ticket = _ImmediateTicket()
        self.tickets = [ticket]
        return ticket

    def pause(self, kind: str) -> None:
        for ticket in self.tickets:
            ticket.cancel()

    def record_background(self, kind: str, message: str) -> None:
        self.background = [*self.background[-19:], (kind, message)]


@dataclass(frozen=True, slots=True)
class Invocation:
    """Trusted host call metadata; never model-authored arguments."""

    call_id: str | None = None
    invocation_id: str | None = None
    activation: object | None = None
    input_at: datetime | None = None

