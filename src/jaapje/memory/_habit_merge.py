"""Deterministic habit merge (#31 §8–§9): current topics plus validated
observations become new topic texts. No I/O, clock or randomness: the same
snapshot, observations and cutoff always give the same plan, whatever order
the observations arrive in.

An evidence occasion is one distinct source date per habit; dates (and the
source events that supplied them, and which dates rest only on answers to
Jaapje's own suggestions) live in the line's replay metadata, so replaying a
day, an overlapping window or a partially published run never counts twice.
Administrator-marked (``!!!``/``xxx``) lines are never rewritten; their
identities, keys and exact normalized text block candidates in every topic,
and each candidate's semantic assessment against every marked line is
checked individually: one doubtful candidate never blocks the others.

An ADD creates a tentative ``~~~`` line, hidden from live context until it
is corroborated: ``CORROBORATION`` distinct dates, at least one with
unprompted evidence. A tentative line without new evidence for
``TENTATIVE_DAYS`` is removed and its key floored. A CONFLICT adds a pending
challenger that, corroborated the same way, supersedes its still-active
predecessor in the same topic replacement; the predecessor's other
challengers then challenge the successor, counting only evidence dated after
its activation. A proposal observation (sensitive, inferred or derived from a
proposal) creates, or by UPDATE turns its target into, a ``???`` line that
only the administrator can accept; ``???`` survives every machine rewrite.
"""

import hashlib
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from types import MappingProxyType
from typing import Literal, get_args

from ._habit_state import AnalysisState, id_high_water
from ._habits import TOKEN, HabitLine, HabitState, iso_date, normalize_text, parse_topic
from ._layout import HABIT_TOPICS, FixedTopic
from ._markdown import Marker

type Operation = Literal["NONE", "UPDATE", "ADD", "CONFLICT"]
type Relation = Literal["same", "contradicts", "unrelated", "uncertain"]
type RejectionReason = Literal[
    "invalid",
    "future_evidence",
    "protected_target",
    "protected_identity",
    "protected_text",
    "missing_assessment",
    "inconsistent_assessment",
    "uncertain_assessment",
    "protected_conflict",
    "rejected_match",
    "unknown_target",
    "inactive_target",
    "key_mismatch",
    "before_floor",
    "incompatible_operations",
    "key_in_use",
    "id_collision",
    "duplicate_text",
]

MAX_TEXT = 300
"""Longest accepted habit text, in characters."""
CORROBORATION = 3
"""Distinct source dates at which a tentative line becomes live and a
challenger supersedes its predecessor (one of them unprompted)."""
TENTATIVE_DAYS = 60
"""Days without new evidence after which a tentative line is removed."""

_ORDER = {topic.name: index for index, topic in enumerate(HABIT_TOPICS)}
_RELATIONS: frozenset[str] = frozenset(get_args(Relation.__value__))


@dataclass(frozen=True)
class SourceEvent:
    """One cited source event with its Python-derived local calendar date."""

    event_id: str
    day: date


@dataclass(frozen=True)
class HabitObservation:
    """A validated extraction candidate (#31 §8); the operation is a proposal.

    ``topic`` is the destination for ADD; NONE/UPDATE/CONFLICT stay in their
    target's topic. ``new_id`` is the caller-allocated stable id for a line
    an ADD or CONFLICT creates. ``relations`` maps every ``ProtectedLine``
    id to ``same``, ``contradicts``, ``unrelated`` or ``uncertain``.
    ``prompted`` names the evidence events that answer a heard Jaapje
    suggestion; ``proposal`` makes the line a ``???`` proposal.
    """

    pattern_key: str
    topic: str
    text: str
    operation: Operation
    evidence: tuple[SourceEvent, ...]
    relations: Mapping[str, str]
    target: str | None = None
    new_id: str | None = None
    prompted: frozenset[str] = frozenset()
    proposal: bool = False


