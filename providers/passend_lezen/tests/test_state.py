"""Canonical Passend Lezen listening history (SQLite, corrections, bookmarks, forget)."""

from __future__ import annotations

import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from providers.passend_lezen.module.contracts import Json, PLError, Unavailable
from providers.passend_lezen.module.projection import (
    HistorySnapshot,
    SnapshotPublisher,
    SnapshotReceiver,
)
from providers.passend_lezen.module.state import CheckpointPolicy, HistoryStore, Identity

PROV: Json = {"operation_id": "op_1", "actor": "user_via_agent"}


class FakeClock:
    def __init__(self) -> None:
        self.at = datetime(2026, 3, 1, 9, 0, tzinfo=UTC)

    def now(self) -> datetime:
        self.at += timedelta(seconds=1)
        return self.at

    def monotonic(self) -> float:
        return 0.0


def ident(entity_id: str, owner_id: str | None = None, entity_type: str = "book") -> Identity:
    return Identity(
        entity_id=entity_id,
        entity_type=entity_type,
        owner_id=owner_id or entity_id,
        label=f"Titel {entity_id}",
        source_key=("book", entity_id),
        artifact_id=f"art_{entity_id}",
    )


def store(root: Path, publisher: SnapshotPublisher | None = None) -> HistoryStore:
    return HistoryStore(root, clock=FakeClock(), publisher=publisher)


def test_identity_json_round_trip_and_fields() -> None:
    identity = ident("b1")
    assert Identity.from_json(identity.to_json()) == identity
    assert identity.to_json()["source_key"] == ["book", "b1"]
    fields: dict[str, Any] = {**identity.to_json_fields(), "artifact_id": "x"}
    assert Identity(**fields).artifact_id == "x"


def test_private_permissions(tmp_path: Path) -> None:
    root = tmp_path / "hist"
    store(root).close()
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE((root / "history.sqlite3").stat().st_mode) == 0o600


def test_checkpoint_survives_crash_with_policy_bound(tmp_path: Path) -> None:
    history = store(tmp_path)
    policy = CheckpointPolicy()
    identity = ident("b1")
    last_saved: float | None = None
    position = 0.0
    for tick in range(1, 60):
        position = tick * 0.5
        if policy.due(last_saved, position):
            history.checkpoint(identity, position, anchor={"node_id": "n1", "path": ["1"]})
            last_saved = position
    reopened = store(tmp_path)  # simulated crash: original never closed
    record = reopened.get("b1")
    assert record is not None and record.seconds is not None
    assert record.seconds <= position
    assert position - record.seconds <= policy.max_replay_seconds
    assert record.anchor == {"node_id": "n1", "path": ["1"]}
    assert record.completion == "partial" and record.origin == "playback"
    assert record.updated_at.tzinfo is not None
    assert record.identity.artifact_id == "art_b1"


def test_policy_due_rules() -> None:
    policy = CheckpointPolicy()
    assert policy.due(None, 0.0)
    assert not policy.due(10.0, 13.5)
    assert policy.due(10.0, 14.0)
    assert policy.due(10.0, 9.0)


def test_checkpoint_keeps_completed(tmp_path: Path) -> None:
    history = store(tmp_path)
    history.complete(ident("b1"), seconds=100.0)
    assert history.checkpoint(ident("b1"), 5.0).completion == "completed"


def test_mark_semantics(tmp_path: Path) -> None:
    history = store(tmp_path)
    history.checkpoint(ident("b1"), 42.0, anchor={"node_id": "c3"})
    history.checkpoint(ident("n1", owner_id="b1", entity_type="node"), 7.0)
    history.checkpoint(ident("b2"), 9.0)

    [done] = history.mark([ident("b1")], "completed", provenance=PROV)
    assert done.completion == "completed" and done.seconds == 42.0

    [undone] = history.mark([ident("b1")], "not_completed", provenance=PROV)
    assert undone.completion == "partial"
    assert undone.seconds == 42.0 and undone.anchor == {"node_id": "c3"}

    [fresh] = history.mark([ident("b9")], "completed", provenance=PROV)
    assert fresh.completion == "completed" and fresh.seconds is None
    [unmarked] = history.mark([ident("b9")], "not_completed", provenance=PROV)
    assert unmarked.completion == "unheard"

    history.mark([ident("b1")], "unheard", provenance=PROV)
    assert history.get("b1") is None
    assert history.get("n1") is None
    assert history.get("b2") is not None


def test_corrections_and_provenance(tmp_path: Path) -> None:
    history = store(tmp_path)
    history.checkpoint(ident("b1"), 3.0)
    history.mark([ident("b1")], "completed", provenance=PROV)
    [row] = history.corrections("b1")
    assert row["provenance"] == PROV
    assert row["before"]["completion"] == "partial"
    assert row["after"]["completion"] == "completed"
    assert row["correction_id"]
    revision = history.revision
    for bad in ({}, {"operation_id": "op", "actor": ""}, {"actor": "x"}):
        with pytest.raises(PLError) as caught:
            history.mark([ident("b1")], "unheard", provenance=bad)
        assert caught.value.code == "invalid_arguments"
    assert history.revision == revision
    assert history.get("b1") is not None


