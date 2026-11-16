import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest

from jaapje.memory import MemoryStore, MemoryWorker, SetPreference
from jaapje.provenance import CallContext
from jaapje.tools import create_registry

NOW = datetime(2026, 10, 19, 8, 30, tzinfo=UTC)
CONTEXT = CallContext(
    input_at=NOW, run_id="run", session_id="session", turn_id="turn", call_id="c", actor="agent"
)


def tree(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and path.name != ".lock"
    }


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "memory"


@pytest.fixture
def store(root: Path) -> MemoryStore:
    store = MemoryStore(root)
    assert store.initialize(NOW).status == "ok"
    return store


def set_preference(store: MemoryStore, key: str, value: str):
    return store.apply(SetPreference(key=key, value=value), CONTEXT)


@pytest.mark.parametrize(
    ("key", "raw", "stored", "typed"),
    [
        ("book_speed", "0.5", "0.5", 0.5),
        ("book_speed", "50%", "0.5", 0.5),
        ("newspaper_speed", "2", "2", 2.0),
        ("newspaper_speed", "200 procent", "2", 2.0),
        ("book_speed", "1,25", "1.25", 1.25),
    ],
)
def test_reading_speeds_accept_only_the_supported_range_inclusive(
    store: MemoryStore, root: Path, key: str, raw: str, stored: str, typed: float
) -> None:
    result = set_preference(store, key, raw)

    assert (result.status, result.data["value"]) == ("ok", typed)
    topic = "_boeken.md" if key == "book_speed" else "_kranten.md"
    assert f"- {key}: {stored}\n" in (root / "preferences" / topic).read_text()


@pytest.mark.parametrize(
    "raw", ["0.49", "2.01", "250%", "49%", "0", "-1", "nan", "inf", "1e3", "snel"]
)
def test_reading_speeds_outside_0_5_to_2_are_refused_never_clamped(
    store: MemoryStore, root: Path, raw: str
) -> None:
    before = tree(root)

    result = set_preference(store, "book_speed", raw)

    assert result.status == "invalid_input"
    assert "0.5" in result.message and "2.0" in result.message
    assert tree(root) == before


@pytest.mark.parametrize(
    ("raw", "stored", "typed"),
    [("80%", "0.8", 0.8), ("80 procent", "0.8", 0.8), ("0.35", "0.35", 0.35),
     ("100%", "1", 1.0), ("0", "0", 0.0)],
)
def test_speech_volume_is_a_normalized_level_in_the_bediening_topic(
    store: MemoryStore, root: Path, raw: str, stored: str, typed: float
) -> None:
    result = set_preference(store, "speech_volume", raw)

    assert (result.status, result.record, result.data["value"]) == (
        "ok",
        "preferences/_bediening.md",
        typed,
    )
    assert f"- speech_volume: {stored}\n" in (root / "preferences" / "_bediening.md").read_text()


@pytest.mark.parametrize("raw", ["1.5", "80", "120%", "-5%", "hard"])
def test_speech_volume_outside_0_to_1_is_refused(store: MemoryStore, root: Path, raw: str) -> None:
    before = tree(root)

    assert set_preference(store, "speech_volume", raw).status == "invalid_input"
    assert tree(root) == before


@pytest.mark.parametrize("key", ["music_volume", "music_level", "volume"])
def test_music_level_is_not_a_memory_preference(store: MemoryStore, key: str) -> None:
    result = set_preference(store, key, "50%")

    assert result.status == "invalid_input"
    assert "speech_volume" in result.choices


def test_fresh_install_reports_fallbacks_without_fabricating_explicit_preferences(
    store: MemoryStore, root: Path
) -> None:
    before = tree(root)

    settings = {
        key: store.effective_preference(key)
        for key in ("personality", "default_newspaper", "book_speed", "newspaper_speed",
                    "speech_volume")
    }

    assert {key: (s.status, s.value) for key, s in settings.items()} == {
        "personality": ("fallback", "gezellig"),
        "default_newspaper": ("fallback", "Trouw"),
        "book_speed": ("fallback", 1.0),
        "newspaper_speed": ("fallback", 1.0),
        "speech_volume": ("fallback", None),
    }
    assert tree(root) == before


