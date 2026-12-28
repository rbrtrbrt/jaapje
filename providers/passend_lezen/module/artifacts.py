"""Private, immutable reading artifacts on the configured SSD.

Downloads and narrations are assembled in ``root/staging/<random>``, fsynced
and atomically renamed to ``root/artifacts/<artifact_id>``. Only fully validated
artifacts enter ``root/artifacts.sqlite3``. A book still being checked can be
played by id but cannot be discovered as offline audio or survive a restart.
Artifacts are never overwritten: a refresh publishes a new id. In-memory use
leases protect playing artifacts from deletion. Nothing here touches
listening history; an evicted artifact only means the audio is gone.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import stat
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, Self, cast

from .contracts import Json, PLError, Unavailable
from .ports import BookValidation, Clock

log = logging.getLogger(__name__)

ArtifactKind = Literal["book_audio", "book_preview", "article_text", "article_audio"]

_DIR_MODE = 0o700
_FILE_MODE = 0o600
_ID = re.compile(r"art_[0-9a-f]{24}")


def _ssd_missing() -> PLError:
    return PLError(
        "storage_error",
        "De opslagschijf voor Passend Lezen is niet beschikbaar; er wordt niets op de SD-kaart gezet.",
        retry="after_user_action",
        reason="ssd_missing",
    )


def _io_failure() -> PLError:
    return PLError(
        "storage_error",
        "Opslaan op de opslagschijf is mislukt.",
        retry="backoff",
        reason="io_failure",
    )


def _invalid_artifact() -> PLError:
    return PLError(
        "storage_error",
        "De gedownloade of gemaakte audio is onvolledig of ongeldig en is niet bewaard.",
        retry="backoff",
        reason="invalid_artifact",
    )


def _in_use() -> PLError:
    return PLError(
        "storage_error",
        "Deze audio wordt nu gebruikt en kan niet worden verwijderd.",
        retry="after_user_action",
        reason="in_use",
    )


def require_ssd_root(
    root: Path,
    expected_mount: Path | None,
    *,
    is_mount: Callable[[Path], bool] = os.path.ismount,
) -> Path:
    """Validate the private cache root on the SSD; never create parents, never fall back."""
    try:
        if not root.is_dir():
            raise _ssd_missing()
        resolved = root.resolve(strict=True)
        if expected_mount is not None:
            mount = expected_mount.resolve()
            if not is_mount(mount) or not resolved.is_relative_to(mount):
                raise _ssd_missing()
            if resolved.stat().st_dev != mount.stat().st_dev:
                raise _ssd_missing()
        for name in ("artifacts", "staging"):
            directory = resolved / name
            directory.mkdir(mode=_DIR_MODE, exist_ok=True)
            directory.chmod(_DIR_MODE)
    except OSError as exc:
        raise _ssd_missing() from exc
    return resolved


@dataclass(frozen=True)
class ArtifactRecord:
    artifact_id: str
    kind: ArtifactKind
    owner_id: str
    identity: Mapping[str, str]
    source_version: str
    narration: str | None
    bytes: int
    files: tuple[str, ...]
    duration_seconds: float | None
    metadata: Mapping[str, object]
    restrictions: Mapping[str, object]
    created_at: datetime
    last_used_at: datetime
    expires_at: datetime | None

    def public(self) -> Json:
        """Model/status-safe view: identity and sizes, never paths or content."""
        return {
            "artifact_id": self.artifact_id,
            "kind": self.kind,
            "owner_id": self.owner_id,
            "identity": dict(self.identity),
            "source_version": self.source_version,
            "narration": self.narration,
            "bytes": self.bytes,
            "file_count": len(self.files),
            "duration_seconds": self.duration_seconds,
            "restrictions": dict(self.restrictions),
            "created_at": self.created_at.isoformat(),
            "last_used_at": self.last_used_at.isoformat(),
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
        }


@dataclass
class _PendingBook:
    record: ArtifactRecord
    validation: BookValidation


class Staging:
    """A private directory for one artifact under construction.

    As a context manager it discards itself on exit unless it was published.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.published = False

    def discard(self) -> None:
        if not self.published:
            shutil.rmtree(self.path, ignore_errors=True)

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.discard()


