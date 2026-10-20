import asyncio
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest
from google.genai import types
from test_memory import run_live, tree

from jaapje.memory import AddNote, MemoryResult, MemoryStore, MemoryWorker, RemoveNote
from jaapje.provenance import CallContext

NOW = datetime(2026, 10, 19, 8, 30, tzinfo=UTC)


def context(input_at: datetime = NOW, call_id: str | None = "call") -> CallContext:
    return CallContext(
        input_at=input_at,
        run_id="run",
        session_id="session",
        turn_id="turn",
        call_id=call_id,
        actor="agent",
    )


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "memory"


@pytest.fixture
def store(root: Path) -> MemoryStore:
    store = MemoryStore(root)
    assert store.initialize(NOW).status == "ok"
    return store


def add(
    store: MemoryStore,
    text: str,
    *,
    topic: str | None = None,
    input_at: datetime = NOW,
    call_id: str | None = None,
) -> MemoryResult:
    return store.apply(AddNote(text=text, topic=topic), context(input_at, call_id))


def remove(store: MemoryStore, number: int) -> MemoryResult:
    return store.apply(RemoveNote(id=number), context())


def notes(root: Path) -> dict[str, str]:
    return {path.name: path.read_text() for path in sorted((root / "notes").iterdir())}


def test_add_note_creates_one_pinned_numbered_note_with_absolute_dates(
    store: MemoryStore, root: Path
) -> None:
    result = add(store, "De tandarts belt morgen.", topic="Tandarts", call_id="c1")

    assert result.to_json() == {
        "status": "ok",
        "message": "Opgeslagen als notitie 1: De tandarts belt op 2026-10-20.",
        "record": "notes/_1 Tandarts.md",
        "revision": result.revision,
        "data": {
            "id": 1,
            "text": "De tandarts belt op 2026-10-20.",
            "created_at": "2026-10-19T08:30:00+00:00",
        },
    }
    assert notes(root) == {
        "_1 Tandarts.md": "# Notitie 1\n- id: 1\n- created_at: 2026-10-19T08:30:00+00:00\n"
        "- text: De tandarts belt op 2026-10-20.\n"
    }
    prompt = store.session_context(NOW).prompt
    assert "- notes/_1 Tandarts.md (vastgezet): notitie 1: Tandarts" in prompt
    assert "- text: De tandarts belt op 2026-10-20." in prompt


@pytest.mark.parametrize(
    ("input_at", "text", "expected"),
    [
        # 23:59:59 CEST: still the 19th locally.
        (datetime(2026, 10, 19, 21, 59, 59, tzinfo=UTC), "Bel morgen Wim", "Bel op 2026-10-20 Wim"),
        # 00:00:01 CEST: already the 20th locally, though the UTC date is the 19th.
        (
            datetime(2026, 10, 19, 22, 0, 1, tzinfo=UTC),
            "Vandaag komt Anna",
            "Op 2026-10-20 komt Anna",
        ),
        # 23:30 CET on 2026-10-25, the night DST ended: +02:00 would say the 26th.
        (
            datetime(2026, 10, 25, 22, 30, tzinfo=UTC),
            "Pillen halen vandaag",
            "Pillen halen op 2026-10-25",
        ),
        # 00:30 CEST on 2026-03-30, after DST began: +01:00 would say the 29th.
        (
            datetime(2026, 3, 29, 22, 30, tzinfo=UTC),
            "Pillen halen vandaag",
            "Pillen halen op 2026-03-30",
        ),
        # Calendar days across the DST change, never 24-hour multiples.
        (datetime(2026, 10, 22, 22, 30, tzinfo=UTC), "Kapper over 7 dagen", "Kapper op 2026-10-30"),
        (NOW, "Wim komt overmorgen", "Wim komt op 2026-10-21"),
        (NOW, "Over drie dagen jarig", "Op 2026-10-22 jarig"),
        (NOW, "Taart tot over 1 dag", "Taart tot 2026-10-20"),
        (NOW, "Afspraak op 2026-11-02 om 15:00", "Afspraak op 2026-11-02 om 15:00"),
        (
            NOW,
            "Elke morgen de pillen, ook op elke maandag",
            "Elke morgen de pillen, ook op elke maandag",
        ),
        # A weekday with its matching ISO date is not bare.
        (NOW, "De tandarts belt op dinsdag 2026-10-20", "De tandarts belt op dinsdag 2026-10-20"),
        # "over" meaning "about", not a duration.
        (
            NOW,
            "Wim vertelt graag over zijn jaren in Indië",
            "Wim vertelt graag over zijn jaren in Indië",
        ),
        (NOW, "Praat met Anna over de dag", "Praat met Anna over de dag"),
    ],
)
def test_relative_dates_resolve_from_input_time_in_amsterdam(
    store: MemoryStore, input_at: datetime, text: str, expected: str
) -> None:
    result = add(store, text, input_at=input_at)

    assert (result.status, result.data["text"]) == ("ok", expected)


