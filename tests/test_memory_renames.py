import errno
import fcntl
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from test_memory import CONTEXT, NOW, tree, write

from jaapje.memory import (
    MemoryResult,
    MemoryStore,
    SetPersonFact,
    SetPreference,
    _renames,
    _storage,
)

OLD = "_Willem Janssen_Wim_(zoon).md"
NEW = "_Willem Janssen_Wim_Willy_(zoon).md"
WILLEM_TEXT = (
    "# Willem Janssen\n- full_name: Willem Janssen\n- aliases: Wim\n- relationship: zoon\n"
    "- phone: +31612345678\n\nKomt op zondag, meestal met de kinderen.\n"
)
JOURNAL = Path(".state") / "renames.md"


class Crash(BaseException):
    """The process dies here: nothing in the store may catch it."""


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


def journal(root: Path) -> str | None:
    path = root / JOURNAL
    return path.read_text() if path.exists() else None


def pending(root: Path) -> bool:
    return "- source:" in (journal(root) or "")


def renamed(text: str, field: str, value: str) -> str:
    lines = [
        f"- {field}: {value}" if line.startswith(f"- {field}:") else line
        for line in text.split("\n")
    ]
    return "\n".join(lines)


@pytest.mark.parametrize("pinned", [True, False])
@pytest.mark.parametrize(
    ("attribute", "value", "filename", "body"),
    [
        ("bijnaam", "Willy", "Willem Janssen_Wim_Willy_(zoon).md", ("aliases", "Wim, Willy")),
        ("aliases", "wim, Willy", "Willem Janssen_Wim_Willy_(zoon).md", ("aliases", "Wim, Willy")),
        ("relatie", "neef", "Willem Janssen_Wim_(neef).md", ("relationship", "neef")),
        ("naam", "Willem Jansen", "Willem Jansen_Wim_(zoon).md", ("full_name", "Willem Jansen")),
    ],
)
def test_identity_changes_rename_the_record_keeping_pin_and_contents(
    store: MemoryStore,
    root: Path,
    pinned: bool,
    attribute: str,
    value: str,
    filename: str,
    body: tuple[str, str],
) -> None:
    old = OLD if pinned else OLD.removeprefix("_")
    new = ("_" if pinned else "") + filename
    write(root / "people" / old, WILLEM_TEXT)

    result = fact(store, "Wim", attribute, value)

    assert (result.status, result.record) == ("ok", f"people/{new}")
    assert result.data["previous_record"] == f"people/{old}"
    expected = renamed(WILLEM_TEXT, *body)
    if body[0] == "full_name":
        expected = expected.replace("# Willem Janssen\n", "# Willem Jansen\n")
    assert people(root) == {new: expected}
    assert not pending(root)
    prompt = store.session_context(NOW).prompt
    assert f"- people/{new} ({'vastgezet' if pinned else 'op aanvraag'})" in prompt
    assert f"people/{old}" not in prompt
    assert store.read(f"people/{old}").status == "not_found"
    assert fact(store, value.split(",")[-1], "note", "Belt elke week").record == f"people/{new}"


def test_a_relationship_is_added_to_a_person_without_one(store: MemoryStore, root: Path) -> None:
    write(root / "people" / "Marieke Bakker.md", "# Marieke Bakker\nHuisarts in het dorp.\n")

    result = fact(store, "Marieke Bakker", "relatie", "huisarts")

    assert result.record == "people/Marieke Bakker_(huisarts).md"
    assert people(root) == {
        "Marieke Bakker_(huisarts).md": "# Marieke Bakker\nHuisarts in het dorp.\n"
        "- relationship: huisarts\n"
    }


@pytest.mark.parametrize("existing", [NEW, NEW.removeprefix("_")])
def test_a_rename_never_overwrites_an_existing_record(
    store: MemoryStore, root: Path, existing: str
) -> None:
    write(root / "people" / OLD, WILLEM_TEXT)
    write(root / "people" / existing, "# Een ander\n")
    before = tree(root)

    result = fact(store, f"people/{OLD}", "bijnaam", "Willy")

    assert result.status == "conflict"
    assert result.choices == (f"people/{OLD}", f"people/{NEW}")
    assert tree(root) == before


