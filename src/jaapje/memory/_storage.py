"""Root-relative, symlink-refusing file access and the shared atomic writer.

Every path is resolved one component at a time through directory file
descriptors opened with ``O_NOFOLLOW``, never by string-prefix checks, so a
symlinked record or directory is refused rather than followed.
"""

import errno
import fcntl
import hashlib
import os
import stat
import uuid
from collections.abc import Generator
from contextlib import contextmanager, suppress
from pathlib import Path

MAX_RECORD_BYTES = 1024 * 1024
_FALLBACK_NAME_MAX = 255
LOCK_NAME = ".lock"
"""Advisory lock in the memory root: every application writer holds it while
publishing, and administrators can take it for cooperative maintenance
(``flock memory/.lock vim ...``). A non-cooperating editor is not excluded."""

_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class StorageError(Exception):
    """Storage failed before anything changed; ``category`` is health-safe."""

    def __init__(self, category: str) -> None:
        super().__init__(category)
        self.category = category


class PublishUncertainError(Exception):
    """The new content replaced the record, but its durability is unknown."""


class RecordChangedError(Exception):
    """The record changed between planning and publication; nothing was written."""


def _category(exc: OSError) -> str:
    if exc.errno in {errno.ELOOP, errno.ENOTDIR, errno.EISDIR}:
        return "unsafe_path"
    if exc.errno in {errno.ENOSPC, errno.EDQUOT}:
        return "storage_full"
    if exc.errno in {errno.EACCES, errno.EPERM, errno.EROFS}:
        return "storage_denied"
    return "storage_error"


def revision(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _open_directory(name: str | Path, parent_fd: int | None, *, create: bool) -> int | None:
    try:
        if create:
            if parent_fd is None:
                Path(name).mkdir(mode=0o700, parents=True, exist_ok=True)
            else:
                with suppress(FileExistsError):
                    os.mkdir(name, mode=0o700, dir_fd=parent_fd)
        return os.open(name, _DIRECTORY_FLAGS, dir_fd=parent_fd)
    except FileNotFoundError:
        if create:
            raise StorageError("storage_error") from None
        return None
    except OSError as exc:
        raise StorageError(_category(exc)) from exc


@contextmanager
def root_directory(path: Path, *, create: bool) -> Generator[int | None]:
    """The memory root's descriptor (closed on exit), or None if it is absent."""
    descriptor = _open_directory(path, None, create=create)
    try:
        yield descriptor
    finally:
        if descriptor is not None:
            os.close(descriptor)


@contextmanager
def directory(parent_fd: int | None, name: str, *, create: bool) -> Generator[int | None]:
    """A child directory opened without following symlinks; None if it (or
    its parent) is absent. Domains open their own directory with this."""
    descriptor = None if parent_fd is None else _open_directory(name, parent_fd, create=create)
    try:
        yield descriptor
    finally:
        if descriptor is not None:
            os.close(descriptor)


def publish(
    root_fd: int,
    domain: str,
    dir_fd: int,
    name: str,
    data: bytes,
    *,
    expected: bytes | None,
    absent: tuple[str, ...] = (),
) -> None:
    """Revalidate the planning snapshot under the writer lock, then replace.

    The domain directory must still be the one planned against, ``name`` must
    still hold ``expected`` (None: absent), and every ``absent`` name (e.g. the
    other pin variant) must still be missing; otherwise ``RecordChangedError``.
    """
    _revalidate(root_fd, domain, dir_fd, name, expected)
    if any(read_file(dir_fd, other) is not None for other in absent if other != name):
        raise RecordChangedError
    write_atomic(dir_fd, name, data)


def publish_root(root_fd: int, name: str, data: bytes, *, expected: bytes | None) -> None:
    """Revalidate one root-level file under the writer lock, then atomically replace."""
    if read_file(root_fd, name) != expected:
        raise RecordChangedError
    write_atomic(root_fd, name, data)


def withdraw(root_fd: int, domain: str, dir_fd: int, name: str, *, expected: bytes) -> None:
    """Revalidate like ``publish``, then durably delete ``name`` (``remove``).

    Raises ``StorageError`` when the record is unchanged and
    ``PublishUncertainError`` when only the directory fsync after deletion failed.
    """
    _revalidate(root_fd, domain, dir_fd, name, expected)
    remove(dir_fd, name)


def _revalidate(root_fd: int, domain: str, dir_fd: int, name: str, expected: bytes | None) -> None:
    """The domain directory is still the one planned against and ``name``
    still holds ``expected`` (None: absent); otherwise ``RecordChangedError``."""
    check_directory(root_fd, domain, dir_fd)
    if read_file(dir_fd, name) != expected:
        raise RecordChangedError


def check_directory(root_fd: int, domain: str, dir_fd: int) -> None:
    """``RecordChangedError`` unless ``domain`` is still the directory ``dir_fd``
    was opened as (not deleted, replaced or moved since planning)."""
    with directory(root_fd, domain, create=False) as current:
        if current is None:
            raise RecordChangedError
        first, second = os.fstat(current), os.fstat(dir_fd)
        if (first.st_dev, first.st_ino) != (second.st_dev, second.st_ino):
            raise RecordChangedError


def name_fits(dir_fd: int, name: str) -> bool:
    """Whether ``name`` fits the filesystem's filename limit (never truncate)."""
    try:
        limit = os.fpathconf(dir_fd, "PC_NAME_MAX")
    except OSError, ValueError:
        limit = _FALLBACK_NAME_MAX
    return len(name.encode()) <= limit


def read_file(dir_fd: int, name: str) -> bytes | None:
    """Read one regular file, refusing symlinks, devices and oversized files."""
    try:
        descriptor = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dir_fd
        )
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise StorageError(_category(exc)) from exc
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise StorageError("unsafe_path")
        chunks: list[bytes] = []
        size = 0
        while chunk := os.read(descriptor, MAX_RECORD_BYTES + 1 - size):
            chunks.append(chunk)
            size += len(chunk)
            if size > MAX_RECORD_BYTES:
                raise StorageError("oversized_record")
        return b"".join(chunks)
    except OSError as exc:
        raise StorageError(_category(exc)) from exc
    finally:
        os.close(descriptor)


