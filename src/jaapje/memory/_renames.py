"""Application renames (#46): durable intents, crash recovery and pinning.

A rename (a person's identity change or an administrator's pin/unpin) never
overwrites a destination and never leaves two live records or none. Holding
the writer lock, and only while no other rename is pending, it first durably
records the intent (domain, old and new filename, expected revisions) in
``renames.md`` in the operational-state directory, then links the new record
into place without replacement, checks the old record is still the planned
one, removes it, and only then clears the intent.

``recover`` runs under the lock before every application write and at
startup, before discovery is relied on. From the files' revisions it finishes
a rename whose two files are both as planned and clears one that left a single
live record; neither, or both with one changed (an editor touched a file
mid-rename), stays pending for the administrator and blocks application
writes to that domain and every rename. External renames and pin changes need
nothing here: every operation rescans.
"""

import unicodedata
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote

from ._index import PIN, Found, Namespace, Refused, Stale, Unreadable, is_record_name, lookup
from ._layout import DOMAINS
from ._markdown import owned_fields
from ._results import MemoryResult, record_changed, unavailable
from ._state import open_state
from ._storage import (
    PublishUncertainError,
    RecordChangedError,
    StorageError,
    check_directory,
    create_exclusive,
    directory,
    name_fits,
    read_file,
    remove,
    revision,
)

JOURNAL = "renames.md"
_WHERE = f"{JOURNAL} in de toestandsmap van het geheugen (standaard memory/.state)"
_FIELDS = ("domain", "source", "destination", "source_revision", "destination_revision")
_HEADING = "# Hernoeming\n\n"
CLEARED = (_HEADING + "Er is geen hernoeming bezig.\n").encode()
_PENDING = (
    "Bezig. Jaapje maakt deze hernoeming zelf af of ongedaan. Lukt dat niet, zorg dan dat "
    "alleen het juiste bestand bestaat en verwijder dit bestand.\n\n"
)


@dataclass(frozen=True)
class RenameJournal:
    """``renames.md`` in the operational-state directory (``_state``)."""

    state_dir: Path

    def read(self) -> bytes | None:
        with open_state(self.state_dir, create=False) as state:
            return None if state is None else state.read(JOURNAL)

    def publish(self, data: bytes, *, expected: bytes | None) -> None:
        with open_state(self.state_dir, create=True) as state:
            assert state is not None
            state.publish(JOURNAL, data, expected=expected)


@dataclass(frozen=True)
class Intent:
    domain: str
    source: str
    destination: str
    source_revision: str
    destination_revision: str

    @property
    def records(self) -> tuple[str, str]:
        return f"{self.domain}/{self.source}", f"{self.domain}/{self.destination}"

    def render(self) -> bytes:
        values = {
            **vars(self),
            "source": _encode(self.source),
            "destination": _encode(self.destination),
        }
        fields = "".join(f"- {key}: {values[key]}\n" for key in _FIELDS)
        return (_HEADING + _PENDING + fields).encode()


@dataclass(frozen=True)
class Unresolved:
    """A pending rename recovery could neither finish nor undo; ``intent`` is
    None when the journal itself is unreadable or malformed."""

    intent: Intent | None

    def blocks(self, domain: str | None) -> bool:
        """Whether writes to ``domain`` must wait; None is startup, which only
        recovers. ``rename`` refuses while any intent is pending."""
        return domain is not None and (self.intent is None or self.intent.domain == domain)


class RenamePendingError(Exception):
    """A rename stays pending for the administrator: another one is unresolved,
    or the source changed after the destination was linked (both exist)."""

    def __init__(self, unresolved: Unresolved) -> None:
        super().__init__("rename pending")
        self.unresolved = unresolved


def _encode(name: str) -> str:
    """A filename as a journal value that round-trips: ``%``, control
    characters and leading/trailing whitespace become ``%XX``."""
    lead, end = len(name) - len(name.lstrip()), len(name.rstrip())
    return "".join(
        quote(char, safe="")
        if char == "%" or unicodedata.category(char) == "Cc" or not lead <= index < end
        else char
        for index, char in enumerate(name)
    )


