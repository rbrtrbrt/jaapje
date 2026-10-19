"""Synchronous memory store: a thin dispatcher over the domain modules.

Call only from the storage worker: it performs blocking filesystem I/O and
relies on that single thread to serialize application writers. A new domain
adds a command to ``MemoryCommand``, a ``case`` in ``apply`` (validate, then
write under ``_locked``), its ``Namespace`` in ``NAMESPACES`` and its
sections in ``_context``.
"""

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from ..provenance import CallContext
from ._context import build_context
from ._index import Namespace, read_record, scan, topic_namespace
from ._layout import HABIT_TOPICS, create_skeleton
from ._preferences import NAMESPACE as PREFERENCES
from ._preferences import SetPreference, validate_preference, write_preference
from ._results import (
    MemoryContext,
    MemoryResult,
    outcome_uncertain,
    read_unavailable,
    record_changed,
    unavailable,
)
from ._storage import (
    PublishUncertainError,
    RecordChangedError,
    StorageError,
    advisory_lock,
    root_directory,
)

type MemoryCommand = SetPreference
"""Closed union of domain commands; never a generic (path, text) write."""

NAMESPACES: tuple[Namespace, ...] = (
    Namespace("people", "Personen", "geen personen bekend"),
    Namespace("books", "Boeken", "geen boeken bekend"),
    PREFERENCES,
    Namespace("notes", "Notities", "geen notities"),
    topic_namespace(HABIT_TOPICS, "Gewoontes", "geen gewoontes bekend"),
)
"""The only scanned (and readable) record namespaces, in index order; a domain
module replaces its generic entry with its own ``Namespace``."""


class MemoryStore:
    """Plain-Markdown memory under an explicitly configured root."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def initialize(self, now: datetime) -> MemoryResult:
        """Create the skeleton (see ``_layout.create_skeleton``).

        ``choices`` of a ``conflict`` lists topics present as both pin
        variants. ``now`` is part of the #31 §2 interface; the skeleton itself
        is time-independent.
        """
        del now
        return self._locked(_skeleton_result)

    def session_context(self, now: datetime) -> MemoryContext:
        """Deterministic memory section for one connection, from a fresh scan;
        raises ``StorageError`` when storage cannot be read safely."""
        with root_directory(self.root, create=False) as root_fd:
            return build_context(root_fd, scan(root_fd, NAMESPACES), now)

    def read(self, indexed_path: str) -> MemoryResult:
        """``readMemory``: exactly one current indexed record plus its revision.

        Takes no writer lock: records are replaced atomically, so a read sees
        whole old or new content, even while an administrator holds the lock.
        """
        try:
            with root_directory(self.root, create=False) as root_fd:
                return read_record(root_fd, NAMESPACES, indexed_path)
        except StorageError:
            return read_unavailable()

    def apply(self, command: MemoryCommand, context: CallContext) -> MemoryResult:
        """Validate the complete request, then publish at most one atomic write.

        ``context`` is trusted provenance; preferences record none, later
        domains derive dates and call identity from it.
        """
        del context
        match command:
            case SetPreference():
                request = validate_preference(command)
                if isinstance(request, MemoryResult):
                    return request
                return self._locked(lambda root_fd: write_preference(root_fd, request))

    def _locked(self, write: Callable[[int], MemoryResult]) -> MemoryResult:
        """Run ``write`` holding the shared writer lock; map storage failures
        to truthful results."""
        try:
            with root_directory(self.root, create=True) as root_fd:
                assert root_fd is not None
                with advisory_lock(root_fd):
                    return write(root_fd)
        except StorageError as exc:
            return unavailable(exc.category)
        except PublishUncertainError:
            return outcome_uncertain()
        except RecordChangedError:
            return record_changed()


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
