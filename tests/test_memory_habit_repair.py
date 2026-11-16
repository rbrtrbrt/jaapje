import asyncio
import shutil
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from jaapje.memory import (
    HabitObservation,
    HabitSnapshot,
    HabitsUnreadable,
    MemoryStore,
    MemoryWorker,
    RawRecord,
    ResetDomain,
    ResetRecord,
    SourceEvent,
    allocate_habit_ids,
    merge_habits,
)

NOW = datetime(2026, 10, 19, 8, 30, tzinfo=UTC)


def test_explicit_habit_state_repair_restores_reads_and_refuses_healthy_state(
    tmp_path: Path,
) -> None:
    store = MemoryStore(tmp_path / "memory")
    assert store.initialize(NOW).status == "ok"
    state = tmp_path / "memory" / ".state" / "habits.md"
    state.write_text("- generation: kapot\n")
    assert isinstance(store.read_habits(), HabitsUnreadable)
    worker = MemoryWorker(store)

    async def scenario() -> tuple[str, str]:
        try:
            first = await worker.repair_habit_state(date(2026, 10, 19))
            second = await worker.repair_habit_state(date(2026, 10, 19))
            return first.status, second.status
        finally:
            await worker.close()

    assert asyncio.run(scenario()) == ("ok", "conflict")
    assert not isinstance(store.read_habits(), HabitsUnreadable)


def test_missing_habit_state_after_empty_topic_repair_fails_closed_and_keeps_id_high_water(
    tmp_path: Path,
) -> None:
    store = MemoryStore(tmp_path / "memory")
    assert store.initialize(NOW).status == "ok"
    state = tmp_path / "memory" / ".state" / "habits.md"
    state.write_text("- generation: kapot\n- id_high_water: 12\n")
    assert store.repair_habit_state(date(2026, 10, 19)).status == "ok"
    assert store.read_habits().state.id_high_water == 12
    state.unlink()

    assert store.read_habits() == HabitsUnreadable("state_missing")
    assert store.initialize(NOW).status == "ok"
    assert store.read_habits() == HabitsUnreadable("state_missing")
    assert store.repair_habit_state(date(2026, 10, 20)).status == "ok"
    assert store.read_habits().state.id_high_water == 12


