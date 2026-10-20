import asyncio
import errno
import os
from pathlib import Path

import pytest
from google.genai import types
from test_memory import CONTEXT, NOW, run_live, tree, write

from jaapje.memory import MemoryResult, MemoryStore, MemoryWorker, SetPersonFact

WILLEM = "people/_Willem Janssen_Wim_(zoon).md"
WILLEM_TEXT = (
    "# Willem Janssen\n- full_name: Willem Janssen\n- aliases: Wim\n- relationship: zoon\n"
)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "memory"


@pytest.fixture
def store(root: Path) -> MemoryStore:
    store = MemoryStore(root)
    assert store.initialize(NOW).status == "ok"
    return store


def fact(store: MemoryStore, name: str, attribute: str, value: str) -> MemoryResult:
    return store.apply(SetPersonFact(name=name, attribute=attribute, value=value), CONTEXT)


def people(root: Path) -> dict[str, str]:
    return {path.name: path.read_text() for path in sorted((root / "people").iterdir())}


@pytest.mark.parametrize("name", ["Willem Janssen", "willem  JANSSEN", "Wim", "wim", "zoon"])
def test_full_name_alias_and_relationship_update_the_same_pinned_record(
    store: MemoryStore, root: Path, name: str
) -> None:
    write(root / WILLEM, WILLEM_TEXT)

    result = fact(store, name, "phone", "06-12345678")

    assert (result.status, result.record) == ("ok", WILLEM)
    assert result.data == {
        "person": "Willem Janssen",
        "attribute": "phone",
        "value": "+31612345678",
    }
    assert people(root) == {Path(WILLEM).name: WILLEM_TEXT + "- phone: +31612345678\n"}


def test_index_shows_parsed_identity_but_keeps_facts_inside(store: MemoryStore, root: Path) -> None:
    write(
        root / "people" / "Pieter de Vries_Piet_(buurman).md", "# Pieter\n- phone: +31687654321\n"
    )
    write(root / "people" / "Jan%5FPiet 100%25_(huis%28arts%29).md", "# Jan\n")

    prompt = store.session_context(NOW).prompt

    assert (
        "- people/Pieter de Vries_Piet_(buurman).md (op aanvraag): Pieter de Vries; ook: Piet; "
        "relatie: buurman\n" in prompt
    )
    assert "(op aanvraag): Jan_Piet 100%; relatie: huis(arts)" in prompt
    assert "+31687654321" not in prompt
    assert fact(store, "Jan_Piet 100%", "note", "Komt op dinsdag").record == (
        "people/Jan%5FPiet 100%25_(huis%28arts%29).md"
    )
    assert fact(store, "huis(arts)", "note", "Belt terug").status == "ok"


@pytest.mark.parametrize(
    ("records", "name"),
    [
        (("Willem Janssen_Willem_(zoon).md", "Willem de Boer_Willem_(buurman).md"), "Willem"),
        (("Willem Janssen_Wim.md", "Willem Bakker_Wim.md"), "wim"),
        (("Willem Janssen_(zoon).md", "Karel Janssen_(zoon).md"), "zoon"),
        (("Willem Janssen_(zoon).md", "_Willem Janssen_(neef).md"), "Willem Janssen"),
    ],
)
def test_ambiguous_names_and_relationships_never_pick_or_mutate(
    store: MemoryStore, root: Path, records: tuple[str, ...], name: str
) -> None:
    write(root / "people" / "Karel Smit_(zoon van de buren).md", "# Karel\n")
    for record in records:
        write(root / "people" / record, f"# {record}\n")
    before = tree(root)

    result = fact(store, name, "phone", "+31612345678")

    assert result.status == "ambiguous"
    assert set(result.choices) == {f"people/{record}" for record in records}
    assert tree(root) == before
    chosen = fact(store, result.choices[0], "phone", "+31612345678")
    assert (chosen.status, chosen.record) == ("ok", result.choices[0])


