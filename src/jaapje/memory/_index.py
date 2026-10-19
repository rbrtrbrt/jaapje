"""Filename discovery index and the single-record read path behind ``readMemory``.

Only registered namespaces (``_store.NAMESPACES``) are scanned, one directory
level deep, through symlink-refusing directory descriptors; dotfiles, temps,
backups, subdirectories and unknown directories are never records. Building
the index reads no bodies. Each domain module supplies its ``Namespace``:
which filenames are records, the discovery label parsed from a filename, how
a body renders as usable context and any extra guidance for a read result.
Nothing is cached: every read, write and session assembly rescans.
"""

import os
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field

from ._layout import FixedTopic
from ._markdown import without_rejected_lines
from ._results import MemoryResult, read_unavailable
from ._storage import StorageError, directory, read_file, revision

PIN = "_"
SUFFIX = ".md"


def _any_name(_name: str) -> bool:
    return True


def _no_label(_name: str) -> str | None:
    return None


def _no_guidance(_root_fd: int, _name: str) -> str:
    return ""


@dataclass(frozen=True)
class Namespace:
    """One domain directory's discovery rules, supplied by its domain module."""

    domain: str
    title: str
    """Dutch heading in the index, e.g. ``Personen``."""
    empty: str
    """Dutch wording for a genuinely empty domain, e.g. ``geen notities``."""
    accepts: Callable[[str], bool] = _any_name
    """Whether a safe ``*.md`` filename is one of this domain's records."""
    label: Callable[[str], str | None] = _no_label
    """Discovery fields parsed from the filename alone (never the body)."""
    usable: Callable[[str], str] = without_rejected_lines
    """A body as usable context: what pinned seeding and ``readMemory`` show."""
    guidance: Callable[[int, str], str] = _no_guidance
    """Extra Dutch instruction appended to a successful read of ``name``."""


def topic_namespace(
    topics: Sequence[FixedTopic],
    title: str,
    empty: str,
    *,
    usable: Callable[[str], str] = without_rejected_lines,
    guidance: Callable[[int, str], str] = _no_guidance,
) -> Namespace:
    """A fixed-topic domain: only the topics' pin variants are records."""
    names = frozenset(name for topic in topics for name in topic.variants)
    return Namespace(
        topics[0].domain,
        title,
        empty,
        accepts=names.__contains__,
        usable=usable,
        guidance=guidance,
    )


@dataclass(frozen=True)
class IndexEntry:
    domain: str
    name: str
    label: str | None

    @property
    def record(self) -> str:
        """Path relative to the memory root, as shown to and used by the model."""
        return f"{self.domain}/{self.name}"

    @property
    def pinned(self) -> bool:
        return self.name.startswith(PIN)

    def line(self) -> str:
        state = "vastgezet" if self.pinned else "op aanvraag"
        label = f": {self.label}" if self.label else ""
        return f"- {self.record} ({state}){label}"


@dataclass(frozen=True)
class DomainIndex:
    """One domain's current records. ``readable`` is False when the directory
    itself could not be opened safely (e.g. a symlink): unknown, not empty."""

    namespace: Namespace
    entries: tuple[IndexEntry, ...] = ()
    refused: frozenset[str] = field(default_factory=frozenset[str])
    """Record-like names that are not regular files (symlinks, directories)."""
    readable: bool = True

    def lines(self) -> list[str]:
        title = self.namespace.title
        if not self.readable:
            return [f"{title}: kon niet veilig gelezen worden; dat betekent niet dat het leeg is."]
        refused = (
            [
                f"- ({len(self.refused)} bestand(en) niet veilig leesbaar; de beheerder moet "
                "dit herstellen)"
            ]
            if self.refused
            else []
        )
        if not self.entries:
            return [f"{title}: {self.namespace.empty}.", *refused]
        return [f"{title}:", *(entry.line() for entry in self.entries), *refused]

    def find(self, name: str) -> IndexEntry | None:
        """The entry named ``name``; an NFC-equal spelling counts when unique."""
        for entry in self.entries:
            if entry.name == name:
                return entry
        wanted = unicodedata.normalize("NFC", name)
        matches = [e for e in self.entries if unicodedata.normalize("NFC", e.name) == wanted]
        return matches[0] if len(matches) == 1 else None


def is_record_name(name: str) -> bool:
    """A visible Markdown filename: not a dotfile/temp, ``.md`` (so never a
    ``.bak`` or ``~`` backup), a nonempty stem and representable as UTF-8."""
    if name.startswith((".", "#")) or not name.endswith(SUFFIX) or "\x00" in name or "/" in name:
        return False
    if not name.removesuffix(SUFFIX).removeprefix(PIN):
        return False
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _sort_key(entry: IndexEntry) -> tuple[str, str]:
    return entry.name.removeprefix(PIN).casefold(), entry.name


