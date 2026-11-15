"""Synchronous memory store: a thin dispatcher over the domain modules.

Call only from the storage worker: it performs blocking filesystem I/O and
relies on that single thread to serialize application writers. A new domain
adds a command to ``MemoryCommand``, a ``case`` in ``apply`` (validate, then
write under ``_locked`` with its domain), its ``Namespace`` in ``NAMESPACES``
and its sections in ``_context``. Every locked write first recovers an
interrupted rename (``_renames``).
"""

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from ..provenance import CallContext
from ._admin import AdminDomain, RawRecord, overview, read_raw
from ._admin_edit import AdminCommand, ResetDomain, apply_admin
from ._analysis_state import AnalysisStatus, read_status, write_status
from ._books import NAMESPACE as BOOKS_NAMESPACE
from ._books import UpdateBookProgress, validate_book_progress, write_book_progress
from ._calendar import local_date
from ._context import build_context
from ._habit_merge import HabitPlan, HabitSnapshot
from ._habit_publish import (
    HabitPublication,
    HabitsUnreadable,
    changes,
    publish_plan,
    read_snapshot,
)
from ._habits import NAMESPACE as HABITS
from ._habits import HabitReview, review
from ._index import (
    DomainIndex,
    Found,
    Namespace,
    Refused,
    Stale,
    Unreadable,
    lookup,
    scan,
)
from ._layout import create_skeleton
from ._newspapers import (
    SetNewspaperProgress,
    validate_newspaper_progress,
    write_newspaper_progress,
)
from ._notes import NAMESPACE as NOTES
from ._notes import AddNote, RemoveNote, add_note, remove_note, validate_note, validate_removal
from ._notes import state_conflicts as note_state_conflicts
from ._people import NAMESPACE as PEOPLE
from ._people import SetPersonFact, validate_person_fact, write_person_fact
from ._preferences import NAMESPACE as PREFERENCES
from ._preferences import SetPreference, validate_preference, write_preference
from ._renames import (
    RenameJournal,
    RenamePendingError,
    journal_conflicts,
    recover,
    rename_blocked,
    set_pinned,
)
from ._results import (
    MemoryContext,
    MemoryResult,
    outcome_uncertain,
    read_unavailable,
    record_changed,
    unavailable,
)
from ._state import state_path
from ._storage import (
    PublishUncertainError,
    RecordChangedError,
    StorageError,
    advisory_lock,
    root_directory,
)

type MemoryCommand = (
    SetPreference | SetPersonFact | AddNote | RemoveNote | UpdateBookProgress | SetNewspaperProgress
)
"""Closed union of domain commands; never a generic (path, text) write."""

NAMESPACES: tuple[Namespace, ...] = (
    PEOPLE,
    BOOKS_NAMESPACE,
    PREFERENCES,
    NOTES,
    HABITS,
)
"""The only scanned (and readable) record namespaces, in index order; a domain
module replaces its generic entry with its own ``Namespace``."""


