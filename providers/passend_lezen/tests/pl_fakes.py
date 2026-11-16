"""Hermetic fakes for the Passend Lezen ports (source, narrator, player, clock, host)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from providers.passend_lezen.module.contracts import TTS_MODEL
from providers.passend_lezen.module.ports import (
    AccessReport,
    ArticleText,
    BookPackage,
    BookQuery,
    EditionContents,
    EditionDiscovery,
    EditionRequest,
    LendingOutcome,
    NarrationOutput,
    NarrationRequest,
    NodeAnchor,
    PlayableMedia,
    PlayerListener,
    RemoteState,
    SourceCoverage,
    SourceEntity,
    SourceKey,
    SourcePage,
    TextBlock,
)


class FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self.base = start or datetime(2026, 11, 16, 8, 0, tzinfo=UTC)
        self.offset = 0.0

    def now(self) -> datetime:
        return self.base + timedelta(seconds=self.offset)

    def monotonic(self) -> float:
        return 1000.0 + self.offset

    def advance(self, seconds: float) -> None:
        self.offset += seconds


def book(key: str, title: str, *, author: str = "Auteur", duration: float = 600.0) -> SourceEntity:
    return SourceEntity(
        key=SourceKey("book", (key,)),
        label=title,
        metadata={"author": author, "narrator": "Lezer"},
        duration_seconds=duration,
        capabilities=frozenset({"borrow", "download"}),
    )


def edition(publication: str, day: date, fmt: str = "ekt") -> SourceEntity:
    return SourceEntity(
        key=SourceKey("edition", (publication, fmt, f"{publication}-{day.isoformat()}")),
        label=f"{publication} {day.isoformat()}",
        publication=publication,
        format=fmt,  # type: ignore[arg-type]
        edition_date=day,
    )


def form(publication: str, fmt: str = "ekt") -> SourceEntity:
    return SourceEntity(
        key=SourceKey("publication_form", (publication, fmt)),
        label=f"{publication} ({fmt})",
        publication=publication,
        format=fmt,  # type: ignore[arg-type]
    )


@dataclass
class FakeSource:
    books: dict[str, SourceEntity] = field(default_factory=dict)
    editions: dict[tuple[str, str], list[SourceEntity]] = field(default_factory=dict)
    contents: dict[SourceKey, EditionContents] = field(default_factory=dict)
    texts: dict[SourceKey, ArticleText] = field(default_factory=dict)
    book_nodes: dict[SourceKey, tuple[SourceEntity, ...]] = field(default_factory=dict)
    loans: set[SourceKey] = field(default_factory=set)
    subscriptions: set[tuple[str, str]] = field(default_factory=set)
    uncertain: set[str] = field(default_factory=set)
    failing_discovery: set[str] = field(default_factory=set)
    calls: list[str] = field(default_factory=list)
    download_gate: asyncio.Event | None = None
    search_gate: asyncio.Event | None = None
    lending_gate: asyncio.Event | None = None
    lending_dispatched: asyncio.Event | None = None
    preview: bool = False

    # catalogue -----------------------------------------------------------------
    async def authenticate(self) -> None:
        self.calls.append("authenticate")

    async def search_books(self, query: BookQuery, page_token: str | None) -> SourcePage:
        self.calls.append("search_books")
        title = query.search.get("title", "").casefold()
        if self.search_gate is not None:
            await self.search_gate.wait()
        pool = list(self.books.values())
        if query.collection == "shelf":
            pool = [b for b in pool if b.key in self.loans]
        hits = tuple(b for b in pool if title in b.label.casefold())
        return SourcePage(hits, SourceCoverage(len(pool), len(hits), exhausted=True))

    async def newspapers(self, collection, publications, format) -> SourcePage:  # noqa: A002
        self.calls.append("newspapers")
        rows = tuple(
            form(pub, fmt)
            for (pub, fmt) in self.editions
            if (not publications or pub in publications) and (format is None or fmt == format)
        )
        return SourcePage(rows, SourceCoverage(len(rows), len(rows), exhausted=True))

    async def facets(self, kind):
        self.calls.append("facets")
        return {"genres": ["Thriller"]}

    async def book_detail(self, book_key: SourceKey) -> SourceEntity:
        self.calls.append("book_detail")
        return self.books[book_key.parts[0]]

    async def book_contents(self, book_key: SourceKey) -> tuple[SourceEntity, ...]:
        self.calls.append("book_contents")
        return self.book_nodes.get(book_key, ())

    async def discover_editions(self, publication, format, request: EditionRequest):  # noqa: A002
        self.calls.append("discover_editions")
        if publication in self.failing_discovery:
            return EditionDiscovery("failed", detail="index_unreachable")
        rows = sorted(self.editions.get((publication, format), []), key=lambda e: e.edition_date)
        if request.mode == "latest":
            rows = rows[-1:]
        elif request.mode == "exact":
            rows = [e for e in rows if e.edition_date in request.dates]
        elif request.mode == "previous":
            rows = [e for e in rows if e.edition_date < request.anchor_date][-1:]
        elif request.mode == "next":
            rows = [e for e in rows if e.edition_date > request.anchor_date][:1]
        return EditionDiscovery("found" if rows else "absent", tuple(rows))

    async def edition_contents(self, edition_key: SourceKey) -> EditionContents:
        self.calls.append("edition_contents")
        return self.contents[edition_key]

    async def article_text(self, article: SourceKey) -> ArticleText:
        self.calls.append("article_text")
        return self.texts[article]

    # access and lending ----------------------------------------------------------
    async def access(self, key: SourceKey) -> AccessReport:
        self.calls.append("access")
        now = datetime(2026, 11, 16, tzinfo=UTC)
        if key.type == "book":
            if key in self.loans:
                return AccessReport(True, now)
            return AccessReport(False, now, "borrow", self.books[key.parts[0]])
        publication, fmt = key.parts[0], key.parts[1]
        if (publication, fmt) in self.subscriptions:
            return AccessReport(True, now)
        return AccessReport(False, now, "subscribe", form(publication, fmt))

    async def lending(self, action, key: SourceKey) -> LendingOutcome:
        self.calls.append(f"lending:{action}")
        if self.lending_gate is not None:
            if self.lending_dispatched is not None:
                self.lending_dispatched.set()
            try:
                await self.lending_gate.wait()
            except asyncio.CancelledError:
                if action == "borrow":
                    self.loans.add(key)  # The remote server committed after client cancellation.
                raise
        if action in self.uncertain:
            self.loans.add(key)
            return LendingOutcome("unknown", None, None, "timeout")
        before = "borrowed" if key in self.loans else "not_borrowed"
        if action == "borrow":
            self.loans.add(key)
        elif action == "return":
            self.loans.discard(key)
        elif action == "subscribe":
            self.subscriptions.add((key.parts[0], key.parts[1]))
        elif action == "unsubscribe":
            self.subscriptions.discard((key.parts[0], key.parts[1]))
        after = "borrowed" if key in self.loans else "not_borrowed"
        return LendingOutcome("committed", before, after)

    async def remote_state(self, key: SourceKey, aspect) -> RemoteState:
        self.calls.append(f"remote_state:{aspect}")
        now = datetime(2026, 11, 16, tzinfo=UTC)
        if aspect == "loan":
            return RemoteState(key, "borrowed" if key in self.loans else "not_borrowed", now)
        if aspect == "subscription":
            state = (key.parts[0], key.parts[1]) in self.subscriptions
            return RemoteState(key, "subscribed" if state else "not_subscribed", now)
        return RemoteState(key, "unknown", now)

    async def download_book(self, book_key: SourceKey, staging: Path) -> BookPackage:
        self.calls.append("download_book")
        if self.download_gate is not None:
            await self.download_gate.wait()
        (staging / "book.mp3").write_bytes(b"ID3" + b"\0" * 1024)
        entity = self.books[book_key.parts[0]]
        duration = entity.duration_seconds or 600.0
        return BookPackage(
            source_version="daisy-1",
            duration_seconds=duration,
            nodes=(
                NodeAnchor("n1", "Hoofdstuk 1", "chapter", ("Hoofdstuk 1",), 0.0),
                NodeAnchor("n2", "Hoofdstuk 2", "chapter", ("Hoofdstuk 2",), duration / 2),
            ),
            files=("book.mp3",),
            restrictions={"watermark": "personal"},
        )

    async def book_preview(self, book_key: SourceKey, staging: Path) -> BookPackage:
        self.calls.append("book_preview")
        from providers.passend_lezen.module.contracts import Unavailable

        if not self.preview:
            raise Unavailable("source_preview_unavailable")
        (staging / "preview.mp3").write_bytes(b"ID3" + b"\0" * 64)
        return BookPackage("preview-1", 30.0, (), ("preview.mp3",))


def newspaper(source: FakeSource, publication: str, day: date, articles: list[tuple[str, str, str]]):
    """Add an EKT edition with ``(anchor, headline, group)`` articles and two-block bodies."""
    ed = edition(publication, day)
    source.editions.setdefault((publication, "ekt"), []).append(ed)
    groups: dict[str, SourceEntity] = {}
    rows: list[SourceEntity] = []
    for anchor, headline, group in articles:
        if group not in groups:
            groups[group] = SourceEntity(
                key=SourceKey("group", (*ed.key.parts, group)), label=group, parent=ed.key
            )
        key = SourceKey("article", (*ed.key.parts, anchor))
        rows.append(
            SourceEntity(
                key=key,
                label=headline,
                parent=groups[group].key,
                publication=publication,
                format="ekt",
                edition_date=day,
                version="v1",
                metadata={"byline": "Redactie", "item_type": "artikel"},
            )
        )
        source.texts[key] = ArticleText(
            key,
            "v1",
            (
                TextBlock("b1", "headline", headline),
                TextBlock("b2", "body", f"Tekst van {headline} op {day.isoformat()}."),
            ),
        )
    source.contents[ed.key] = EditionContents(ed, tuple(groups.values()), tuple(rows))
    return ed, rows


class FakeNarrator:
    def __init__(self) -> None:
        self.requests: list[NarrationRequest] = []
        self.gate: asyncio.Event | None = None

    @property
    def model(self) -> str:
        return TTS_MODEL

    @property
    def voices(self) -> tuple[str, ...]:
        return ("Kore",)

    @property
    def profiles(self) -> tuple[str, ...]:
        return ("nieuws",)

    async def synthesize(self, request: NarrationRequest, staging: Path) -> NarrationOutput:
        self.requests.append(request)
        if self.gate is not None:
            await self.gate.wait()
        (staging / "audio.wav").write_bytes(b"RIFF" + b"\0" * 256)
        alignment = tuple((b.block_id, 10.0 * i) for i, b in enumerate(request.blocks))
        return NarrationOutput(("audio.wav",), 10.0 * len(request.blocks), alignment)


class FakePlayer:
    def __init__(self) -> None:
        self.listener: PlayerListener | None = None
        self.media: PlayableMedia | None = None
        self.seconds = 0.0
        self.playing = False
        self.speed = 1.0
        self.volume = 1.0
        self.starts: list[tuple[str, float]] = []

    def bind(self, listener: PlayerListener) -> None:
        self.listener = listener

    def start(self, media: PlayableMedia, *, seconds: float, speed: float, volume: float) -> None:
        self.media, self.seconds, self.speed, self.volume = media, seconds, speed, volume
        self.playing = True
        self.starts.append((media.artifact_id, seconds))

    def pause(self) -> None:
        self.playing = False

    def resume(self) -> None:
        if self.media is not None:
            self.playing = True

    def stop(self) -> None:
        self.playing = False
        self.media = None

    def seek(self, seconds: float) -> None:
        self.seconds = seconds

    def set_speed(self, speed: float) -> None:
        self.speed = speed

    def set_volume(self, volume: float) -> None:
        self.volume = volume

    def position(self) -> float:
        return self.seconds

    def is_playing(self) -> bool:
        return self.playing

    def snapshot(self):
        return {"seconds": self.seconds, "playing": self.playing}

    def tick(self, seconds: float) -> None:
        """Advance actual playback by ``seconds`` source time, reporting progress."""
        assert self.listener is not None and self.playing
        self.seconds += seconds
        self.listener.progress(self.seconds)

    def finish(self) -> None:
        assert self.listener is not None
        self.playing = False
        self.listener.ended()


class RecordingHost:
    """Host fake whose tickets can be fenced or deferred like ContentHost."""

    def __init__(self, *, defer: bool = False) -> None:
        self.defer = defer
        self.tickets: list[FakeTicket] = []
        self.paused: list[str] = []
        self.background: list[tuple[str, str]] = []
        self.activations: list[object | None] = []

    def request_start(self, kind: str, activation: object | None) -> FakeTicket:
        self.activations.append(activation)
        for ticket in self.tickets:
            ticket.cancel()
        ticket = FakeTicket(self)
        self.tickets.append(ticket)
        return ticket

    def pause(self, kind: str) -> None:
        self.paused.append(kind)
        for ticket in self.tickets:
            ticket.cancel()

    def record_background(self, kind: str, message: str) -> None:
        self.background.append((kind, message))

    def close_conversation(self) -> None:
        for ticket in self.tickets:
            ticket.run_deferred()


class FakeTicket:
    def __init__(self, host: RecordingHost) -> None:
        self.host = host
        self._valid = True
        self.deferred: Callable[[], None] | None = None

    @property
    def valid(self) -> bool:
        return self._valid

    def commit(self, start: Callable[[], None]) -> str:
        if not self._valid:
            return "stale"
        if self.host.defer:
            self.deferred = start
            return "deferred"
        self._valid = False
        start()
        return "started"

    def cancel(self) -> None:
        self._valid = False

    def run_deferred(self) -> None:
        if self._valid and self.deferred is not None:
            self._valid = False
            self.deferred()