def test_bookmarks(tmp_path: Path) -> None:
    history = store(tmp_path)
    one = history.add_bookmark("Mooi  Stuk", "b1", [ident("b1")], {"seconds": 12.0})
    two = history.add_bookmark("mooi stuk", "b1", [ident("b1")], None)
    other = history.add_bookmark("Mooi stuk", "b2", [ident("b2")], None)
    assert one.bookmark_id.startswith("bm_")
    assert {b.bookmark_id for b in history.find_bookmarks("MOOI stuk")} == {
        one.bookmark_id,
        two.bookmark_id,
        other.bookmark_id,
    }
    assert {b.bookmark_id for b in history.find_bookmarks("mooi stuk", "b1")} == {
        one.bookmark_id,
        two.bookmark_id,
    }
    renamed = history.rename_bookmark(two.bookmark_id, "Ander")
    assert renamed.name == "Ander" and renamed.revision > two.revision
    history.delete_bookmark(other.bookmark_id)
    with pytest.raises(Unavailable) as caught:
        history.delete_bookmark(other.bookmark_id)
    assert caught.value.reason == "expired_reference"
    with pytest.raises(Unavailable):
        history.rename_bookmark("bm_missing", "x")

    reopened = store(tmp_path)
    assert reopened.bookmark(one.bookmark_id) == one
    assert [b.name for b in reopened.bookmarks("b1")] == ["Ander", "Mooi  Stuk"]
    assert reopened.bookmarks("b2") == []


def test_forget_scope(tmp_path: Path) -> None:
    history = store(tmp_path)
    history.checkpoint(ident("b1"), 1.0)
    history.checkpoint(ident("b2"), 2.0)
    history.mark([ident("b1")], "completed", provenance=PROV)
    only = history.add_bookmark("a", "b1", [ident("b1")], None)
    mixed = history.add_bookmark("b", "b1", [ident("b1"), ident("b2")], None)
    history.save_plan("last", {"items": [{"entity_id": "b1"}]})
    history.save_plan("interruption", {"items": [{"entity_id": "b2"}]})

    outcome = history.forget(["b1"], provenance=PROV)
    assert outcome["progress"] == 1
    assert outcome["bookmarks_deleted"] == 1 and outcome["bookmarks_trimmed"] == 1
    assert outcome["plans_cleared"] == 1
    assert history.get("b1") is None and history.get("b2") is not None
    assert history.corrections("b1") == []
    assert history.bookmark(only.bookmark_id) is None
    trimmed = history.bookmark(mixed.bookmark_id)
    assert trimmed is not None and [m.entity_id for m in trimmed.members] == ["b2"]
    assert history.load_plan("last") is None
    assert history.load_plan("interruption") == {"items": [{"entity_id": "b2"}]}


def test_plans_and_settings_do_not_bump_revision(tmp_path: Path) -> None:
    history = store(tmp_path)
    history.save_plan("last", {"cursor": 1})
    history.set_defaults("book", {"speed": 1.2})
    history.set_defaults("book", {"volume": 0.5})
    history.set_item_settings("b1", {"speed": 0.9})
    assert history.revision == 0
    reopened = store(tmp_path)
    assert reopened.load_plan("last") == {"cursor": 1}
    assert reopened.defaults("book") == {"speed": 1.2, "volume": 0.5}
    assert reopened.defaults("newspaper") == {}
    assert reopened.item_settings("b1") == {"speed": 0.9}
    reopened.clear_plan("last")
    assert reopened.load_plan("last") is None


def test_records_order_and_filters(tmp_path: Path) -> None:
    history = store(tmp_path)
    history.checkpoint(ident("b1"), 1.0)
    history.checkpoint(ident("n1", owner_id="b1", entity_type="node"), 1.0)
    history.checkpoint(ident("b2"), 1.0)
    assert [r.identity.entity_id for r in history.records()] == ["b2", "n1", "b1"]
    assert [r.identity.entity_id for r in history.records(owner_id="b1")] == ["n1", "b1"]
    assert [r.identity.entity_id for r in history.records(["b1", "b2"])] == ["b2", "b1"]


def test_revision_and_snapshot_order(tmp_path: Path) -> None:
    seen: list[HistorySnapshot] = []
    history = store(tmp_path, SnapshotPublisher(seen.append))
    history.checkpoint(ident("b1"), 1.0)
    history.add_bookmark("x", "b1", [ident("b1")], None)
    history.mark([ident("b1")], "completed", provenance=PROV)
    assert history.revision == 3
    revisions = [s.revision for s in seen]
    assert revisions == [1, 2, 3]
    assert seen[-1].progress[0]["completion"] == "completed"
    assert len(seen[-1].bookmarks) == 1
    assert store(tmp_path).revision == 3

    receiver = SnapshotReceiver()
    assert receiver.accept(seen[1])
    assert not receiver.accept(seen[0])
    assert not receiver.accept(seen[1])
    assert receiver.accept(seen[2])
    assert receiver.latest is seen[2]


def test_failing_sink_does_not_break_checkpoint(tmp_path: Path) -> None:
    def sink(snapshot: HistorySnapshot) -> None:
        raise RuntimeError("boom /secret/path")

    publisher = SnapshotPublisher(sink)
    history = store(tmp_path, publisher)
    record = history.checkpoint(ident("b1"), 5.0)
    assert record.seconds == 5.0
    assert history.get("b1") is not None
    assert publisher.failures == 1 and publisher.last_error == "RuntimeError"
    assert publisher.last_published_revision is None


def test_read_snapshot_after_restart_preserves_committed_revision_without_publishing(tmp_path: Path) -> None:
    published: list[HistorySnapshot] = []
    history = store(tmp_path, SnapshotPublisher(published.append))
    identity = ident("b1")
    history.checkpoint(identity, 12.0, anchor={"node_id": "n1"})
    history.save_plan("last", {"current": {"identity": identity.to_json(), "start_seconds": 12.0}})
    latest = published[-1]
    history.close()
    reopened = store(tmp_path, SnapshotPublisher(published.append))
    snapshot = reopened.snapshot()
    assert snapshot.revision == latest.revision
    assert snapshot.progress == latest.progress
    assert snapshot.bookmarks == latest.bookmarks
    assert reopened.revision == latest.revision
    assert len(published) == 1
