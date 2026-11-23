import asyncio
import hashlib
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from jaapje.memory import MemoryStore, MemoryWorker
from jaapje.memory._habits import Evidence, HabitLine, HabitMetadata, parse_topic, usable
from jaapje.tools import create_registry, declarations

NOW = datetime(2026, 10, 19, 8, 30, tzinfo=UTC)
HABIT_HEADINGS = {
    "kranten": "Kranten",
    "boeken": "Boeken",
    "radio": "Radio",
    "telefoon": "Telefoon",
    "dagritme": "Dagritme",
    "bediening": "Bediening",
}
METADATA = "<!-- habit:id=h17; key=newspaper.morning; dates=2026-10-18,2026-10-01; state=active -->"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "memory"


@pytest.fixture
def store(root: Path) -> MemoryStore:
    store = MemoryStore(root)
    assert store.initialize(NOW).status == "ok"
    return store


def line(text: str) -> HabitLine:
    (parsed,) = parse_topic(text)
    return parsed


def prose(parsed: HabitLine) -> str:
    return parsed.raw[parsed.prefix.text : parsed.text_end - parsed.start]


STRUCTURES = ["", "  ", "- ", "* ", "+ ", "1. ", "12. ", "# ", "## ", "### ", "> ", "\t- "]
NESTED = ["> - ", "> > ", "> 1. ", "  > * ", "- > + "]


@pytest.mark.parametrize("structure", STRUCTURES + NESTED)
@pytest.mark.parametrize(
    ("marker", "expected"), [("!!!", "authoritative"), ("xxx", "rejected"), ("XXX", "rejected")]
)
def test_marker_after_any_whitespace_and_structural_tokens(
    structure: str, marker: str, expected: str
) -> None:
    text = f"{structure}{marker} Leest Trouw."

    parsed = line(text)

    assert parsed.marker == expected
    assert prose(parsed) == "Leest Trouw."
    assert text[parsed.prefix.body : parsed.prefix.text] == f"{marker} "
    # Removing the marker span restores the unmarked line (the admin "restore").
    restored = text[: parsed.prefix.body] + text[parsed.prefix.text :]
    assert restored == f"{structure}Leest Trouw."
    assert line(restored).marker is None


@pytest.mark.parametrize(
    "text",
    [
        "- Leest Trouw.",
        "- Leest !!! Trouw.",
        "- xxxl formaat",
        "-!!! geen opsomming",
        "#!!! geen kop",
        "- Leest Trouw. xxx",
    ],
)
def test_text_without_a_leading_marker_is_unmarked(text: str) -> None:
    assert line(text).marker is None


@pytest.mark.parametrize(
    "text", ["- !!! xxx Leest NRC.", "- xxx !!! Leest NRC.", "> - !!!xxx Leest NRC."]
)
def test_rejection_wins_over_authority(text: str) -> None:
    parsed = line(text)

    assert parsed.marker == "rejected"
    assert not parsed.live


@pytest.mark.parametrize("structure", ["- ", "> - ", "1. ", "  * "])
@pytest.mark.parametrize("sigils", ["???", "~~~", "??? ~~~", "~~~???", "!!! ???", "~~~ !!!"])
def test_review_sigils_combine_in_any_order_and_hide_the_line(structure: str, sigils: str) -> None:
    text = (
        f"{structure}{sigils} Leest Trouw. "
        "<!-- habit:id=h1; key=n; dates=2026-10-01; state=active -->"
    )

    parsed = line(text)

    assert prose(parsed) == "Leest Trouw."
    assert parsed.prefix.proposal == ("???" in sigils)
    assert parsed.prefix.tentative == ("~~~" in sigils)
    assert parsed.marker == ("authoritative" if "!!!" in sigils else None)
    assert parsed.metadata is not None
    assert not parsed.live  # hidden even next to !!!
    assert usable(text) == ""


