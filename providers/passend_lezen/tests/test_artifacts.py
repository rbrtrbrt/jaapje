"""Private SSD artifact store: root check, staging, atomic publish, leases and deletion."""

import json
import os
import stat
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from providers.passend_lezen.module.artifacts import ArtifactStore, Staging, require_ssd_root
from providers.passend_lezen.module.contracts import PLError, Unavailable


class FakeClock:
    def __init__(self) -> None:
        self.at = datetime(2026, 11, 16, 8, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self.at

    def monotonic(self) -> float:
        return self.at.timestamp()

    def advance(self, **kwargs: float) -> None:
        self.at += timedelta(**kwargs)


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return require_ssd_root(tmp_path, None)


@pytest.fixture
def store(root: Path, clock: FakeClock) -> ArtifactStore:
    return ArtifactStore(root, clock=clock)


def publish(
    store: ArtifactStore,
    owner: str = "book_1",
    *,
    narration: str | None = None,
    data: bytes = b"audio",
):
    with store.staging() as staging:
        (staging.path / "part1.mp3").write_bytes(data)
        return store.publish(
            staging,
            kind="book_audio",
            owner_id=owner,
            identity={"source_key": "b\x1f1", "label": "Boek"},
            source_version="v1",
            narration=narration,
            duration_seconds=12.5,
            metadata={"nodes": []},
            restrictions={},
            expires_at=None,
        )


def published_ids(root: Path) -> list[str]:
    return sorted(p.name for p in (root / "artifacts").iterdir())


# --------------------------------------------------------------------------- SSD root


def test_missing_root_is_ssd_missing_and_no_parent_is_created(tmp_path: Path):
    with pytest.raises(PLError) as caught:
        require_ssd_root(tmp_path / "ssd" / "pl", None)
    assert (caught.value.code, caught.value.reason) == ("storage_error", "ssd_missing")
    assert not (tmp_path / "ssd").exists()


def test_root_when_expected_mount_is_not_mounted_is_ssd_missing(tmp_path: Path):
    with pytest.raises(PLError) as caught:
        require_ssd_root(tmp_path, tmp_path, is_mount=lambda _: False)
    assert caught.value.reason == "ssd_missing"
    assert not (tmp_path / "artifacts").exists()


def test_root_outside_expected_mount_is_ssd_missing(tmp_path: Path):
    (tmp_path / "mnt").mkdir()
    (tmp_path / "sd").mkdir()
    with pytest.raises(PLError) as caught:
        require_ssd_root(tmp_path / "sd", tmp_path / "mnt", is_mount=lambda _: True)
    assert caught.value.reason == "ssd_missing"


def test_root_on_other_device_than_expected_mount_is_ssd_missing():
    if Path("/proc").stat().st_dev == Path("/").stat().st_dev:
        pytest.skip("/proc is not a separate filesystem here")
    with pytest.raises(PLError) as caught:
        require_ssd_root(Path("/proc"), Path("/"), is_mount=lambda _: True)
    assert caught.value.reason == "ssd_missing"


def test_valid_root_below_mount_gets_private_artifacts_and_staging_dirs(tmp_path: Path):
    (tmp_path / "pl").mkdir()
    root = require_ssd_root(tmp_path / "pl", tmp_path, is_mount=lambda _: True)
    assert root == (tmp_path / "pl").resolve()
    assert mode(root / "artifacts") == 0o700
    assert mode(root / "staging") == 0o700


# --------------------------------------------------------------------------- publish


def test_published_artifact_is_private_findable_and_public_view_has_no_paths(
    store: ArtifactStore, root: Path, clock: FakeClock
):
    record = publish(store, data=b"12345")

    assert store.get(record.artifact_id) == record
    assert store.find("book_1", "book_audio") == record
    assert store.records() == [record]
    assert (record.bytes, record.files, record.created_at) == (5, ("part1.mp3",), clock.at)
    assert record.last_used_at == clock.at
    directory = store.path(record.artifact_id)
    assert directory.parent == root / "artifacts"
    assert mode(directory) == 0o700
    assert mode(directory / "part1.mp3") == 0o600
    assert mode(root / "artifacts.sqlite3") == 0o600
    public = json.dumps(record.public())
    assert str(root) not in public
    assert record.public()["artifact_id"] == record.artifact_id
    assert store.bytes_used() == 5


def _empty(_: Path) -> None:
    pass


def _zero_byte(path: Path) -> None:
    (path / "a.mp3").write_bytes(b"")


def _subdir(path: Path) -> None:
    (path / "a.mp3").write_bytes(b"x")
    (path / "nested").mkdir()


def _symlink(path: Path) -> None:
    (path / "a.mp3").write_bytes(b"x")
    os.symlink("/etc/hostname", path / "b.mp3")


@pytest.mark.parametrize("fill", [_empty, _zero_byte, _subdir, _symlink])
def test_malformed_staging_is_refused_discarded_and_never_published(
    store: ArtifactStore, root: Path, fill: Callable[[Path], None]
):
    with pytest.raises(PLError) as caught, store.staging() as staging:
        fill(staging.path)
        store.publish(
            staging,
            kind="article_text",
            owner_id="art_1",
            identity={},
            source_version="v",
            narration=None,
            duration_seconds=None,
            metadata={},
            restrictions={},
            expires_at=None,
        )
    assert (caught.value.code, caught.value.reason) == ("storage_error", "invalid_artifact")
    assert store.records() == []
    assert published_ids(root) == []
    assert list((root / "staging").iterdir()) == []


def test_failing_validator_discards_staging_and_publishes_nothing(store: ArtifactStore, root: Path):
    def reject(_: Path) -> None:
        raise ValueError("truncated mp3")

    with store.staging() as staging:
        (staging.path / "a.mp3").write_bytes(b"partial")
        with pytest.raises(PLError) as caught:
            store.publish(
                staging,
                kind="book_audio",
                owner_id="book_1",
                identity={},
                source_version="v",
                narration=None,
                duration_seconds=1.0,
                metadata={},
                restrictions={},
                expires_at=None,
                validator=reject,
            )
        assert not staging.path.exists()
    assert caught.value.reason == "invalid_artifact"
    assert store.find("book_1", "book_audio") is None
    assert published_ids(root) == []


def test_artifact_becomes_visible_only_after_validation_and_atomic_rename(
    store: ArtifactStore, root: Path
):
    seen: list[object] = []

    def validator(path: Path) -> None:
        seen.append((store.records(), published_ids(root), path.parent == root / "staging"))

    with store.staging() as staging:
        (staging.path / "a.mp3").write_bytes(b"x")
        record = store.publish(
            staging,
            kind="book_audio",
            owner_id="book_1",
            identity={},
            source_version="v",
            narration=None,
            duration_seconds=1.0,
            metadata={},
            restrictions={},
            expires_at=None,
            validator=validator,
        )
    assert seen == [([], [], True)]
    assert published_ids(root) == [record.artifact_id]
    assert list((root / "staging").iterdir()) == []


def test_staging_abandoned_by_exception_is_discarded(store: ArtifactStore, root: Path):
    with pytest.raises(RuntimeError), store.staging() as staging:
        (staging.path / "a.mp3").write_bytes(b"half a download")
        raise RuntimeError("network dropped")
    assert isinstance(staging, Staging)
    assert not staging.path.exists()
    assert store.records() == []


def test_crash_leftovers_are_removed_when_the_store_is_opened(
    store: ArtifactStore, root: Path, clock: FakeClock
):
    kept = publish(store)
    leftover = root / "staging" / "crashed"
    leftover.mkdir()
    (leftover / "a.mp3").write_bytes(b"partial")
    orphan = root / "artifacts" / "art_orphan"
    orphan.mkdir()
    (orphan / "a.mp3").write_bytes(b"renamed but never indexed")

    reopened = ArtifactStore(root, clock=clock)

    assert list((root / "staging").iterdir()) == []
    assert published_ids(root) == [kept.artifact_id]
    assert reopened.records() == [kept]


def test_refresh_publishes_a_new_immutable_id_and_find_returns_newest_match(
    store: ArtifactStore, clock: FakeClock
):
    first = publish(store, narration="voice-a")
    clock.advance(minutes=1)
    second = publish(store, narration="voice-b")

    assert first.artifact_id != second.artifact_id
    assert store.get(first.artifact_id) == first
    assert store.find("book_1", "book_audio") == second
    assert store.find("book_1", "book_audio", narration="voice-a") == first
    assert store.find("book_1", "book_audio", source_version="other") is None
    assert store.find("book_1", "article_audio") is None


def test_touch_updates_last_used_at(store: ArtifactStore, clock: FakeClock):
    record = publish(store)
    clock.advance(hours=2)
    store.touch(record.artifact_id)
    touched = store.get(record.artifact_id)
    assert touched is not None
    assert touched.last_used_at == clock.at
    assert touched.created_at == record.created_at


# --------------------------------------------------------------------------- leases and delete


def test_leases_report_holders_and_release_is_idempotent(store: ArtifactStore):
    record = publish(store)
    playing = store.lease(record.artifact_id, "reader:1")
    with store.lease(record.artifact_id, "preview:2"):
        assert store.holders(record.artifact_id) == ("reader:1", "preview:2")
    assert store.holders(record.artifact_id) == ("reader:1",)
    playing.release()
    playing.release()
    assert not store.leased(record.artifact_id)


def test_delete_of_leased_artifact_is_refused_in_use_and_keeps_files(store: ArtifactStore):
    record = publish(store)
    lease = store.lease(record.artifact_id, "reader:1")

    with pytest.raises(PLError) as caught:
        store.delete(record.artifact_id, reason="manual")
    assert (caught.value.code, caught.value.reason) == ("storage_error", "in_use")
    assert (store.path(record.artifact_id) / "part1.mp3").read_bytes() == b"audio"

    lease.release()
    store.delete(record.artifact_id, reason="manual")
    assert store.get(record.artifact_id) is None
    assert not store.path(record.artifact_id).exists()
    assert store.bytes_used() == 0


def test_lease_of_deleted_artifact_is_unavailable(store: ArtifactStore):
    record = publish(store)
    store.delete(record.artifact_id, reason="manual")
    with pytest.raises(Unavailable):
        store.lease(record.artifact_id, "reader:1")


def test_records_survive_reopening_the_index(store: ArtifactStore, root: Path, clock: FakeClock):
    record = publish(store)
    assert ArtifactStore(root, clock=clock).get(record.artifact_id) == record
