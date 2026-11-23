"""Durable last-played timestamps keyed by stable track identity.

Only ``record_emitted`` (called by the player when a track's audio actually
began emitting) changes recency; browsing, queueing, preparation and start
requests never do. Grouped recency (album, work recording) is the most recent
of its constituent tracks, computed by the resolver from this mapping.
``reset`` clears recency only: music files and listening plans are untouched.

File format (private JSON, replaced atomically)::

    {"version": 1, "last_played": {"trk_…": "2026-11-15T20:01:02.123456+00:00"}}
"""

import json
import os
import tempfile
import threading
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import cast

from jaapje.music.catalog import TrackId

FORMAT_VERSION = 1


class RecencyError(Exception):
    """Recency could not be read or written; the message says what to do."""


class RecencyDurabilityError(RecencyError):
    """The new timestamps are published, but crash durability is uncertain."""


class RecencyStore:
    """Thread-safe last-played store backed by one private JSON file.

    A missing file means nothing has been played. An unreadable or corrupt
    file is never overwritten implicitly: the store reports ``problem``,
    treats every track as unplayed for selection, refuses ``record_emitted``
    and needs an administrator ``reset()`` to recover.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._played: dict[TrackId, datetime] = {}
        self._problem: str | None = None
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return
        except OSError as exc:
            self._problem = f"recency file unreadable ({exc.strerror}); reset recency to recover"
            return
        try:
            self._played = _decode(raw)
        except (ValueError, TypeError) as exc:
            self._problem = f"recency file corrupt ({exc}); reset recency to recover"

    @property
    def path(self) -> Path:
        return self._path

    @property
    def problem(self) -> str | None:
        """Why recency is degraded (corrupt/unreadable file), or None when healthy."""
        return self._problem

    def snapshot(self) -> Mapping[TrackId, datetime]:
        """An immutable copy of track → last actual emission (UTC)."""
        with self._lock:
            return MappingProxyType(dict(self._played))

    def last_played(self, track_ids: Iterable[TrackId]) -> datetime | None:
        """Most recent emission among ``track_ids`` (grouped recency), or None."""
        with self._lock:
            times = [self._played[t] for t in track_ids if t in self._played]
        return max(times, default=None)

    def record_emitted(self, track_id: TrackId, when: datetime) -> None:
        """Record that ``track_id`` actually began emitting at ``when`` (aware).

        Keeps the later of the stored and the given time, and persists before
        returning. Pre-publication failures raise ``RecencyError`` without changing
        memory. ``RecencyDurabilityError`` means replacement is visible and the
        live snapshot agrees, but directory crash durability could not be confirmed.
        """
        if when.tzinfo is None or when.utcoffset() is None:
            raise ValueError("emission time must be timezone-aware")
        when = when.astimezone(UTC)
        with self._lock:
            if self._problem is not None:
                raise RecencyError(self._problem)
            current = self._played.get(track_id)
            if current is not None and current >= when:
                return
            updated = {**self._played, track_id: when}
            try:
                self._write(updated)
            except RecencyDurabilityError:
                self._played = updated
                raise
            self._played = updated

    def reset(self) -> None:
        """Administrator reset: forget all recency (also recovers a corrupt file)."""
        with self._lock:
            try:
                self._write({})
            except RecencyDurabilityError:
                self._played = {}
                self._problem = None
                raise
            self._played = {}
            self._problem = None

    def _write(self, played: Mapping[TrackId, datetime]) -> None:
        document = {
            "version": FORMAT_VERSION,
            "last_played": {key: played[key].isoformat() for key in sorted(played)},
        }
        data = json.dumps(document, indent=1, sort_keys=True).encode() + b"\n"
        try:
            _write_atomic(self._path, data)
        except OSError as exc:
            raise RecencyError(f"recency could not be saved ({exc.strerror})") from exc


def _decode(raw: bytes) -> dict[TrackId, datetime]:
    document: object = json.loads(raw)
    if not isinstance(document, dict):
        raise ValueError("not a JSON object")
    fields = cast(dict[str, object], document)
    if fields.get("version") != FORMAT_VERSION:
        raise ValueError(f"unsupported version {fields.get('version')!r}")
    entries = fields.get("last_played")
    if not isinstance(entries, dict):
        raise ValueError("last_played is not an object")
    played: dict[TrackId, datetime] = {}
    for key, value in cast(dict[object, object], entries).items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise ValueError("entries must map strings to ISO timestamps")
        moment = datetime.fromisoformat(value)
        if moment.tzinfo is None:
            raise ValueError(f"timestamp for {key} has no timezone")
        played[TrackId(key)] = moment.astimezone(UTC)
    return played


def _write_atomic(path: Path, data: bytes) -> None:
    """Private same-directory temp file, fsync, replace, directory fsync."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    try:
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError as exc:
        raise RecencyDurabilityError("recency published; directory durability is uncertain") from exc