@dataclass(frozen=True)
class TopicFile:
    """One habit topic as read: the variant in place (or the one to create)."""

    topic: FixedTopic
    name: str
    data: bytes | None
    """Exact current bytes; None when the topic is absent."""
    text: str
    """Decoded ``data``, or the empty topic when absent."""


@dataclass(frozen=True)
class HabitSnapshot:
    """All six topics, the analysis state and the habits directory identity,
    read at one moment: the merge input and what publication revalidates."""

    topics: tuple[TopicFile, ...]
    state: AnalysisState
    state_data: bytes | None
    directory: tuple[int, int] | None


@dataclass(frozen=True)
class ProtectedLine:
    """A marked line every candidate is assessed against (by ``line_id``)."""

    line_id: str
    """``<topic>@<revision>:<line number>``: bound to the topic bytes the
    model saw, so assessments of an older revision never match."""
    topic: str
    marker: Marker
    text: str
    habit_id: str | None
    key: str | None


@dataclass(frozen=True)
class Rejection:
    pattern_key: str
    reason: RejectionReason


def _no_floors() -> Mapping[str, date]:
    return MappingProxyType({})


@dataclass(frozen=True)
class HabitPlan:
    """New text for each changed topic, plus what publication must record."""

    snapshot: HabitSnapshot
    texts: Mapping[str, str]
    """Topic name → complete new text; changed topics only."""
    floors: Mapping[str, date] = field(default_factory=_no_floors)
    """Observation floors including those derived from deleted habits."""
    accepted: tuple[str, ...] = ()
    """Pattern keys merged (including replays that changed nothing)."""
    rejections: tuple[Rejection, ...] = ()

    def rejection_counts(self) -> dict[RejectionReason, int]:
        return dict(Counter(rejection.reason for rejection in self.rejections))


type _Group = list[tuple[HabitObservation, dict[str, date]]]
"""Observations with their countable events (id → source date)."""


@dataclass
class _Habit:
    """Working copy of one machine line without an administrator marker (or
    a line being created)."""

    topic: str
    habit_id: str
    key: str
    text: str
    dates: set[date]
    events: set[str]
    prompted: set[date]
    """Dates whose only evidence so far answers a Jaapje suggestion."""
    state: HabitState
    challenges: str | None
    since: date | None
    """A challenger's evidence counts towards activation only after this date
    (when its target took over from the line it originally challenged)."""
    proposal: bool
    """``???``: hidden until the administrator accepts it."""
    tentative: bool
    """``~~~``: hidden until corroborated (or accepted early)."""
    extra: tuple[tuple[str, str], ...]
    line: HabitLine | None
    applied: frozenset[str]
    changed: bool = False
    removed: bool = False


def protected_habit_lines(snapshot: HabitSnapshot) -> tuple[ProtectedLine, ...]:
    """Every marked line of every topic, in topic and line order."""
    return tuple(
        ProtectedLine(
            f"{file.topic.name}@{topic_revision(file.text)}:{number}",
            file.topic.name,
            line.marker,
            line.prose,
            line.metadata.habit_id if line.metadata else None,
            line.metadata.key if line.metadata else None,
        )
        for file in snapshot.topics
        for number, line in enumerate(parse_topic(file.text), start=1)
        if line.marker is not None
    )


@dataclass(frozen=True)
class HabitTarget:
    """A machine habit without an administrator marker that NONE/UPDATE/
    CONFLICT may target (``???``/``~~~`` lines included)."""

    habit_id: str
    topic: str
    key: str
    text: str
    state: HabitState
    challenges: str | None
    dates: tuple[date, ...]
    proposal: bool
    tentative: bool


def habit_targets(snapshot: HabitSnapshot) -> tuple[HabitTarget, ...]:
    """Every line the merge accepts as a target, in topic and line order."""
    parsed = {file.topic.name: parse_topic(file.text) for file in snapshot.topics}
    return tuple(
        HabitTarget(
            habit.habit_id,
            habit.topic,
            habit.key,
            habit.text,
            habit.state,
            habit.challenges,
            tuple(sorted(habit.dates)),
            habit.proposal,
            habit.tentative,
        )
        for habit in _machine_habits(parsed)
    )


