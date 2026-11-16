import asyncio
import fcntl
import json
import os
import random
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

import pytest

from jaapje.memory import (
    HabitObservation,
    HabitPlan,
    HabitPublication,
    HabitSnapshot,
    HabitsUnreadable,
    MemoryStore,
    MemoryWorker,
    SourceEvent,
    _habit_publish,
    allocate_habit_ids,
    load_observations,
    merge_habits,
    protected_habit_lines,
)
from jaapje.memory._habits import parse_topic, usable
from jaapje.memory._storage import StorageError, root_directory

NOW = datetime(2026, 10, 20, 3, 0, tzinfo=UTC)
CUTOFF = date(2026, 10, 20)
D1, D2, D3, D4 = (date(2026, 10, day) for day in (11, 12, 13, 14))
TROUW = (
    "- Leest 's ochtends Trouw. _(1x, laatst 2026-10-01)_ "
    "<!-- habit:id=h1; key=newspaper.morning; dates=2026-10-01; state=active -->"
)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """Initialized memory whose (empty) habit state exists, as after any run:
    hand-written machine metadata in a topic is then not lost state."""
    root = tmp_path / "memory"
    assert MemoryStore(root).initialize(NOW).status == "ok"
    state_file(root).parent.mkdir(mode=0o700, exist_ok=True)
    state_file(root).write_text("# Gewoonte-analyse\n")
    return root


class Learned(NamedTuple):
    plan: HabitPlan
    publication: HabitPublication


def read_habits(root: Path) -> HabitSnapshot:
    snapshot = MemoryStore(root).read_habits()
    assert isinstance(snapshot, HabitSnapshot)
    return snapshot


def publish_habits(root: Path, plan: HabitPlan) -> HabitPublication:
    return MemoryStore(root).publish_habits(plan)


def learn_habits(root: Path, observations: list[HabitObservation], cutoff: date) -> Learned:
    """The nightly job's last step: merge against a snapshot, then publish."""
    plan = merge_habits(read_habits(root), observations, cutoff)
    return Learned(plan, publish_habits(root, plan))


def state_file(root: Path) -> Path:
    return root / ".state" / "habits.md"


def write_topic(root: Path, name: str, body: str, *, crlf: bool = False) -> bytes:
    path = root / "habits" / name
    heading = path.read_text(encoding="utf-8").splitlines()[0]
    text = f"{heading}\n{body}\n"
    data = (text.replace("\n", "\r\n") if crlf else text).encode("utf-8")
    path.write_bytes(data)
    return data


def topic(root: Path, name: str) -> str:
    return (root / "habits" / name).read_text(encoding="utf-8")


def habit_lines(root: Path, name: str):
    return [line for line in parse_topic(topic(root, name)) if line.metadata]


def observe(
    root: Path,
    key: str,
    text: str,
    operation: str,
    days: list[date],
    *,
    topic_name: str = "kranten",
    target: str | None = None,
    new_id: str | None = None,
    events: list[str] | None = None,
    relations: dict[str, str] | None = None,
    prompted: bool = False,
    proposal: bool = False,
) -> HabitObservation:
    """A validated observation assessing every protected line as unrelated;
    ``prompted``: every event answers a heard Jaapje suggestion."""
    ids = events or [f"{key}-{day.isoformat()}" for day in days]
    if relations is None:
        snapshot = read_habits(root)
        relations = {line.line_id: "unrelated" for line in protected_habit_lines(snapshot)}
    return HabitObservation(
        pattern_key=key,
        topic=topic_name,
        text=text,
        operation=operation,  # type: ignore[arg-type]
        evidence=tuple(SourceEvent(event, day) for event, day in zip(ids, days, strict=True)),
        relations=relations,
        target=target,
        new_id=new_id,
        prompted=frozenset(ids) if prompted else frozenset(),
        proposal=proposal,
    )


def challenge(
    root: Path, key: str, text: str, day: date, new_id: str, target: str = "h1"
) -> HabitObservation:
    return observe(root, key, text, "CONFLICT", [day], target=target, new_id=new_id)


# --- evidence and replay ---------------------------------------------------


def test_a_replayed_day_or_overlapping_window_does_not_double_count(root: Path) -> None:
    add = observe(root, "radio.evening", "Luistert 's avonds naar Radio 1.", "ADD", [D1, D1],
                  topic_name="radio", new_id="h7", events=["e1", "e2"])  # fmt: skip

    first = learn_habits(root, [add], CUTOFF)
    replay = learn_habits(root, [add], CUTOFF)
    overlap = learn_habits(root, [observe(root, "radio.evening", "Luistert naar Radio 1.", "ADD",
                                          [D1, D2], topic_name="radio", new_id="h8",
                                          events=["e2", "e3"])], CUTOFF)  # fmt: skip

    assert first.publication.outcome == "published"
    assert replay.publication.outcome == "unchanged"
    assert overlap.publication.published == ("habits/radio",)
    (line,) = habit_lines(root, "radio.md")
    assert line.prose == "Luistert 's avonds naar Radio 1."
    assert line.suffix is not None and line.suffix.count == 2 and line.suffix.last == D2
    assert line.metadata is not None
    assert (line.metadata.habit_id, line.metadata.dates) == ("h7", (D1, D2))
    assert dict(line.metadata.extra)["events"] == "e1,e2,e3"