class Lease:
    """One holder's use of an artifact; while held the artifact cannot be deleted."""

    def __init__(self, store: ArtifactStore, artifact_id: str, holder: str) -> None:
        self.artifact_id = artifact_id
        self.holder = holder
        self._store = store
        self._released = False

    def release(self) -> None:
        if not self._released:
            self._released = True
            self._store._release(self)  # pyright: ignore[reportPrivateUsage]

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    identity TEXT NOT NULL,
    source_version TEXT NOT NULL,
    narration TEXT,
    bytes INTEGER NOT NULL,
    files TEXT NOT NULL,
    duration_seconds REAL,
    metadata TEXT NOT NULL,
    restrictions TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_used_at TEXT NOT NULL,
    expires_at TEXT
);
CREATE INDEX IF NOT EXISTS artifacts_owner ON artifacts (owner_id, kind);
"""

_COLUMNS = (
    "artifact_id, kind, owner_id, identity, source_version, narration, bytes, files, "
    "duration_seconds, metadata, restrictions, created_at, last_used_at, expires_at"
)


def _record(row: tuple[Any, ...]) -> ArtifactRecord:
    return ArtifactRecord(
        artifact_id=row[0],
        kind=row[1],
        owner_id=row[2],
        identity=json.loads(row[3]),
        source_version=row[4],
        narration=row[5],
        bytes=row[6],
        files=tuple(json.loads(row[7])),
        duration_seconds=row[8],
        metadata=json.loads(row[9]),
        restrictions=json.loads(row[10]),
        created_at=datetime.fromisoformat(row[11]),
        last_used_at=datetime.fromisoformat(row[12]),
        expires_at=datetime.fromisoformat(row[13]) if row[13] else None,
    )


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class ArtifactStore:
    """Index and files of published artifacts under an already validated SSD root."""

    def __init__(self, root: Path, *, clock: Clock) -> None:
        self.root = root
        self._clock = clock
        self._artifacts = root / "artifacts"
        self._staging = root / "staging"
        self._lock = threading.RLock()
        self._leases: dict[str, list[Lease]] = {}
        self._pending: dict[str, _PendingBook] = {}
        try:
            self._db = self._open(root / "artifacts.sqlite3")
            self._recover()
        except (OSError, sqlite3.Error) as exc:
            raise _io_failure() from exc

    @staticmethod
    def _open(path: Path) -> sqlite3.Connection:
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, _FILE_MODE))
        path.chmod(_FILE_MODE)
        db = sqlite3.connect(path, check_same_thread=False, autocommit=True)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        db.executescript(_SCHEMA)
        for suffix in ("-wal", "-shm"):
            side = path.with_name(path.name + suffix)
            if side.exists():
                side.chmod(_FILE_MODE)
        return db

    def _recover(self) -> None:
        """Remove crash leftovers: staging dirs, unindexed dirs and rows without files."""
        for leftover in self._staging.iterdir():
            if leftover.is_dir() and not leftover.is_symlink():
                shutil.rmtree(leftover, ignore_errors=True)
            else:
                leftover.unlink(missing_ok=True)
        indexed = {row[0] for row in self._db.execute("SELECT artifact_id FROM artifacts")}
        for directory in self._artifacts.iterdir():
            if directory.name not in indexed:
                shutil.rmtree(directory, ignore_errors=True)
        for artifact_id in indexed:
            if not (self._artifacts / artifact_id).is_dir():
                self._db.execute("DELETE FROM artifacts WHERE artifact_id = ?", (artifact_id,))

    # ----------------------------------------------------------------- publish

    def staging(self) -> Staging:
        path = self._staging / secrets.token_hex(12)
        try:
            path.mkdir(mode=_DIR_MODE)
        except OSError as exc:
            raise _io_failure() from exc
        return Staging(path)

    def publish(
        self,
        staging: Staging,
        *,
        kind: ArtifactKind,
        owner_id: str,
        identity: Mapping[str, str],
        source_version: str,
        narration: str | None,
        duration_seconds: float | None,
        metadata: Mapping[str, object],
        restrictions: Mapping[str, object],
        expires_at: datetime | None,
        validator: Callable[[Path], None] | None = None,
        validation: BookValidation | None = None,
    ) -> ArtifactRecord:
        """Seal and move the artifact; defer indexing books with outstanding validation."""
        if staging.published or staging.path.parent != self._staging:
            raise _invalid_artifact()
        try:
            if validation is not None and kind != "book_audio":
                raise _invalid_artifact()
            files, size = self._seal(staging.path)
            if validator is not None:
                validator(staging.path)
        except PLError:
            staging.discard()
            raise
        except Exception as exc:
            staging.discard()
            raise _invalid_artifact() from exc

        now = self._clock.now()
        with self._lock:
            artifact_id = f"art_{secrets.token_hex(12)}"
            while (self._artifacts / artifact_id).exists() or self.get(artifact_id) is not None:
                artifact_id = f"art_{secrets.token_hex(12)}"
            target = self._artifacts / artifact_id
            try:
                for name in files:
                    (staging.path / name).chmod(_FILE_MODE)
                staging.path.chmod(_DIR_MODE)
                os.rename(staging.path, target)
                staging.published = True
                _fsync_dir(self._artifacts)
                _fsync_dir(self._staging)
            except OSError as exc:
                if staging.published:
                    shutil.rmtree(target, ignore_errors=True)
                else:
                    staging.discard()
                raise _io_failure() from exc
            record = ArtifactRecord(
                artifact_id=artifact_id,
                kind=kind,
                owner_id=owner_id,
                identity=dict(identity),
                source_version=source_version,
                narration=narration,
                bytes=size,
                files=files,
                duration_seconds=duration_seconds,
                metadata=dict(metadata),
                restrictions=dict(restrictions),
                created_at=now,
                last_used_at=now,
                expires_at=expires_at,
            )
            if validation is not None:
                self._pending[artifact_id] = _PendingBook(record, validation)
            else:
                try:
                    self._insert(record)
                except PLError:
                    shutil.rmtree(target, ignore_errors=True)
                    raise
        return record

    def _insert(self, record: ArtifactRecord) -> None:
        try:
            self._db.execute(
                f"INSERT INTO artifacts ({_COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    record.artifact_id,
                    record.kind,
                    record.owner_id,
                    json.dumps(record.identity),
                    record.source_version,
                    record.narration,
                    record.bytes,
                    json.dumps(record.files),
                    record.duration_seconds,
                    json.dumps(record.metadata),
                    json.dumps(record.restrictions),
                    record.created_at.isoformat(),
                    record.last_used_at.isoformat(),
                    record.expires_at.isoformat() if record.expires_at else None,
                ),
            )
        except sqlite3.Error as exc:
            raise _io_failure() from exc
        log.info("published %s artifact %s (%d bytes)", record.kind, record.artifact_id, record.bytes)

    def validation(self, artifact_id: str) -> BookValidation | None:
        with self._lock:
            book = self._pending.get(artifact_id)
            return book.validation if book is not None else None

    def confirm_book(self, artifact_id: str) -> None:
        """Index the validated book in place without interrupting existing leases."""
        with self._lock:
            book = self._pending.get(artifact_id)
            if book is None:
                raise Unavailable("artifact_missing", artifact_id=artifact_id)
            self._insert(book.record)
            del self._pending[artifact_id]

    def discard_book(self, artifact_id: str) -> None:
        """After playback stops, drop an unconfirmed book. Never remove an indexed copy."""
        with self._lock:
            if artifact_id not in self._pending:
                return
            if self.leased(artifact_id):
                raise _in_use()
            del self._pending[artifact_id]
            shutil.rmtree(self._artifacts / artifact_id, ignore_errors=True)

    @staticmethod
    def _seal(path: Path) -> tuple[tuple[str, ...], int]:
        """Check the staging dir holds only non-empty regular files and fsync each."""
        files: list[str] = []
        size = 0
        for entry in sorted(path.iterdir()):
            info = entry.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
                raise _invalid_artifact()
            fd = os.open(entry, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            files.append(entry.name)
            size += info.st_size
        if not files:
            raise _invalid_artifact()
        return tuple(files), size

    # ----------------------------------------------------------------- queries

    def _query(self, where: str, args: tuple[object, ...] = ()) -> list[ArtifactRecord]:
        with self._lock:
            try:
                rows = self._db.execute(
                    f"SELECT {_COLUMNS} FROM artifacts {where}", args
                ).fetchall()
            except sqlite3.Error as exc:
                raise _io_failure() from exc
        return [_record(cast(tuple[Any, ...], row)) for row in rows]

    def get(self, artifact_id: str) -> ArtifactRecord | None:
        with self._lock:
            book = self._pending.get(artifact_id)
            if book is not None:
                return book.record
            found = self._query("WHERE artifact_id = ?", (artifact_id,))
        return found[0] if found else None

    def find(
        self,
        owner_id: str,
        kind: ArtifactKind,
        *,
        narration: str | None = None,
        source_version: str | None = None,
    ) -> ArtifactRecord | None:
        """Newest artifact of ``kind`` for ``owner_id`` matching the given fingerprints."""
        where = "WHERE owner_id = ? AND kind = ?"
        args: list[object] = [owner_id, kind]
        if narration is not None:
            where += " AND narration = ?"
            args.append(narration)
        if source_version is not None:
            where += " AND source_version = ?"
            args.append(source_version)
        found = self._query(where + " ORDER BY created_at DESC, rowid DESC LIMIT 1", tuple(args))
        return found[0] if found else None

    def records(self) -> list[ArtifactRecord]:
        return self._query("ORDER BY created_at, rowid")

    def path(self, artifact_id: str) -> Path:
        """Private directory of an artifact; for the player adapter only."""
        if not _ID.fullmatch(artifact_id):
            raise Unavailable("artifact_missing", artifact_id=artifact_id)
        return self._artifacts / artifact_id

    def touch(self, artifact_id: str) -> None:
        with self._lock:
            now = self._clock.now()
            book = self._pending.get(artifact_id)
            if book is not None:
                book.record = replace(book.record, last_used_at=now)
                return
            try:
                self._db.execute(
                    "UPDATE artifacts SET last_used_at = ? WHERE artifact_id = ?",
                    (now.isoformat(), artifact_id),
                )
            except sqlite3.Error as exc:
                raise _io_failure() from exc

    def bytes_used(self) -> int:
        with self._lock:
            try:
                row = self._db.execute("SELECT COALESCE(SUM(bytes), 0) FROM artifacts").fetchone()
            except sqlite3.Error as exc:
                raise _io_failure() from exc
            pending = sum(book.record.bytes for book in self._pending.values())
            return int(cast(tuple[int], row)[0]) + pending

    # ----------------------------------------------------------------- leases

    def lease(self, artifact_id: str, holder: str) -> Lease:
        with self._lock:
            if self.get(artifact_id) is None:
                raise Unavailable("artifact_missing", artifact_id=artifact_id)
            lease = Lease(self, artifact_id, holder)
            self._leases.setdefault(artifact_id, []).append(lease)
            return lease

    def _release(self, lease: Lease) -> None:
        with self._lock:
            held = self._leases.get(lease.artifact_id, [])
            if lease in held:
                held.remove(lease)
            if not held:
                self._leases.pop(lease.artifact_id, None)

    def leased(self, artifact_id: str) -> bool:
        with self._lock:
            return bool(self._leases.get(artifact_id))

    def holders(self, artifact_id: str) -> tuple[str, ...]:
        with self._lock:
            return tuple(lease.holder for lease in self._leases.get(artifact_id, []))

    # ----------------------------------------------------------------- delete

    def delete(self, artifact_id: str, *, reason: str) -> None:
        """Remove an unleased artifact: index row first, then its files."""
        with self._lock:
            if artifact_id in self._pending or self.leased(artifact_id):
                raise _in_use()
            if not _ID.fullmatch(artifact_id):
                return
            try:
                self._db.execute("DELETE FROM artifacts WHERE artifact_id = ?", (artifact_id,))
                shutil.rmtree(self._artifacts / artifact_id, ignore_errors=True)
            except sqlite3.Error as exc:
                raise _io_failure() from exc
        log.info("deleted artifact %s (%s)", artifact_id, reason)

    def close(self) -> None:
        with self._lock:
            for artifact_id in self._pending:
                shutil.rmtree(self._artifacts / artifact_id, ignore_errors=True)
            self._pending.clear()
            self._db.close()
