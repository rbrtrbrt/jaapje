"""Operational-state directory (#31 §2, §10): Markdown outside discovery.

Deployment configures it (``--memory-state-dir`` / ``JAAPJE_MEMORY_STATE_DIR``;
default ``<memory root>/.state``). Each consumer owns one file in it (notes:
``notes.md``; renames: ``renames.md``). It is never scanned or readable as memory, and application
writers publish here only while holding the memory root's writer lock.
"""

import os
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ._layout import DOMAINS
from ._storage import directory, publish, read_file, root_directory

DEFAULT_NAME = ".state"


def state_path(root: Path, configured: Path | None) -> Path:
    """The configured state directory, or ``<root>/.state``.

    Refuses a memory domain directory: its files would be indexed as records.
    """
    path = configured if configured is not None else root / DEFAULT_NAME
    absolute = Path(os.path.abspath(path))
    if absolute in {Path(os.path.abspath(root / domain)) for domain in DOMAINS}:
        raise ValueError(f"memory state directory may not be a memory domain: {path}")
    return path


@dataclass(frozen=True)
class StateDirectory:
    """An open state directory; ``publish`` revalidates like ``_storage.publish``."""

    parent_fd: int
    name: str
    fd: int

    def read(self, filename: str) -> bytes | None:
        return read_file(self.fd, filename)

    def publish(self, filename: str, data: bytes, *, expected: bytes | None) -> None:
        publish(self.parent_fd, self.name, self.fd, filename, data, expected=expected)


@contextmanager
def open_state(path: Path, *, create: bool) -> Generator[StateDirectory | None]:
    """The state directory opened without following a symlinked final
    component; None when absent and ``create`` is False."""
    with (
        root_directory(path.parent, create=create) as parent_fd,
        directory(parent_fd, path.name, create=create) as fd,
    ):
        yield None if parent_fd is None or fd is None else StateDirectory(parent_fd, path.name, fd)