def parse_journal(data: bytes | None) -> Intent | Unresolved | None:
    """The pending intent; None when there is none."""
    if data is None:
        return None
    try:
        fields = owned_fields(data.decode("utf-8"), _FIELDS)
        values = {
            field.key: unquote(field.value, errors="strict")
            if field.key in {"source", "destination"}
            else field.value
            for field in fields
        }
    except UnicodeDecodeError:
        return Unresolved(None)
    if not fields:
        return None
    if (
        len(fields) != len(_FIELDS)
        or len(values) != len(_FIELDS)
        or values["domain"] not in DOMAINS
        or not all(is_record_name(values[key]) for key in ("source", "destination"))
        or values["source"] == values["destination"]
    ):
        return Unresolved(None)
    return Intent(**values)


def recover(root_fd: int, journal: RenameJournal) -> Unresolved | None:
    """Finish, undo or clear a pending rename; call holding the writer lock.
    A storage failure leaves it pending, retried by the next write."""
    try:
        data = journal.read()
    except StorageError:
        return Unresolved(None)
    intent = parse_journal(data)
    if intent is None or isinstance(intent, Unresolved):
        return intent
    try:
        with directory(root_fd, intent.domain, create=False) as dir_fd:
            if dir_fd is None or not _settle(dir_fd, intent):
                return Unresolved(intent)
        journal.publish(CLEARED, expected=data)
    except StorageError, PublishUncertainError, RecordChangedError:
        return Unresolved(intent)
    return None


def _settle(dir_fd: int, intent: Intent) -> bool:
    """Leave exactly one of the two records: finish a rename whose files are
    both as planned; with only one present there is nothing to do. False when
    neither or both exist with one changed (only the administrator can tell
    which is right)."""
    source = read_file(dir_fd, intent.source)
    destination = read_file(dir_fd, intent.destination)
    planned = source is not None and revision(source) == intent.source_revision
    published = destination is not None and revision(destination) == intent.destination_revision
    if planned and published:
        remove(dir_fd, intent.source)
        return True
    return (source is None) != (destination is None)


def journal_conflicts(journal: RenameJournal) -> frozenset[str]:
    """Health-safe categories for a rename still pending (domain only)."""
    try:
        state = parse_journal(journal.read())
    except StorageError:
        return frozenset({"unreadable_state:renames"})
    if state is None:
        return frozenset()
    intent = state.intent if isinstance(state, Unresolved) else state
    return frozenset({f"rename_pending:{intent.domain}" if intent else "corrupt_state:renames"})


def rename(
    root_fd: int,
    journal: RenameJournal,
    domain: str,
    dir_fd: int,
    source: tuple[str, bytes],
    destination: tuple[str, bytes],
    *,
    absent: tuple[str, ...] = (),
) -> None:
    """Replace ``source`` (name, planned bytes) by ``destination`` (name, new
    bytes); call holding the writer lock after ``recover``.

    ``absent`` names (e.g. the destination's other pin variant) must not
    exist. Raises ``RecordChangedError`` when nothing changed (stale plan or
    an existing destination), ``StorageError`` when nothing was published,
    ``PublishUncertainError`` when the destination exists but the rename did
    not complete (``recover`` finishes it) and ``RenamePendingError`` when
    another rename is unresolved (nothing changed) or the source changed
    after the destination was linked.
    """
    (old, old_data), (new, new_data) = source, destination
    check_directory(root_fd, domain, dir_fd)
    if read_file(dir_fd, old) != old_data or any(
        read_file(dir_fd, name) is not None for name in (new, *absent)
    ):
        raise RecordChangedError
    current = journal.read()
    match parse_journal(current):
        case None:
            pass
        case Intent() as other:
            raise RenamePendingError(Unresolved(other))
        case Unresolved() as other:
            raise RenamePendingError(other)
    intent = Intent(domain, old, new, revision(old_data), revision(new_data))
    pending = intent.render()
    journal.publish(pending, expected=current)
    try:
        create_exclusive(dir_fd, new, new_data)
    except RecordChangedError, StorageError:
        with suppress(StorageError, PublishUncertainError, RecordChangedError):
            journal.publish(CLEARED, expected=pending)
        raise
    try:
        if read_file(dir_fd, old) != old_data:
            raise RenamePendingError(Unresolved(intent))
        remove(dir_fd, old)
        journal.publish(CLEARED, expected=pending)
    except (StorageError, RecordChangedError) as exc:
        raise PublishUncertainError from exc