def test_none_adds_only_unseen_dates_and_update_rewords_without_corroborating(
    root: Path,
) -> None:
    write_topic(root, "kranten.md", TROUW)
    reinforce = observe(root, "newspaper.morning", "Leest Trouw.", "NONE", [D1, D2], target="h1")
    reword = observe(root, "newspaper.morning", "Leest 's ochtends eerst Trouw.", "UPDATE", [D3],
                     target="h1", events=["u1"])  # fmt: skip

    learn_habits(root, [reinforce, reword], CUTOFF)
    replayed = learn_habits(
        root,
        [
            observe(
                root,
                "newspaper.morning",
                "Leest Trouw anders.",
                "UPDATE",
                [D3],
                target="h1",
                events=["u1"],
            )
        ],  # fmt: skip
        CUTOFF,
    )

    (line,) = habit_lines(root, "kranten.md")
    assert line.prose == "Leest 's ochtends eerst Trouw."
    assert line.metadata is not None and line.metadata.habit_id == "h1"
    assert line.metadata.dates == (date(2026, 10, 1), D1, D2)
    assert line.suffix is not None and (line.suffix.count, line.suffix.last) == (3, D2)
    assert replayed.publication.outcome == "unchanged"


def test_evidence_after_the_frozen_cutoff_is_refused(root: Path) -> None:
    future = observe(root, "radio.night", "Luistert 's nachts.", "ADD", [CUTOFF],
                     topic_name="radio", new_id="h2")  # fmt: skip

    plan = merge_habits(read_habits(root), [future], CUTOFF)

    assert not plan.texts
    assert plan.rejection_counts() == {"future_evidence": 1}


# --- challengers -------------------------------------------------------------


def test_three_dates_corroborate_one_challenger_without_deleting_either_line(
    root: Path,
) -> None:
    write_topic(root, "kranten.md", TROUW)
    nrc = "Leest 's ochtends NRC."

    learn_habits(root, [challenge(root, "newspaper.nrc", nrc, D1, "h2")], CUTOFF)
    learn_habits(root, [challenge(root, "newspaper.nrc", nrc, D2, "h3")], CUTOFF)
    pending = topic(root, "kranten.md")
    learn_habits(root, [challenge(root, "newspaper.nrc", nrc, D3, "h4")], CUTOFF)

    trouw = "- Leest 's ochtends Trouw. _(1x, laatst 2026-10-01)_"
    assert usable(pending) == f"# Kranten\n{trouw}\n"
    old, new = habit_lines(root, "kranten.md")
    assert (old.prose, old.state, new.prose, new.state) == (
        "Leest 's ochtends Trouw.", "superseded", nrc, "active"
    )  # fmt: skip
    assert new.metadata is not None and new.metadata.habit_id == "h2"
    assert usable(topic(root, "kranten.md")) == f"# Kranten\n- {nrc} _(3x, laatst 2026-10-13)_\n"


def test_three_same_day_events_or_different_alternatives_do_not_supersede(
    root: Path,
) -> None:
    write_topic(root, "kranten.md", TROUW)
    same_day = observe(root, "newspaper.nrc", "Leest NRC.", "CONFLICT", [D1, D1, D1],
                       target="h1", new_id="h2", events=["e1", "e2", "e3"])  # fmt: skip
    alternatives = [
        challenge(root, f"newspaper.{name}", f"Leest {name}.", day, f"h{index}")
        for index, (name, day) in enumerate(
            [("volkskrant", D2), ("parool", D3), ("telegraaf", D4)], start=3
        )
    ]

    learn_habits(root, [same_day, *alternatives], CUTOFF)

    lines = habit_lines(root, "kranten.md")
    assert [line.state for line in lines] == ["active", "pending", "pending", "pending", "pending"]
    assert all(line.suffix and line.suffix.count == 1 for line in lines[1:])
    assert usable(topic(root, "kranten.md")) == (
        "# Kranten\n- Leest 's ochtends Trouw. _(1x, laatst 2026-10-01)_\n"
    )


def test_corroboration_never_supersedes_a_protected_predecessor(root: Path) -> None:
    write_topic(root, "kranten.md", TROUW.replace("- ", "- !!! ", 1))

    plan = merge_habits(
        read_habits(root),
        [challenge(root, "newspaper.nrc", "Leest NRC.", day, "h2") for day in (D1, D2, D3)],
        CUTOFF,
    )

    assert not plan.texts
    assert plan.rejection_counts() == {"protected_target": 3}


def states(root: Path) -> list[tuple[str, str | None]]:
    return [(line.prose, line.state) for line in habit_lines(root, "kranten.md")]