def test_only_an_unambiguous_new_full_name_creates_an_unpinned_person(
    store: MemoryStore, root: Path
) -> None:
    before = tree(root)
    for name in (
        "Wim",
        "zoon",
        "mijn zoon",
        "de buurman",
        "Willem Janssen (zoon)",
        "Jan/Piet Smit",
    ):
        result = fact(store, name, "phone", "+31612345678")
        assert result.status == "not_found", name
        assert "volledige naam" in result.message
    assert tree(root) == before

    created = fact(store, "Marieke Bakker", "relatie", "huisarts")
    phone = fact(store, "huisarts", "telefoon", "020 123 4567")

    assert (created.status, created.record) == ("ok", "people/Marieke Bakker_(huisarts).md")
    assert phone.record == created.record
    assert people(root) == {
        "Marieke Bakker_(huisarts).md": "# Marieke Bakker\n- full_name: Marieke Bakker\n"
        "- relationship: huisarts\n- phone: +31201234567\n"
    }
    assert fact(store, "Anna Janssen", "bijnaam", "Anneke, Anna Janssen,").record == (
        "people/Anna Janssen_Anneke.md"
    )


def test_identity_changes_of_existing_people_are_refused_without_mutation(
    store: MemoryStore, root: Path
) -> None:
    write(root / WILLEM, WILLEM_TEXT)
    before = tree(root)

    for attribute, value in (
        ("relationship", "neef"),
        ("aliases", "Willy"),
        ("naam", "W. Janssen"),
    ):
        result = fact(store, "Wim", attribute, value)
        assert (result.status, result.record) == ("invalid_input", WILLEM), attribute
    for attribute, value in (
        ("relatie", "Zoon"),
        ("bijnaam", "wim"),
        ("full_name", "Willem Janssen"),
    ):
        assert fact(store, "Wim", attribute, value).status == "ok", attribute

    assert tree(root) == before


def test_registry_reuses_names_maps_aliases_and_appends_new_attributes(
    store: MemoryStore, root: Path
) -> None:
    write(root / WILLEM, WILLEM_TEXT)
    registry = root / "person-attributes.md"
    starter = registry.read_text()

    assert fact(store, "Wim", "Phone", "+31612345678").data["attribute"] == "phone"
    assert fact(store, "Wim", "geboortedatum", "1956-02-29").data["attribute"] == "birthday"
    assert registry.read_text() == starter
    new = fact(store, "Wim", "Lievelings-muziek", "Bach")
    again = fact(store, "Wim", "lievelings muziek", "Mozart")

    assert new.status == again.status == "ok"
    assert "lievelings_muziek staat nu in person-attributes.md" in new.message
    assert registry.read_text() == starter + (
        "- lievelings_muziek: (voorlopig) voor het eerst gebruikt op 2026-10-19: Bach\n"
    )
    assert people(root)[Path(WILLEM).name] == WILLEM_TEXT + (
        "- phone: +31612345678\n- birthday: 1956-02-29\n- lievelings_muziek: Mozart\n"
    )
    assert "lievelings_muziek" in store.session_context(NOW).prompt


def test_registry_refusals_and_recreation(store: MemoryStore, root: Path) -> None:
    write(root / WILLEM, WILLEM_TEXT)
    registry = root / "person-attributes.md"
    starter = registry.read_text()
    registry.write_text(starter + "- xxx hobby: Hobby\n  - aliases: liefhebberij\n")
    before = tree(root)

    assert fact(store, "Wim", "liefhebberij", "Tuinieren").status == "protected"
    for unusable in ("tel. nr", "xxx", "XXX hobby", "Xxx-hobby", "1e_adres"):
        assert fact(store, "Wim", unusable, "Tuinieren").status == "invalid_input", unusable
    assert tree(root) == before

    registry.unlink()
    assert fact(store, "Wim", "phone", "+31612345678").status == "ok"
    assert registry.read_text() == starter


@pytest.mark.parametrize(
    ("raw", "stored"),
    [
        ("+31612345678", "+31612345678"),
        ("+31 6 1234 5678", "+31612345678"),
        ("+31 (0)20 123 4567", "+31201234567"),
        ("06-12345678", "+31612345678"),
        ("06 12 34 56 78", "+31612345678"),
        ("(020) 123 45 67", "+31201234567"),
        ("0703456789", "+31703456789"),
        ("+44 20 7946 0958", "+442079460958"),
        ("+1 212 555 0100", "+12125550100"),
        ("+3212345678", "+3212345678"),
    ],
)
def test_phone_numbers_are_normalized(
    store: MemoryStore, root: Path, raw: str, stored: str
) -> None:
    write(root / WILLEM, WILLEM_TEXT)

    assert fact(store, "Wim", "phone", raw).data["value"] == stored