class MemoryStore:
    """Plain-Markdown memory under an explicitly configured root.

    ``state_dir`` holds operational Markdown outside discovery (``_state``);
    default ``<root>/.state``. Raises ``ValueError`` if it is a domain directory.
    """

    def __init__(self, root: Path, state_dir: Path | None = None) -> None:
        self.root = root
        self.state_dir = state_path(root, state_dir)
        self._renames = RenameJournal(self.state_dir)

    def initialize(self, now: datetime) -> MemoryResult:
        """Recover an interrupted rename, then create the skeleton (see
        ``_layout.create_skeleton``).

        ``choices`` of a ``conflict`` lists topics present as both pin
        variants. ``now`` is part of the #31 §2 interface; the skeleton itself
        is time-independent.
        """
        del now
        return self._locked(_skeleton_result, domain=None)

    def session_context(self, now: datetime) -> MemoryContext:
        """Deterministic memory section for one connection, from a fresh scan;
        raises ``StorageError`` when storage cannot be read safely. Conflicts
        include operational state that blocks writes (corrupt note state, a
        pending rename)."""
        with root_directory(self.root, create=False) as root_fd:
            context = build_context(root_fd, scan(root_fd, NAMESPACES), now)
        state = note_state_conflicts(self.state_dir) | journal_conflicts(self._renames)
        return replace(context, conflicts=context.conflicts | state) if state else context

    def read(self, indexed_path: str) -> MemoryResult:
        """``readMemory``: one current indexed record as usable model context
        (``Namespace.usable`` plus ``guidance``) and its byte revision.

        Safety lives in ``_index.lookup``. Takes no writer lock: records are
        replaced atomically, so a read sees whole old or new content, even
        while an administrator holds the lock.
        """
        try:
            with root_directory(self.root, create=False) as root_fd:
                match lookup(root_fd, NAMESPACES, indexed_path):
                    case Found() as found:
                        assert root_fd is not None
                        return _found_result(root_fd, found)
                    case Refused():
                        return _refused_result(indexed_path)
                    case Stale(listing):
                        return _stale_result(indexed_path, listing)
                    case Unreadable(category="oversized_record"):
                        return MemoryResult(
                            status="conflict",
                            message=f"{indexed_path} is te groot om te lezen; de beheerder "
                            "moet het inkorten. Zeg dat je het nu niet kunt nakijken.",
                        )
                    case Unreadable():
                        return read_unavailable()
        except StorageError:
            return read_unavailable()

    def admin_overview(self) -> tuple[AdminDomain, ...]:
        """Administrator listing of every domain and the root files (#54);
        raises ``StorageError`` when the root cannot be opened safely."""
        with root_directory(self.root, create=False) as root_fd:
            return overview(root_fd, NAMESPACES)

    def read_raw(self, path: str) -> RawRecord:
        """Administrator view: one record's unfiltered text via ``_admin.read_raw``
        (``_index.lookup`` plus the root-file allowlist). Takes no writer lock."""
        try:
            with root_directory(self.root, create=False) as root_fd:
                return read_raw(root_fd, NAMESPACES, path)
        except StorageError as exc:
            return RawRecord("unreadable", path, category=exc.category)

    def admin_apply(self, command: AdminCommand, now: datetime) -> MemoryResult:
        """Closed administrator writes, serialized with live and nightly writes."""
        domain = command.domain if isinstance(command, ResetDomain) else command.record.partition("/")[0]
        return self._locked(
            lambda root_fd: apply_admin(
                root_fd, NAMESPACES, self._renames, self.state_dir, command, now,
            ),
            domain=domain,
        )

    def read_habits(self) -> HabitSnapshot | HabitsUnreadable:
        """The nightly job's input (#31 §8–§9): all six habit topics and the
        analysis state at one moment. Build the extraction prompt and the
        ``merge_habits`` plan from this same snapshot. Takes no writer lock:
        ``publish_habits`` revalidates the whole snapshot under it."""
        try:
            with root_directory(self.root, create=False) as root_fd:
                return read_snapshot(root_fd, self.state_dir)
        except StorageError as exc:
            return HabitsUnreadable(exc.category)

    def habit_review(self) -> HabitReview | None:
        """``???`` proposals per habit record and the ``~~~`` count, for the
        administrator; None when the habits cannot be read safely."""
        snapshot = self.read_habits()
        if isinstance(snapshot, HabitsUnreadable):
            return None
        return review(
            (f"{file.topic.domain}/{file.name}", file.text)
            for file in snapshot.topics
            if file.data is not None
        )

    def publish_habits(self, plan: HabitPlan) -> HabitPublication:
        """Publish a ``merge_habits`` plan under the shared writer lock (see
        ``_habit_publish``); a plan that changes nothing takes no lock."""
        if not changes(plan):
            return HabitPublication("unchanged")
        reports: list[HabitPublication] = []

        def publish(root_fd: int) -> MemoryResult:
            reports.append(publish_plan(root_fd, self.state_dir, plan))
            return MemoryResult(status="ok", message="")

        # Without a report, ``_locked`` failed (or a pending rename blocked
        # habits/) before the plan ran.
        failure = self._locked(publish, domain="habits")
        return reports[0] if reports else HabitPublication("failed", reason=failure.status)

    def read_analysis_state(self) -> AnalysisStatus:
        return read_status(self.state_dir)

    def write_analysis_state(self, status: AnalysisStatus) -> MemoryResult:
        def write(_root_fd: int) -> MemoryResult:
            write_status(self.state_dir, status)
            return MemoryResult(status="ok", message="")

        return self._locked(write, domain=None)

    def apply(self, command: MemoryCommand, context: CallContext) -> MemoryResult:
        """Validate the complete request, then publish under the writer lock.

        ``context`` is trusted provenance; preferences record none, notes
        derive dates from its input time and deduplicate on its call ID,
        progress takes ``last_played_at`` and the local "today" from ``input_at``.
        """
        match command:
            case SetPreference():
                request = validate_preference(command)
                if isinstance(request, MemoryResult):
                    return request
                return self._locked(
                    lambda root_fd: write_preference(root_fd, request), domain="preferences"
                )
            case SetPersonFact():
                fact = validate_person_fact(command)
                if isinstance(fact, MemoryResult):
                    return fact
                return self._locked(
                    lambda root_fd: write_person_fact(root_fd, self._renames, fact, context),
                    domain="people",
                )
            case AddNote():
                note = validate_note(command, context)
                if isinstance(note, MemoryResult):
                    return note
                return self._locked(
                    lambda root_fd: add_note(root_fd, self.state_dir, note), domain="notes"
                )
            case RemoveNote():
                removal = validate_removal(command)
                if isinstance(removal, MemoryResult):
                    return removal
                return self._locked(lambda root_fd: remove_note(root_fd, removal), domain="notes")
            case UpdateBookProgress():
                book = validate_book_progress(command)
                if isinstance(book, MemoryResult):
                    return book
                played = context.input_at
                return self._locked(
                    lambda root_fd: write_book_progress(root_fd, book, played), domain="books"
                )
            case SetNewspaperProgress():
                today = local_date(context.input_at)
                paper = validate_newspaper_progress(command, today)
                if isinstance(paper, MemoryResult):
                    return paper
                return self._locked(
                    lambda root_fd: write_newspaper_progress(root_fd, paper, today),
                    domain="newspapers.md",
                )

    def set_pinned(self, record: str, pinned: bool, *, revision: str | None = None) -> MemoryResult:
        """Pin or unpin one indexed record (administrator only, never a Gemini
        tool): a no-overwrite rename to or from the leading ``_`` that keeps
        its bytes. ``revision`` (from a read) turns an intervening edit into
        ``conflict``; ``data`` holds ``pinned`` and, after a rename,
        ``previous_record``."""

        def pin(root_fd: int) -> MemoryResult:
            result = set_pinned(root_fd, self._renames, NAMESPACES, record, pinned, revision)
            if result.status == "conflict" and result.revision is None:
                raw = read_raw(root_fd, NAMESPACES, record)
                return replace(result, record=record, revision=raw.revision)
            return result

        return self._locked(pin, domain=record.partition("/")[0])

    def _locked(self, write: Callable[[int], MemoryResult], *, domain: str | None) -> MemoryResult:
        """Run ``write`` holding the shared writer lock after recovering an
        interrupted rename; an unresolved one blocks writes to ``domain`` (the
        record directory or root file written; None only for startup, which
        just recovers). Maps storage failures to truthful results."""
        try:
            with root_directory(self.root, create=True) as root_fd:
                assert root_fd is not None
                with advisory_lock(root_fd):
                    pending = recover(root_fd, self._renames)
                    if pending is not None and pending.blocks(domain):
                        return rename_blocked(pending)
                    return write(root_fd)
        except StorageError as exc:
            return unavailable(exc.category)
        except PublishUncertainError:
            return outcome_uncertain()
        except RecordChangedError:
            return record_changed()
        except RenamePendingError as exc:
            return rename_blocked(exc.unresolved)