def test_remaining_challengers_are_reclassified_against_the_successor(root: Path) -> None:
    write_topic(root, "kranten.md", TROUW)
    trouw, nrc, volks = "Leest 's ochtends Trouw.", "Leest NRC.", "Leest de Volkskrant."
    d5, d6 = date(2026, 10, 15), date(2026, 10, 16)

    learn_habits(root, [challenge(root, "newspaper.nrc", nrc, D1, "h2"),
                        challenge(root, "newspaper.volkskrant", volks, D1, "h3")], CUTOFF)  # fmt: skip
    for day, new_id in ((D2, "h4"), (D3, "h5")):
        learn_habits(root, [challenge(root, "newspaper.nrc", nrc, day, new_id)], CUTOFF)
    promoted = states(root)
    pending = habit_lines(root, "kranten.md")[2].metadata
    runs = [
        learn_habits(
            root, [challenge(root, "newspaper.volkskrant", volks, day, new_id, "h2")], CUTOFF
        )
        for day, new_id in ((D4, "h6"), (d5, "h7"))
    ]
    after_two = states(root)
    runs.append(learn_habits(
        root, [challenge(root, "newspaper.volkskrant", volks, d6, "h8", "h2")], CUTOFF
    ))  # fmt: skip

    assert promoted == [(trouw, "superseded"), (nrc, "active"), (volks, "pending")]
    assert pending is not None
    assert dict(pending.extra)["challenges"] == "h2"
    assert dict(pending.extra)["since"] == "2026-10-13"
    assert after_two == promoted  # evidence from before NRC took over does not count
    assert states(root) == [(trouw, "superseded"), (nrc, "superseded"), (volks, "active")]
    assert all(not run.plan.rejections for run in runs)
    assert usable(topic(root, "kranten.md")) == f"# Kranten\n- {volks} _(4x, laatst 2026-10-16)_\n"


def test_a_challenger_tie_waits_for_later_evidence(root: Path) -> None:
    write_topic(root, "kranten.md", TROUW)
    nrc, volks = "Leest NRC.", "Leest de Volkskrant."
    tied = [
        observe(root, "newspaper.nrc", nrc, "CONFLICT", [D1, D2, D3], target="h1", new_id="h2"),
        observe(root, "newspaper.volkskrant", volks, "CONFLICT", [D1, D2, D3], target="h1",
                new_id="h3"),
    ]  # fmt: skip

    learn_habits(root, tied, CUTOFF)
    tie = [state for _, state in states(root)]
    learn_habits(root, [challenge(root, "newspaper.volkskrant", volks, D4, "h4")], CUTOFF)

    assert tie == ["active", "pending", "pending"]
    assert [state for _, state in states(root)] == ["superseded", "pending", "active"]


# --- tentative lines, prompted answers and proposals ----------------------------


def test_an_add_starts_tentative_and_only_unprompted_evidence_lets_it_go_live(
    root: Path,
) -> None:
    text = "Luistert 's avonds naar Radio 1."

    def seen(day: date, *, prompted: bool, event: str | None = None) -> HabitObservation:
        add = day == D1
        return observe(root, "radio.evening", text, "ADD" if add else "NONE", [day],
                       topic_name="radio", target=None if add else "h1",
                       new_id="h1" if add else None, events=[event] if event else None,
                       prompted=prompted)  # fmt: skip

    learn_habits(root, [seen(D1, prompted=True)], CUTOFF)
    created = topic(root, "radio.md")
    learn_habits(root, [seen(D2, prompted=True)], CUTOFF)
    learn_habits(root, [seen(D3, prompted=True)], CUTOFF)
    prompted_only = topic(root, "radio.md")
    untagged_replay = learn_habits(root, [seen(D2, prompted=False), seen(D3, prompted=False)],
                                   CUTOFF)  # fmt: skip
    learn_habits(root, [seen(D2, prompted=True, event="asked-again")], CUTOFF)
    recorded = topic(root, "radio.md")
    untagged_again = learn_habits(root, [seen(D2, prompted=False, event="asked-again")], CUTOFF)
    replay = learn_habits(root, [seen(D3, prompted=True)], CUTOFF)
    learn_habits(root, [seen(D3, prompted=False, event="own-words")], CUTOFF)
    unprompted_replay = learn_habits(root, [seen(D3, prompted=False, event="own-words")], CUTOFF)

    assert f"\n- ~~~ {text} _(1x, laatst 2026-10-11)_ <!--" in created
    assert usable(created) == "# Radio\n"
    (tentative,) = [line for line in parse_topic(prompted_only) if line.metadata]
    assert tentative.prefix.tentative and not tentative.live
    assert tentative.suffix is not None and tentative.suffix.count == 3
    assert tentative.metadata is not None
    assert dict(tentative.metadata.extra)["prompted"] == "2026-10-11,2026-10-12,2026-10-13"
    assert replay.publication.outcome == "unchanged"
    # A replay that loses the prompted tag on an event the line holds changes nothing.
    assert untagged_replay.publication.outcome == "unchanged"
    assert "asked-again" in recorded and "\n- ~~~ " in recorded
    assert untagged_again.publication.outcome == "unchanged"
    assert unprompted_replay.publication.outcome == "unchanged"
    (line,) = habit_lines(root, "radio.md")
    assert not line.prefix.markers and line.live
    assert line.metadata is not None
    assert dict(line.metadata.extra)["prompted"] == "2026-10-11,2026-10-12"
    assert usable(topic(root, "radio.md")) == f"# Radio\n- {text} _(3x, laatst 2026-10-13)_\n"