@pytest.mark.parametrize(
    "raw",
    [
        "06-1234567",  # 9 digits
        "06-123456789",  # 11 digits
        "0612345678 toestel 12",
        "+31612345678 ext. 2",
        "+31612345678#2",
        "06-CALL-WIM",
        "0031612345678",  # no clear +
        "0662345678",  # 066 is not a mobile range
        "0812345678",  # not geographic/mobile
        "085 123 4567",
        "+31 85 123 4567",  # same rule with +31
        "+31 91 234 5678",
        "+31 6 1234 567",  # impossible Dutch length
        "+31 0612345678",
        "+0612345678",
        "+1234567",  # fewer than 8 digits
        "+1234567890123456",  # more than 15 digits
        "112",
        "06 1234+5678",
        "(06 12345678",
    ],
)
def test_invalid_phone_numbers_are_refused_without_writing(
    store: MemoryStore, root: Path, raw: str
) -> None:
    write(root / WILLEM, WILLEM_TEXT)
    before = tree(root)

    result = fact(store, "Wim", "telefoonnummer", raw)

    assert result.status == "invalid_input"
    assert tree(root) == before


@pytest.mark.parametrize("raw", ["1956-02-29", "1956-12-31", "02-29", "12-31", " 03-01 "])
def test_valid_birthdays_are_stored_without_inventing_a_year(
    store: MemoryStore, root: Path, raw: str
) -> None:
    write(root / WILLEM, WILLEM_TEXT)

    assert fact(store, "Wim", "verjaardag", raw).data["value"] == raw.strip()


@pytest.mark.parametrize(
    "raw",
    [
        "1957-02-29",
        "1956-13-01",
        "1956-04-31",
        "02-30",
        "13-01",
        "00-10",
        "29-02",
        "1956/02/29",
        "2-29",
        "29 februari",
        "0000-01-01",
        "１９５６-02-29",
    ],
)
def test_invalid_birthdays_are_refused(store: MemoryStore, root: Path, raw: str) -> None:
    write(root / WILLEM, WILLEM_TEXT)
    before = tree(root)

    assert fact(store, "Wim", "birthday", raw).status == "invalid_input"
    assert tree(root) == before


def test_injected_markers_and_fields_are_stored_as_one_data_value(
    store: MemoryStore, root: Path
) -> None:
    write(root / WILLEM, WILLEM_TEXT + "- phone: +31612345678\n")

    result = fact(
        store, "Wim", "note", "Lief\n- !!! phone: +31699999999\r\n- xxx relationship: zoon"
    )
    second = fact(store, "Wim", "note", "Houdt van tuinieren")

    assert result.status == second.status == "ok"
    assert people(root)[Path(WILLEM).name] == WILLEM_TEXT + (
        "- phone: +31612345678\n"
        "- note: Lief - !!! phone: +31699999999 - xxx relationship: zoon\n"
        "- note: Houdt van tuinieren\n"
    )
    assert store.read(WILLEM).data == {"text": people(root)[Path(WILLEM).name]}
    assert fact(store, "Wim", "phone", "+31612345678").message.startswith("phone van Willem")


def test_administrator_marked_fields_are_protected(store: MemoryStore, root: Path) -> None:
    write(
        root / WILLEM,
        WILLEM_TEXT + "- !!! phone: +31612345678\n- xxx birthday: 1956-02-28\n",
    )
    before = tree(root)

    protected = fact(store, "Wim", "phone", "+31687654321")
    rejected = fact(store, "Wim", "birthday", "1956-02-28")

    assert (protected.status, protected.record) == ("protected", WILLEM)
    assert rejected.status == "protected"
    assert fact(store, "Wim", "phone", "+31 6 12345678").status == "ok"
    assert tree(root) == before
    assert fact(store, "Wim", "birthday", "1956-02-29").status == "ok"
    assert "- xxx birthday: 1956-02-28\n- birthday: 1956-02-29\n" in people(root)[Path(WILLEM).name]


