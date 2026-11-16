import asyncio
import errno
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from jaapje.memory import (
    AddNote,
    MemoryResult,
    MemoryStore,
    MemoryWorker,
    RemoveNote,
    SetPreference,
)
from jaapje.provenance import CallContext

NOW = datetime(2026, 10, 19, 8, 30, tzinfo=UTC)


def context(call_id: str | None) -> CallContext:
    return CallContext(
        input_at=NOW, run_id="r", session_id="s", turn_id="t", call_id=call_id, actor="agent"
    )


def add(store: MemoryStore, text: str, call_id: str | None) -> MemoryResult:
    return store.apply(AddNote(text=text), context(call_id))


def notes(root: Path) -> list[str]:
    return sorted(path.name for path in (root / "notes").iterdir())


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "memory"


@pytest.fixture
def store(root: Path) -> MemoryStore:
    store = MemoryStore(root)
    assert store.initialize(NOW).status == "ok"
    return store


def test_initialization_creates_durable_allocation_state(store: MemoryStore, root: Path) -> None:
    assert "- next_id: 1\n" in (root / ".state" / "notes.md").read_text()
    assert store.session_context(NOW).conflicts == frozenset()


@pytest.mark.parametrize("lost", ["file", "directory"])
def test_missing_initialized_state_fails_closed_for_notes_only(
    store: MemoryStore, root: Path, lost: str
) -> None:
    assert add(store, "Een", "a").data["id"] == 1
    state = root / ".state"
    if lost == "file":
        (state / "notes.md").unlink()
    else:
        shutil.rmtree(state)

    refused = add(store, "Twee", "b")

    assert refused.status == "conflict"
    assert "Er is niets opgeslagen." in refused.message
    assert notes(root) == ["_1 Een.md"]
    assert "missing_state:notes" in store.session_context(NOW).conflicts
    assert store.read("notes/_1 Een.md").status == "ok"
    preference = store.apply(SetPreference(key="personality", value="kort"), context("p"))
    assert preference.status == "ok"
    assert store.initialize(NOW).status == "ok"
    assert add(store, "Drie", "c").status == "conflict"  # startup never silently recreates it


def test_missing_state_fails_closed_even_after_every_note_was_removed(
    store: MemoryStore, root: Path
) -> None:
    assert add(store, "Een", "a").data["id"] == 1
    assert store.apply(RemoveNote(id=1), context("delete")).status == "ok"
    (root / ".state" / "notes.md").unlink()

    assert add(store, "Een", "a").status == "conflict"
    assert notes(root) == []


def test_explicit_repair_restores_note_writes_above_every_known_number(
    store: MemoryStore, root: Path
) -> None:
    assert add(store, "Een", "a").data["id"] == 1
    assert add(store, "Twee", "b").data["id"] == 2
    (root / ".state" / "notes.md").write_text("- next_id: kapot\n")

    assert store.repair_note_state(2).status == "invalid_input"  # note 2 exists
    repaired = store.repair_note_state(7)
    assert repaired.status == "ok"

    assert add(store, "Drie", "c").data["id"] == 7
    assert store.session_context(NOW).conflicts == frozenset()


def test_repair_is_refused_while_allocation_state_is_healthy(
    store: MemoryStore, root: Path
) -> None:
    before = (root / ".state" / "notes.md").read_bytes()

    assert store.repair_note_state(50).status == "conflict"
    assert (root / ".state" / "notes.md").read_bytes() == before


def test_missing_state_health_is_sanitized_and_reads_keep_working(
    store: MemoryStore, root: Path
) -> None:
    assert add(store, "Tandarts belt Wim", "a").status == "ok"
    (root / ".state" / "notes.md").unlink()
    worker = MemoryWorker(store)

    async def scenario() -> tuple[dict[str, object], str]:
        try:
            context_ = await worker.session_context()
            assert context_ is not None
            read = await worker.read("notes/_1 Tandarts belt Wim.md")
            return worker.snapshot(), read.status
        finally:
            await worker.close()

    health, read = asyncio.run(scenario())

    assert (health["state"], health["conflicts"], read) == ("degraded", 1, "ok")
    assert "Tandarts" not in repr(health)


def test_worker_exposes_explicit_note_state_repair(store: MemoryStore, root: Path) -> None:
    (root / ".state" / "notes.md").unlink()
    worker = MemoryWorker(store)

    async def scenario() -> tuple[str, int | None]:
        try:
            repaired = await worker.repair_note_state(3)
            added = await worker.apply(AddNote(text="Melk"), context("m"))
            value = added.data.get("id")
            return repaired.status, value if isinstance(value, int) else None
        finally:
            await worker.close()

    assert asyncio.run(scenario()) == ("ok", 3)


def test_fresh_note_state_publication_failure_is_visible_without_disabling_other_memory(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = os.replace

    def refuse_state(source, destination, **kwargs):
        if destination == "notes.md":
            raise PermissionError(errno.EACCES, "private path and note text")
        return original(source, destination, **kwargs)

    monkeypatch.setattr(os, "replace", refuse_state)
    worker = MemoryWorker(MemoryStore(root), clock=lambda: NOW)

    async def scenario():
        try:
            initialized = await worker.initialize()
            preference = await worker.apply(SetPreference(key="personality", value="kort"), context("p"))
            read = await worker.read("preferences/_defaults.md")
            return initialized, preference, read, worker.snapshot()
        finally:
            await worker.close()

    initialized, preference, read, health = asyncio.run(scenario())
    assert initialized.status == "unavailable"
    assert preference.status == read.status == "ok"
    assert health["state"] == "degraded"
    assert health["failures"] == {"initialize": "unavailable"}
    assert "private path" not in repr(health)