def test_prompted_answers_alone_never_let_a_challenger_supersede(root: Path) -> None:
    write_topic(root, "kranten.md", TROUW)
    nrc = "Leest 's ochtends NRC."
    asked = observe(root, "newspaper.nrc", nrc, "CONFLICT", [D1, D2, D3], target="h1",
                    new_id="h2", prompted=True)  # fmt: skip
    said = observe(root, "newspaper.nrc", nrc, "CONFLICT", [D2], target="h1", new_id="h3",
                   events=["own-words"])  # fmt: skip

    learn_habits(root, [asked], CUTOFF)
    waiting = states(root)
    learn_habits(root, [said], CUTOFF)

    assert waiting == [("Leest 's ochtends Trouw.", "active"), (nrc, "pending")]
    assert states(root) == [("Leest 's ochtends Trouw.", "superseded"), (nrc, "active")]


def test_a_stale_tentative_line_is_removed_and_its_old_evidence_floored(root: Path) -> None:
    kept = (
        "- !!! ~~~ Luistert naar Radio 4. "
        "<!-- habit:id=h9; key=radio.classic; dates=2026-01-01; state=active -->"
    )
    write_topic(root, "radio.md", kept)

    def add(days: list[date], new_id: str) -> HabitObservation:
        return observe(root, "radio.evening", "Luistert 's avonds.", "ADD", days,
                       topic_name="radio", new_id=new_id)  # fmt: skip

    learn_habits(root, [add([D1], "h1")], CUTOFF)
    quiet = learn_habits(root, [], D1 + timedelta(days=60))
    expiry = D1 + timedelta(days=61)
    expired = learn_habits(root, [], expiry)
    resurrect = learn_habits(root, [add([D1, D2], "h2")], expiry)

    assert quiet.publication.outcome == "unchanged"
    assert expired.publication.published == ("habits/radio", "state/habits.md")
    assert topic(root, "radio.md") == f"# Radio\n{kept}\n"  # admin-touched lines stay
    floor = (expiry - timedelta(days=1)).isoformat()
    assert f"- floor radio.evening: {floor}" in state_file(root).read_text()
    assert resurrect.plan.rejection_counts() == {"before_floor": 1}


def test_an_expired_tentative_line_frees_its_challengers(root: Path) -> None:
    learn_habits(root, [observe(root, "radio.evening", "Luistert 's avonds.", "ADD", [D1],
                                topic_name="radio", new_id="h1")], CUTOFF)  # fmt: skip
    learn_habits(root, [observe(root, "radio.morning", "Luistert 's ochtends.", "CONFLICT", [D2],
                                target="h1", new_id="h2")], CUTOFF)  # fmt: skip
    expiry = D1 + timedelta(days=61)

    learn_habits(root, [], expiry)
    (freed,) = habit_lines(root, "radio.md")
    again = learn_habits(root, [observe(root, "radio.morning", "Luistert 's ochtends.", "NONE",
                                        [D1 + timedelta(days=30)], target="h2")], expiry)  # fmt: skip

    assert freed.prefix.tentative and freed.state == "active" and freed.metadata is not None
    assert freed.metadata.habit_id == "h2"
    assert not {"challenges", "since"} & dict(freed.metadata.extra).keys()
    assert again.plan.accepted == ("radio.morning",)
    (line,) = habit_lines(root, "radio.md")
    assert line.prefix.tentative and line.suffix is not None and line.suffix.count == 2


def test_a_challenger_of_a_proposal_is_a_proposal_too(root: Path) -> None:
    write_topic(root, "kranten.md", TROUW.replace("- ", "- ??? ", 1))
    nrc = "Leest 's ochtends NRC."

    learn_habits(root, [observe(root, "newspaper.nrc", nrc, "CONFLICT", [D1], target="h1",
                                new_id="h2")], CUTOFF)  # fmt: skip

    old, challenger = habit_lines(root, "kranten.md")
    assert old.prefix.proposal and challenger.prefix.proposal
    assert (challenger.prose, challenger.state) == (nrc, "pending")


def test_a_proposal_stays_hidden_through_promotion_and_updates(root: Path) -> None:
    write_topic(root, "kranten.md", TROUW)
    knee, stiff = "Loopt 's ochtends moeizaam door kniepijn.", "Loopt 's ochtends stroef."

    def seen(
        operation: str, days: list[date], text: str = knee, *, proposal: bool = False
    ) -> HabitObservation:
        add = operation == "ADD"
        return observe(root, "health.knee", text, operation, days, topic_name="dagritme",
                       target=None if add else "h2", new_id="h2" if add else None,
                       proposal=proposal)  # fmt: skip

    flag_trouw = observe(root, "newspaper.morning", "Leest 's ochtends Trouw aan tafel.",
                         "UPDATE", [D4], target="h1", proposal=True)  # fmt: skip
    learn_habits(root, [seen("ADD", [D1], proposal=True)], CUTOFF)
    created = topic(root, "_dagritme.md")
    learn_habits(root, [seen("NONE", [D2, D3])], CUTOFF)
    (corroborated,) = habit_lines(root, "_dagritme.md")
    learn_habits(root, [seen("UPDATE", [D4], stiff), flag_trouw], CUTOFF)
    replay = learn_habits(root, [seen("UPDATE", [D4], stiff), flag_trouw], CUTOFF)
    (line,) = habit_lines(root, "_dagritme.md")
    (trouw,) = habit_lines(root, "kranten.md")
    write_topic(root, "kranten.md", trouw.raw.replace("??? ", "", 1))  # the administrator accepts
    accepted = learn_habits(root, [flag_trouw], CUTOFF)

    assert f"- ??? ~~~ {knee} _(1x" in created
    assert corroborated.prefix.proposal and not corroborated.prefix.tentative
    assert line.prefix.proposal and line.prose == stiff
    assert trouw.prefix.proposal and trouw.prose == "Leest 's ochtends Trouw aan tafel."
    assert "Loopt" not in usable(topic(root, "_dagritme.md"))
    assert "Trouw" not in usable(trouw.raw)
    assert replay.publication.outcome == "unchanged"
    assert accepted.publication.outcome == "unchanged"  # a replay never re-proposes