def habit_line_ids(snapshot: HabitSnapshot) -> dict[str, bool]:
    """Every id a candidate may cite as a line it derives from → whether
    that line carries ``???``: each habit id, and ``<topic>@<revision>:<line
    number>`` for every nonblank line (the ``ProtectedLine`` form)."""
    lines: dict[str, bool] = {}
    for file in snapshot.topics:
        revision = topic_revision(file.text)
        for number, line in enumerate(parse_topic(file.text), start=1):
            if not line.raw.strip():
                continue
            lines[f"{file.topic.name}@{revision}:{number}"] = line.prefix.proposal
            if line.metadata is not None:
                habit_id = line.metadata.habit_id
                lines[habit_id] = lines.get(habit_id, False) or line.prefix.proposal
    return lines


def allocate_habit_ids(snapshot: HabitSnapshot, count: int) -> tuple[str, ...]:
    """``count`` fresh ``h<N>`` ids for ADD/CONFLICT ``new_id``s, numbered
    above every id the topics (marked lines included) or the analysis state
    know, so a deleted habit's id is never reused."""
    known = set(habit_identities(file.text for file in snapshot.topics)) | set(
        snapshot.state.habits
    )
    start = id_high_water(known, snapshot.state.id_high_water)
    return tuple(f"h{number}" for number in range(start + 1, start + 1 + count))


def _machine_habits(parsed: Mapping[str, Sequence[HabitLine]]) -> Iterator[_Habit]:
    """Unmarked lines with usable replay metadata whose id is unique."""
    ids = Counter(
        line.metadata.habit_id for lines in parsed.values() for line in lines if line.metadata
    )
    for topic, lines in parsed.items():
        for line in lines:
            if line.marker is None and line.metadata and ids[line.metadata.habit_id] == 1:
                habit = _habit(topic, line)
                if habit is not None:
                    yield habit


def habit_protection_reason(
    protected: Sequence[ProtectedLine], observation: HabitObservation
) -> RejectionReason | None:
    """Shared extraction/merge protection checks; no mutation or evidence counting."""
    ids = {line.habit_id for line in protected if line.habit_id}
    if observation.target in ids:
        return "protected_target"
    keys = {line.key for line in protected if line.key}
    if observation.pattern_key in keys or observation.new_id in ids:
        return "protected_identity"
    if normalize_text(observation.text) in {normalize_text(p.text) for p in protected}:
        return "protected_text"
    relations = observation.relations
    lines = {line.line_id: line for line in protected}
    if lines.keys() - relations.keys():
        return "missing_assessment"
    if relations.keys() - lines.keys() or not set(relations.values()) <= _RELATIONS:
        return "inconsistent_assessment"
    if "uncertain" in relations.values():
        return "uncertain_assessment"
    for line_id, relation in relations.items():
        match lines[line_id].marker, relation:
            case "authoritative", "same" | "contradicts":
                return "protected_conflict"
            case "rejected", "same":
                return "rejected_match"
            case _:
                pass
    return None


