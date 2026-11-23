"""Retention of the private reading cache: cap, ordered eviction, protection and expiry."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from providers.passend_lezen.module.artifacts import (
    ArtifactKind,
    ArtifactRecord,
    ArtifactStore,
    require_ssd_root,
)
from providers.passend_lezen.module.contracts import PLError
from providers.passend_lezen.module.retention import (
    BookProgress,
    EvictionReport,
    Retention,
    RetentionConfig,
)


class FakeClock:
    def __init__(self) -> None:
        self.at = datetime(2026, 11, 16, 8, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self.at

    def monotonic(self) -> float:
        return self.at.timestamp()

    def advance(self, **kwargs: float) -> None:
        self.at += timedelta(**kwargs)


class FakeDisk:
    """A filesystem whose usage is `baseline` plus the real bytes under the artifact dir."""

    def __init__(self, root: Path, total: int, baseline: int = 0) -> None:
        self.root = root
        self.total = total
        self.baseline = baseline

    def __call__(self, _: Path) -> tuple[int, int, int]:
        files = (self.root / "artifacts").rglob("*")
        used = self.baseline + sum(p.stat().st_size for p in files if p.is_file())
        return self.total, used, self.total - used


class World:
    def __init__(
        self, tmp_path: Path, *, total: int, baseline: int = 0, cap_bytes: int | None = None
    ) -> None:
        self.root = require_ssd_root(tmp_path, None)
        self.clock = FakeClock()
        self.store = ArtifactStore(self.root, clock=self.clock)
        self.progress: dict[str, BookProgress] = {}
        self.protected: set[str] = set()
        self.disk = FakeDisk(self.root, total, baseline)
        self.retention = Retention(
            self.store,
            RetentionConfig(cap_bytes=cap_bytes),
            clock=self.clock,
            disk_usage=self.disk,
            book_progress=lambda owner: self.progress.get(owner, "unplayed"),
            protected=lambda: frozenset(self.protected),
        )

    def add(
        self,
        kind: ArtifactKind,
        owner: str,
        size: int,
        *,
        progress: BookProgress = "unplayed",
        expires_at: datetime | None = None,
    ) -> ArtifactRecord:
        self.clock.advance(minutes=1)
        if kind.startswith("book"):
            self.progress[owner] = progress
        with self.store.staging() as staging:
            (staging.path / "data.bin").write_bytes(b"x" * size)
            return self.store.publish(
                staging,
                kind=kind,
                owner_id=owner,
                identity={},
                source_version="v1",
                narration=None,
                duration_seconds=None,
                metadata={},
                restrictions={},
                expires_at=expires_at,
            )

    def alive(self, record: ArtifactRecord) -> bool:
        return (
            self.store.get(record.artifact_id) is not None
            and (self.store.path(record.artifact_id) / "data.bin").is_file()
        )


def evicted(report: EvictionReport) -> list[str]:
    return [e.artifact_id for e in report.events if e.outcome == "evicted"]


# --------------------------------------------------------------------------- cap


def test_default_cap_is_80_percent_of_filesystem_total(tmp_path: Path):
    w = World(tmp_path, total=1000)
    book = w.add("book_audio", "book_1", 700)

    fits = w.retention.make_room(100)
    assert (fits.satisfied, fits.events) == (True, ())
    assert w.alive(book)

    over = w.retention.make_room(101)
    assert over.satisfied
    assert evicted(over) == [book.artifact_id]
    assert over.freed_bytes == 700


def test_configured_cap_bytes_counts_artifact_bytes_instead_of_filesystem_fraction(tmp_path: Path):
    w = World(tmp_path, total=100_000, baseline=95_000, cap_bytes=500)
    book = w.add("book_audio", "book_1", 400)

    assert w.retention.make_room(100).events == ()
    assert evicted(w.retention.make_room(101)) == [book.artifact_id]


def test_required_bytes_beyond_free_space_is_no_space_even_under_configured_cap(tmp_path: Path):
    w = World(tmp_path, total=1000, cap_bytes=10_000)
    with pytest.raises(PLError) as caught:
        w.retention.make_room(1001)
    assert (caught.value.code, caught.value.reason) == ("storage_error", "no_space")


# --------------------------------------------------------------------------- pressure


def _filled(tmp_path: Path) -> tuple[World, dict[str, ArtifactRecord]]:
    """Cap 800 of 1000, baseline 300 + five 100-byte artifacts = exactly at the cap."""
    w = World(tmp_path, total=1000, baseline=300)
    items = {
        "unfinished": w.add("book_audio", "book_paused", 100, progress="unfinished"),
        "completed": w.add("book_audio", "book_done", 100, progress="completed"),
        "unplayed": w.add("book_preview", "book_new", 100, progress="unplayed"),
        "old_audio": w.add("article_audio", "art_1", 100),
        "new_text": w.add("article_text", "art_2", 100),
    }
    w.clock.advance(minutes=1)
    w.store.touch(items["unplayed"].artifact_id)
    w.clock.advance(minutes=1)
    w.store.touch(items["completed"].artifact_id)
    w.clock.advance(minutes=1)
    w.store.touch(items["unfinished"].artifact_id)
    return w, items


def test_pressure_evicts_newspapers_oldest_first_then_disposable_books_lru_then_unfinished_books(
    tmp_path: Path,
):
    w, items = _filled(tmp_path)

    report = w.retention.make_room(500)

    assert report.satisfied
    assert evicted(report) == [
        items["old_audio"].artifact_id,
        items["new_text"].artifact_id,
        items["unplayed"].artifact_id,
        items["completed"].artifact_id,
        items["unfinished"].artifact_id,
    ]
    assert {e.reason for e in report.events} == {"pressure"}
    assert report.freed_bytes == 500


def test_pressure_eviction_stops_as_soon_as_space_suffices(tmp_path: Path):
    w, items = _filled(tmp_path)

    report = w.retention.make_room(101)

    assert evicted(report) == [items["old_audio"].artifact_id, items["new_text"].artifact_id]
    assert all(w.alive(items[k]) for k in ("unfinished", "completed", "unplayed"))


def test_focused_protected_and_leased_artifacts_survive_and_shortfall_is_honest_no_space(
    tmp_path: Path,
):
    w, items = _filled(tmp_path)
    w.protected = {"book_done", items["unfinished"].artifact_id}
    lease = w.store.lease(items["unplayed"].artifact_id, "reader:1")

    with pytest.raises(PLError) as caught:
        w.retention.make_room(500)

    assert (caught.value.code, caught.value.reason) == ("storage_error", "no_space")
    report = caught.value.details["eviction"]
    assert report["satisfied"] is False
    assert [e["artifact_id"] for e in report["events"] if e["outcome"] == "evicted"] == [
        items["old_audio"].artifact_id,
        items["new_text"].artifact_id,
    ]
    assert {e["artifact_id"] for e in report["events"] if e["outcome"] == "protected"} == {
        items[k].artifact_id for k in ("unplayed", "completed", "unfinished")
    }
    assert all(w.alive(items[k]) for k in ("unfinished", "completed", "unplayed"))
    assert not w.alive(items["old_audio"])
    assert [e.outcome for e in w.retention.events()][:2] == ["evicted", "evicted"]
    lease.release()


# --------------------------------------------------------------------------- expiry


def test_seven_day_expiry_defers_playing_article_until_release_and_evicts_queued_one(
    tmp_path: Path,
):
    w = World(tmp_path, total=10_000)
    ttl = RetentionConfig().newspaper_ttl
    assert ttl == timedelta(days=7)
    playing = w.add("article_audio", "art_playing", 10, expires_at=w.clock.now() + ttl)
    queued = w.add("article_audio", "art_queued", 10, expires_at=w.clock.now() + ttl)
    book = w.add("book_audio", "book_1", 10)
    lease = w.store.lease(playing.artifact_id, "reader:1")

    w.clock.advance(days=6, hours=23)
    assert w.retention.expire().events == ()
    assert not w.retention.is_expired(queued)

    w.clock.advance(hours=1)
    assert w.retention.is_expired(queued)
    assert w.retention.is_expired(playing)
    report = w.retention.expire()
    outcomes = {e.artifact_id: (e.reason, e.outcome) for e in report.events}
    assert outcomes == {
        playing.artifact_id: ("expiry", "deferred"),
        queued.artifact_id: ("expiry", "evicted"),
    }
    assert w.alive(playing)
    assert not w.alive(queued)
    assert w.alive(book)

    lease.release()
    after = w.retention.expire()
    assert evicted(after) == [playing.artifact_id]
    assert not w.alive(playing)


# --------------------------------------------------------------------------- observability


def test_events_and_snapshot_expose_usage_reasons_and_failure_without_paths(tmp_path: Path):
    w = World(tmp_path, total=1000)
    article = w.add("article_text", "art_1", 50, expires_at=w.clock.now())
    w.add("book_audio", "book_1", 200)
    w.protected = {"book_1"}
    w.retention.expire()
    with pytest.raises(PLError):
        w.retention.make_room(700)

    assert [(e.artifact_id, e.reason, e.outcome) for e in w.retention.events()][0] == (
        article.artifact_id,
        "expiry",
        "evicted",
    )
    assert ("pressure", "protected") in {(e.reason, e.outcome) for e in w.retention.events()}

    snapshot = w.retention.snapshot()
    assert snapshot["usage"] == {
        "total_bytes": 1000,
        "used_bytes": 200,
        "free_bytes": 800,
        "cap_bytes": 800,
        "cap_basis": "filesystem_fraction",
        "artifact_bytes": 200,
    }
    assert snapshot["artifacts"] == {"book_audio": {"count": 1, "bytes": 200}}
    assert snapshot["last_failure"]["reason"] == "no_space"
    assert snapshot["last_failure"]["required_bytes"] == 700
    assert len(snapshot["events"]) == 2
    assert str(tmp_path) not in json.dumps(snapshot)


def test_event_log_keeps_only_the_newest_200_events(tmp_path: Path):
    w = World(tmp_path, total=10_000)
    record = w.add("article_audio", "art_1", 1)
    lease = w.store.lease(record.artifact_id, "reader:1")
    for _ in range(205):
        with pytest.raises(PLError):
            w.retention.make_room(9_000)
    assert len(w.retention.events()) == 200
    assert all(e.outcome == "protected" for e in w.retention.events())
    lease.release()