@pytest.mark.parametrize(
    "text", ["- xxx ??? Leest NRC.", "- ~~~ xxx Leest NRC.", "- ??? !!! XXX ~~~ Leest NRC."]
)
def test_rejection_beats_every_sigil(text: str) -> None:
    parsed = line(text)

    assert parsed.marker == "rejected"
    assert prose(parsed) == "Leest NRC."
    assert not parsed.live


@pytest.mark.parametrize("text", ["- Leest ??? Trouw.", "- Wat??? Niets.", "-~~~ geen opsomming"])
def test_sigils_count_only_at_the_line_start(text: str) -> None:
    parsed = line(text)

    assert not parsed.prefix.markers
    assert parsed.live


def test_evidence_suffix_and_metadata_are_parsed() -> None:
    text = (
        f"- Leest 's ochtends de krant. _(2x, laatst 2026-10-18)_ {METADATA[:-4]}; Events=e1,e9 -->"
    )

    parsed = line(text)

    assert prose(parsed) == "Leest 's ochtends de krant."
    assert parsed.suffix == Evidence(2, date(2026, 10, 18))
    assert parsed.metadata == HabitMetadata(
        habit_id="h17",
        key="newspaper.morning",
        dates=(date(2026, 10, 1), date(2026, 10, 18)),
        extra=(("events", "e1,e9"),),
    )
    assert parsed.state == "active"
    assert parsed.live


@pytest.mark.parametrize(
    "suffix",
    [
        "",
        "_(0x, laatst 2026-10-18)_",
        "_(3x, laatst 2026-02-30)_",
        "_(3x, laatst gisteren)_",
        "_(3x, laatst 20261018)_",
        "(3x, laatst 2026-10-18)",
    ],
)
def test_missing_or_malformed_suffix_degrades_to_count_one_date_unknown(suffix: str) -> None:
    text = f"- Luistert 's avonds naar de radio. {suffix}".rstrip()

    parsed = line(text)

    assert parsed.suffix is None
    assert prose(parsed) == text.removeprefix("- ")
    assert parsed.live


@pytest.mark.parametrize(
    "fields",
    [
        "key=a; dates=2026-10-01; state=active",
        "id=h1; key=a; state=active",
        "id=h1; key=a; dates=2026-02-30; state=active",
        "id=h1; key=a; dates=2026-10-01,2026-10-01; state=active",
        "id=h1; key=a; dates=; state=active",
        "id=h1; id=h2; key=a; dates=2026-10-01; state=active",
        "id=H 1; key=a; dates=2026-10-01; state=active",
        "id=h1; key=a; dates=2026-10-01; state=active; geen paar",
    ],
)
def test_malformed_metadata_preserves_prose_and_readable_evidence(fields: str) -> None:
    text = f"- Belt zondags met Wim. _(4x, laatst 2026-10-12)_ <!-- habit:{fields} -->"

    parsed = line(text)

    assert parsed.metadata is None
    assert parsed.has_comment
    assert prose(parsed) == "Belt zondags met Wim."
    assert parsed.suffix == Evidence(4, date(2026, 10, 12))
    assert parsed.live


@pytest.mark.parametrize(
    ("state", "live"),
    [
        ("state=active", True),
        ("State = active", True),
        ("state=pending", False),
        ("STATE=pending", False),
        ("state=superseded", False),
        ("state=Active", False),
        ("state=", False),
        ("state=pending; state=active", False),
        ("", False),
    ],
)
def test_only_active_states_are_live_even_with_otherwise_malformed_metadata(
    state: str, live: bool
) -> None:
    valid = line(f"- Tekst <!-- habit:id=h1; key=a; dates=2026-10-01; {state} -->")
    broken = line(f"- Tekst <!-- habit:id=h1; key=a; dates=2026-13-01; {state} -->")
    trailing = line(f"- Tekst <!-- habit:id=h1; key=a; dates=2026-10-01; {state} --> klopt dit?")
    unclosed = line(f"- Tekst <!-- habit:id=h1; key=a; dates=2026-10-01; {state}")

    assert valid.live is broken.live is trailing.live is unclosed.live is live
    assert broken.metadata is trailing.metadata is unclosed.metadata is None