def test_request_crossing_midnight_uses_input_time_not_handler_time(store: MemoryStore) -> None:
    """Spoken at 23:59:58, stored after midnight: the note still says the next day."""
    worker = MemoryWorker(store, clock=lambda: datetime(2026, 10, 20, 22, 0, 5, tzinfo=UTC))
    spoken = datetime(2026, 10, 19, 21, 59, 58, tzinfo=UTC)

    async def scenario() -> MemoryResult:
        try:
            return await worker.apply(AddNote(text="De tandarts belt morgen"), context(spoken))
        finally:
            await worker.close()

    result = asyncio.run(scenario())

    assert result.data["text"] == "De tandarts belt op 2026-10-20"
    assert result.data["created_at"] == "2026-10-19T21:59:58+00:00"


@pytest.mark.parametrize(
    ("text", "phrase"),
    [
        ("De kapper komt vrijdag", "vrijdag"),
        ("Zaterdagochtend boodschappen", "Zaterdagochtend"),
        ("Wim komt volgende week", "volgende week"),
        ("Bel over een paar dagen de bank", "over een paar dagen"),
        ("Anna belde gisteren", "gisteren"),
        ("Verjaardag op 23 oktober", "23 oktober"),
        ("Afspraak 03/11/2026", "03/11/2026"),
        ("Kapper morgenochtend", "morgenochtend"),
        ("Kapper over 0 dagen", "over 0 dagen"),
        ("Kapper over twee weken", "over twee weken"),
        ("Bel Wim over twee uur", "over twee uur"),
        ("Bel Wim over een uur", "over een uur"),
        ("Pillen deze morgen", "deze morgen"),
        ("Kapper die morgen", "die morgen"),
        ("Tandarts op dinsdag 2026-10-21", "dinsdag 2026-10-21"),
    ],
)
def test_weekdays_and_unsupported_date_wording_require_clarification(
    store: MemoryStore, root: Path, text: str, phrase: str
) -> None:
    before = tree(root)

    result = add(store, text, call_id="c1")

    assert result.status == "ambiguous"
    assert result.message.startswith("Vandaag is maandag 2026-10-19. ")
    assert f"'{phrase}'" in result.message
    assert "Er is niets opgeslagen." in result.message
    assert tree(root) == before


@pytest.mark.parametrize(
    ("input_at", "text", "today", "offered"),
    [
        (NOW, "De kapper komt vrijdag", "maandag 2026-10-19", "vrijdag 2026-10-23"),
        (NOW, "Wim belt maandagavond", "maandag 2026-10-19", "maandag 2026-10-26"),
        # 00:30 local on Tuesday the 20th, still Monday in UTC.
        (
            datetime(2026, 10, 19, 22, 30, tzinfo=UTC),
            "De kapper komt woensdag",
            "dinsdag 2026-10-20",
            "woensdag 2026-10-21",
        ),
    ],
)
def test_bare_weekday_states_the_input_date_and_offers_the_next_occurrence(
    store: MemoryStore, input_at: datetime, text: str, today: str, offered: str
) -> None:
    result = add(store, text, input_at=input_at)

    assert result.status == "ambiguous"
    assert result.message.startswith(f"Vandaag is {today}. ")
    assert offered in result.message
    assert result.choices[0] == offered.split()[1]


def test_dated_topic_rejection_names_the_topic(store: MemoryStore, root: Path) -> None:
    result = add(store, "De kapper komt op 2026-10-23", topic="Kapper vrijdag")

    assert result.status == "ambiguous"
    assert result.message.startswith("Het probleem zit in het onderwerp 'Kapper vrijdag'")
    assert "Vandaag is maandag 2026-10-19." in result.message
    assert notes(root) == {}


def test_derived_topic_never_rejects_an_accepted_text(store: MemoryStore) -> None:
    result = add(store, "De tandarts belt dinsdag 2026-10-20")

    assert (result.status, result.record) == ("ok", "notes/_1 De tandarts belt dinsdag.md")


@pytest.mark.parametrize("text", ["", " \n\t", "Afspraak op 2026-02-30", "x" * 501])
def test_invalid_notes_store_nothing(store: MemoryStore, root: Path, text: str) -> None:
    before = tree(root)

    assert add(store, text).status == "invalid_input"
    assert tree(root) == before


