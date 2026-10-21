"""Safe publication of a habit merge plan (#31 §5, §9) and validated-candidate
fixtures for running merge plus publication without Gemini.

``read_snapshot`` captures all six topics, the analysis state and the habits
directory identity at one moment; the nightly job builds its extraction
prompt from that snapshot and merges against the same one, so the plan
always describes the text the model assessed. ``publish_plan`` runs under the
shared writer lock (``MemoryStore.publish_habits``) and revalidates that whole
snapshot before its first write: any change (a caregiver edit in an unrelated
topic, a re-pin, a deleted file or directory, a state change) invalidates the
entire plan. Each changed topic first gets ``<filename>.bak`` with its exact
current bytes, then is replaced atomically; unchanged topics keep their
backups. Atomicity is per topic, so the result names exactly which files
were published, failed or are uncertain; replay metadata travels inside each
topic, so rerunning the same observations recovers without double counting.
Backups are never merge inputs.
"""

import json
import os
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Literal, cast

from ._habit_merge import (
    HabitObservation,
    HabitPlan,
    HabitSnapshot,
    SourceEvent,
    TopicFile,
    habit_identities,
)
from ._habit_state import STATE_NAME, AnalysisState, id_high_water, parse_state, render_state
from ._habits import iso_date
from ._layout import HABIT_TOPICS, FixedTopic
from ._state import open_state
from ._storage import (
    PublishUncertainError,
    RecordChangedError,
    StorageError,
    directory,
    read_file,
    write_atomic,
)

DOMAIN = HABIT_TOPICS[0].domain
BACKUP_SUFFIX = ".bak"
STATE_RECORD = f"state/{STATE_NAME}"
"""How publication reports the analysis state file."""

type PublicationOutcome = Literal[
    "published", "unchanged", "partial", "uncertain", "invalidated", "failed"
]


@dataclass(frozen=True)
class HabitPublication:
    """What publication did. ``published``/``failed``/``uncertain`` name
    topic records (``habits/kranten``) or ``STATE_RECORD``; a failed file is
    unchanged, an uncertain one was replaced but may not be durable."""

    outcome: PublicationOutcome
    published: tuple[str, ...] = ()
    failed: tuple[tuple[str, str], ...] = ()
    """(record, health-safe storage category)."""
    uncertain: tuple[str, ...] = ()
    reason: str | None = None
    """Why nothing was written (``invalidated``/``failed``/``uncertain``),
    e.g. ``record_changed``, ``unavailable``, ``busy`` or ``timeout``."""


@dataclass(frozen=True)
class HabitsUnreadable:
    """The habit snapshot could not be read safely: a storage category,
    ``split_topic``, ``undecodable``, ``state_corrupt`` or ``timeout``."""

    reason: str


def read_snapshot(root_fd: int | None, state_dir: Path) -> HabitSnapshot:
    """Every habit topic and the analysis state; an absent root, directory or
    state is empty. Raises ``StorageError`` when a topic exists as both pin
    variants (``split_topic``), is not UTF-8 (``undecodable``) or the state
    does not parse (``state_corrupt``)."""
    state_data = _read_state(state_dir)
    state = AnalysisState() if state_data is None else parse_state(_decode(state_data))
    if state is None:
        raise StorageError("state_corrupt")
    with directory(root_fd, DOMAIN, create=False) as dir_fd:
        topics = tuple(_topic_file(dir_fd, topic) for topic in HABIT_TOPICS)
        return HabitSnapshot(topics, state, state_data, _identity(dir_fd))


def changes(plan: HabitPlan) -> bool:
    """Whether publishing ``plan`` would write anything."""
    current = {file.topic.name: file.text for file in plan.snapshot.topics}
    return bool(plan.texts) or _next_state(plan, current) is not None


def publish_plan(root_fd: int, state_dir: Path, plan: HabitPlan) -> HabitPublication:
    """Publish ``plan`` if its whole snapshot is still current (see module);
    call holding the writer lock."""
    snapshot = plan.snapshot
    if _read_state(state_dir) != snapshot.state_data:
        return HabitPublication("invalidated", reason="record_changed")
    with directory(root_fd, DOMAIN, create=False) as dir_fd:
        if _identity(dir_fd) != snapshot.directory or not _topics_current(dir_fd, snapshot):
            return HabitPublication("invalidated", reason="record_changed")
        if dir_fd is not None:
            return _write(dir_fd, state_dir, plan)
    with directory(root_fd, DOMAIN, create=True) as dir_fd:
        assert dir_fd is not None
        return _write(dir_fd, state_dir, plan)


def load_observations(text: str) -> tuple[HabitObservation, ...]:
    """Validated-candidate fixtures: a JSON array of objects with
    ``pattern_key``, ``destination_topic``, ``text_nl``, ``operation``,
    optional ``target_habit_id``/``new_habit_id``, ``evidence`` (list of
    ``{"event_id", "date": "YYYY-MM-DD"}``), ``relations`` (protected line
    id → relation), optional ``prompted_evidence_event_ids`` (list) and
    ``proposal`` (bool). Raises ``ValueError`` on any other shape."""
    items = json.loads(text)
    if not isinstance(items, list):
        raise ValueError("fixture must be a JSON array")
    return tuple(_observation(item) for item in cast(list[object], items))