# --- protection ----------------------------------------------------------------


def test_nested_marked_lines_keep_every_byte(root: Path) -> None:
    marked = [
        "> - !!! Leest  zondags de Volkskrant.   _(9x, laatst 2026-01-02)_ "
        "<!-- habit:id=h5; key=newspaper.sunday; dates=2026-01-02; state=pending -->",
        "  * XXX Leest het AD. <!-- habit:id=h6; key=newspaper.ad; dates=; state=bezig -->",
        "1. > !!!xxx Café-krant\t ",
    ]
    original = write_topic(root, "kranten.md", "\n".join([TROUW, *marked]), crlf=True)
    add = observe(root, "newspaper.evening", "Leest 's avonds de krant na.", "ADD", [D1],
                  new_id="h9")  # fmt: skip

    result = learn_habits(root, [add, observe(root, "newspaper.morning", "x", "NONE", [D1],
                                              target="h1")], CUTOFF)  # fmt: skip

    data = (root / "habits" / "kranten.md").read_bytes()
    assert result.publication.published == ("habits/kranten", "state/habits.md")
    for line in marked:
        assert f"\r\n{line}\r\n".encode() in data
    assert data.startswith(original[: original.index(b"\r\n") + 2])
    assert data.endswith(b"state=active -->\r\n")
    assert (root / "habits" / "kranten.md.bak").read_bytes() == original


def test_known_rejected_identities_and_text_are_blocked_across_topics(root: Path) -> None:
    write_topic(
        root,
        "kranten.md",
        "- xxx Leest  de  Telegraaf. "
        "<!-- habit:id=h4; key=newspaper.telegraaf; dates=2026-10-01; state=active -->",
    )
    candidates = [
        observe(root, "newspaper.telegraaf", "Leest graag kranten.", "ADD", [D1],
                topic_name="boeken", new_id="h10"),
        observe(root, "boeken.telegraaf", "LEEST de Telegraaf.", "ADD", [D1],
                topic_name="boeken", new_id="h11"),
        observe(root, "boeken.new", "Leest detectives.", "ADD", [D1], topic_name="boeken",
                new_id="h4"),
        observe(root, "boeken.thrillers", "Leest thrillers.", "ADD", [D1], topic_name="boeken",
                new_id="h12"),
    ]  # fmt: skip

    result = learn_habits(root, candidates, CUTOFF)

    assert result.plan.rejection_counts() == {
        "protected_identity": 2,
        "protected_text": 1,
    }
    assert result.plan.accepted == ("boeken.thrillers",)
    assert [line.prose for line in habit_lines(root, "boeken.md")] == ["Leest thrillers."]


@pytest.mark.parametrize(
    ("relation", "reason"),
    [
        ("uncertain", "uncertain_assessment"),
        (None, "missing_assessment"),
        ("same", "protected_conflict"),
        ("contradicts", "protected_conflict"),
        ("misschien", "inconsistent_assessment"),
    ],
)
def test_a_doubtful_candidate_is_excluded_while_an_unrelated_one_publishes(
    root: Path, relation: str | None, reason: str
) -> None:
    write_topic(root, "_dagritme.md", "- !!! Doet om 14:00 een middagdutje.")
    (line_id,) = [line.line_id for line in protected_habit_lines(read_habits(root))]
    relations = {} if relation is None else {line_id: relation}
    doubtful = observe(root, "nap.late", "Slaapt 's middags lang.", "ADD", [D1],
                       topic_name="dagritme", new_id="h2", relations=relations)  # fmt: skip
    unrelated = observe(root, "phone.sunday", "Belt zondags met Wim.", "ADD", [D1],
                        topic_name="telefoon", new_id="h3")  # fmt: skip

    result = learn_habits(root, [doubtful, unrelated], CUTOFF)

    assert result.plan.rejection_counts() == {reason: 1}
    assert result.publication.published == ("habits/telefoon", "state/habits.md")
    assert "Slaapt" not in topic(root, "_dagritme.md")