def topic_revision(text: str) -> str:
    """The revision in line ids (``<topic>@<revision>:<line number>``)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def habit_identities(texts: Iterable[str]) -> dict[str, str]:
    """Habit id → pattern key for every line with valid replay metadata."""
    identities: dict[str, str] = {}
    for text in texts:
        for line in parse_topic(text):
            if line.metadata is not None:
                identities.setdefault(line.metadata.habit_id, line.metadata.key)
    return identities


def merge_habits(
    snapshot: HabitSnapshot, observations: Sequence[HabitObservation], cutoff: date
) -> HabitPlan:
    """Merge ``observations`` into ``snapshot``. ``cutoff`` is the first local
    date not covered by the run: later evidence is refused, and a habit that
    vanished since the last publication floors its key at the day before."""
    return _Merge(snapshot, cutoff).run(observations)


def _events(value: str) -> set[str] | None:
    items = [item.strip() for item in value.split(",") if item.strip()]
    return set(items) if all(TOKEN.fullmatch(item) for item in items) else None


def _clean_text(text: str) -> bool:
    """A single line of plain prose without sigils that renders back to itself."""
    if not text or len(text) > MAX_TEXT or "<!--" in text or "-->" in text:
        return False
    if any(character in text for character in "\r\n"):
        return False
    (line,) = parse_topic(f"- {text}")
    return not line.prefix.markers and line.suffix is None and line.prose == text


class _Merge:
    def __init__(self, snapshot: HabitSnapshot, cutoff: date) -> None:
        self.snapshot = snapshot
        self.cutoff = cutoff
        self.protected = protected_habit_lines(snapshot)
        self.parsed = {file.topic.name: parse_topic(file.text) for file in snapshot.topics}
        all_lines = [line for lines in self.parsed.values() for line in lines]
        ids = Counter(line.metadata.habit_id for line in all_lines if line.metadata)
        self.known: set[str] = set(ids) | set(snapshot.state.habits)
        self.habits: dict[str, _Habit] = {
            habit.habit_id: habit for habit in _machine_habits(self.parsed)
        }
        self.texts: set[str] = {
            line.normalized for line in all_lines if line.marker is None and line.normalized
        }
        self.floors: dict[str, date] = dict(snapshot.state.floors)
        last = cutoff - timedelta(days=1)
        for habit_id, key in snapshot.state.habits.items():
            if habit_id not in ids:
                self.floors[key] = max(self.floors.get(key, last), last)
        self.rejections: list[Rejection] = []
        self.accepted: list[str] = []

    def run(self, observations: Sequence[HabitObservation]) -> HabitPlan:
        valid: _Group = []
        for observation in sorted(observations, key=_order):
            events = self._check(observation)
            if isinstance(events, dict):
                valid.append((observation, events))
            else:
                self._reject(observation, events)
        for group in self._compatible(valid):
            self._apply(group)
        self._promote()
        self._expire()
        return HabitPlan(
            self.snapshot,
            MappingProxyType(self._render()),
            MappingProxyType(self.floors),
            tuple(sorted(set(self.accepted))),
            tuple(sorted(self.rejections, key=lambda item: (item.pattern_key, item.reason))),
        )

    def _reject(self, observation: HabitObservation, reason: RejectionReason) -> None:
        self.rejections.append(Rejection(observation.pattern_key, reason))

    def _check(self, observation: HabitObservation) -> dict[str, date] | RejectionReason:
        """The observation's countable events (id → date), or why it is refused."""
        events: dict[str, date] = {}
        for event in observation.evidence:
            counted = events.setdefault(event.event_id, event.day)
            if not TOKEN.fullmatch(event.event_id) or counted != event.day:
                return "invalid"
        if not _well_formed(observation) or not events:
            return "invalid"
        if max(events.values()) >= self.cutoff:
            return "future_evidence"
        if reason := habit_protection_reason(self.protected, observation):
            return reason
        if reason := self._target(observation):
            return reason
        target = self.habits.get(observation.target) if observation.target is not None else None
        topic = target.topic if target is not None else observation.topic
        floors = [
            floor
            for floor in (
                self.floors.get(observation.pattern_key),
                self.snapshot.state.scope_floors.get(topic),
                self.snapshot.state.scope_floors.get("habits"),
            )
            if floor is not None
        ]
        floor = max(floors) if floors else None
        if floor is not None:
            events = {event: day for event, day in events.items() if day > floor}
            if not events:
                return "before_floor"
        return events

    def _target(self, observation: HabitObservation) -> RejectionReason | None:
        if observation.operation == "ADD":
            return None
        assert observation.target is not None
        target = self.habits.get(observation.target)
        if target is None:
            return "unknown_target"
        if observation.operation == "CONFLICT":
            return None if target.state == "active" else "inactive_target"
        if target.state == "superseded":
            return "inactive_target"
        return "key_mismatch" if target.key != observation.pattern_key else None

    def _compatible(self, valid: _Group) -> list[_Group]:
        """Group by key; refuse every group whose operations contradict each
        other, including an UPDATE and a CONFLICT on one target."""
        groups: dict[str, _Group] = {}
        for item in valid:
            groups.setdefault(item[0].pattern_key, []).append(item)
        accepted: list[_Group] = []
        for group in groups.values():
            if _consistent([observation for observation, _ in group]):
                accepted.append(group)
            else:
                for observation, _ in group:
                    self._reject(observation, "incompatible_operations")
        operations: dict[str, set[Operation]] = {}
        for group in accepted:
            for observation, _ in group:
                if observation.target is not None:
                    operations.setdefault(observation.target, set()).add(observation.operation)
        contested = {target for target, ops in operations.items() if {"UPDATE", "CONFLICT"} <= ops}
        result: list[_Group] = []
        for group in accepted:
            if group[0][0].target in contested:
                for observation, _ in group:
                    self._reject(observation, "incompatible_operations")
            else:
                result.append(group)
        return result

    def _apply(self, group: _Group) -> None:
        first = group[0][0]
        merged: dict[str, date] = {}
        for observation, events in group:
            if observation.operation != "UPDATE":
                merged.update(events)
        prompted = frozenset(event for observation, _ in group for event in observation.prompted)
        match first.operation:
            case "ADD":
                self._add(group, merged, prompted)
            case "CONFLICT":
                self._challenge(group, merged, prompted)
            case "NONE" | "UPDATE":
                assert first.target is not None
                target = self.habits[first.target]
                _reinforce(target, merged, prompted)
                updates = [(o, e) for o, e in group if o.operation == "UPDATE"]
                refused = bool(updates) and not self._update(target, updates)
                if not refused or len(updates) < len(group):
                    self.accepted.append(first.pattern_key)

    def _add(self, group: _Group, events: dict[str, date], prompted: frozenset[str]) -> None:
        first = group[0][0]
        same_key = [habit for habit in self.habits.values() if habit.key == first.pattern_key]
        active = [habit for habit in same_key if habit.state == "active"]
        if len(active) == 1:
            _reinforce(active[0], events, prompted)
            self.accepted.append(first.pattern_key)
            return
        if same_key:
            self._reject_all(group, "key_in_use")
            return
        self._create(group, events, prompted, first.topic, "active", None)

    def _challenge(self, group: _Group, events: dict[str, date], prompted: frozenset[str]) -> None:
        first = group[0][0]
        assert first.target is not None
        challengers = [
            habit
            for habit in self.habits.values()
            if habit.state == "pending"
            and habit.challenges == first.target
            and habit.key == first.pattern_key
        ]
        if len(challengers) > 1:
            self._reject_all(group, "key_in_use")
        elif challengers:
            _reinforce(challengers[0], events, prompted)
            self.accepted.append(first.pattern_key)
        else:
            topic = self.habits[first.target].topic
            self._create(group, events, prompted, topic, "pending", first.target)

    def _create(
        self,
        group: _Group,
        events: dict[str, date],
        prompted: frozenset[str],
        topic: str,
        state: HabitState,
        challenges: str | None,
    ) -> None:
        """A new line: an ADD starts tentative (``~~~``), a challenger pending;
        either is a ``???`` proposal when any observation in ``group`` is, and a
        challenger also when the line it challenges is (only the administrator
        decides a proposal)."""
        first = group[0][0]
        assert first.new_id is not None
        normalized = normalize_text(first.text)
        if first.new_id in self.known:
            self._reject_all(group, "id_collision")
        elif normalized in self.texts:
            self._reject_all(group, "duplicate_text")
        else:
            self.known.add(first.new_id)
            self.texts.add(normalized)
            self.habits[first.new_id] = _Habit(
                topic=topic,
                habit_id=first.new_id,
                key=first.pattern_key,
                text=first.text,
                dates=set(events.values()),
                events=set(events),
                prompted=_prompted_days(events, prompted),
                state=state,
                challenges=challenges,
                since=None,
                proposal=any(observation.proposal for observation, _ in group)
                or (challenges is not None and self.habits[challenges].proposal),
                tentative=state == "active",
                extra=(),
                line=None,
                applied=frozenset(),
                changed=True,
            )
            self.accepted.append(first.pattern_key)

    def _update(self, target: _Habit, updates: _Group) -> bool:
        """Reword ``target`` (keeping identity and evidence) unless every
        cited event already reached it: a replay never rewords. A proposal
        update makes the line a ``???`` proposal again; ``???`` and ``~~~``
        otherwise stay as they are. False when the new wording is refused."""
        fresh = {event for _, events in updates for event in events} - target.applied
        if not fresh:
            return True
        text = updates[0][0].text
        normalized = normalize_text(text)
        proposal = any(observation.proposal for observation, _ in updates)
        if normalized != normalize_text(target.text):
            if normalized in self.texts:
                self._reject_all(updates, "duplicate_text")
                return False
            self.texts.add(normalized)
            target.text = text
        elif not proposal or target.proposal:
            return True
        target.proposal = target.proposal or proposal
        target.events |= fresh
        target.changed = True
        return True

    def _reject_all(self, group: _Group, reason: RejectionReason) -> None:
        for observation, _ in group:
            self._reject(observation, reason)

    def _promote(self) -> None:
        """A tentative (``~~~``) line loses its sigil once corroborated (see
        ``_corroborated``). A corroborated pending challenger supersedes its
        active predecessor in the same topic. Among several, the earliest
        third date wins, then more dates, then the most recent date; a full
        tie waits for later evidence. The predecessor's other challengers are
        reclassified against the successor: only their evidence dated after
        its activation counts, and none activates in this run."""
        for habit in self.habits.values():
            if habit.tentative and _corroborated(habit):
                habit.tentative, habit.changed = False, True
        contenders: dict[str, list[_Habit]] = {}
        for habit in self.habits.values():
            if habit.state != "pending" or habit.challenges is None:
                continue
            target = self.habits.get(habit.challenges)
            if target is None or target.state != "active" or target.topic != habit.topic:
                continue
            if _corroborated(habit):
                contenders.setdefault(habit.challenges, []).append(habit)
        for target_id, items in sorted(contenders.items()):
            items.sort(key=_rank)
            if len(items) > 1 and _rank(items[0])[:3] == _rank(items[1])[:3]:
                continue
            winner, target = items[0], self.habits[target_id]
            target.state, winner.state = "superseded", "active"
            target.changed = winner.changed = True
            activated = _counting(winner)[CORROBORATION - 1]
            for habit in self.habits.values():
                if habit.state == "pending" and habit.challenges == target_id:
                    habit.challenges, habit.since = winner.habit_id, activated
                    habit.changed = True

    def _expire(self) -> None:
        """Remove ``~~~`` lines without evidence for ``TENTATIVE_DAYS`` before
        the cutoff, flooring their keys like any deleted machine habit so their
        old evidence cannot bring them back. A removed line's pending
        challengers become tentative habits of their own."""
        last = self.cutoff - timedelta(days=1)
        expired = [
            habit
            for habit in self.habits.values()
            if habit.tentative and (self.cutoff - max(habit.dates)).days > TENTATIVE_DAYS
        ]
        for habit in expired:
            habit.removed = habit.changed = True
            self.floors[habit.key] = max(self.floors.get(habit.key, last), last)
            for challenger in self.habits.values():
                if challenger.state == "pending" and challenger.challenges == habit.habit_id:
                    challenger.state, challenger.challenges, challenger.since = "active", None, None
                    challenger.tentative = challenger.changed = True

    def _render(self) -> dict[str, str]:
        texts: dict[str, str] = {}
        for file in self.snapshot.topics:
            topic = file.topic.name
            text = file.text
            for habit in sorted(
                (h for h in self.habits.values() if h.topic == topic and h.changed and h.line),
                key=_start,
                reverse=True,
            ):
                line = habit.line
                assert line is not None
                if habit.removed:
                    newline = text.find("\n", line.end)
                    text = text[: line.start] + text[len(text) if newline < 0 else newline + 1 :]
                else:
                    text = text[: line.start] + _render_line(habit) + text[line.end :]
            created = sorted(
                (
                    h
                    for h in self.habits.values()
                    if h.line is None and h.topic == topic and not h.removed
                ),
                key=lambda h: (min(h.dates), h.key),
            )
            if created:
                newline = "\r\n" if "\r\n" in text else "\n"
                if text and not text.endswith("\n"):
                    text += newline
                text += "".join(_render_line(habit) + newline for habit in created)
            if text != file.text:
                texts[topic] = text
        return texts


