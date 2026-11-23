"""Retention of the private reading cache on the SSD.

The cache stays under a cap (a configured byte budget for artifacts, or by
default 80 % of the filesystem). Under pressure disposable newspapers go first
(oldest first), then unplayed/completed books (least recently used first) and
only as a last resort other paused unfinished books. Current/focused and leased
(in use) artifacts are never evicted: if eligible space does not suffice,
preparation fails honestly with ``no_space``. Newspaper artifacts expire after
seven days; a playing (leased) article is deferred until it is released.
Retention only deletes artifacts; it has no access to listening history.
"""

from __future__ import annotations

import logging
import shutil
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from .artifacts import ArtifactRecord, ArtifactStore
from .contracts import Json, PLError
from .ports import Clock

log = logging.getLogger(__name__)

BookProgress = Literal["unplayed", "unfinished", "completed"]
EvictionReason = Literal["expiry", "pressure", "manual"]
EvictionOutcome = Literal["evicted", "protected", "deferred", "failed"]

NEWSPAPER_KINDS = frozenset({"article_audio", "article_text"})
EVENT_LOG_SIZE = 200
SNAPSHOT_EVENTS = 20


@dataclass(frozen=True)
class RetentionConfig:
    cap_fraction: float = 0.8
    cap_bytes: int | None = None
    newspaper_ttl: timedelta = timedelta(days=7)


