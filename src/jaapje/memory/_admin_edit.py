"""Closed administrator commands, applied only under the shared writer lock."""

import os
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Literal
from zoneinfo import ZoneInfo

from ._admin import ROOT_FILES, RawRecord, domain_snapshot, read_raw
from ._admin_lines import mark_changed, mark_line
from ._habit_merge import habit_identities
from ._habit_publish import read_snapshot, remember_state
from ._habit_state import STATE_NAME, render_state
from ._index import Namespace
from ._layout import ATTRIBUTE_REGISTRY, FIXED_TOPICS, STARTER_ATTRIBUTES
from ._people import admin_identity_matches, admin_rename_person
from ._progress import BEGIN, END, parse_blocks
from ._renames import RenameJournal
from ._results import MemoryResult
from ._state import open_state
from ._storage import (
    MAX_RECORD_BYTES,
    PublishUncertainError,
    RecordChangedError,
    StorageError,
    check_directory,
    directory,
    publish,
    read_file,
    remove,
    revision,
    withdraw,
    write_atomic,
)

_LOCAL = ZoneInfo("Europe/Amsterdam")


@dataclass(frozen=True)
class EditRecord:
    record: str
    revision: str
    text: str


@dataclass(frozen=True)
class MarkLine:
    record: str
    revision: str
    line: int
    action: Literal["accept", "reject", "restore", "clear_tentative", "authoritative"]


@dataclass(frozen=True)
class RenamePerson:
    record: str
    revision: str
    attribute: str
    value: str


@dataclass(frozen=True)
class ResetRecord:
    record: str
    revision: str


@dataclass(frozen=True)
class ResetDomain:
    domain: str
    revision: str


type AdminCommand = EditRecord | MarkLine | RenamePerson | ResetRecord | ResetDomain


def apply_admin(
    root_fd: int,
    namespaces: Sequence[Namespace],
    journal: RenameJournal,
    state_dir: Path,
    command: AdminCommand,
    now: datetime,
) -> MemoryResult:
    """Validate and mutate an allowlisted record, while holding the writer lock."""
    if isinstance(command, ResetDomain):
        return _reset_domain(root_fd, namespaces, state_dir, command, now)
    raw = read_raw(root_fd, namespaces, command.record)
    if raw.status == "refused":
        return _invalid("Dit is geen veilig bewerkbaar geheugenbestand.")
    if raw.status == "unreadable":
        return MemoryResult(
            status="unavailable", message="Dit bestand kan niet veilig worden gelezen."
        )
    if raw.status == "missing" or not command.revision or raw.revision != command.revision:
        return _conflict(raw)
    try:
        if isinstance(command, RenamePerson):
            if not command.record.startswith("people/"):
                return _invalid("Hernoemen is alleen mogelijk voor personen.")
            return admin_rename_person(
                root_fd,
                journal,
                raw.path,
                command.revision,
                command.attribute,
                command.value,
            )
        if isinstance(command, ResetRecord):
            if _managed(raw.path):
                return _protected(raw.path)
            return _reset_record(root_fd, raw, state_dir, now)
        if isinstance(command, EditRecord):
            text = mark_changed(raw.text, command.text)
        else:
            if command.action not in {"accept", "reject", "restore", "clear_tentative", "authoritative"}:
                return _invalid("Kies een expliciete markerbewerking.")
            lines = raw.text.split("\n")
            count = len(lines) - (1 if raw.text.endswith("\n") else 0)
            if not 1 <= command.line <= count:
                return _invalid("Deze fysieke regel bestaat niet meer; herlaad het bestand.")
            lines[command.line - 1] = mark_line(lines[command.line - 1], command.action)
            text = "\n".join(lines)
        if _managed(raw.path) and not _same_progress(raw.text, text):
            return _protected(raw.path)
        if raw.path.startswith("people/") and not admin_identity_matches(raw.path, text):
            return MemoryResult(
                status="conflict",
                record=raw.path,
                revision=raw.revision,
                message="Naam, bijnamen en relatie moeten bij de bestandsnaam passen. "
                "Gebruik het formulier Hernoemen voor identiteitswijzigingen.",
            )
        data = text.encode("utf-8")
        if len(data) > MAX_RECORD_BYTES:
            return _invalid("Het bestand is te groot; kort het in voor opslaan.")
        if text != raw.text:
            _replace_record(root_fd, raw, data)
        return _ok(raw.path, data, "Opgeslagen.")
    except RecordChangedError:
        return _conflict(read_raw(root_fd, namespaces, command.record))