def _start(habit: _Habit) -> int:
    assert habit.line is not None
    return habit.line.start


def _order(observation: HabitObservation) -> tuple[object, ...]:
    days = [event.day for event in observation.evidence]
    return (
        min(days, default=date.min),
        _ORDER.get(observation.topic, len(_ORDER)),
        observation.pattern_key,
        observation.operation,
        observation.target or "",
        observation.new_id or "",
        observation.text,
        sorted((event.day, event.event_id) for event in observation.evidence),
        sorted(observation.prompted),
        observation.proposal,
    )


def _well_formed(observation: HabitObservation) -> bool:
    if observation.topic not in _ORDER or not TOKEN.fullmatch(observation.pattern_key):
        return False
    if not _clean_text(observation.text):
        return False
    if not observation.prompted <= {event.event_id for event in observation.evidence}:
        return False
    target, new_id = observation.target, observation.new_id
    match observation.operation:
        case "ADD":
            return target is None and new_id is not None and bool(TOKEN.fullmatch(new_id))
        case "CONFLICT":
            return (
                target is not None
                and new_id is not None
                and bool(TOKEN.fullmatch(target))
                and bool(TOKEN.fullmatch(new_id))
            )
        case "NONE" | "UPDATE":
            return target is not None and new_id is None and bool(TOKEN.fullmatch(target))