@dataclass(frozen=True)
class EvictionEvent:
    at: datetime
    artifact_id: str
    kind: str
    owner_id: str
    reason: EvictionReason
    outcome: EvictionOutcome
    bytes: int
    detail: str = ""

    def to_json(self) -> Json:
        return {
            "at": self.at.isoformat(),
            "artifact_id": self.artifact_id,
            "kind": self.kind,
            "owner_id": self.owner_id,
            "reason": self.reason,
            "outcome": self.outcome,
            "bytes": self.bytes,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class EvictionReport:
    events: tuple[EvictionEvent, ...] = ()
    freed_bytes: int = 0
    satisfied: bool = True

    def to_json(self) -> Json:
        return {
            "events": [event.to_json() for event in self.events],
            "freed_bytes": self.freed_bytes,
            "satisfied": self.satisfied,
        }


@dataclass
class _Run:
    """Events and freed bytes of one retention pass."""

    events: list[EvictionEvent] = field(default_factory=list[EvictionEvent])
    freed: int = 0

    def report(self, satisfied: bool) -> EvictionReport:
        return EvictionReport(tuple(self.events), self.freed, satisfied)


class Retention:
    def __init__(
        self,
        store: ArtifactStore,
        config: RetentionConfig,
        *,
        clock: Clock,
        disk_usage: Callable[[Path], tuple[int, int, int]] = shutil.disk_usage,
        book_progress: Callable[[str], BookProgress],
        protected: Callable[[], frozenset[str]],
    ) -> None:
        self._store = store
        self._config = config
        self._clock = clock
        self._disk_usage = disk_usage
        self._book_progress = book_progress
        self._protected = protected
        self._events: deque[EvictionEvent] = deque(maxlen=EVENT_LOG_SIZE)
        self._deferred: set[str] = set()
        self._last_failure: Json | None = None

    # ----------------------------------------------------------------- capacity

    def _usage(self) -> tuple[int, int, int]:
        try:
            return self._disk_usage(self._store.root)
        except OSError as exc:
            raise PLError(
                "storage_error",
                "De opslagschijf voor Passend Lezen is niet beschikbaar.",
                retry="after_user_action",
                reason="ssd_missing",
            ) from exc

    def _cap(self, total: int) -> int:
        if self._config.cap_bytes is not None:
            return self._config.cap_bytes
        return int(self._config.cap_fraction * total)

    def _fits(self, required: int, staged: int = 0) -> bool:
        total, used, free = self._usage()
        if required > free:
            return False
        if self._config.cap_bytes is not None:
            return self._store.bytes_used() + staged + required <= self._config.cap_bytes
        return used + required <= self._cap(total)

    def _is_protected(self, record: ArtifactRecord, protected: frozenset[str]) -> bool:
        return (
            record.artifact_id in protected
            or record.owner_id in protected
            or self._store.leased(record.artifact_id)
        )

    def _event(
        self,
        run: _Run,
        record: ArtifactRecord,
        reason: EvictionReason,
        outcome: EvictionOutcome,
        detail: str = "",
        *,
        logged: bool = True,
    ) -> None:
        event = EvictionEvent(
            self._clock.now(),
            record.artifact_id,
            record.kind,
            record.owner_id,
            reason,
            outcome,
            record.bytes,
            detail,
        )
        run.events.append(event)
        if logged:
            self._events.append(event)
            log.info(
                "retention %s %s: %s %s (%d bytes) %s",
                reason,
                outcome,
                record.kind,
                record.artifact_id,
                record.bytes,
                detail,
            )

    def _evict(
        self, run: _Run, record: ArtifactRecord, reason: EvictionReason, protected: frozenset[str]
    ) -> bool:
        """Delete one artifact unless protected; record the outcome. True if evicted."""
        held: EvictionOutcome = "deferred" if reason == "expiry" else "protected"
        if self._is_protected(record, protected):
            first = record.artifact_id not in self._deferred
            if reason == "expiry":
                self._deferred.add(record.artifact_id)
            detail = "in_use" if self._store.leased(record.artifact_id) else "current_or_focused"
            self._event(run, record, reason, held, detail, logged=reason != "expiry" or first)
            return False
        try:
            self._store.delete(record.artifact_id, reason=reason)
        except PLError as exc:
            outcome: EvictionOutcome = held if exc.reason == "in_use" else "failed"
            self._event(run, record, reason, outcome, exc.reason or exc.code)
            if outcome == "failed":
                self._fail(reason, exc.reason or exc.code, 0)
            return False
        self._deferred.discard(record.artifact_id)
        run.freed += record.bytes
        self._event(run, record, reason, "evicted")
        return True

    def _fail(self, reason: str, detail: str, required: int) -> None:
        self._last_failure = {
            "at": self._clock.now().isoformat(),
            "reason": reason,
            "detail": detail,
            "required_bytes": required,
        }

    def _candidates(self) -> list[ArtifactRecord]:
        """Pressure eviction order: newspapers, disposable books LRU, unfinished books LRU."""
        newspapers: list[ArtifactRecord] = []
        disposable: list[ArtifactRecord] = []
        unfinished: list[ArtifactRecord] = []
        for record in self._store.records():
            if record.kind in NEWSPAPER_KINDS:
                newspapers.append(record)
            elif self._book_progress(record.owner_id) == "unfinished":
                unfinished.append(record)
            else:
                disposable.append(record)
        newspapers.sort(key=lambda r: r.created_at)
        disposable.sort(key=lambda r: r.last_used_at)
        unfinished.sort(key=lambda r: r.last_used_at)
        return [*newspapers, *disposable, *unfinished]

    # ----------------------------------------------------------------- operations

    def make_room(self, required_bytes: int, *, staged_bytes: int = 0) -> EvictionReport:
        """Reserve new bytes; staged bytes already occupy disk but still count toward the cache cap."""
        run = _Run()
        if self._fits(required_bytes, staged_bytes):
            return run.report(True)
        protected = self._protected()
        satisfied = False
        for record in self._candidates():
            self._evict(run, record, "pressure", protected)
            if self._fits(required_bytes, staged_bytes):
                satisfied = True
                break
        report = run.report(satisfied)
        if not satisfied:
            self._fail("no_space", "protected_or_in_use", required_bytes)
            raise PLError(
                "storage_error",
                "Er is niet genoeg ruimte op de opslagschijf zonder audio te verwijderen die nu "
                "gebruikt wordt of bewaard moet blijven.",
                retry="after_user_action",
                reason="no_space",
                details={"eviction": report.to_json()},
            )
        return report

    def expire(self) -> EvictionReport:
        """Delete expired newspaper artifacts; leased/protected ones are deferred."""
        run = _Run()
        protected = self._protected()
        expired = [
            r for r in self._store.records() if r.kind in NEWSPAPER_KINDS and self.is_expired(r)
        ]
        expired.sort(key=lambda r: r.expires_at or r.created_at)
        satisfied = True
        for record in expired:
            satisfied = self._evict(run, record, "expiry", protected) and satisfied
        return run.report(satisfied)

    def remove(self, artifact_id: str) -> EvictionReport:
        """Explicit (manual) deletion, logged like eviction; in use → ``in_use``."""
        run = _Run()
        record = self._store.get(artifact_id)
        if record is None:
            return run.report(True)
        try:
            self._store.delete(artifact_id, reason="manual")
        except PLError:
            self._event(run, record, "manual", "protected", "in_use")
            raise
        run.freed += record.bytes
        self._event(run, record, "manual", "evicted")
        return run.report(True)

    def is_expired(self, record: ArtifactRecord) -> bool:
        return record.expires_at is not None and record.expires_at <= self._clock.now()

    # ----------------------------------------------------------------- observability

    def events(self) -> tuple[EvictionEvent, ...]:
        return tuple(self._events)

    def snapshot(self) -> Json:
        """Usage, artifact totals by kind and recent outcomes; no paths or content."""
        by_kind: dict[str, Json] = {}
        for record in self._store.records():
            entry = by_kind.setdefault(record.kind, {"count": 0, "bytes": 0})
            entry["count"] += 1
            entry["bytes"] += record.bytes
        usage: Json
        try:
            total, used, free = self._usage()
            usage = {
                "total_bytes": total,
                "used_bytes": used,
                "free_bytes": free,
                "cap_bytes": self._cap(total),
                "cap_basis": "configured"
                if self._config.cap_bytes is not None
                else "filesystem_fraction",
                "artifact_bytes": self._store.bytes_used(),
            }
        except PLError as exc:
            usage = {"error": exc.reason}
        return {
            "usage": usage,
            "artifacts": by_kind,
            "events": [event.to_json() for event in list(self._events)[-SNAPSHOT_EVENTS:]],
            "last_failure": self._last_failure,
        }
