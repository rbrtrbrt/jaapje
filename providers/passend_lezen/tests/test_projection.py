"""History snapshot projection: one-way, versioned, failure-isolated."""

from __future__ import annotations

from datetime import UTC, datetime

from providers.passend_lezen.module.projection import (
    HistorySnapshot,
    SnapshotPublisher,
    SnapshotReceiver,
)

AS_OF = datetime(2026, 3, 1, tzinfo=UTC)


def snap(revision: int) -> HistorySnapshot:
    return HistorySnapshot(revision, AS_OF, ({"entity_id": "b1"},), ())


def test_snapshot_json() -> None:
    assert snap(4).to_json() == {
        "schema": 1,
        "revision": 4,
        "as_of": AS_OF.isoformat(),
        "progress": [{"entity_id": "b1"}],
        "bookmarks": [],
    }


def test_publisher_records_success_and_failure() -> None:
    received: list[int] = []
    publisher = SnapshotPublisher(lambda s: received.append(s.revision))
    publisher.publish(snap(1))
    assert received == [1] and publisher.last_published_revision == 1

    def broken(snapshot: HistorySnapshot) -> None:
        raise ValueError("secret detail")

    failing = SnapshotPublisher(broken)
    failing.publish(snap(2))
    assert failing.failures == 1 and failing.last_error == "ValueError"
    SnapshotPublisher(None).publish(snap(3))


def test_receiver_rejects_stale() -> None:
    receiver = SnapshotReceiver()
    assert receiver.latest is None
    assert receiver.accept(snap(2))
    assert not receiver.accept(snap(1))
    assert not receiver.accept(snap(2))
    assert receiver.accept(snap(5))
    assert receiver.latest == snap(5)
