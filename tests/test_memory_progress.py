import functools
import math
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
import test_memory
from google.genai import types
from test_agent import SimulatedPortAudio, make_agent

from jaapje.agent import JaapjeAgent
from jaapje.memory import (
    MemoryStore,
    MemoryWorker,
    SetNewspaperProgress,
    UpdateBookProgress,
)
from jaapje.provenance import CallContext
from jaapje.transcript import ConversationTranscript

NOW = datetime(2026, 10, 19, 8, 30, tzinfo=UTC)
HEMEL = "De ontdekking van de hemel_Harry Mulisch.md"


def at(moment: datetime) -> CallContext:
    return CallContext(
        input_at=moment,
        run_id="run",
        session_id="session",
        turn_id="turn",
        call_id="call",
        actor="agent",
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


def book(
    store: MemoryStore,
    title: str = "De ontdekking van de hemel",
    author: str = "Harry Mulisch",
    chapter: float = 3,
    position: float = 125,
    moment: datetime = NOW,
):
    command = UpdateBookProgress(book=title, author=author, chapter=chapter, position=position)
    return store.apply(command, at(moment))


def paper(store: MemoryStore, source: str, day: str, article: str, moment: datetime = NOW):
    command = SetNewspaperProgress(source=source, date=day, article_id=article)
    return store.apply(command, at(moment))


def progress(store: MemoryStore, now: datetime = NOW) -> str:
    prompt = store.session_context(now).prompt
    return prompt[prompt.index("## Huidige voortgang") :]


@pytest.mark.parametrize(
    ("title", "author", "chapter", "position"),
    [
        ("", "Harry Mulisch", 1, 0),
        ("   ", "Harry Mulisch", 1, 0),
        ("..", "Harry Mulisch", 1, 0),
        ("Boek/Deel 2", "Harry Mulisch", 1, 0),
        ("Boek", "Harry\nMulisch", 1, 0),
        ("Boek\x00", "Harry Mulisch", 1, 0),
        ("Boek" * 70, "Harry Mulisch", 1, 0),
        ("Boek", "Harry Mulisch", 0, 0),
        ("Boek", "Harry Mulisch", -2, 0),
        ("Boek", "Harry Mulisch", 1.5, 0),
        ("Boek", "Harry Mulisch", math.nan, 0),
        ("Boek", "Harry Mulisch", True, 0),
        ("Boek", "Harry Mulisch", 1, -0.5),
        ("Boek", "Harry Mulisch", 1, math.inf),
        ("Boek", "Harry Mulisch", 1, math.nan),
        ("Boek", "Harry Mulisch", 1, False),
    ],
)
def test_book_progress_validation_rejects_without_writing(
    store: MemoryStore, root: Path, title: str, author: str, chapter: float, position: float
) -> None:
    before = tree(root)

    result = book(store, title, author, chapter, position)

    assert result.status == "invalid_input"
    assert "niets opgeslagen" in result.message
    assert tree(root) == before


@pytest.mark.parametrize(
    ("source", "day", "article"),
    [
        ("NOS", "2026-10-19", "a1"),
        ("De Telegraaf", "2026-10-19", "a1"),
        ("Trouw", "2026-02-30", "a1"),
        ("Trouw", "20261019", "a1"),
        ("Trouw", "19-10-2026", "a1"),
        ("Trouw", "2026-W43-1", "a1"),
        ("Trouw", "2026-10-20", "a1"),
        ("Trouw", "2026-10-12", "a1"),
        ("Trouw", "2026-10-19", ""),
        ("Trouw", "2026-10-19", "  "),
        ("Trouw", "2026-10-19", "a1\n- article: a2"),
        ("Trouw", "2026-10-19", "a" * 257),
    ],
)
def test_newspaper_progress_validation_rejects_without_writing(
    store: MemoryStore, root: Path, source: str, day: str, article: str
) -> None:
    before = tree(root)

    result = paper(store, source, day, article)

    assert result.status == "invalid_input"
    assert tree(root) == before


def test_book_record_is_created_then_resolved_by_title_and_author(
    store: MemoryStore, root: Path
) -> None:
    created = book(store)
    later = datetime(2026, 10, 19, 19, 5, 30, tzinfo=UTC)
    rewound = book(store, "de ontdekking van de  HEMEL", "harry mulisch", 2, 17.25, later)

    assert (created.status, created.record) == ("ok", f"books/{HEMEL}")
    assert os.listdir(root / "books") == [HEMEL]
    assert (rewound.status, rewound.record) == ("ok", f"books/{HEMEL}")
    assert rewound.data == {
        "book": "De ontdekking van de hemel",
        "author": "Harry Mulisch",
        "chapter": 2,
        "position_seconds": 17.25,
        "last_played_at": "2026-10-19T19:05:30+00:00",
    }
    assert (root / "books" / HEMEL).read_text() == (
        "# De ontdekking van de hemel\n"
        "- title: De ontdekking van de hemel\n"
        "- author: Harry Mulisch\n"
        "- chapter: 2\n"
        "- position_seconds: 17.25\n"
        "- last_played_at: 2026-10-19T19:05:30+00:00\n"
    )


def test_other_editions_are_separate_books_never_guessed(store: MemoryStore, root: Path) -> None:
    assert book(store).status == "ok"
    assert book(store, "De ontdekking van de hemel (verkort)").status == "ok"
    assert book(store, author="H. Mulisch").status == "ok"

    assert sorted(os.listdir(root / "books")) == [
        "De ontdekking van de hemel (verkort)_Harry Mulisch.md",
        "De ontdekking van de hemel_H. Mulisch.md",
        HEMEL,
    ]


def test_reserved_filename_characters_round_trip_into_the_index(
    store: MemoryStore, root: Path
) -> None:
    first = book(store, "100% _Echt_", "#Anoniem")
    again = book(store, "100% _echt_", "#anoniem", 4, 0)

    assert first.record == again.record == "books/100%25 %5FEcht%5F_%23Anoniem.md"
    assert os.listdir(root / "books") == ["100%25 %5FEcht%5F_%23Anoniem.md"]
    assert '(op aanvraag): "100% _Echt_" van #Anoniem' in store.session_context(NOW).prompt


@pytest.mark.parametrize(
    ("name", "title", "author"),
    [
        ("100% Liefde_Jan Jansen.md", "100% Liefde", "Jan Jansen"),
        ("Foo%20Bar_Jan Jansen.md", "Foo%20Bar", "Jan Jansen"),
        ("Het %5fboek_%2eJan.md", "Het _boek", ".Jan"),
    ],
)
def test_caregiver_named_records_are_updated_in_place_not_duplicated(
    store: MemoryStore, root: Path, name: str, title: str, author: str
) -> None:
    (root / "books" / name).write_text(f"# {title}\n")

    result = book(store, title, author, 2, 30)

    assert (result.status, result.record) == ("ok", f"books/{name}")
    assert os.listdir(root / "books") == [name]
    assert "- chapter: 2\n" in (root / "books" / name).read_text()


def test_existing_record_keeps_pin_and_prose_and_changes_only_owned_values(
    store: MemoryStore, root: Path
) -> None:
    path = root / "books" / f"_{HEMEL}"
    original = (
        "# De ontdekking van de hemel\r\nVoorgelezen door Jan.\r\n"
        "- chapter:   3\r\n<!-- notitie -->\r\n- position_seconds: 125"
    )
    path.write_bytes(original.encode())

    result = book(store, chapter=3, position=90)

    assert result.record == f"books/_{HEMEL}"
    assert os.listdir(root / "books") == [f"_{HEMEL}"]
    assert (
        path.read_bytes()
        == (
            original.replace("125", "90") + "\r\n- last_played_at: 2026-10-19T08:30:00+00:00\r\n"
        ).encode()
    )


@pytest.mark.parametrize(
    ("files", "status"),
    [
        ({f"_{HEMEL}": "# x\n", HEMEL: "# x\n"}, "conflict"),
        ({HEMEL: "# x\n- title: Het stenen bruidsbed\n"}, "conflict"),
        ({HEMEL: "# x\n- chapter: 3\n- chapter: 4\n"}, "conflict"),
        ({HEMEL: "# x\n- chapter: drie\n"}, "conflict"),
        ({HEMEL: "# x\n- last_played_at: gisteren\n"}, "conflict"),
        ({HEMEL: "# x\n- !!! chapter: 1\n"}, "protected"),
        ({HEMEL: "# x\n- xxx chapter: 3\n"}, "protected"),
    ],
)
def test_inconsistent_or_marked_book_records_are_never_overwritten(
    store: MemoryStore, root: Path, files: dict[str, str], status: str
) -> None:
    for name, text in files.items():
        (root / "books" / name).write_text(text)
    before = tree(root)

    assert book(store).status == status
    assert tree(root) == before


def test_article_marking_is_idempotent_and_papers_stay_distinct(
    store: MemoryStore, root: Path
) -> None:
    first = paper(store, "trouw", "2026-10-19", "art-1")
    data = (root / "newspapers.md").read_bytes()
    repeated = paper(store, "Trouw", "2026-10-19", "art-1")

    assert (first.status, first.record) == ("ok", "newspapers.md")
    assert first.data["source"] == "Trouw"
    assert (repeated.status, repeated.revision) == ("ok", first.revision)
    assert "stond al" in repeated.message
    assert (root / "newspapers.md").read_bytes() == data

    assert paper(store, "NRC", "2026-10-19", "art-1").status == "ok"
    assert paper(store, "Trouw", "2026-10-18", "art-1").status == "ok"
    assert paper(store, "Trouw", "2026-10-19", "art-2").status == "ok"
    text = (root / "newspapers.md").read_text()
    assert text.endswith(
        "## Trouw 2026-10-19\n- article: art-1\n- article: art-2\n\n"
        "## NRC 2026-10-19\n- article: art-1\n\n"
        "## Trouw 2026-10-18\n- article: art-1\n"
    )
    summary = progress(store)
    assert "Trouw 2026-10-19: 2 artikel(en) gelezen, ID's: art-1, art-2." in summary
    assert "NRC 2026-10-19: 1 artikel(en) gelezen, ID's: art-1." in summary
    assert "2026-10-18" not in summary


@pytest.mark.parametrize(
    ("moment", "pruned", "kept"),
    [
        # Autumn: 00:30 CET on 1 November is still 31 October in UTC.
        (datetime(2026, 10, 31, 23, 30, tzinfo=UTC), "2026-10-25", "2026-10-26"),
        # The same local day at 23:30 CET.
        (datetime(2026, 11, 1, 22, 30, tzinfo=UTC), "2026-10-25", "2026-10-26"),
        # Spring: 00:30 CEST on 4 April is still 3 April in UTC.
        (datetime(2027, 4, 3, 22, 30, tzinfo=UTC), "2027-03-28", "2027-03-29"),
    ],
)
def test_editions_outside_seven_local_calendar_days_are_pruned_on_write(
    store: MemoryStore, root: Path, moment: datetime, pruned: str, kept: str
) -> None:
    (root / "newspapers.md").write_text(
        f"# Kranten\n\nMijn eigen uitleg.\n\n## Trouw {pruned}\n- article: oud\nopmerking\n\n"
        f"## NRC {kept}\n- article: net\n"
    )

    result = paper(store, "NRC", kept, "nieuw", moment)

    assert (result.status, result.data["pruned_editions"]) == ("ok", 1)
    assert (root / "newspapers.md").read_text() == (
        f"# Kranten\n\nMijn eigen uitleg.\n\n## NRC {kept}\n- article: net\n- article: nieuw\n"
    )


def test_malformed_or_rejected_newspaper_state_is_not_overwritten(
    store: MemoryStore, root: Path
) -> None:
    path = root / "newspapers.md"
    for text, status in (
        ("# Kranten\n## Trouw 2026-10-19\n- article: a\n## Trouw 2026-10-19\n", "conflict"),
        ("# Kranten\n## Trouw 2026-02-30\n- article: a\n", "conflict"),
        ("# Kranten\n## Trouw 2026-10-19\n- xxx article: a1\n", "protected"),
    ):
        path.write_text(text)
        assert paper(store, "Trouw", "2026-10-19", "a1").status == status
        assert path.read_text() == text


def test_current_book_is_the_latest_played_and_ties_are_surfaced(
    store: MemoryStore, root: Path
) -> None:
    assert "Huidig boek: nog geen boek met opgeslagen voortgang." in progress(store)
    evening = datetime(2026, 10, 18, 18, 42, tzinfo=UTC)
    assert book(store, "Oud boek", "A", 9, 10, datetime(2026, 10, 1, tzinfo=UTC)).status == "ok"
    assert book(store, moment=evening).status == "ok"

    assert (
        f'- Huidig boek: "De ontdekking van de hemel" van Harry Mulisch (books/{HEMEL}): '
        "hoofdstuk 3, 125 seconden in het hoofdstuk, laatst gespeeld 2026-10-18 20:42."
    ) in progress(store)

    assert book(store, "Het stenen bruidsbed", "Harry Mulisch", 1, 0, evening).status == "ok"
    summary = progress(store)
    assert "Huidig boek onduidelijk" in summary
    assert '"De ontdekking van de hemel"' in summary
    assert '"Het stenen bruidsbed"' in summary
    assert "Oud boek" not in summary
    assert "kies niet zelf" in summary


def test_unreadable_progress_is_flagged_rather_than_silently_skipped(
    store: MemoryStore, root: Path
) -> None:
    assert book(store, "Oud boek", "A", 9, 10, datetime(2026, 10, 1, tzinfo=UTC)).status == "ok"
    (root / "books" / HEMEL).write_text("# x\n- last_played_at: gisteravond\n")
    (root / "newspapers.md").write_bytes(b"# Kranten\n\xff\n")

    context = store.session_context(NOW)
    summary = progress(store)

    assert '- Huidig boek: "Oud boek" van A' in summary
    assert f"De voortgang van books/{HEMEL} is onleesbaar" in summary
    assert "newspapers.md kon niet gelezen worden" in summary
    assert {"progress:books", "unreadable:newspapers.md"} <= context.conflicts


@pytest.mark.parametrize(
    "fields",
    [
        "- chapter: 3\n- chapter: 4\n",
        "- chapter: drie\n",
        "- position_seconds: -5\n",
        "- position_seconds: 1\n- position_seconds: 2\n",
    ],
)
def test_malformed_chapter_or_position_is_flagged_not_shown_as_unknown(
    store: MemoryStore, root: Path, fields: str
) -> None:
    (root / "books" / HEMEL).write_text(f"# x\n{fields}- last_played_at: {NOW.isoformat()}\n")

    context = store.session_context(NOW)

    assert "Huidig boek: nog geen boek met opgeslagen voortgang." in context.prompt
    assert f"De voortgang van books/{HEMEL} is onleesbaar" in context.prompt
    assert "hoofdstuk onbekend" not in context.prompt
    assert "positie onbekend" not in context.prompt
    assert "progress:books" in context.conflicts


def test_summaries_load_unpinned_progress_without_seeding_book_bodies(
    store: MemoryStore, root: Path
) -> None:
    assert book(store).status == "ok"
    path = root / "books" / HEMEL
    path.write_text(path.read_text() + "Geheime aantekening van de dochter.\n")
    assert paper(store, "Trouw", "2026-10-19", "a1").status == "ok"

    prompt = store.session_context(NOW).prompt

    assert f"- books/{HEMEL} (op aanvraag)" in prompt
    assert "Geheime aantekening" not in prompt
    assert "- title:" not in prompt
    assert "Huidig boek: " in prompt
    assert "Trouw 2026-10-19: 1 artikel(en) gelezen" in prompt
    tomorrow = datetime(2026, 10, 19, 22, 30, tzinfo=UTC)
    assert "Krant van vandaag (2026-10-20): nog geen artikelen gelezen." in progress(
        store, tomorrow
    )


def test_live_reconnect_context_shows_both_progress_updates(
    monkeypatch: pytest.MonkeyPatch, root: Path
) -> None:
    def fixed_agent(monkeypatch: pytest.MonkeyPatch, pa: SimulatedPortAudio) -> JaapjeAgent:
        agent = make_agent(monkeypatch, pa)
        agent.transcript = ConversationTranscript(None, clock=lambda: NOW)
        return agent

    monkeypatch.setattr(test_memory, "make_agent", fixed_agent)
    monkeypatch.setattr(
        test_memory, "MemoryWorker", functools.partial(MemoryWorker, clock=lambda: NOW)
    )

    instructions, results, health = test_memory.run_live(
        monkeypatch,
        root,
        [
            (
                "Ik ben bij hoofdstuk 3, ongeveer twee minuten erin, en lees het NRC-artikel",
                [
                    types.FunctionCall(
                        name="updateBookProgress",
                        id="book",
                        args={
                            "book": "De ontdekking van de hemel",
                            "author": "Harry Mulisch",
                            "chapter": 3,
                            "position": 125,
                        },
                    ),
                    types.FunctionCall(
                        name="setNewspaperProgress",
                        id="paper",
                        args={"source": "NRC", "date": "2026-10-19", "articleId": "nrc-42"},
                    ),
                ],
            )
        ],
    )

    assert [result["status"] for result in results] == ["ok", "ok"]
    assert health["writes"] == 2
    first, second = instructions
    assert "Huidig boek: nog geen boek met opgeslagen voortgang." in first
    assert "Krant van vandaag (2026-10-19): nog geen artikelen gelezen." in first
    assert (
        f'Huidig boek: "De ontdekking van de hemel" van Harry Mulisch (books/{HEMEL}): '
        "hoofdstuk 3, 125 seconden in het hoofdstuk, laatst gespeeld 2026-10-19 10:30."
    ) in second
    assert "NRC 2026-10-19: 1 artikel(en) gelezen, ID's: nrc-42." in second