def _observation(item: object) -> HabitObservation:
    if not isinstance(item, dict):
        raise ValueError("observation must be an object")
    fields = cast(dict[str, object], item)
    operation = fields.get("operation")
    if operation not in ("NONE", "UPDATE", "ADD", "CONFLICT"):
        raise ValueError(f"unknown operation: {operation!r}")
    evidence = fields.get("evidence")
    relations = fields.get("relations")
    prompted = fields.get("prompted_evidence_event_ids", [])
    proposal = fields.get("proposal", False)
    if not isinstance(evidence, list) or not isinstance(relations, dict):
        raise ValueError("evidence must be a list and relations an object")
    if not isinstance(prompted, list) or not isinstance(proposal, bool):
        raise ValueError("prompted evidence must be a list and proposal a boolean")
    return HabitObservation(
        pattern_key=_string(fields, "pattern_key"),
        topic=_string(fields, "destination_topic"),
        text=_string(fields, "text_nl"),
        operation=operation,
        evidence=tuple(_event(event) for event in cast(list[object], evidence)),
        relations={
            str(line_id): str(relation)
            for line_id, relation in cast(dict[object, object], relations).items()
        },
        target=_optional(fields, "target_habit_id"),
        new_id=_optional(fields, "new_habit_id"),
        prompted=frozenset(str(event) for event in cast(list[object], prompted)),
        proposal=proposal,
    )


def _event(item: object) -> SourceEvent:
    if not isinstance(item, dict):
        raise ValueError("evidence entries must be objects")
    fields = cast(dict[str, object], item)
    day = iso_date(_string(fields, "date"))
    if day is None:
        raise ValueError("evidence date must be YYYY-MM-DD")
    return SourceEvent(_string(fields, "event_id"), day)


def _string(fields: dict[str, object], name: str) -> str:
    value = fields.get(name)
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    return value


def _optional(fields: dict[str, object], name: str) -> str | None:
    return None if fields.get(name) is None else _string(fields, name)


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise StorageError("undecodable") from None


def _read_state(state_dir: Path) -> bytes | None:
    with open_state(state_dir, create=False) as state:
        return None if state is None else state.read(STATE_NAME)


def _identity(dir_fd: int | None) -> tuple[int, int] | None:
    if dir_fd is None:
        return None
    status = os.fstat(dir_fd)
    return status.st_dev, status.st_ino


def _topic_file(dir_fd: int | None, topic: FixedTopic) -> TopicFile:
    present = [
        (name, data)
        for name in topic.variants
        if dir_fd is not None and (data := read_file(dir_fd, name)) is not None
    ]
    if len(present) > 1:
        raise StorageError("split_topic")
    if not present:
        return TopicFile(topic, topic.initial_filename, None, topic.empty_text)
    name, data = present[0]
    return TopicFile(topic, name, data, _decode(data))


def _topics_current(dir_fd: int | None, snapshot: HabitSnapshot) -> bool:
    """Whether both pin variants of all six topics still hold exactly the
    snapshot's bytes (absent where it saw none)."""
    for file in snapshot.topics:
        for name in file.topic.variants:
            expected = file.data if name == file.name else None
            actual = None if dir_fd is None else read_file(dir_fd, name)
            if actual != expected:
                return False
    return True


def _next_state(plan: HabitPlan, texts: dict[str, str]) -> AnalysisState | None:
    """The state to record once ``texts`` are in place; None if unchanged."""
    habits = habit_identities(texts.values())
    current = plan.snapshot.state
    # Capture both the previous identities and those actually published, including
    # legacy state without an explicit mark, before replacing the current mapping.
    known = (
        set(current.habits)
        | set(habits)
        | set(habit_identities(file.text for file in plan.snapshot.topics))
    )
    high_water = id_high_water(known, current.id_high_water)
    if (
        habits == dict(current.habits)
        and dict(plan.floors) == dict(current.floors)
        and high_water == current.id_high_water
    ):
        return None
    return AnalysisState(
        habits=MappingProxyType(habits),
        floors=plan.floors,
        scope_floors=current.scope_floors,
        generation=current.generation,
        id_high_water=high_water,
    )


def _write(dir_fd: int, state_dir: Path, plan: HabitPlan) -> HabitPublication:
    published: list[str] = []
    failed: list[tuple[str, str]] = []
    uncertain: list[str] = []
    in_place = {file.topic.name: file.text for file in plan.snapshot.topics}
    for file in plan.snapshot.topics:
        text = plan.texts.get(file.topic.name)
        if text is None:
            continue
        record = file.topic.record
        try:
            if file.data is not None:
                write_atomic(dir_fd, file.name + BACKUP_SUFFIX, file.data)
        except StorageError as exc:
            failed.append((record, exc.category))
            continue
        except PublishUncertainError:
            failed.append((record, "backup_uncertain"))
            continue
        try:
            write_atomic(dir_fd, file.name, text.encode("utf-8"))
        except StorageError as exc:
            failed.append((record, exc.category))
            continue
        except PublishUncertainError:
            uncertain.append(record)
        else:
            published.append(record)
        in_place[file.topic.name] = text
    state = _next_state(plan, in_place)
    if state is not None:
        try:
            with open_state(state_dir, create=True) as files:
                assert files is not None
                data = render_state(state).encode("utf-8")
                files.publish(STATE_NAME, data, expected=plan.snapshot.state_data)
        except StorageError as exc:
            failed.append((STATE_RECORD, exc.category))
        except RecordChangedError:
            failed.append((STATE_RECORD, "record_changed"))
        except PublishUncertainError:
            uncertain.append(STATE_RECORD)
        else:
            published.append(STATE_RECORD)
    report = (tuple(published), tuple(failed), tuple(uncertain))
    if failed:
        if published or uncertain:
            return HabitPublication("partial", *report)
        return HabitPublication("failed", *report, reason=failed[0][1])
    if uncertain:
        return HabitPublication("uncertain", *report)
    return HabitPublication("published" if published else "unchanged", *report)