@pytest.mark.parametrize("state", ["pending", "superseded", "bezig"])
def test_authority_outranks_state_and_rejection_outranks_both(state: str) -> None:
    comment = f"<!-- habit:id=h3; key=nap; dates=2026-10-01; state={state} -->"

    assert line(f"- !!! Doet een middagdutje. {comment}").live
    assert not line(f"- xxx !!! Doet een middagdutje. {comment}").live


def test_spans_address_exact_bytes_across_crlf_and_non_ascii() -> None:
    text = (
        "# Bediening\r\n"
        "- Zegt \u201cvolgende\u201d i.p.v. knoppen. _(3x, laatst 2026-10-01)_ " + METADATA + "\r\n"
        "> - !!! Café-stem: altijd langzaam.\r\n"
    )

    lines = parse_topic(text)

    assert [text[item.start : item.end] for item in lines] == [item.raw for item in lines]
    assert len(lines) == 4
    habit = lines[1]
    text_start = habit.start + habit.prefix.text
    rewritten = text[:text_start] + "Zegt \u201cverder\u201d." + text[habit.text_end :]
    assert rewritten.encode() == text.encode().replace(
        "Zegt \u201cvolgende\u201d i.p.v. knoppen.".encode(), "Zegt \u201cverder\u201d.".encode()
    )
    assert parse_topic(rewritten)[1].metadata == habit.metadata
    assert text[habit.comment_start : habit.comment_end] == " " + METADATA
    assert habit.comment_end == habit.end


def test_usable_keeps_only_live_lines_without_habit_comments() -> None:
    text = (
        "# Kranten\n"
        "\n"
        f"- Leest Trouw. _(8x, laatst 2026-07-30)_ {METADATA}\n"
        "- Leest NRC. <!-- habit:id=h18; key=n; dates=2026-10-01; state=pending -->\n"
        "- Leest AD. <!-- habit:id=h9; key=n; dates=2026-01-01; state=superseded -->\n"
        "- Leest het NRC-katern. <!-- habit:id=h19; key=n; state=pending --> klopt dit?\n"
        "- xxx Leest De Telegraaf.\n"
        "> - !!! xxx Leest Het Parool.\n"
        "- !!! Nooit de sportbijlage voorlezen.\n"
        "- !!! Leest de Volkskrant. <!-- habit:id=h20; key=v; dates=2026-10-01; state=pending -->\n"
        "- Leest de puzzel. <!-- habit:kapot -->\n"
        "- Leest het weerbericht. <!-- habit:id=h21; state=active --> (zegt Wim)\n"
    )

    assert usable(text) == (
        "# Kranten\n"
        "\n"
        "- Leest Trouw. _(8x, laatst 2026-07-30)_\n"
        "- !!! Nooit de sportbijlage voorlezen.\n"
        "- !!! Leest de Volkskrant.\n"
        "- Leest het weerbericht. (zegt Wim)\n"
    )


def test_six_habit_topics_created_with_headings_and_routine_and_operation_pinned(
    store: MemoryStore, root: Path
) -> None:
    del store
    files = sorted(path.name for path in (root / "habits").iterdir())

    assert files == [
        "_bediening.md",
        "_dagritme.md",
        "boeken.md",
        "kranten.md",
        "radio.md",
        "telefoon.md",
    ]
    for name in files:
        assert (root / "habits" / name).read_text() == (
            f"# {HABIT_HEADINGS[name.removeprefix('_').removesuffix('.md')]}\n"
        )


def test_deleted_habit_topic_is_recreated_empty_reusing_the_existing_pin_variant(
    store: MemoryStore, root: Path
) -> None:
    (root / "habits" / "_dagritme.md").unlink()
    (root / "habits" / "kranten.md").rename(root / "habits" / "_kranten.md")
    (root / "habits" / "_kranten.md").write_text("# Kranten\n- Leest Trouw.\n")

    assert store.initialize(NOW).status == "ok"

    assert (root / "habits" / "_dagritme.md").read_text() == "# Dagritme\n"
    assert (root / "habits" / "_kranten.md").read_text() == "# Kranten\n- Leest Trouw.\n"
    assert not (root / "habits" / "kranten.md").exists()