def test_invalid_utf8_habit_state_requires_and_accepts_explicit_repair(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory")
    assert store.initialize(NOW).status == "ok"
    state = tmp_path / "memory" / ".state" / "habits.md"
    state.write_bytes(b"# \xff\n- id_high_water: 12\n")

    assert isinstance(store.read_habits(), HabitsUnreadable)
    assert store.repair_habit_state(date(2026, 10, 19)).status == "ok"
    snapshot = store.read_habits()
    assert not isinstance(snapshot, HabitsUnreadable)
    assert snapshot.state.id_high_water == 12


@pytest.mark.parametrize("removal", ["expiry", "delete", "reset_record", "reset_domain"])
@pytest.mark.parametrize("external_state", [False, True])
def test_published_habit_high_water_survives_empty_topics_and_whole_state_directory_loss(
    tmp_path: Path,
    removal: str,
    external_state: bool,
) -> None:
    root = tmp_path / "memory"
    state_dir = tmp_path / "operational" if external_state else root / ".state"
    store = MemoryStore(root, state_dir)
    assert store.initialize(NOW).status == "ok"
    snapshot = store.read_habits()
    assert isinstance(snapshot, HabitSnapshot)
    observation = HabitObservation(
        pattern_key="radio.evening",
        topic="radio",
        text="Luistert 's avonds naar de radio.",
        operation="ADD",
        evidence=(SourceEvent("radio-event", NOW.date() - timedelta(days=1)),),
        relations={},
        new_id="h12",
    )
    plan = merge_habits(snapshot, [observation], NOW.date())
    assert store.publish_habits(plan).outcome == "published"
    cutoff = NOW.date() + timedelta(days=61)
    if removal == "reset_domain":
        domain = next(item for item in store.admin_overview() if item.name == "habits")
        assert store.admin_apply(ResetDomain("habits", domain.revision), NOW).status == "ok"
    elif removal == "reset_record":
        raw = store.read_raw("habits/radio.md")
        assert isinstance(raw, RawRecord)
        assert store.admin_apply(ResetRecord(raw.path, raw.revision), NOW).status == "ok"
    else:
        if removal == "delete":
            (root / "habits" / "radio.md").write_text("# Radio\n")
        snapshot = store.read_habits()
        assert isinstance(snapshot, HabitSnapshot)
        assert store.publish_habits(merge_habits(snapshot, [], cutoff)).outcome == "published"
    snapshot = store.read_habits()
    assert isinstance(snapshot, HabitSnapshot)
    assert not snapshot.state.habits
    assert snapshot.state.id_high_water == 12
    shutil.rmtree(state_dir)

    assert store.read_habits() == HabitsUnreadable("state_missing")
    restarted = MemoryStore(root, state_dir)
    assert restarted.initialize(NOW).status == "ok"
    assert restarted.read_habits() == HabitsUnreadable("state_missing")
    assert restarted.repair_habit_state(cutoff).status == "ok"
    repaired = restarted.read_habits()
    assert isinstance(repaired, HabitSnapshot)
    assert repaired.state.id_high_water == 12
    assert allocate_habit_ids(repaired, 1) == ("h13",)


def test_startup_backfills_existing_state_without_resetting_its_high_water(
    tmp_path: Path,
) -> None:
    root = tmp_path / "memory"
    store = MemoryStore(root)
    assert store.initialize(NOW).status == "ok"
    state = root / ".state" / "habits.md"
    state.write_text("# Gewoonte-analyse\n- id_high_water: 12\n")
    marker = root / ".habit-identities"
    marker.unlink(missing_ok=True)

    assert store.initialize(NOW).status == "ok"
    state.unlink()

    assert store.read_habits() == HabitsUnreadable("state_missing")
    assert store.repair_habit_state(NOW.date()).status == "ok"
    snapshot = store.read_habits()
    assert isinstance(snapshot, HabitSnapshot)
    assert snapshot.state.id_high_water == 12


def test_corrupt_identity_marker_requires_explicit_repair_and_preserves_salvaged_numbers(
    tmp_path: Path,
) -> None:
    root = tmp_path / "memory"
    store = MemoryStore(root)
    assert store.initialize(NOW).status == "ok"
    state = root / ".state" / "habits.md"
    state.write_text("- generation: kapot\n- id_high_water: 12\n")
    assert store.repair_habit_state(NOW.date()).status == "ok"
    (root / ".habit-identities").write_bytes(b"# \xff\n- id_high_water: 29\n")

    assert store.read_habits() == HabitsUnreadable("state_corrupt")
    assert store.initialize(NOW).status == "ok"
    assert store.read_habits() == HabitsUnreadable("state_corrupt")
    assert store.repair_habit_state(NOW.date()).status == "ok"
    snapshot = store.read_habits()
    assert isinstance(snapshot, HabitSnapshot)
    assert snapshot.state.id_high_water == 29
    state.unlink()
    assert store.read_habits() == HabitsUnreadable("state_missing")
    assert store.repair_habit_state(NOW.date()).status == "ok"
    assert store.read_habits().state.id_high_water == 29


def test_a_prepared_plan_cannot_publish_after_initialized_state_goes_missing(
    tmp_path: Path,
) -> None:
    root = tmp_path / "memory"
    store = MemoryStore(root)
    assert store.initialize(NOW).status == "ok"
    snapshot = store.read_habits()
    assert isinstance(snapshot, HabitSnapshot)
    observation = HabitObservation(
        pattern_key="radio.evening",
        topic="radio",
        text="Luistert 's avonds naar de radio.",
        operation="ADD",
        evidence=(SourceEvent("radio-event", NOW.date() - timedelta(days=1)),),
        relations={},
        new_id="h13",
    )
    plan = merge_habits(snapshot, [observation], NOW.date())
    state = root / ".state" / "habits.md"
    state.write_text("- generation: kapot\n- id_high_water: 12\n")
    assert store.repair_habit_state(NOW.date()).status == "ok"
    state.unlink()

    assert store.publish_habits(plan).outcome == "failed"
    assert (root / "habits" / "radio.md").read_text() == "# Radio\n"
    assert store.read_habits() == HabitsUnreadable("state_missing")