def _consistent(group: list[HabitObservation]) -> bool:
    """One key: all ADD with one text, all CONFLICT on one target with one
    text, or NONE/UPDATE on one target with at most one new wording."""
    operations = {observation.operation for observation in group}
    if len({observation.target for observation in group}) > 1:
        return False
    texts = {normalize_text(o.text) for o in group if o.operation in {"ADD", "CONFLICT", "UPDATE"}}
    if operations == {"ADD"}:
        return len(texts) == 1 and len({observation.topic for observation in group}) == 1
    if operations == {"CONFLICT"}:
        return len(texts) == 1
    return operations <= {"NONE", "UPDATE"} and len(texts) <= 1


def _habit(topic: str, line: HabitLine) -> _Habit | None:
    """The machine habit on ``line``; None when its replay metadata lacks a
    state or carries unreadable merge fields (prose is kept, nothing counts)."""
    metadata, state = line.metadata, line.state
    if metadata is None or state is None:
        return None
    extra = dict(metadata.extra)
    events = _events(extra.get("events", ""))
    challenges = extra.get("challenges")
    since = None if "since" not in extra else iso_date(extra["since"])
    prompted = _dates(extra.get("prompted", ""))
    if events is None or (challenges is not None and not TOKEN.fullmatch(challenges)):
        return None
    if "since" in extra and since is None:
        return None
    if prompted is None or not prompted <= set(metadata.dates):
        return None
    return _Habit(
        topic=topic,
        habit_id=metadata.habit_id,
        key=metadata.key,
        text=line.prose,
        dates=set(metadata.dates),
        events=events,
        prompted=prompted,
        state=state,
        challenges=challenges,
        since=since,
        proposal=line.prefix.proposal,
        tentative=line.prefix.tentative,
        extra=tuple(item for item in metadata.extra if item[0] not in _MERGE_FIELDS),
        line=line,
        applied=frozenset(events),
    )