def rename_blocked(unresolved: Unresolved) -> MemoryResult:
    intent = unresolved.intent
    if intent is None:
        return MemoryResult(
            status="conflict",
            message=f"Het hernoemingsbestand {_WHERE} is onleesbaar; de beheerder moet het "
            "herstellen of verwijderen. Er is niets veranderd.",
        )
    old, new = intent.records
    return MemoryResult(
        status="conflict",
        message=f"Het hernoemen van {old} naar {new} is niet afgerond (beide bestanden kunnen "
        "bestaan) en kon niet automatisch hersteld worden. De beheerder moet zorgen dat alleen "
        f"het juiste bestand bestaat en daarna {_WHERE} verwijderen; tot dan wordt er in "
        f"{intent.domain} niets opgeslagen en niets hernoemd.",
        choices=(old, new),
    )


def set_pinned(
    root_fd: int,
    journal: RenameJournal,
    namespaces: Sequence[Namespace],
    record: str,
    pinned: bool,
    expected_revision: str | None,
) -> MemoryResult:
    """Pin (leading ``_``) or unpin one indexed record by renaming it, keeping
    its bytes; ``expected_revision`` (from a read) makes an intervening edit
    a ``conflict``. Call holding the writer lock after ``recover``."""
    match lookup(root_fd, namespaces, record):
        case Refused():
            return MemoryResult(
                status="invalid_input",
                message=f"{record!r} is geen geheugenbestand; er is niets veranderd.",
            )
        case Stale(listing):
            return MemoryResult(
                status="not_found",
                message=f"{record} bestaat niet (meer); er is niets veranderd.",
                choices=tuple(entry.record for entry in listing.entries),
            )
        case Unreadable(category):
            return unavailable(category)
        case Found() as found:
            return _pin(root_fd, journal, found, pinned, expected_revision)


def _pin(
    root_fd: int, journal: RenameJournal, found: Found, pinned: bool, expected_revision: str | None
) -> MemoryResult:
    entry, data = found.entry, found.data
    if expected_revision is not None and found.revision != expected_revision:
        return record_changed()
    state = "vastgezet" if pinned else "op aanvraag"
    if entry.pinned == pinned:
        return MemoryResult(
            status="ok",
            message=f"{entry.record} is al {state}; er is niets veranderd.",
            record=entry.record,
            revision=found.revision,
            data={"pinned": pinned},
        )
    new = PIN + entry.name if pinned else entry.name.removeprefix(PIN)
    if not is_record_name(new) or new.startswith(PIN) != pinned or not found.namespace.accepts(new):
        return MemoryResult(
            status="invalid_input",
            message=f"{entry.record} kan zo niet {state} worden; hernoem het met de hand.",
            record=entry.record,
        )
    new_record = f"{entry.domain}/{new}"
    with directory(root_fd, entry.domain, create=False) as dir_fd:
        if dir_fd is None:
            return record_changed()
        if not name_fits(dir_fd, new):
            return MemoryResult(
                status="invalid_input",
                message=f"{new_record} is te lang voor een bestandsnaam; er is niets veranderd.",
                record=entry.record,
            )
        try:
            exists = read_file(dir_fd, new) is not None
        except StorageError:
            exists = True
        if exists:
            return MemoryResult(
                status="conflict",
                message=f"{new_record} bestaat al; het wordt niet overschreven. De beheerder moet "
                "kiezen welk bestand blijft. Er is niets veranderd.",
                record=entry.record,
                choices=(entry.record, new_record),
            )
        rename(root_fd, journal, entry.domain, dir_fd, (entry.name, data), (new, data))
    return MemoryResult(
        status="ok",
        message=f"{entry.record} is nu {state}: {new_record}.",
        record=new_record,
        revision=found.revision,
        data={"pinned": pinned, "previous_record": entry.record},
    )
