"""One-way canonical provider history → regenerable memory, never the reverse.

Only trusted provider snapshots enter this adapter. Source identity and unknown
versions are preserved; current-book selection comes from the real provider plan,
not filename ordering or the newest memory timestamp. The sink must enqueue work
nonblockingly (MemoryWorker.submit_progress), keeping disk I/O off playback.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from threading import RLock
from typing import Any, Literal, cast
from zoneinfo import ZoneInfo

from providers.passend_lezen.module.projection import HistorySnapshot

from .content_host import ContentKind
from .memory import (
    ArticleProgress,
    BookProgressSnapshot,
    CurrentProgress,
    EditionProgressSnapshot,
    ProgressAnchor,
    ProgressSnapshot,
    ProjectionResult,
)

_AMSTERDAM = ZoneInfo("Europe/Amsterdam")


def _optional(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _required(value: object) -> str:
    result = _optional(value)
    if result is None:
        raise ValueError("missing_identity")
    return result


def _updated(row: Mapping[str, Any]) -> datetime:
    value = datetime.fromisoformat(_required(row.get("updated_at")))
    if value.tzinfo is None:
        raise ValueError("missing_timezone")
    return value


def _origin(row: Mapping[str, Any]) -> tuple[Literal["playback", "correction"], str | None]:
    if row.get("origin") in {"user_mark", "correction"}:
        return "correction", _required(row.get("correction_id"))
    if row.get("origin") not in {"playback", "played_to_end"}:
        raise ValueError("unknown_origin")
    return "playback", None


class HistoryMemoryProjection:
    def __init__(
        self,
        submit: Callable[[ProgressSnapshot], object],
        *,
        current_book: Callable[[], str | None],
        focus: Callable[[], ContentKind | None],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._submit = submit
        self._current_book = current_book
        self._focus = focus
        self._clock = clock
        self._revision = -1
        self._books: dict[str, BookProgressSnapshot] = {}
        self._editions: dict[str, EditionProgressSnapshot] = {}
        self._inflight: dict[str, ProgressSnapshot] = {}
        self._failed: set[str] = set()
        self._valid = False
        self._lock = RLock()
        self._failures = 0
        self._known = False

    def accept(self, snapshot: HistorySnapshot) -> None:
        with self._lock:
            self._accept(snapshot)

    def _accept(self, snapshot: HistorySnapshot) -> None:
        if snapshot.schema != 1:
            self._failures += 1
            self._valid = False
            self._known = False
            return
        if snapshot.revision < self._revision:
            return
        if snapshot.revision == self._revision:
            self.rebuild()
            return
        self._revision = snapshot.revision
        self._valid = True
        books: dict[str, BookProgressSnapshot] = {}
        editions: dict[str, EditionProgressSnapshot] = {}
        today = self._clock().astimezone(_AMSTERDAM).date()
        for row in snapshot.progress:
            try:
                identity = cast(Mapping[str, Any], row["identity"])
                if identity.get("entity_type") in {"book", "node", "loan"}:
                    item = self._book(identity, row)
                    books[item.book_id] = item
                elif identity.get("entity_type") == "article":
                    self._article(editions, identity, row, today)
                else:
                    raise ValueError("unsupported_progress_scope")
            except (ValueError, KeyError, TypeError):
                self._failures += 1
                self._valid = False
        # An emptied edition still needs an empty managed projection; annotations stay.
        for identity, old in self._editions.items():
            if identity not in editions and 0 <= (today - old.edition_date).days < 7:
                editions[identity] = replace(
                    old, articles=(), revision=snapshot.revision,
                    listened_at=snapshot.as_of, origin="playback", correction_id=None,
                )
        if set(self._books) - set(books):
            # A missing canonical book is not evidence that it was completed/unheard.
            self._valid = False
        self._books, self._editions = books, editions
        self._failed.intersection_update((*books, *editions))
        self.rebuild()

    def rebuild(self) -> None:
        """Revalidate regenerable projections from our latest trusted canonical state."""
        with self._lock:
            for item in (*self._books.values(), *self._editions.values()):
                self._publish(item)
            self._known = self._valid and not self._failed

    def _publish(self, item: ProgressSnapshot) -> None:
        identity = item.book_id if isinstance(item, BookProgressSnapshot) else item.edition_id
        if self._inflight.get(identity) == item:
            return
        self._inflight[identity] = item
        try:
            result = self._submit(item)
        except Exception:  # projection never raises into committed playback/history
            self._settle(identity, item, False)
            return
        if isinstance(result, (Future, asyncio.Future)):
            def completed(future: Future[Any] | asyncio.Future[Any]) -> None:
                try:
                    outcome = None if future.cancelled() else future.result()
                    success = isinstance(outcome, ProjectionResult) and not outcome.failed
                except (Exception, asyncio.CancelledError):
                    success = False
                self._settle(identity, item, success)
            result.add_done_callback(completed)
        else:
            self._settle(
                identity, item,
                result is None or (isinstance(result, ProjectionResult) and not result.failed),
            )

    def _settle(self, identity: str, item: ProgressSnapshot, success: bool) -> None:
        with self._lock:
            if self._inflight.get(identity) != item:
                return
            self._inflight.pop(identity)
            current = self._books.get(identity) or self._editions.get(identity)
            if current != item:
                return
            if success:
                self._failed.discard(identity)
            else:
                self._failures += 1
                self._failed.add(identity)
            self._known = self._valid and not self._failed

    @staticmethod
    def _book(identity: Mapping[str, Any], row: Mapping[str, Any]) -> BookProgressSnapshot:
        book_id = _required(identity.get("entity_id"))
        completion = row["completion"]
        if completion not in {"unheard", "partial", "completed"}:
            raise ValueError("unknown_completion")
        origin, correction = _origin(row)
        artifact = _optional(identity.get("artifact_id"))
        version = _optional(identity.get("source_version"))
        chapter = identity.get("entity_type") == "node"
        owner = _required(identity.get("owner_id")) if chapter else None
        anchor = None
        if artifact is not None and version is not None and completion != "unheard":
            raw_anchor = row.get("anchor")
            source_anchor: Mapping[str, object] = (
                cast(Mapping[str, object], raw_anchor) if isinstance(raw_anchor, dict) else {}
            )
            anchor = ProgressAnchor(
                position_seconds=row.get("seconds"),
                node_id=book_id if chapter else _optional(source_anchor.get("node_id")),
                node_label=_required(identity.get("label")) if chapter else _optional(source_anchor.get("node_label")),
            )
        return BookProgressSnapshot(
            provider="passend_lezen", revision=row["revision"], book_id=book_id,
            edition_id=_optional(identity.get("edition_id")) or owner or book_id,
            artifact_id=artifact, source_version=version,
            title=_required(identity.get("label")), author=_optional(identity.get("author")),
            state="completed" if completion == "completed" and not chapter else (
                "unheard" if completion == "unheard" else "in_progress"
            ),
            anchor=anchor, listened_at=_updated(row), origin=origin, correction_id=correction,
            scope="chapter" if chapter else "book", owner_book_id=owner,
        )

    @staticmethod
    def _article(
        editions: dict[str, EditionProgressSnapshot],
        identity: Mapping[str, Any], row: Mapping[str, Any], today: date,
    ) -> None:
        edition_id = _required(identity.get("edition_id"))
        edition_date = date.fromisoformat(_required(identity.get("edition_date")))
        if not today - timedelta(days=6) <= edition_date <= today:
            return
        origin, correction = _origin(row)
        publication = _required(identity.get("publication"))
        source_format = identity.get("format")
        if source_format not in {"ekt", "spoken"}:
            raise ValueError("unknown_format")
        articles: tuple[ArticleProgress, ...] = ()
        if row.get("completion") != "unheard":
            articles = (ArticleProgress(
                article_id=_required(identity.get("entity_id")),
                source_version=_required(identity.get("source_version")),
                artifact_id=_optional(identity.get("artifact_id")),
                title=_required(identity.get("label")),
                state="finished" if row["completion"] == "completed" else "in_progress",
                position_seconds=row.get("seconds"),
            ),)
        previous = editions.get(edition_id)
        if previous is not None:
            if previous.publication != publication or previous.edition_date != edition_date:
                raise ValueError("inconsistent_edition_identity")
            articles = (*previous.articles, *articles)
            if previous.origin == "correction":
                origin = "correction"
                # One real correction witness, stable across row ordering; never
                # synthesize an ID or relabel mixed corrected/played evidence.
                correction = min(value for value in (previous.correction_id, correction) if value is not None)
        editions[edition_id] = EditionProgressSnapshot(
            provider="passend_lezen", revision=max(row["revision"], previous.revision if previous else 0),
            publication=publication, format=cast(Literal["ekt", "spoken"], source_format),
            edition_id=edition_id, edition_date=edition_date,
            source_version=_optional(identity.get("edition_version")), articles=articles,
            listened_at=max(_updated(row), previous.listened_at) if previous else _updated(row),
            origin=origin, correction_id=correction,
        )

    def current_progress(self) -> CurrentProgress:
        with self._lock:
            current = self._current_book()
            book = self._books.get(current) if current is not None else None
            focus = self._focus()
            return CurrentProgress(
                books=(book,) if book is not None else (),
                newspapers=tuple(self._editions.values()),
                focus=None if focus is None else focus.value,
                known=self._known,
            )

    def health_snapshot(self) -> dict[str, object]:
        with self._lock:
            return {"revision": self._revision, "failures": self._failures, "known": self._known}