def test_inconsistent_identity_blocks_every_mutation_until_repaired(
    store: MemoryStore, root: Path
) -> None:
    write(root / "people" / "_Willem Janssen_Willy_(zoon).md", WILLEM_TEXT)
    before = tree(root)

    for attribute, value in (("phone", "+31687654321"), ("relatie", "neef"), ("bijnaam", "W")):
        result = fact(store, "Willy", attribute, value)
        assert result.status == "conflict", attribute
        assert result.record == "people/_Willem Janssen_Willy_(zoon).md"
        assert "aliases" in result.message
    assert tree(root) == before

    path = root / "people" / "_Willem Janssen_Willy_(zoon).md"
    path.write_text(renamed(WILLEM_TEXT, "aliases", "willy"))
    assert fact(store, "Willy", "phone", "+31687654321").status == "ok"


def test_external_renames_and_pin_toggles_are_visible_on_the_next_read(
    store: MemoryStore, root: Path
) -> None:
    write(root / "people" / OLD, WILLEM_TEXT)
    assert f"### people/{OLD}" in store.session_context(NOW).prompt
    external = "Willem Janssen_Wim_Willy_(zoon).md"
    (root / "people" / OLD).rename(root / "people" / external)
    (root / "people" / external).write_text(renamed(WILLEM_TEXT, "aliases", "Wim, Willy"))

    prompt = store.session_context(NOW).prompt
    stale = store.read(f"people/{OLD}")
    updated = fact(store, "Willy", "phone", "+31687654321")

    assert f"- people/{external} (op aanvraag): Willem Janssen; ook: Wim, Willy" in prompt
    assert "Komt op zondag" not in prompt
    assert (stale.status, stale.choices) == ("not_found", (f"people/{external}",))
    assert (updated.status, updated.record) == ("ok", f"people/{external}")
    (root / "preferences" / "_kranten.md").rename(root / "preferences" / "kranten.md")
    assert "- preferences/kranten.md (op aanvraag)" in store.session_context(NOW).prompt


def test_administrator_pins_and_unpins_any_record_keeping_its_bytes(
    store: MemoryStore, root: Path
) -> None:
    write(root / "people" / OLD, WILLEM_TEXT)
    kranten = (root / "preferences" / "_kranten.md").read_bytes()

    unpinned = store.set_pinned(f"people/{OLD}", pinned=False)
    again = store.set_pinned(unpinned.record or "", pinned=False)
    topic = store.set_pinned("preferences/_kranten.md", pinned=False)
    repinned = store.set_pinned(unpinned.record or "", pinned=True, revision=unpinned.revision)

    assert (unpinned.status, unpinned.record) == ("ok", "people/Willem Janssen_Wim_(zoon).md")
    assert unpinned.data == {"pinned": False, "previous_record": f"people/{OLD}"}
    assert (again.status, again.record, again.data) == (
        "ok",
        unpinned.record,
        {"pinned": False},
    )
    assert (topic.status, topic.record) == ("ok", "preferences/kranten.md")
    assert (root / "preferences" / "kranten.md").read_bytes() == kranten
    assert not (root / "preferences" / "_kranten.md").exists()
    assert (repinned.status, repinned.record) == ("ok", f"people/{OLD}")
    assert people(root) == {OLD: WILLEM_TEXT}
    assert store.set_pinned(f"people/{OLD}", pinned=True).data == {"pinned": True}
    assert not pending(root)
    assert fact(store, "Wim", "phone", "+31687654321").record == f"people/{OLD}"


def test_pin_refusals_change_nothing(store: MemoryStore, root: Path) -> None:
    write(root / "people" / OLD, WILLEM_TEXT)
    write(root / "preferences" / "kranten.md", "# Kranten\n")
    before = tree(root)

    split = store.set_pinned("preferences/_kranten.md", pinned=False)
    stale = store.set_pinned(f"people/{OLD}", pinned=False, revision="sha256:" + "0" * 64)
    outside = store.set_pinned("../geheim.md", pinned=True)
    missing = store.set_pinned("people/Iemand Anders.md", pinned=True)
    descriptor = os.open(root / ".lock", os.O_RDWR)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        locked = store.set_pinned(f"people/{OLD}", pinned=False)
    finally:
        os.close(descriptor)

    assert (split.status, split.choices) == (
        "conflict",
        ("preferences/_kranten.md", "preferences/kranten.md"),
    )
    assert stale.status == "conflict"
    assert outside.status == "invalid_input"
    assert (missing.status, missing.choices) == ("not_found", (f"people/{OLD}",))
    assert locked.status == "unavailable"
    assert tree(root) == before