def test_same_against_a_rejected_line_is_refused_but_contradicting_it_is_allowed(
    root: Path,
) -> None:
    write_topic(root, "radio.md", "- xxx Luistert naar Radio 538.")
    (line_id,) = [line.line_id for line in protected_habit_lines(read_habits(root))]
    same = observe(root, "radio.pop", "Luistert naar popmuziek.", "ADD", [D1],
                   topic_name="radio", new_id="h2", relations={line_id: "same"})  # fmt: skip
    opposite = observe(root, "radio.classic", "Luistert naar Radio 4.", "ADD", [D1],
                       topic_name="radio", new_id="h3", relations={line_id: "contradicts"})  # fmt: skip

    plan = merge_habits(read_habits(root), [same, opposite], CUTOFF)

    assert plan.rejection_counts() == {"rejected_match": 1}
    assert plan.accepted == ("radio.classic",)


@pytest.mark.parametrize("second", ["conflict", "rival"])
def test_incompatible_operations_on_one_target_are_all_refused(root: Path, second: str) -> None:
    write_topic(root, "kranten.md", TROUW)
    reword = observe(root, "newspaper.morning", "Leest Trouw bij het ontbijt.", "UPDATE", [D1],
                     target="h1")  # fmt: skip
    others = {
        "conflict": challenge(root, "newspaper.nrc", "Leest NRC.", D2, "h2"),
        "rival": observe(root, "newspaper.morning", "Leest Trouw aan tafel.", "UPDATE", [D3],
                         target="h1"),
    }  # fmt: skip

    plan = merge_habits(read_habits(root), [reword, others[second]], CUTOFF)

    assert not plan.texts
    assert plan.rejection_counts() == {"incompatible_operations": 2}


def test_merge_is_independent_of_observation_order(root: Path) -> None:
    write_topic(root, "kranten.md", TROUW)
    observations = [
        challenge(root, "newspaper.nrc", "Leest NRC.", D1, "h2"),
        observe(root, "newspaper.morning", "Leest Trouw.", "NONE", [D2], target="h1"),
        observe(root, "radio.a", "Luistert naar Radio 1.", "ADD", [D3], topic_name="radio",
                new_id="h3"),
        observe(root, "radio.b", "Luistert naar Radio 2.", "ADD", [D1], topic_name="radio",
                new_id="h4"),
        observe(root, "radio.c", "Luistert naar Radio 1.", "ADD", [D2], topic_name="radio",
                new_id="h5"),
    ]  # fmt: skip
    snapshot = read_habits(root)
    expected = merge_habits(snapshot, observations, CUTOFF)

    for seed in range(5):
        shuffled = observations[:]
        random.Random(seed).shuffle(shuffled)
        assert merge_habits(snapshot, shuffled, CUTOFF) == expected
    assert expected.rejection_counts() == {"duplicate_text": 1}


# --- publication ----------------------------------------------------------------