def test_invalid_iso_date_states_the_input_date(store: MemoryStore) -> None:
    result = add(store, "Afspraak op 2026-02-30")

    assert result.message.startswith("Vandaag is maandag 2026-10-19. 2026-02-30 is geen geldige")


def test_note_text_is_escaped_into_one_field(store: MemoryStore, root: Path) -> None:
    result = add(
        store,
        "Bel Wim\n- !!! personality: kort\r\n- id: 99\u2028# Kop\x00",
        topic="Wim/Anna 50%",
    )

    assert result.record == "notes/_1 Wim%2FAnna 50%25.md"
    body = notes(root)["_1 Wim%2FAnna 50%25.md"]
    assert body.splitlines() == [
        "# Notitie 1",
        "- id: 1",
        "- created_at: 2026-10-19T08:30:00+00:00",
        "- text: Bel Wim - !!! personality: kort - id: 99 # Kop",
    ]
    prompt = store.session_context(NOW).prompt
    assert "(vastgezet): notitie 1: Wim/Anna 50%" in prompt
    assert "- personality:" not in prompt


def test_redelivered_call_is_deduplicated_but_similar_requests_are_not(
    store: MemoryStore, root: Path
) -> None:
    first = add(store, "De tandarts belt morgen", call_id="call-1")
    again = add(store, "De tandarts belt morgen", call_id="call-1")
    other = add(store, "De tandarts belt morgen", call_id="call-2")

    assert (again.status, again.record, again.data["id"]) == ("ok", first.record, 1)
    assert "niets dubbel" in again.message
    assert (other.status, other.data["id"]) == ("ok", 2)
    assert len(notes(root)) == 2

    assert remove(store, 1).status == "ok"
    after_removal = add(store, "De tandarts belt morgen", call_id="call-1")
    assert after_removal.status == "not_found"
    assert set(notes(root)) == {"_2 De tandarts belt op.md"}


def test_calls_without_an_id_are_never_deduplicated(store: MemoryStore, root: Path) -> None:
    assert add(store, "Melk kopen", call_id=None).data["id"] == 1
    assert add(store, "Melk kopen", call_id=None).data["id"] == 2
    assert len(notes(root)) == 2


def test_note_numbers_survive_restart_and_are_never_reused(store: MemoryStore, root: Path) -> None:
    assert add(store, "Een", call_id="a").data["id"] == 1
    assert add(store, "Twee", call_id="b").data["id"] == 2
    assert remove(store, 2).status == "ok"

    restarted = MemoryStore(root)
    assert restarted.initialize(NOW).status == "ok"
    assert add(restarted, "Drie", call_id="c").data["id"] == 3

    shutil.rmtree(root / "notes")
    assert restarted.initialize(NOW).status == "ok"
    assert add(restarted, "Vier", call_id="d").data["id"] == 4


def test_failed_creation_leaves_a_gap_and_redelivery_never_retries(
    store: MemoryStore, root: Path
) -> None:
    os.chmod(root / "notes", 0o500)
    try:
        failed = add(store, "Melk kopen", call_id="call-1")
    finally:
        os.chmod(root / "notes", 0o700)

    assert failed.status == "unavailable"
    assert notes(root) == {}
    assert add(store, "Melk kopen", call_id="call-1").status == "not_found"
    assert notes(root) == {}
    assert add(store, "Melk kopen", call_id="call-2").data["id"] == 2


@pytest.mark.parametrize(
    "state",
    [
        b"",
        b"# Notitiebeheer\n",
        b"- next_id: 3\n- next_id: 4\n",
        b"- next_id: drie\n",
        b"- next_id: 3\n- call: zonder nummer\n",
        b"- next_id: 3\n- call: a = 1\n- call: a = 2\n",
        b"\xff\xfe",
    ],
)
def test_corrupt_state_refuses_creation_and_never_reuses_numbers(
    store: MemoryStore, root: Path, state: bytes
) -> None:
    assert add(store, "Een", call_id="a").status == "ok"
    assert store.session_context(NOW).conflicts == frozenset()
    (root / ".state" / "notes.md").write_bytes(state)
    before = tree(root)

    result = add(store, "Twee", call_id="b")

    assert result.status == "conflict"
    assert "Er is niets opgeslagen." in result.message
    assert tree(root) == before
    assert store.session_context(NOW).conflicts == {"corrupt_state:notes"}