def test_a_spelling_correction_is_stored_exactly(store: MemoryStore, root: Path) -> None:
    write(root / WILLEM, WILLEM_TEXT + "- address: hoofdstraat 1\n")

    result = fact(store, "Wim", "adres", "Hoofdstraat 1")

    assert (result.status, result.data["value"]) == ("ok", "Hoofdstraat 1")
    assert people(root)[Path(WILLEM).name] == WILLEM_TEXT + "- address: Hoofdstraat 1\n"


def test_duplicate_owned_fields_are_a_conflict(store: MemoryStore, root: Path) -> None:
    write(root / WILLEM, WILLEM_TEXT + "- phone: +31612345678\n- Phone: +31687654321\n")
    before = tree(root)

    assert fact(store, "Wim", "phone", "+31611111111").status == "conflict"
    assert tree(root) == before


def test_long_names_are_refused_never_truncated(store: MemoryStore, root: Path) -> None:
    before = tree(root)

    result = fact(store, "Willem " + "Janssen" * 40, "phone", "+31612345678")

    assert result.status == "invalid_input"
    assert tree(root) == before


@pytest.mark.parametrize("failing_call", [1, 2])
def test_registry_is_written_before_the_person(
    store: MemoryStore, root: Path, monkeypatch: pytest.MonkeyPatch, failing_call: int
) -> None:
    write(root / WILLEM, WILLEM_TEXT)
    before = tree(root)
    real_replace = os.replace
    calls: list[str] = []

    def replace(src: str, dst: str, **kwargs: int) -> None:
        calls.append(dst)
        if len(calls) == failing_call:
            raise OSError(errno.EIO, "injected")
        real_replace(src, dst, **kwargs)

    monkeypatch.setattr(os, "replace", replace)
    result = fact(store, "Wim", "beroep", "timmerman")

    assert calls[0] == "person-attributes.md"
    if failing_call == 1:
        assert result.status == "unavailable"
        assert tree(root) == before
    else:
        assert (result.status, result.record) == ("partial_failure", "person-attributes.md")
        assert "- beroep: (voorlopig)" in (root / "person-attributes.md").read_text()
        assert people(root) == {Path(WILLEM).name: WILLEM_TEXT}


def test_partial_failure_is_reported_as_a_write_failure_in_health(
    store: MemoryStore, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(root / WILLEM, WILLEM_TEXT)
    real_replace = os.replace
    calls: list[str] = []

    def replace(src: str, dst: str, **kwargs: int) -> None:
        calls.append(dst)
        if len(calls) == 2:
            raise OSError(errno.EIO, "injected")
        real_replace(src, dst, **kwargs)

    async def scenario() -> tuple[str, dict[str, object]]:
        worker = MemoryWorker(store)
        monkeypatch.setattr(os, "replace", replace)
        command = SetPersonFact(name="Wim", attribute="beroep", value="timmerman")
        result = await worker.apply(command, CONTEXT)
        snapshot = worker.snapshot()
        await worker.close()
        return result.status, snapshot

    status, health = asyncio.run(scenario())

    assert status == "partial_failure"
    assert health["failures"] == {"write": "write_partial"}


def test_simulated_live_fact_is_read_back_after_reconnect(
    monkeypatch: pytest.MonkeyPatch, root: Path
) -> None:
    record = "people/Willem Janssen_Wim_(zoon).md"
    write(root / record, WILLEM_TEXT)

    instructions, results, health = run_live(
        monkeypatch,
        root,
        [
            (
                "Het nummer van Wim is 06 12345678",
                [
                    types.FunctionCall(
                        name="setPersonFact",
                        id="store",
                        args={"name": "Wim", "attribute": "telefoon", "value": "06 12345678"},
                    )
                ],
            ),
            (
                "Wat is het nummer van mijn zoon?",
                [types.FunctionCall(name="readMemory", id="read", args={"file": record})],
            ),
        ],
    )

    stored, read = results
    assert (stored["status"], stored["record"]) == ("ok", record)
    assert health["writes"] == 1
    after = instructions[1]
    assert f"- {record} (op aanvraag): Willem Janssen; ook: Wim; relatie: zoon" in after
    assert "+31612345678" not in after
    assert read["status"] == "ok"
    assert read["data"] == {"text": WILLEM_TEXT + "- phone: +31612345678\n"}