def test_partial_multi_topic_failure_is_reported_and_replay_safe(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = json.dumps([
        {"pattern_key": "newspaper.evening", "destination_topic": "kranten",
         "text_nl": "Leest 's avonds het nieuws na.", "operation": "ADD", "new_habit_id": "h1",
         "evidence": [{"event_id": "e1", "date": "2026-10-11"}], "relations": {}},
        {"pattern_key": "books.detective", "destination_topic": "boeken",
         "text_nl": "Luistert detectives.", "operation": "ADD", "new_habit_id": "h2",
         "evidence": [{"event_id": "e2", "date": "2026-10-12"}], "relations": {}},
    ])  # fmt: skip
    observations = load_observations(fixture)
    real = _habit_publish.write_atomic

    def full_disk(dir_fd: int, name: str, data: bytes) -> None:
        if name == "boeken.md":
            raise StorageError("storage_full")
        real(dir_fd, name, data)

    monkeypatch.setattr(_habit_publish, "write_atomic", full_disk)
    first = learn_habits(root, observations, CUTOFF)
    monkeypatch.setattr(_habit_publish, "write_atomic", real)
    kranten = (root / "habits" / "kranten.md").read_bytes()
    backup = (root / "habits" / "kranten.md.bak").read_bytes()
    second = learn_habits(root, observations, CUTOFF)

    assert first.publication.outcome == "partial"
    assert first.publication.published == ("habits/kranten", "state/habits.md")
    assert first.publication.failed == (("habits/boeken", "storage_full"),)
    assert second.publication.published == ("habits/boeken", "state/habits.md")
    assert (root / "habits" / "kranten.md").read_bytes() == kranten
    assert (root / "habits" / "kranten.md.bak").read_bytes() == backup
    assert backup == b"# Kranten\n"
    assert (root / "habits" / "boeken.md.bak").read_bytes() == b"# Boeken\n"
    for name in ("kranten.md", "boeken.md"):
        (line,) = habit_lines(root, name)
        assert line.suffix is not None and line.suffix.count == 1


def _edit_other_topic(root: Path) -> None:
    write_topic(root, "telefoon.md", "- Belt graag.")


def _pin_other_topic(root: Path) -> None:
    (root / "habits" / "boeken.md").rename(root / "habits" / "_boeken.md")


def _record_reset(root: Path) -> None:
    state_file(root).parent.mkdir(exist_ok=True)
    state_file(root).write_text("- floor radio.evening: 2026-10-19\n")


def _replace_directory(root: Path) -> None:
    habits = root / "habits"
    habits.rename(root / "old-habits")
    habits.mkdir()
    for item in (root / "old-habits").iterdir():
        (habits / item.name).write_bytes(item.read_bytes())


@pytest.mark.parametrize(
    "change", [_edit_other_topic, _pin_other_topic, _record_reset, _replace_directory]
)
def test_any_change_to_the_planned_snapshot_aborts_publication(
    root: Path, change: Callable[[Path], None]
) -> None:
    add = observe(root, "radio.evening", "Luistert 's avonds.", "ADD", [D1],
                  topic_name="radio", new_id="h1")  # fmt: skip
    plan = merge_habits(read_habits(root), [add], CUTOFF)
    change(root)

    publication = publish_habits(root, plan)

    assert (publication.outcome, publication.reason) == ("invalidated", "record_changed")
    assert topic(root, "radio.md") == "# Radio\n"
    assert not (root / "habits" / "radio.md.bak").exists()


def test_a_caregiver_edit_during_extraction_invalidates_the_plan(root: Path) -> None:
    write_topic(root, "kranten.md", "- !!! Leest Trouw.")
    snapshot = read_habits(root)  # what the extraction prompt was built from
    (line,) = protected_habit_lines(snapshot)
    write_topic(root, "kranten.md", "- !!! Nooit NRC voorstellen.")
    nrc = observe(root, "newspaper.nrc", "Leest NRC.", "ADD", [D1], new_id="h2",
                  relations={line.line_id: "unrelated"})  # fmt: skip

    publication = publish_habits(root, merge_habits(snapshot, [nrc], CUTOFF))
    stale = merge_habits(read_habits(root), [nrc], CUTOFF)

    assert (publication.outcome, publication.reason) == ("invalidated", "record_changed")
    assert topic(root, "kranten.md") == "# Kranten\n- !!! Nooit NRC voorstellen.\n"
    assert stale.rejection_counts() == {"missing_assessment": 1}


def test_a_held_writer_lock_publishes_nothing(root: Path) -> None:
    add = observe(root, "radio.evening", "Luistert 's avonds.", "ADD", [D1],
                  topic_name="radio", new_id="h1")  # fmt: skip
    plan = merge_habits(read_habits(root), [add], CUTOFF)
    descriptor = os.open(root / ".lock", os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        publication = publish_habits(root, plan)
    finally:
        os.close(descriptor)

    assert (publication.outcome, publication.reason) == ("failed", "unavailable")
    assert topic(root, "radio.md") == "# Radio\n"


def test_deleting_a_learned_habit_floors_its_pre_reset_evidence(root: Path) -> None:
    def add(days: list[date], new_id: str) -> HabitObservation:
        return observe(root, "radio.evening", "Luistert 's avonds.", "ADD", days,
                       topic_name="radio", new_id=new_id)  # fmt: skip

    learn_habits(root, [add([D1], "h1")], date(2026, 10, 12))
    write_topic(root, "radio.md", "")  # the caregiver deletes the learned line
    resurrect = learn_habits(root, [add([D1, D2], "h2")], CUTOFF)
    later = learn_habits(root, [add([D2, CUTOFF], "h3")], date(2026, 10, 21))

    assert resurrect.plan.rejection_counts() == {"before_floor": 1}
    assert resurrect.publication.published == ("state/habits.md",)
    assert "- floor radio.evening: 2026-10-19" in state_file(root).read_text()
    assert not (root / "habit-analysis.md").exists()
    (line,) = habit_lines(root, "radio.md")
    assert line.metadata is not None and line.metadata.habit_id == "h3"
    assert line.metadata.dates == (CUTOFF,)
    assert later.publication.published == ("habits/radio", "state/habits.md")


@pytest.mark.parametrize("legacy_state", [False, True])
def test_id_allocation_survives_published_deletion_and_restart(
    root: Path, legacy_state: bool
) -> None:
    write_topic(root, "kranten.md", TROUW)
    learn_habits(root, [], CUTOFF)
    if legacy_state:
        state_file(root).write_text("- habit h1: newspaper.morning\n")
    write_topic(root, "kranten.md", "")
    deleted = learn_habits(root, [], CUTOFF)
    assert deleted.publication.outcome == "published"
    snapshot = read_habits(root)  # A fresh consumer reads persisted state, not the old snapshot.
    assert not snapshot.state.habits
    assert snapshot.state.id_high_water == 1
    assert allocate_habit_ids(snapshot, 2) == ("h2", "h3")
    add = observe(
        root,
        "radio.evening",
        "Luistert naar Radio 1.",
        "ADD",
        [D2],
        topic_name="radio",
        new_id=allocate_habit_ids(snapshot, 1)[0],
    )
    assert learn_habits(root, [add], CUTOFF).publication.outcome == "published"
    assert read_habits(root).state.id_high_water == 2
    assert "- id_high_water: 2\n" in state_file(root).read_text()


@pytest.mark.parametrize(
    "entry",
    [
        "- id_high_water: -1\n",
        "- id_high_water: nope\n",
        "- id_high_water: 1\n- id_high_water: 2\n",
    ],
)
def test_corrupt_id_high_water_is_refused(root: Path, entry: str) -> None:
    state_file(root).parent.mkdir(exist_ok=True)
    state_file(root).write_text(entry)
    assert MemoryStore(root).read_habits() == HabitsUnreadable("state_corrupt")


def test_removed_metadata_cannot_fabricate_or_receive_evidence(root: Path) -> None:
    learn_habits(
        root,
        [
            observe(
                root,
                "radio.evening",
                "Luistert 's avonds.",
                "ADD",
                [D1],
                topic_name="radio",
                new_id="h1",
            )
        ],  # fmt: skip
        CUTOFF,
    )
    write_topic(root, "radio.md", "- Luistert 's avonds. _(5x, laatst 2026-10-11)_")

    plan = merge_habits(
        read_habits(root),
        [observe(root, "radio.evening", "Luistert 's avonds.", "NONE", [D2], target="h1")],
        CUTOFF,
    )

    assert plan.rejection_counts() == {"unknown_target": 1}
    assert not plan.texts


def test_corrupt_analysis_state_is_refused(root: Path) -> None:
    state_file(root).parent.mkdir(exist_ok=True)
    state_file(root).write_text("# Gewoonte-analyse\n- floor x: gisteren\n")

    assert MemoryStore(root).read_habits() == HabitsUnreadable("state_corrupt")


def repair(root: Path, cutoff: date) -> bool:
    with root_directory(root, create=False) as root_fd:
        return _habit_publish.repair_state(root_fd, MemoryStore(root).state_dir, cutoff)


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_lost_state_beside_published_habits_fails_closed_until_explicit_repair(
    root: Path, damage: str
) -> None:
    add = observe(root, "radio.evening", "Luistert 's avonds.", "ADD", [D1],
                  topic_name="radio", new_id="h7")  # fmt: skip
    assert learn_habits(root, [add], CUTOFF).publication.outcome == "published"
    published = topic(root, "radio.md")
    if damage == "missing":
        state_file(root).unlink()
    else:
        state_file(root).write_text("# Gewoonte-analyse\n- habit h9: x\n- floor x: gisteren\n")
    store = MemoryStore(root)

    assert store.read_habits() == HabitsUnreadable(f"state_{damage}")
    assert store.habit_review() is None
    assert store.read_raw("habits/radio.md").text == published  # safe reads remain
    assert repair(root, D4) is True
    state = state_file(root).read_text()
    assert "- habit h7: radio.evening\n" in state
    assert "- scope_floor habits: 2026-10-13\n" in state
    assert f"- id_high_water: {9 if damage == 'corrupt' else 7}\n" in state
    assert repair(root, D4) is False  # present, parseable state is never rewritten
    # Pre-repair evidence never counts again, under the old or any new key.
    again = observe(root, "radio.evening", "Luistert 's avonds.", "NONE", [D2, D3], target="h7",
                    topic_name="radio")  # fmt: skip
    renamed = observe(root, "radio.night", "Luistert 's nachts.", "ADD", [D3],
                      topic_name="radio", new_id="h10")  # fmt: skip
    replay = learn_habits(root, [again, renamed], D4 + timedelta(days=1))
    assert replay.plan.rejection_counts() == {"before_floor": 2}
    assert topic(root, "radio.md") == published


def test_absent_state_without_published_identities_is_a_fresh_start(root: Path) -> None:
    state_file(root).unlink()  # never ran: no state, no machine identities
    assert isinstance(MemoryStore(root).read_habits(), HabitSnapshot)


def test_the_worker_publishes_fixture_habits_into_the_next_session(root: Path) -> None:
    fixture = json.dumps([
        {"pattern_key": "routine.nap", "destination_topic": "dagritme",
         "text_nl": "Doet na de lunch een dutje.", "operation": "ADD", "new_habit_id": "h1",
         "evidence": [{"event_id": f"e{day}", "date": f"2026-10-{day}"} for day in (11, 12, 13)],
         "relations": {}},
        {"pattern_key": "routine.walk", "destination_topic": "dagritme",
         "text_nl": "Wandelt na het ontbijt.", "operation": "ADD", "new_habit_id": "h2",
         "evidence": [{"event_id": "w1", "date": "2026-10-11"}], "relations": {}},
    ])  # fmt: skip

    async def run() -> tuple[HabitPublication, str]:
        worker = MemoryWorker(MemoryStore(root), clock=lambda: NOW)
        try:
            snapshot = await worker.read_habits()
            assert isinstance(snapshot, HabitSnapshot)
            plan = merge_habits(snapshot, load_observations(fixture), CUTOFF)
            publication = await worker.publish_habits(plan)
            context = await worker.session_context()
            assert context is not None
            return publication, context.prompt
        finally:
            await worker.close()

    publication, prompt = asyncio.run(run())

    assert publication.published == ("habits/dagritme", "state/habits.md")
    assert "- Doet na de lunch een dutje. _(3x, laatst 2026-10-13)_" in prompt
    assert "Wandelt" not in prompt  # one date: still tentative
    assert "- ~~~ Wandelt na het ontbijt. _(1x, laatst 2026-10-11)_" in topic(root, "_dagritme.md")
    assert "habit:" not in prompt


def test_fixture_shape_errors_are_refused() -> None:
    with pytest.raises(ValueError, match="operation"):
        load_observations('[{"operation": "DELETE"}]')