_MERGE_FIELDS = frozenset({"events", "challenges", "since", "prompted"})


def _dates(value: str) -> set[date] | None:
    items = [iso_date(item.strip()) for item in value.split(",") if item.strip()]
    valid = {item for item in items if item is not None}
    return valid if len(valid) == len(items) else None


def _counting(habit: _Habit) -> list[date]:
    """The sorted dates that count towards activating a challenger."""
    return sorted(day for day in habit.dates if habit.since is None or day > habit.since)


def _corroborated(habit: _Habit) -> bool:
    """At least ``CORROBORATION`` counting dates, one of them with unprompted
    evidence: answers to Jaapje's own suggestions alone never promote."""
    counting = _counting(habit)
    return len(counting) >= CORROBORATION and any(day not in habit.prompted for day in counting)


def _rank(habit: _Habit) -> tuple[date, int, int, str]:
    counting = _counting(habit)
    return (counting[CORROBORATION - 1], -len(counting), -counting[-1].toordinal(), habit.habit_id)


def _prompted_days(events: Mapping[str, date], prompted: frozenset[str]) -> set[date]:
    """Dates whose only evidence among ``events`` answers a Jaapje suggestion."""
    return {day for day in events.values()} - {
        day for event, day in events.items() if event not in prompted
    }