def inject(
    monkeypatch: pytest.MonkeyPatch, step: str, error: BaseException, source: str = OLD
) -> None:
    """Fail at one rename step: writing the intent, linking the destination,
    removing the source or clearing the intent."""
    real_replace, real_link, real_unlink = os.replace, os.link, os.unlink
    journal_writes: list[str] = []

    def replace(src: Any, dst: Any, **kwargs: Any) -> None:
        if dst == JOURNAL.name:
            journal_writes.append(dst)
            if (step, len(journal_writes)) in {("intent", 1), ("clear", 2)}:
                raise error
        real_replace(src, dst, **kwargs)

    def link(src: Any, dst: Any, **kwargs: Any) -> None:
        if step == "link":
            raise error
        real_link(src, dst, **kwargs)

    def unlink(path: Any, **kwargs: Any) -> None:
        if step == "remove" and path == source:
            raise error
        real_unlink(path, **kwargs)

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(os, "link", link)
    monkeypatch.setattr(os, "unlink", unlink)


AFTER = renamed(WILLEM_TEXT, "aliases", "Wim, Willy")
STEPS = [("intent", {OLD: WILLEM_TEXT}), ("link", {OLD: WILLEM_TEXT})] + [
    (step, {NEW: AFTER}) for step in ("remove", "clear")
]


@pytest.mark.parametrize(("step", "recovered"), STEPS)
def test_a_crash_at_each_rename_step_is_diagnosed_and_recovered_at_startup(
    store: MemoryStore,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    recovered: dict[str, str],
) -> None:
    write(root / "people" / OLD, WILLEM_TEXT)

    with monkeypatch.context() as patch:
        inject(patch, step, Crash())
        with pytest.raises(Crash):
            fact(store, "Wim", "bijnaam", "Willy")

    if step == "intent":
        assert journal(root) is None
    else:
        text = journal(root) or ""
        assert f"- source: {OLD}\n- destination: {NEW}\n" in text
        assert "rename_pending:people" in store.session_context(NOW).conflicts
    restarted = MemoryStore(root)
    assert restarted.initialize(NOW).status == "ok"
    assert people(root) == recovered
    assert not pending(root)
    assert restarted.session_context(NOW).conflicts == frozenset()
    assert (
        fact(restarted, "Wim", "phone", "+31687654321").record == f"people/{next(iter(recovered))}"
    )