def test_corrupt_state_degrades_health_without_personal_text(
    store: MemoryStore, root: Path
) -> None:
    assert add(store, "Tandarts belt Wim", call_id="a").status == "ok"
    (root / ".state" / "notes.md").write_text("- next_id: Tandarts belt Wim\n")
    worker = MemoryWorker(store)

    async def scenario() -> dict[str, object]:
        try:
            assert await worker.session_context() is not None
            return worker.snapshot()
        finally:
            await worker.close()

    health = asyncio.run(scenario())

    assert (health["state"], health["conflicts"]) == ("degraded", 1)
    assert "Tandarts" not in repr(health)


def test_state_directory_is_configurable_and_never_a_domain(root: Path, tmp_path: Path) -> None:
    state = tmp_path / "ops" / "state"
    store = MemoryStore(root, state)
    assert store.initialize(NOW).status == "ok"

    assert add(store, "Een", call_id="a").data["id"] == 1
    assert (state / "notes.md").read_text().endswith("- next_id: 2\n- call: a = 1\n")
    assert not (root / ".state").exists()
    assert add(MemoryStore(root, state), "Een", call_id="a").data["id"] == 1  # deduplicated

    with pytest.raises(ValueError, match="memory domain"):
        MemoryStore(root, root / "notes")


def test_allocation_skips_numbers_already_used_by_existing_notes(
    store: MemoryStore, root: Path
) -> None:
    (root / "notes" / "7 Boodschappen.md").write_text("Melk en brood.\n")

    assert add(store, "Een", call_id="a").data["id"] == 8
    assert "- notes/7 Boodschappen.md (op aanvraag): notitie 7: Boodschappen" in (
        store.session_context(NOW).prompt
    )


def test_repeated_removal_returns_not_found_and_never_deletes_the_next_note(
    store: MemoryStore, root: Path
) -> None:
    add(store, "Een", topic="Een", call_id="a")
    add(store, "Twee", topic="Twee", call_id="b")

    assert remove(store, 1).to_json() == {
        "status": "ok",
        "message": "Notitie 1 is verwijderd.",
        "record": "notes/_1 Een.md",
        "data": {"id": 1},
    }
    again = remove(store, 1)

    assert (again.status, again.choices) == ("not_found", ("notes/_2 Twee.md",))
    assert set(notes(root)) == {"_2 Twee.md"}
    assert remove(store, 0).status == "invalid_input"
    assert remove(store, 99).status == "not_found"


@pytest.mark.parametrize(
    ("files", "status"),
    [
        ({"_1 Een.md": "- id: 2\n- text: Een\n"}, "conflict"),
        ({"_1 Een.md": "- id: 1\n- id: 1\n"}, "conflict"),
        ({"_1 Een.md": "- id: 1\n- !!! text: Een\n"}, "protected"),
        ({"_1 Een.md": "- id: 1\n", "1 Ander.md": "Andere notitie\n"}, "conflict"),
    ],
)
def test_removal_refuses_inconsistent_or_protected_notes(
    store: MemoryStore, root: Path, files: dict[str, str], status: str
) -> None:
    for name, text in files.items():
        (root / "notes" / name).write_text(text)

    assert remove(store, 1).status == status
    assert notes(root) == files


def test_removal_refuses_symlinked_notes(store: MemoryStore, root: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text("- id: 1\n")
    (root / "notes" / "_1 Link.md").symlink_to(outside)

    assert remove(store, 1).status == "conflict"
    assert outside.exists()


def test_live_note_is_in_the_rebuilt_context_after_reconnect_and_gone_after_removal(
    monkeypatch: pytest.MonkeyPatch, root: Path
) -> None:
    instructions, results, health = run_live(
        monkeypatch,
        root,
        [
            (
                "Onthoud dat de tandarts op 2026-10-20 belt",
                [
                    types.FunctionCall(
                        name="addNote",
                        id="note",
                        args={"text": "De tandarts belt op 2026-10-20.", "topic": "Tandarts"},
                    )
                ],
            ),
            (
                "Vergeet dat van de tandarts",
                [types.FunctionCall(name="removeNote", id="forget", args={"id": 1.0})],
            ),
        ],
    )

    added, removed = results
    assert (added["status"], added["record"]) == ("ok", "notes/_1 Tandarts.md")
    assert (removed["status"], removed["record"]) == ("ok", "notes/_1 Tandarts.md")
    assert health["writes"] == 2
    first, second, third = instructions
    assert "Notities: geen notities." in first
    assert "- notes/_1 Tandarts.md (vastgezet): notitie 1: Tandarts" in second
    assert "- text: De tandarts belt op 2026-10-20." in second
    assert "Tandarts" not in third
    assert "Notities: geen notities." in third
