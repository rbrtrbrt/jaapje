"""Unfiltered administrator reads (#31 §4, #54): the admin panel's memory view.

Domain records are read only through ``_index.lookup``, so the panel inherits
its refusals (traversal, unknown directories, dotfiles, temps, backups,
symlinked records or parents, non-regular files) rather than re-checking
paths. The two root files outside discovery are reachable only through the
explicit ``ROOT_FILES`` allowlist, opened with the same no-follow reader.
Text is raw: no ``Namespace.usable`` filtering, so rejected (``xxx``) lines
show; the model's ``readMemory`` view stays filtered.
"""

import os
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from ._index import Found, Namespace, Refused, Stale, Unreadable, is_record_name, lookup, scan
from ._layout import ATTRIBUTE_REGISTRY
from ._storage import StorageError, directory, read_file, revision

NEWSPAPERS = "newspapers.md"
ROOT_FILES = (ATTRIBUTE_REGISTRY, NEWSPAPERS)
"""Root-level memory files the administrator may read; nothing else in the
root (``.lock``, temps, stray files) is ever served."""


@dataclass(frozen=True)
class AdminRecord:
    path: str
    """Relative to the memory root, e.g. ``people/Wim.md``."""
    pinned: bool | None
    """None for root files, which pinning does not apply to."""
    label: str | None = None


@dataclass(frozen=True)
class AdminDomain:
    """One domain directory (``name`` empty for the root files)."""

    name: str
    title: str
    records: tuple[AdminRecord, ...]
    refused: int = 0
    """Record-like entries that are not safely readable (symlinks, ...)."""
    readable: bool = True
    revision: str = ""
    """Directory identity and current contents; reset requires this exact revision."""


@dataclass(frozen=True)
class RawRecord:
    """One record's unfiltered text, or why it was not read."""

    status: Literal["ok", "refused", "missing", "unreadable"]
    path: str
    text: str = ""
    revision: str | None = None
    category: str | None = None
    """Health-safe storage category when ``unreadable``."""


def overview(root_fd: int | None, namespaces: Sequence[Namespace]) -> tuple[AdminDomain, ...]:
    """Every domain's current records (fresh scan, no bodies) plus the root files."""
    domains = tuple(
        AdminDomain(
            index.namespace.domain,
            index.namespace.title,
            tuple(AdminRecord(entry.record, entry.pinned, entry.label) for entry in index.entries),
            len(index.refused),
            index.readable,
            _domain_revision(root_fd, index.namespace),
        )
        for index in scan(root_fd, namespaces)
    )
    return (*domains, _root_files(root_fd))


def _root_files(root_fd: int | None) -> AdminDomain:
    records: list[AdminRecord] = []
    refused = 0
    for name in ROOT_FILES if root_fd is not None else ():
        try:
            mode = os.stat(name, dir_fd=root_fd, follow_symlinks=False).st_mode
        except FileNotFoundError:
            continue
        except OSError:
            return AdminDomain("", "Hoofdmap", (), readable=False)
        if stat.S_ISREG(mode):
            records.append(AdminRecord(name, None))
        else:
            refused += 1
    return AdminDomain("", "Hoofdmap", tuple(records), refused)


def read_raw(root_fd: int | None, namespaces: Sequence[Namespace], path: str) -> RawRecord:
    """One current record's raw text: a ``_index.lookup`` record or an
    allowlisted root file, never any other path."""
    if path in ROOT_FILES:
        try:
            data = None if root_fd is None else read_file(root_fd, path)
        except StorageError as exc:
            if exc.category == "unsafe_path":
                return RawRecord("refused", path)
            return RawRecord("unreadable", path, category=exc.category)
        return RawRecord("missing", path) if data is None else _decoded(path, data)
    match lookup(root_fd, namespaces, path):
        case Found(entry=entry, data=data):
            return _decoded(entry.record, data)
        case Refused():
            return RawRecord("refused", path)
        case Stale():
            return RawRecord("missing", path)
        case Unreadable(category=category):
            return RawRecord("unreadable", path, category=category)


def _decoded(path: str, data: bytes) -> RawRecord:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return RawRecord("unreadable", path, category="undecodable")
    return RawRecord("ok", path, text, revision(data))


def domain_snapshot(
    root_fd: int | None, namespace: Namespace,
) -> tuple[str, tuple[tuple[str, bytes], ...]]:
    """Revision and safe direct files of a domain; never follow a link.

    Backups of accepted records are included, so a domain reset does not leave
    deleted habit evidence behind. Unexpected entries require manual repair.
    """
    with directory(root_fd, namespace.domain, create=False) as dir_fd:
        if dir_fd is None:
            return revision(b"absent"), ()
        status = os.fstat(dir_fd)
        chunks = [f"{status.st_dev}:{status.st_ino}\n".encode()]
        files: list[tuple[str, bytes]] = []
        try:
            names = sorted(os.listdir(dir_fd))
        except OSError as exc:
            raise StorageError("storage_error") from exc
        for name in names:
            base = name.removesuffix(".bak")
            if not is_record_name(base) or not namespace.accepts(base):
                raise StorageError("unsafe_path")
            data = read_file(dir_fd, name)
            if data is None:
                raise StorageError("record_changed")
            encoded = name.encode("utf-8")
            chunks.extend((len(encoded).to_bytes(8), encoded, len(data).to_bytes(8), data))
            files.append((name, data))
        return revision(b"".join(chunks)), tuple(files)


def _domain_revision(root_fd: int | None, namespace: Namespace) -> str:
    try:
        return domain_snapshot(root_fd, namespace)[0]
    except StorageError:
        return ""