def write_atomic(dir_fd: int, name: str, data: bytes) -> None:
    """Publish ``data`` as ``name``: private same-directory temp, fsync,
    replace, then directory fsync.

    Raises ``StorageError`` when the record is unchanged and
    ``PublishUncertainError`` when only the directory fsync after replacement failed.
    """
    temp = _temp_file(dir_fd, data)
    try:
        os.replace(temp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except OSError as exc:
        with suppress(OSError):
            os.unlink(temp, dir_fd=dir_fd)
        raise StorageError(_category(exc)) from exc
    try:
        os.fsync(dir_fd)
    except OSError as exc:
        raise PublishUncertainError from exc


def create_exclusive(dir_fd: int, name: str, data: bytes) -> None:
    """Publish ``data`` as a new ``name``, never replacing an existing file:
    private temp, fsync, hard link to ``name``, temp removal, directory fsync.

    Raises ``RecordChangedError`` when ``name`` exists, ``StorageError`` when
    nothing was created (including filesystems without hard links) and
    ``PublishUncertainError`` when only the directory fsync after linking failed.
    """
    temp = _temp_file(dir_fd, data)
    try:
        os.link(temp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
    except FileExistsError:
        raise RecordChangedError from None
    except OSError as exc:
        raise StorageError(_category(exc)) from exc
    finally:
        with suppress(OSError):
            os.unlink(temp, dir_fd=dir_fd)
    try:
        os.fsync(dir_fd)
    except OSError as exc:
        raise PublishUncertainError from exc


def remove(dir_fd: int, name: str) -> None:
    """Unlink ``name``, then fsync the directory.

    Raises ``RecordChangedError`` when it is already gone, ``StorageError``
    when it is unchanged and ``PublishUncertainError`` when only the fsync failed.
    """
    try:
        os.unlink(name, dir_fd=dir_fd)
    except FileNotFoundError:
        raise RecordChangedError from None
    except OSError as exc:
        raise StorageError(_category(exc)) from exc
    try:
        os.fsync(dir_fd)
    except OSError as exc:
        raise PublishUncertainError from exc


def _temp_file(dir_fd: int, data: bytes) -> str:
    """A private, fsynced same-directory temp holding ``data`` (outside discovery)."""
    temp = f".jaapje-{uuid.uuid4().hex}.tmp"
    try:
        descriptor = os.open(
            temp,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=dir_fd,
        )
    except OSError as exc:
        raise StorageError(_category(exc)) from exc
    try:
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(descriptor, view) :]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError as exc:
        with suppress(OSError):
            os.unlink(temp, dir_fd=dir_fd)
        raise StorageError(_category(exc)) from exc
    return temp


@contextmanager
def advisory_lock(root_fd: int) -> Generator[None]:
    """Hold the shared writer lock; a concurrent holder fails fast as ``locked``."""
    try:
        descriptor = os.open(
            LOCK_NAME,
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=root_fd,
        )
    except OSError as exc:
        raise StorageError(_category(exc)) from exc
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise StorageError("locked") from None
        except OSError as exc:
            raise StorageError(_category(exc)) from exc
        yield
    finally:
        os.close(descriptor)
