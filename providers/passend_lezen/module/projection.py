"""Trusted, versioned listening-history snapshots for the memory system.

The history store publishes a ``HistorySnapshot`` after every committed
mutation. Projection is one-way: consumers never write back, and a failing
sink never blocks playback or history.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from .contracts import Json


@dataclass(frozen=True, slots=True)
class HistorySnapshot:
    revision: int
    as_of: datetime
    progress: tuple[Json, ...]
    bookmarks: tuple[Json, ...]
    schema: int = 1

    def to_json(self) -> Json:
        return {
            "schema": self.schema,
            "revision": self.revision,
            "as_of": self.as_of.isoformat(),
            "progress": [dict(item) for item in self.progress],
            "bookmarks": [dict(item) for item in self.bookmarks],
        }


class SnapshotPublisher:
    """Delivers snapshots to an optional sink, absorbing every sink failure."""

    def __init__(self, sink: Callable[[HistorySnapshot], None] | None = None) -> None:
        self._sink = sink
        self.failures = 0
        self.last_error: str | None = None
        self.last_published_revision: int | None = None

    def publish(self, snapshot: HistorySnapshot) -> None:
        if self._sink is None:
            return
        try:
            self._sink(snapshot)
        except Exception as exc:  # noqa: BLE001 -- projection must never break history
            self.failures += 1
            self.last_error = type(exc).__name__
            return
        self.last_published_revision = snapshot.revision


class SnapshotReceiver:
    """Consumer-side helper that keeps only the newest snapshot."""

    def __init__(self) -> None:
        self._latest: HistorySnapshot | None = None

    @property
    def latest(self) -> HistorySnapshot | None:
        return self._latest

    def accept(self, snapshot: HistorySnapshot) -> bool:
        if self._latest is not None and snapshot.revision <= self._latest.revision:
            return False
        self._latest = snapshot
        return True