def _replace_record(root_fd: int, raw: RawRecord, data: bytes | None) -> None:
    expected = raw.text.encode("utf-8")
    if raw.path in ROOT_FILES:
        if read_file(root_fd, raw.path) != expected:
            raise RecordChangedError
        if data is None:
            remove(root_fd, raw.path)
        else:
            write_atomic(root_fd, raw.path, data)
        return
    domain, _, name = raw.path.partition("/")
    with directory(root_fd, domain, create=False) as dir_fd:
        if dir_fd is None:
            raise RecordChangedError
        if data is None:
            withdraw(root_fd, domain, dir_fd, name, expected=expected)
        else:
            publish(root_fd, domain, dir_fd, name, data, expected=expected)


def _reset_record(root_fd: int, raw: RawRecord, state_dir: Path, now: datetime) -> MemoryResult:
    domain, _, name = raw.path.partition("/")
    topic = next(
        (item for item in FIXED_TOPICS if item.domain == domain and name in item.variants),
        None,
    )
    changed = False
    data: bytes | None = None
    try:
        if domain == "habits":
            scope = topic.name if topic is not None else "habits"
            _habit_floor(root_fd, state_dir, now, scope, (raw.text,))
            changed = True
        _replace_record(root_fd, raw, None)
        changed = True
        if topic is not None:
            data = topic.empty_text.encode("utf-8")
            with directory(root_fd, domain, create=False) as dir_fd:
                if dir_fd is None:
                    raise RecordChangedError
                publish(root_fd, domain, dir_fd, name, data, expected=None)
        elif raw.path == ATTRIBUTE_REGISTRY:
            data = STARTER_ATTRIBUTES.encode("utf-8")
            if read_file(root_fd, raw.path) is not None:
                raise RecordChangedError
            write_atomic(root_fd, raw.path, data)
    except StorageError, RecordChangedError:
        if not changed:
            raise
        return MemoryResult(
            status="partial_failure",
            record=raw.path,
            message="Het wissen is niet volledig afgerond. Herlaad het bestand; "
            "een gewoontevloer is mogelijk al vastgelegd.",
        )
    return MemoryResult(
        status="ok",
        message="Bestand gewist; vaste onderwerpen zijn leeg hersteld.",
        record=raw.path,
        revision=None if data is None else revision(data),
    )


def _reset_domain(
    root_fd: int,
    namespaces: Sequence[Namespace],
    state_dir: Path,
    command: ResetDomain,
    now: datetime,
) -> MemoryResult:
    if command.domain == "books":
        return _protected("books")
    namespace = next((item for item in namespaces if item.domain == command.domain), None)
    if namespace is None:
        return _invalid("Kies een bestaande geheugenmap; de hoofdmap kan niet worden gewist.")
    try:
        current, files = domain_snapshot(root_fd, namespace)
    except StorageError as exc:
        if exc.category == "unsafe_path":
            return MemoryResult(
                status="conflict",
                message="De map bevat onverwachte of onveilige bestanden. "
                "Herstel die eerst; er is niets gewist.",
                record=command.domain,
            )
        raise
    if not command.revision or current != command.revision:
        return MemoryResult(
            status="conflict",
            message="De map is gewijzigd. Herlaad het overzicht en bevestig opnieuw.",
            record=command.domain,
            revision=current,
        )
    changed = False
    try:
        if command.domain == "habits":
            # A domain-wide floor covers even malformed/untracked habit lines.
            texts: tuple[str, ...] = ()
            _habit_floor(root_fd, state_dir, now, "habits", texts)
            changed = True
        with directory(root_fd, command.domain, create=False) as dir_fd:
            if dir_fd is not None:
                check_directory(root_fd, command.domain, dir_fd)
                if domain_snapshot(root_fd, namespace)[0] != current:
                    raise RecordChangedError
                for name, data in files:
                    withdraw(root_fd, command.domain, dir_fd, name, expected=data)
                    changed = True
                try:
                    os.rmdir(command.domain, dir_fd=root_fd)
                except OSError as exc:
                    raise StorageError("storage_error") from exc
                changed = True
                try:
                    os.fsync(root_fd)
                except OSError as exc:
                    raise PublishUncertainError from exc
        with directory(root_fd, command.domain, create=True) as dir_fd:
            assert dir_fd is not None
            for topic in FIXED_TOPICS:
                if topic.domain == command.domain:
                    publish(
                        root_fd,
                        command.domain,
                        dir_fd,
                        topic.initial_filename,
                        topic.empty_text.encode("utf-8"),
                        expected=None,
                    )
                    changed = True
        return MemoryResult(
            status="ok",
            message="Map gewist; vaste onderwerpen zijn leeg hersteld.",
            record=command.domain,
            revision=domain_snapshot(root_fd, namespace)[0],
        )
    except RecordChangedError:
        return MemoryResult(
            status="partial_failure" if changed else "conflict",
            message="De map is tijdens het wissen gewijzigd. Herlaad het overzicht; "
            "controleer welke bestanden nog bestaan.",
            record=command.domain,
            revision=domain_snapshot(root_fd, namespace)[0],
        )
    except StorageError:
        if not changed:
            raise
        return MemoryResult(
            status="partial_failure",
            message="De map is gedeeltelijk gewist; herlaad het overzicht.",
            record=command.domain,
        )