def _reinforce(habit: _Habit, events: dict[str, date], prompted: frozenset[str]) -> None:
    """Count each previously unseen date once; events on dates already
    counted add nothing, so a replayed day changes no byte. The one exception
    is monotonic: a new event on a date known only from prompted answers is
    recorded, and when it is unprompted the date becomes unprompted. An event
    the line already holds never changes its date's status, so a replay that
    loses the prompted tag cannot promote anything."""
    fresh = {event: day for event, day in events.items() if day not in habit.dates}
    seen = {
        event: day
        for event, day in events.items()
        if day in habit.prompted and event not in habit.events
    }
    upgraded = {event: day for event, day in seen.items() if event not in prompted}
    if fresh or seen:
        habit.dates |= set(fresh.values())
        habit.events |= set(fresh) | set(seen)
        habit.prompted = (habit.prompted - set(upgraded.values())) | _prompted_days(fresh, prompted)
        habit.changed = True


def _render_line(habit: _Habit) -> str:
    dates = sorted(habit.dates)
    fields = [
        f"id={habit.habit_id}",
        f"key={habit.key}",
        "dates=" + ",".join(day.isoformat() for day in dates),
    ]
    if habit.events:
        fields.append("events=" + ",".join(sorted(habit.events)))
    if habit.prompted:
        fields.append("prompted=" + ",".join(day.isoformat() for day in sorted(habit.prompted)))
    if habit.challenges:
        fields.append(f"challenges={habit.challenges}")
    if habit.since:
        fields.append(f"since={habit.since.isoformat()}")
    fields.extend(f"{name}={value}" for name, value in habit.extra)
    fields.append(f"state={habit.state}")
    suffix = f"_({len(dates)}x, laatst {dates[-1].isoformat()})_"
    return f"{_prefix(habit)}{habit.text} {suffix} <!-- habit:{'; '.join(fields)} -->"


def _prefix(habit: _Habit) -> str:
    """Structure and sigils: an existing line keeps its exact prefix bytes
    unless its ``???``/``~~~`` sigils change."""
    sigils = ("??? " if habit.proposal else "") + ("~~~ " if habit.tentative else "")
    line = habit.line
    if line is None:
        return "- " + sigils
    if (line.prefix.proposal, line.prefix.tentative) == (habit.proposal, habit.tentative):
        return line.raw[: line.prefix.text]
    return line.raw[: line.prefix.body] + sigils