def _listing(dir_fd: int, namespace: Namespace) -> DomainIndex:
    entries: list[IndexEntry] = []
    refused: set[str] = set()
    try:
        with os.scandir(dir_fd) as items:
            for item in items:
                name = item.name
                if not is_record_name(name) or not namespace.accepts(name):
                    continue
                if item.is_file(follow_symlinks=False):
                    entries.append(IndexEntry(namespace.domain, name, namespace.label(name)))
                else:
                    refused.add(name)
    except OSError:
        return DomainIndex(namespace, readable=False)
    return DomainIndex(namespace, tuple(sorted(entries, key=_sort_key)), frozenset(refused))


def scan_domain(root_fd: int | None, namespace: Namespace) -> DomainIndex:
    """Current records of one domain; an absent root or directory is empty."""
    try:
        with directory(root_fd, namespace.domain, create=False) as dir_fd:
            return DomainIndex(namespace) if dir_fd is None else _listing(dir_fd, namespace)
    except StorageError:
        return DomainIndex(namespace, readable=False)


def scan(root_fd: int | None, namespaces: Iterable[Namespace]) -> tuple[DomainIndex, ...]:
    return tuple(scan_domain(root_fd, namespace) for namespace in namespaces)


def read_body(dir_fd: int, entry: IndexEntry, namespace: Namespace) -> str:
    """The usable body of an indexed record; ``StorageError`` when it vanished,
    is no longer a regular file or is not UTF-8."""
    data = read_file(dir_fd, entry.name)
    if data is None:
        raise StorageError("vanished")
    try:
        return namespace.usable(data.decode("utf-8"))
    except UnicodeDecodeError:
        raise StorageError("undecodable") from None


def read_record(root_fd: int | None, namespaces: Sequence[Namespace], path: str) -> MemoryResult:
    """Exactly one current indexed record plus its revision (#31 §4).

    The namespace and name are checked syntactically before any I/O; the
    domain is then rescanned, so a stale path gets the refreshed domain index.
    """
    domain, separator, name = path.partition("/")
    namespace = next((ns for ns in namespaces if ns.domain == domain), None)
    if not separator or namespace is None or not is_record_name(name):
        return _refused(path, namespaces)
    try:
        with directory(root_fd, namespace.domain, create=False) as dir_fd:
            if dir_fd is None:
                return _stale(path, DomainIndex(namespace))
            listing = _listing(dir_fd, namespace)
            entry = listing.find(name)
            if entry is None:
                if name in listing.refused:
                    return _refused(path, namespaces)
                return _stale(path, listing)
            data = read_file(dir_fd, entry.name)
            if data is None:
                return _stale(path, _listing(dir_fd, namespace))
            try:
                text = namespace.usable(data.decode("utf-8"))
            except UnicodeDecodeError:
                return MemoryResult(
                    status="conflict",
                    message=f"{entry.record} is onleesbaar (geen geldige tekst); de beheerder "
                    "moet het herstellen. Zeg dat je het nu niet kunt nakijken.",
                    record=entry.record,
                )
            guidance = namespace.guidance(root_fd, entry.name) if root_fd is not None else ""
    except StorageError as exc:
        if exc.category == "unsafe_path":
            return _refused(path, namespaces)
        if exc.category == "oversized_record":
            return MemoryResult(
                status="conflict",
                message=f"{path} is te groot om te lezen; de beheerder moet het inkorten. Zeg "
                "dat je het nu niet kunt nakijken.",
            )
        return read_unavailable()
    message = f"Actuele inhoud van {entry.record}."
    return MemoryResult(
        status="ok",
        message=f"{message} {guidance}" if guidance else message,
        record=entry.record,
        revision=revision(data),
        data={"text": text},
    )


def _refused(path: str, namespaces: Sequence[Namespace]) -> MemoryResult:
    return MemoryResult(
        status="invalid_input",
        message=f"{path!r} is geen leesbaar geheugenbestand. Gebruik precies een pad uit het "
        "geheugenoverzicht, zoals people/<bestand>.md; er is niets gelezen.",
        choices=tuple(namespace.domain for namespace in namespaces),
    )


def _stale(path: str, listing: DomainIndex) -> MemoryResult:
    overview = "\n".join(listing.lines())
    return MemoryResult(
        status="not_found",
        message=f"{path} bestaat niet (meer); misschien is het hernoemd. Actueel overzicht:\n"
        f"{overview}\nKies het juiste bestand hieruit en lees dat. Is er geen passend "
        "bestand, dan staat het gegeven niet in het geheugen.",
        choices=tuple(entry.record for entry in listing.entries),
    )