def _habit_floor(
    root_fd: int, state_dir: Path, now: datetime, scope: str, texts: tuple[str, ...]
) -> None:
    """Durably record reset floors before deleting any habit evidence."""
    snapshot = read_snapshot(root_fd, state_dir)
    state = snapshot.state
    with open_state(state_dir, create=True) as files:
        assert files is not None
        data = files.read(STATE_NAME)
        if data != snapshot.state_data:
            raise RecordChangedError
        day = now.astimezone(_LOCAL).date()
        scopes = dict(state.scope_floors)
        scopes[scope] = max(scopes.get(scope, day), day)
        # A candidate's key and destination are model proposals, not durable
        # identity. Even a record reset must prevent cross-topic resurrection.
        scopes["habits"] = max(scopes.get("habits", day), day)
        floors = dict(state.floors)
        identities = habit_identities(texts)
        keys = set(identities.values())
        if scope == "habits":
            keys.update(state.habits.values())
        for key in keys:
            floors[key] = max(floors.get(key, day), day)
        habits = {
            habit: key
            for habit, key in state.habits.items()
            if scope != "habits" and habit not in identities
        }
        next_state = replace(
            state,
            habits=MappingProxyType(habits),
            floors=MappingProxyType(floors),
            scope_floors=MappingProxyType(scopes),
            generation=state.generation + 1,
        )
        remember_state(root_fd, next_state)
        files.publish(STATE_NAME, render_state(next_state).encode("utf-8"), expected=data)


def _conflict(raw: RawRecord) -> MemoryResult:
    return MemoryResult(
        status="conflict",
        message="Dit bestand is gewijzigd of verwijderd. "
        "Herlaad de actuele inhoud; er is niets overschreven.",
        record=raw.path,
        revision=raw.revision,
    )


def _managed(path: str) -> bool:
    return path == "newspapers.md" or path.startswith("books/")


def _same_progress(previous: str, submitted: str) -> bool:
    old, new = parse_blocks(previous), parse_blocks(submitted)
    if old.malformed or new.malformed:
        return previous == submitted
    # A malformed/partial sentinel is not an annotation or a removable projection.
    for text, parsed in ((previous, old), (submitted, new)):
        if text.count(BEGIN) != len(parsed.blocks) or text.count(END) != len(parsed.blocks):
            return previous == submitted
    return [block.text for block in old.blocks] == [block.text for block in new.blocks]


def _protected(record: str) -> MemoryResult:
    return MemoryResult(
        status="protected", record=record,
        message="Beheerde voortgang kan niet raw gewijzigd of gereset worden. "
        "Gebruik gevalideerde provider/history-correcties; eigen annotaties buiten het blok blijven bewerkbaar.",
    )


def _invalid(message: str) -> MemoryResult:
    return MemoryResult(status="invalid_input", message=message)


def _ok(record: str, data: bytes, message: str) -> MemoryResult:
    return MemoryResult(status="ok", message=message, record=record, revision=revision(data))
