"""Safe publication of a habit merge plan (#31 §5, §9) and the fixture entry
point that runs merge plus publication without Gemini.

``read_habits`` captures all six topics, the analysis state and the habits
directory identity at one moment. ``publish_habits`` then takes the shared
writer lock and revalidates that whole snapshot before its first write: any
change (a caregiver edit in an unrelated topic, a deleted file or directory,
a state change) invalidates the entire plan. Each changed topic first gets
``<filename>.bak`` with its exact current bytes, then is replaced
atomically; unchanged topics keep their backups. Atomicity is per topic, so
the result names exactly which topics were published, failed or are
uncertain; replay metadata travels inside each topic, so rerunning the same
observations later recovers without double counting. Backups are never
merge inputs.
"""

import json
import os
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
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
    merge_habits,
)
from ._habit_state import STATE_NAME, AnalysisState, parse_state, render_state
from ._habits import iso_date
from ._layout import HABIT_TOPICS, FixedTopic
from ._storage import (
    PublishUncertainError,
    StorageError,
    advisory_lock,
    directory,
    read_file,
    root_directory,
    write_atomic,
)

DOMAIN = HABIT_TOPICS[0].domain
BACKUP_SUFFIX = ".bak"

type PublicationOutcome = Literal["published", "unchanged", "partial", "invalidated", "failed"]


@dataclass(frozen=True)
class HabitPublication:
    """What publication did. ``published``/``failed``/``uncertain`` name
    topic records (``habits/kranten``) or the state file; a failed topic is
    unchanged, an uncertain one was replaced but may not be durable."""

    outcome: PublicationOutcome
    published: tuple[str, ...] = ()
    failed: tuple[tuple[str, str], ...] = ()
    """(record, health-safe storage category)."""
    uncertain: tuple[str, ...] = ()
    reason: str | None = None
    """Why nothing was written (``invalidated``/``failed``): ``record_changed``
    or a storage category such as ``locked``."""


@dataclass(frozen=True)
class HabitLearning:
    plan: HabitPlan
    publication: HabitPublication


def read_habits(root: Path) -> HabitSnapshot:
    """Snapshot every habit topic and the analysis state.

    Raises ``StorageError`` when the root is missing or unsafe, a topic exists
    as both pin variants (``split_topic``), a topic is not UTF-8
    (``undecodable``) or the state does not parse (``state_corrupt``).
    """
    with root_directory(root, create=False) as root_fd:
        if root_fd is None:
            raise StorageError("storage_error")
        state_data = read_file(root_fd, STATE_NAME)
        state = AnalysisState() if state_data is None else parse_state(_decode(state_data))
        if state is None:
            raise StorageError("state_corrupt")
        with directory(root_fd, DOMAIN, create=False) as dir_fd:
            topics = tuple(_topic_file(dir_fd, topic) for topic in HABIT_TOPICS)
            return HabitSnapshot(topics, state, state_data, _identity(dir_fd))


def publish_habits(root: Path, plan: HabitPlan) -> HabitPublication:
    """Publish ``plan`` if its whole snapshot is still current (see module)."""
    snapshot = plan.snapshot
    if (
        not plan.texts
        and _next_state(plan, {f.topic.name: f.text for f in snapshot.topics}) is None
    ):
        return HabitPublication("unchanged")
    try:
        with root_directory(root, create=False) as root_fd:
            if root_fd is None:
                return HabitPublication("invalidated", reason="record_changed")
            with advisory_lock(root_fd):
                with directory(root_fd, DOMAIN, create=False) as dir_fd:
                    if _identity(dir_fd) != snapshot.directory or not _current(
                        root_fd, dir_fd, snapshot
                    ):
                        return HabitPublication("invalidated", reason="record_changed")
                with directory(root_fd, DOMAIN, create=True) as dir_fd:
                    assert dir_fd is not None
                    return _write(root_fd, dir_fd, plan)
    except StorageError as exc:
        return HabitPublication("failed", reason=exc.category)


def learn_habits(
    root: Path, observations: Sequence[HabitObservation], cutoff: date
) -> HabitLearning:
    """Merge validated observations into the current topics and publish:
    the nightly job's last step, and the verification path from fixtures
    (``load_observations``) without Gemini. Raises ``StorageError`` like
    ``read_habits`` when the snapshot cannot be read."""
    plan = merge_habits(read_habits(root), observations, cutoff)
    return HabitLearning(plan, publish_habits(root, plan))


def load_observations(text: str) -> tuple[HabitObservation, ...]:
    """Validated-candidate fixtures: a JSON array of objects with
    ``pattern_key``, ``destination_topic``, ``text_nl``, ``operation``,
    optional ``target_habit_id``/``new_habit_id``, ``evidence`` (list of
    ``{"event_id", "date": "YYYY-MM-DD"}``) and ``relations`` (protected line
    id → relation). Raises ``ValueError`` on any other shape."""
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
    if not isinstance(evidence, list) or not isinstance(relations, dict):
        raise ValueError("evidence must be a list and relations an object")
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


def _current(root_fd: int, dir_fd: int | None, snapshot: HabitSnapshot) -> bool:
    """Whether the state and both pin variants of all six topics still hold
    exactly the snapshot's bytes (absent where it saw none)."""
    if read_file(root_fd, STATE_NAME) != snapshot.state_data:
        return False
    for file in snapshot.topics:
        for name in file.topic.variants:
            expected = file.data if name == file.name else None
            actual = None if dir_fd is None else read_file(dir_fd, name)
            if actual != expected:
                return False
    return True


def _next_state(plan: HabitPlan, texts: dict[str, str]) -> AnalysisState | None:
    """The state to record after ``texts`` are in place; None if unchanged."""
    habits = habit_identities(texts.values())
    current = plan.snapshot.state
    if habits == dict(current.habits) and dict(plan.floors) == dict(current.floors):
        return None
    return AnalysisState(MappingProxyType(habits), plan.floors)


def _write(root_fd: int, dir_fd: int, plan: HabitPlan) -> HabitPublication:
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
            write_atomic(root_fd, STATE_NAME, render_state(state).encode("utf-8"))
        except StorageError as exc:
            failed.append((STATE_NAME, exc.category))
        except PublishUncertainError:
            uncertain.append(STATE_NAME)
    if not failed and not uncertain:
        return HabitPublication("published" if published else "unchanged", tuple(published))
    if published or uncertain:
        return HabitPublication("partial", tuple(published), tuple(failed), tuple(uncertain))
    return HabitPublication("failed", (), tuple(failed), reason=failed[0][1])