def test_both_pin_variants_of_a_habit_topic_are_a_conflict_never_merged(
    store: MemoryStore, root: Path
) -> None:
    (root / "habits" / "dagritme.md").write_text("# Dagritme\n- Slaapt na de lunch.\n")

    result = store.initialize(NOW)
    context = store.session_context(NOW)

    assert (result.status, result.choices) == ("conflict", ("habits/dagritme",))
    assert "split_topic:habits/dagritme" in context.conflicts
    assert (root / "habits" / "_dagritme.md").read_text() == "# Dagritme\n"
    assert (root / "habits" / "dagritme.md").read_text() == "# Dagritme\n- Slaapt na de lunch.\n"


def test_session_context_shows_caregiver_habits_but_not_rejected_or_pending_lines(
    store: MemoryStore, root: Path
) -> None:
    raw = (
        b"# Dagritme\n"
        b"- Drinkt om tien uur koffie.\n"
        b"- xxx Gaat om negen uur slapen.\n"
        b"> - !!! Wil na het ontbijt geen nieuws.\n"
        b"- Doet een middagdutje. _(2x, laatst 2026-10-12)_ "
        b"<!-- habit:id=h3; key=nap.late; dates=2026-10-11,2026-10-12; state=pending -->\n"
        b"- ??? Slikt 's ochtends pillen. _(1x, laatst 2026-10-12)_ "
        b"<!-- habit:id=h4; key=health.pills; dates=2026-10-12; state=active -->\n"
        b"- ~~~ !!! Wandelt na de lunch.\n"
    )
    (root / "habits" / "_dagritme.md").write_bytes(raw)

    prompt = store.session_context(NOW).prompt

    assert "### habits/_dagritme.md\n\n# Dagritme\n- Drinkt om tien uur koffie.\n" in prompt
    assert "> - !!! Wil na het ontbijt geen nieuws." in prompt
    for hidden in ("negen uur slapen", "middagdutje", "pillen", "Wandelt", "habit:id"):
        assert hidden not in prompt
    assert (root / "habits" / "_dagritme.md").read_bytes() == raw


def test_unpinned_habit_topic_is_indexed_not_seeded_and_read_memory_filters_it(
    store: MemoryStore, root: Path
) -> None:
    raw = (
        "# Radio\n"
        f"- Luistert 's avonds naar Radio 1. _(5x, laatst 2026-10-17)_ {METADATA}\n"
        "- xxx Luistert naar Radio 538.\n"
        "- ??? ~~~ Luistert naar BNR. "
        "<!-- habit:id=h6; key=r.bnr; dates=2026-10-01; state=active -->\n"
        "- Luistert naar Radio 4. <!-- habit:id=h5; key=r; dates=2026-09-01; state=superseded -->\n"
    ).encode()
    (root / "habits" / "radio.md").write_bytes(raw)

    prompt = store.session_context(NOW).prompt
    result = store.read("habits/radio.md")

    assert "- habits/radio.md (op aanvraag)" in prompt
    assert "Radio 1" not in prompt
    assert result.status == "ok"
    assert result.data == {
        "text": "# Radio\n- Luistert 's avonds naar Radio 1. _(5x, laatst 2026-10-17)_\n"
    }
    assert result.revision == "sha256:" + hashlib.sha256(raw).hexdigest()
    assert (root / "habits" / "radio.md").read_bytes() == raw


def test_no_live_tool_writes_habits(store: MemoryStore) -> None:
    declared = [
        function.name or ""
        for tool in declarations()
        for function in tool.function_declarations or []
    ]

    async def scenario() -> None:
        worker = MemoryWorker(store)
        try:
            registry = create_registry(worker)
            assert registry.get("recordHabit") is None
            assert all(registry.get(name) is not None for name in declared)
        finally:
            await worker.close()

    asyncio.run(scenario())
    assert "readMemory" in declared
    assert not [name for name in declared if "habit" in name.casefold()]