def test_explicit_preference_is_effective_even_when_its_topic_is_unpinned(
    store: MemoryStore, root: Path
) -> None:
    preferences = root / "preferences"
    (preferences / "_boeken.md").rename(preferences / "boeken.md")
    assert set_preference(store, "book_speed", "1.5").status == "ok"

    setting = store.effective_preference("book_speed")

    assert (setting.status, setting.value, setting.record) == (
        "explicit",
        1.5,
        "preferences/boeken.md",
    )


def test_unsupported_stored_speed_needs_correction_and_an_explicit_value_corrects_it(
    store: MemoryStore, root: Path
) -> None:
    topic = root / "preferences" / "_boeken.md"
    topic.write_text("# Boeken\n- book_speed: 2.5\nEigen tekst.\n")
    before = tree(root)

    setting = store.effective_preference("book_speed")
    prompt = store.session_context(NOW).prompt

    assert (setting.status, setting.value, setting.stored) == ("needs_correction", None, "2.5")
    assert "0.5" in setting.message and "2.0" in setting.message
    assert "book_speed staat op 2.5" in prompt
    assert tree(root) == before  # never silently clamped or rewritten

    corrected = set_preference(store, "book_speed", "1.5")
    assert corrected.status == "ok"
    assert topic.read_text() == "# Boeken\n- book_speed: 1.5\nEigen tekst.\n"
    assert store.effective_preference("book_speed").status == "explicit"


def test_duplicate_stored_speed_stays_a_conflict_not_a_correction(
    store: MemoryStore, root: Path
) -> None:
    (root / "preferences" / "_boeken.md").write_text("# Boeken\n- book_speed: 1\n")
    (root / "preferences" / "_kranten.md").write_text("# Kranten\n- book_speed: 1.5\n")

    assert store.effective_preference("book_speed").status == "conflict"
    assert set_preference(store, "book_speed", "1.2").status == "conflict"


def test_set_personality_tool_writes_the_same_canonical_key(
    store: MemoryStore, root: Path
) -> None:
    worker = MemoryWorker(store)
    registry = create_registry(worker)
    handler = registry.get("setPersonality")
    assert handler is not None

    async def scenario() -> object:
        try:
            return await handler({"mode": "kort"}, CONTEXT)  # type: ignore[misc]
        finally:
            await worker.close()

    result = asyncio.run(scenario())

    assert isinstance(result, dict) and result["status"] == "ok"
    assert "- personality: kort\n" in (root / "preferences" / "_defaults.md").read_text()
    assert store.effective_preference("personality").value == "kort"


def test_worker_exposes_effective_preferences_to_consumers(store: MemoryStore) -> None:
    worker = MemoryWorker(store)
    assert set_preference(store, "speech_volume", "60%").status == "ok"

    async def scenario():
        try:
            return await worker.effective_preference("speech_volume")
        finally:
            await worker.close()

    setting = asyncio.run(scenario())

    assert (setting.status, setting.value) == ("explicit", 0.6)


@pytest.mark.parametrize("fault", ["unreadable", "split"])
def test_effective_preference_refuses_uncertain_cross_topic_suppliers(
    store: MemoryStore, root: Path, fault: str
) -> None:
    preferences = root / "preferences"
    if fault == "unreadable":
        (preferences / "_kranten.md").write_bytes(b"# Kranten\n- book_speed: 1.5\n\xff")
    else:
        (preferences / "kranten.md").write_text("# Kranten\n- book_speed: 1.5\n")

    setting = store.effective_preference("book_speed")

    assert (setting.status, setting.value) == ("conflict", None)
