"""Last-played recency: durable, private, emission-only, resettable."""

import json
import stat
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from jaapje.music import RecencyError, RecencyStore, TrackId

T1 = TrackId("trk_1")
T2 = TrackId("trk_2")
NOON = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)


def test_recorded_emission_survives_a_restart_in_a_private_file(tmp_path: Path) -> None:
    path = tmp_path / "state" / "music-recency.json"
    RecencyStore(path).record_emitted(T1, NOON)

    reopened = RecencyStore(path)

    assert reopened.snapshot() == {T1: NOON}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert [p.name for p in path.parent.iterdir()] == ["music-recency.json"]


def test_grouped_recency_is_the_most_recent_constituent_track(tmp_path: Path) -> None:
    store = RecencyStore(tmp_path / "r.json")
    store.record_emitted(T1, NOON)
    store.record_emitted(T2, NOON + timedelta(hours=1))

    assert store.last_played([T1, T2, TrackId("trk_never")]) == NOON + timedelta(hours=1)
    assert store.last_played([TrackId("trk_never")]) is None


def test_an_older_emission_never_moves_recency_backwards(tmp_path: Path) -> None:
    store = RecencyStore(tmp_path / "r.json")
    store.record_emitted(T1, NOON)

    store.record_emitted(T1, NOON - timedelta(days=1))

    assert store.snapshot()[T1] == NOON


def test_emission_times_are_stored_in_utc_and_must_be_timezone_aware(tmp_path: Path) -> None:
    store = RecencyStore(tmp_path / "r.json")
    store.record_emitted(T1, datetime(2026, 11, 15, 13, 0, tzinfo=timezone(timedelta(hours=1))))

    assert store.snapshot()[T1] == NOON
    with pytest.raises(ValueError, match="timezone-aware"):
        store.record_emitted(T2, datetime(2026, 11, 15, 12, 0))


def test_reset_forgets_all_recency_durably(tmp_path: Path) -> None:
    path = tmp_path / "r.json"
    store = RecencyStore(path)
    store.record_emitted(T1, NOON)

    store.reset()

    assert store.snapshot() == {}
    assert RecencyStore(path).snapshot() == {}


def test_corrupt_file_is_reported_left_untouched_and_recovered_only_by_reset(
    tmp_path: Path,
) -> None:
    path = tmp_path / "r.json"
    path.write_text("{not json")
    store = RecencyStore(path)

    assert store.problem is not None and "reset" in store.problem
    assert store.snapshot() == {}
    with pytest.raises(RecencyError):
        store.record_emitted(T1, NOON)
    assert path.read_text() == "{not json"

    store.reset()
    store.record_emitted(T1, NOON)

    assert store.problem is None
    assert json.loads(path.read_text())["last_played"] == {"trk_1": NOON.isoformat()}


def test_failed_write_leaves_the_previous_recency_in_memory_and_on_disk(tmp_path: Path) -> None:
    directory = tmp_path / "state"
    store = RecencyStore(directory / "r.json")
    store.record_emitted(T1, NOON)
    directory.chmod(0o500)
    try:
        with pytest.raises(RecencyError):
            store.record_emitted(T2, NOON)
    finally:
        directory.chmod(0o700)

    assert store.snapshot() == {T1: NOON}
    assert RecencyStore(directory / "r.json").snapshot() == {T1: NOON}


def test_directory_fsync_failure_reports_uncertainty_but_snapshot_matches_published_file(tmp_path, monkeypatch):
    import os
    store = RecencyStore(tmp_path / "recency.json")
    real_fsync = os.fsync
    def fail_directory(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("injected directory durability failure")
        real_fsync(fd)
    monkeypatch.setattr(os, "fsync", fail_directory)
    with pytest.raises(RecencyError, match="durability|duurzaam"):
        store.record_emitted(T1, NOON)
    assert store.snapshot() == RecencyStore(store.path).snapshot() == {T1: NOON}