def test_a_crash_renaming_a_hand_made_filename_with_odd_spacing_recovers_exactly(
    store: MemoryStore, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = " Jan Jansen .md"
    write(root / "people" / source, "# Jan Jansen\n")

    with monkeypatch.context() as patch:
        inject(patch, "remove", Crash(), source=source)
        with pytest.raises(Crash):
            fact(store, "Jan Jansen", "bijnaam", "Jantje")

    assert "- source: %20Jan Jansen .md\n" in (journal(root) or "")
    assert MemoryStore(root).initialize(NOW).status == "ok"
    assert people(root) == {"Jan Jansen_Jantje.md": "# Jan Jansen\n- aliases: Jantje\n"}
    assert not pending(root)


def test_one_live_record_after_an_interrupted_rename_needs_no_repair(
    store: MemoryStore, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(root / "people" / OLD, WILLEM_TEXT)
    with monkeypatch.context() as patch:
        inject(patch, "clear", Crash())
        with pytest.raises(Crash):
            fact(store, "Wim", "bijnaam", "Willy")
    corrected = AFTER + "- note: daarna met de hand verbeterd\n"
    (root / "people" / NEW).write_text(corrected)

    restarted = MemoryStore(root)

    assert restarted.initialize(NOW).status == "ok"
    assert people(root) == {NEW: corrected}
    assert not pending(root)
    assert restarted.session_context(NOW).conflicts == frozenset()


@pytest.mark.parametrize(
    ("step", "status", "recovered"),
    [
        ("intent", "unavailable", {OLD: WILLEM_TEXT}),
        ("link", "unavailable", {OLD: WILLEM_TEXT}),
        ("remove", "outcome_uncertain", {NEW: AFTER}),
        ("clear", "outcome_uncertain", {NEW: AFTER}),
    ],
)
def test_storage_failures_during_a_rename_are_reported_truthfully_and_recovered(
    store: MemoryStore,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    status: str,
    recovered: dict[str, str],
) -> None:
    write(root / "people" / OLD, WILLEM_TEXT)

    with monkeypatch.context() as patch:
        inject(patch, step, OSError(errno.EIO, "injected"))
        result = fact(store, "Wim", "bijnaam", "Willy")

    assert result.status == status
    if status == "unavailable":
        assert people(root) == {OLD: WILLEM_TEXT}
        assert not pending(root)
    follow_up = fact(store, "Willem Janssen", "note", "Belt terug")
    assert follow_up.record == f"people/{next(iter(recovered))}"
    assert set(people(root)) == set(recovered)
    assert not pending(root)


def test_an_edit_during_a_rename_leaves_a_pending_intent_that_blocks_only_its_domain(
    store: MemoryStore, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(root / "people" / OLD, WILLEM_TEXT)
    edited = WILLEM_TEXT + "- note: met de hand bijgewerkt\n"
    real_link = os.link

    def link(src: Any, dst: Any, **kwargs: Any) -> None:
        real_link(src, dst, **kwargs)
        (root / "people" / OLD).write_text(edited)

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", link)
        interrupted = fact(store, "Wim", "bijnaam", "Willy")

    assert interrupted.status == "conflict"
    assert interrupted.choices == (f"people/{OLD}", f"people/{NEW}")
    assert people(root) == {OLD: edited, NEW: AFTER}
    restarted = MemoryStore(root)
    assert restarted.initialize(NOW).status == "ok"
    assert pending(root)
    assert "rename_pending:people" in restarted.session_context(NOW).conflicts
    before = tree(root)
    for name in ("people/" + OLD, "people/" + NEW):
        blocked = fact(restarted, name, "phone", "+31687654321")
        assert (blocked.status, blocked.choices) == ("conflict", interrupted.choices)
    assert restarted.set_pinned(f"people/{OLD}", pinned=False).status == "conflict"
    other_domain = restarted.set_pinned("preferences/_kranten.md", pinned=False)
    assert (other_domain.status, other_domain.choices) == ("conflict", interrupted.choices)
    assert tree(root) == before
    preference = SetPreference(key="personality", value="kort")
    assert restarted.apply(preference, CONTEXT).status == "ok"

    (root / "people" / NEW).unlink()
    (root / JOURNAL).unlink()
    assert fact(restarted, "Wim", "phone", "+31687654321").record == f"people/{OLD}"


def test_a_malformed_journal_blocks_writes_but_not_startup(store: MemoryStore, root: Path) -> None:
    write(root / "people" / OLD, WILLEM_TEXT)
    write(root / JOURNAL, "# Hernoeming\n- domain: people\n- source: x.md\n")
    restarted = MemoryStore(root)

    assert restarted.initialize(NOW).status == "ok"
    assert fact(restarted, "Wim", "phone", "+31687654321").status == "conflict"
    assert restarted.apply(SetPreference(key="personality", value="kort"), CONTEXT).status == (
        "conflict"
    )
    assert "corrupt_state:renames" in restarted.session_context(NOW).conflicts
    (root / JOURNAL).unlink()
    assert fact(restarted, "Wim", "phone", "+31687654321").status == "ok"


def caregiver_edit(monkeypatch: pytest.MonkeyPatch, module: Any, path: Path, text: str) -> None:
    """Save ``text`` to ``path`` after planning, just before publication."""
    real: Callable[[int, str, int], None] = module.check_directory

    def check(root_fd: int, domain: str, dir_fd: int) -> None:
        path.write_text(text)
        real(root_fd, domain, dir_fd)

    monkeypatch.setattr(module, "check_directory", check)


@pytest.mark.parametrize(
    ("module", "change"),
    [
        (_storage, lambda store: fact(store, "Wim", "phone", "+31687654321")),
        (_renames, lambda store: fact(store, "Wim", "bijnaam", "Willy")),
        (_renames, lambda store: store.set_pinned(f"people/{OLD}", pinned=False)),
    ],
)
def test_a_caregiver_edit_between_plan_and_publish_is_a_conflict_without_overwrite(
    store: MemoryStore,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    change: Callable[[MemoryStore], MemoryResult],
) -> None:
    write(root / "people" / OLD, WILLEM_TEXT)
    edited = WILLEM_TEXT + "- note: door de verzorger\n"

    with monkeypatch.context() as patch:
        caregiver_edit(patch, module, root / "people" / OLD, edited)
        result = change(store)

    assert result.status == "conflict"
    assert people(root) == {OLD: edited}
    assert not pending(root)


def test_the_rename_journal_lives_in_the_configured_state_directory(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    store = MemoryStore(root, state_dir)
    assert store.initialize(NOW).status == "ok"
    write(root / "people" / OLD, WILLEM_TEXT)

    with monkeypatch.context() as patch:
        inject(patch, "remove", Crash())
        with pytest.raises(Crash):
            fact(store, "Wim", "bijnaam", "Willy")

    assert f"- source: {OLD}\n" in (state_dir / JOURNAL.name).read_text()
    assert journal(root) is None
    assert "rename_pending:people" in store.session_context(NOW).conflicts
    assert MemoryStore(root, state_dir).initialize(NOW).status == "ok"
    assert people(root) == {NEW: AFTER}