def _skeleton_result(root_fd: int) -> MemoryResult:
    split = create_skeleton(root_fd)
    if split:
        return MemoryResult(
            status="conflict",
            message="Deze onderwerpen bestaan zowel vastgezet als los; de beheerder moet "
            "er één kiezen: " + ", ".join(split),
            choices=tuple(split),
        )
    return MemoryResult(status="ok", message="Geheugen is klaar.")


def _found_result(root_fd: int, found: Found) -> MemoryResult:
    record = found.entry.record
    try:
        text = found.namespace.usable(found.data.decode("utf-8"))
    except UnicodeDecodeError:
        return MemoryResult(
            status="conflict",
            message=f"{record} is onleesbaar (geen geldige tekst); de beheerder moet het "
            "herstellen. Zeg dat je het nu niet kunt nakijken.",
            record=record,
        )
    guidance = found.namespace.guidance(root_fd, found.entry.name)
    message = f"Actuele inhoud van {record}."
    return MemoryResult(
        status="ok",
        message=f"{message} {guidance}" if guidance else message,
        record=record,
        revision=found.revision,
        data={"text": text},
    )


def _refused_result(path: str) -> MemoryResult:
    return MemoryResult(
        status="invalid_input",
        message=f"{path!r} is geen leesbaar geheugenbestand. Gebruik precies een pad uit het "
        "geheugenoverzicht, zoals people/<bestand>.md; er is niets gelezen.",
        choices=tuple(namespace.domain for namespace in NAMESPACES),
    )


def _stale_result(path: str, listing: DomainIndex) -> MemoryResult:
    overview = "\n".join(listing.lines())
    return MemoryResult(
        status="not_found",
        message=f"{path} bestaat niet (meer); misschien is het hernoemd. Actueel overzicht:\n"
        f"{overview}\nKies het juiste bestand hieruit en lees dat. Is er geen passend "
        "bestand, dan staat het gegeven niet in het geheugen.",
        choices=tuple(entry.record for entry in listing.entries),
    )
