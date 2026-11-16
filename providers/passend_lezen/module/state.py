"""Canonical local listening history for Passend Lezen.

``HistoryStore`` is the single authority for positions, completion, corrections,
bookmarks, saved playback plans and local settings. It lives in its own SQLite
database, separate from the artifact cache: a record keeps its ``artifact_id``
even after the artifact is evicted. Every history mutation runs in one
transaction, bumps the persisted ``revision`` and, after commit, publishes a
``HistorySnapshot``.
"""

from __future__ import annotations

import json
import os
import sqlite3
import unicodedata
import uuid
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, TypeVar, cast

from .contracts import Json, PLError, Unavailable
from .ports import Clock
from .projection import HistorySnapshot, SnapshotPublisher

Completion = Literal["completed", "partial", "unheard"]
Origin = Literal["playback", "played_to_end", "user_mark", "correction"]
MarkState = Literal["completed", "not_completed", "unheard"]
PlanKind = Literal["last", "interruption"]
OwnerType = Literal["book", "newspaper"]

SNAPSHOT_LIMIT = 500
_T = TypeVar("_T")


@dataclass(frozen=True, slots=True)
class Identity:
    """Exact identity of a listened entity, independent of any cached artifact."""

    entity_id: str
    entity_type: str
    owner_id: str
    label: str
    publication: str | None = None
    format: str | None = None
    edition_date: str | None = None
    source_key: tuple[str, ...] = ()
    source_version: str | None = None
    artifact_id: str | None = None
    narration: str | None = None
    author: str | None = None
    edition_id: str | None = None
    edition_version: str | None = None

    def to_json_fields(self) -> dict[str, Any]:
        """Constructor kwargs (``source_key`` stays a tuple)."""
        return {
            "entity_id": self.entity_id,
            "entity_type": self.entity_type,
            "owner_id": self.owner_id,
            "label": self.label,
            "publication": self.publication,
            "format": self.format,
            "edition_date": self.edition_date,
            "source_key": self.source_key,
            "source_version": self.source_version,
            "artifact_id": self.artifact_id,
            "narration": self.narration,
            "author": self.author,
            "edition_id": self.edition_id,
            "edition_version": self.edition_version,
        }

    def to_json(self) -> Json:
        return {**self.to_json_fields(), "source_key": list(self.source_key)}

    @classmethod
    def from_json(cls, data: Json) -> Identity:
        return cls(
            entity_id=data["entity_id"],
            entity_type=data["entity_type"],
            owner_id=data["owner_id"],
            label=data["label"],
            publication=data.get("publication"),
            format=data.get("format"),
            edition_date=data.get("edition_date"),
            source_key=tuple(data.get("source_key") or ()),
            source_version=data.get("source_version"),
            artifact_id=data.get("artifact_id"),
            narration=data.get("narration"),
            author=data.get("author"),
            edition_id=data.get("edition_id"),
            edition_version=data.get("edition_version"),
        )


@dataclass(frozen=True, slots=True)
class ProgressRecord:
    identity: Identity
    seconds: float | None
    anchor: Json | None
    completion: Completion
    origin: Origin
    updated_at: datetime
    revision: int

    def to_json(self) -> Json:
        return {
            "identity": self.identity.to_json(),
            "seconds": self.seconds,
            "anchor": self.anchor,
            "completion": self.completion,
            "origin": self.origin,
            "updated_at": self.updated_at.isoformat(),
            "revision": self.revision,
        }


@dataclass(frozen=True, slots=True)
class Bookmark:
    bookmark_id: str
    name: str | None
    owner_id: str
    members: tuple[Identity, ...]
    position: Json | None
    created_at: datetime
    revision: int

    def to_json(self) -> Json:
        return {
            "bookmark_id": self.bookmark_id,
            "name": self.name,
            "owner_id": self.owner_id,
            "members": [member.to_json() for member in self.members],
            "position": self.position,
            "created_at": self.created_at.isoformat(),
            "revision": self.revision,
        }


@dataclass(frozen=True, slots=True)
class CheckpointPolicy:
    """When to persist a playback position.

    Guarantee: with progress callbacks at most 1 source second apart, a save
    happens before the position runs ``interval_source_seconds`` (4 s) past the
    last save, so an abrupt failure replays at most ``interval + 1`` ≤
    ``max_replay_seconds`` (5 s) of source time.
    """

    interval_source_seconds: float = 4.0
    max_replay_seconds: float = 5.0

    def due(self, last_saved: float | None, position: float) -> bool:
        if last_saved is None:
            return True
        return position < last_saved or position - last_saved >= self.interval_source_seconds


def normalize_name(name: str) -> str:
    return " ".join(unicodedata.normalize("NFC", name).casefold().split())


def _dump(value: Any) -> str | None:
    return None if value is None else json.dumps(value, ensure_ascii=False, sort_keys=True)


def _load(text: str | None) -> Any:
    return None if text is None else json.loads(text)


def _references(value: Any, ids: set[str]) -> bool:
    if isinstance(value, str):
        return value in ids
    if isinstance(value, dict):
        return any(_references(item, ids) for item in cast(dict[str, Any], value).values())
    if isinstance(value, list):
        return any(_references(item, ids) for item in cast(list[Any], value))
    return False


def _check_provenance(provenance: Json) -> None:
    for key in ("operation_id", "actor"):
        value = provenance.get(key)
        if not isinstance(value, str) or not value.strip():
            raise PLError(
                "invalid_arguments",
                f"Herkomst van de wijziging ontbreekt ({key}).",
                retry="after_user_action",
            )


_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS progress (
    entity_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, identity TEXT NOT NULL,
    seconds REAL, anchor TEXT, completion TEXT NOT NULL, origin TEXT NOT NULL,
    updated_at TEXT NOT NULL, revision INTEGER NOT NULL, seq INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS progress_owner ON progress(owner_id);
CREATE TABLE IF NOT EXISTS corrections (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, correction_id TEXT NOT NULL, entity_id TEXT NOT NULL,
    before TEXT, after TEXT, provenance TEXT NOT NULL, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bookmarks (
    bookmark_id TEXT PRIMARY KEY, name TEXT, name_key TEXT, owner_id TEXT NOT NULL,
    members TEXT NOT NULL, position TEXT, created_at TEXT NOT NULL, revision INTEGER NOT NULL,
    seq INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS plans (kind TEXT PRIMARY KEY, plan TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settings (scope TEXT PRIMARY KEY, data TEXT NOT NULL);
"""


class HistoryStore:
    def __init__(
        self, root: Path, *, clock: Clock, publisher: SnapshotPublisher | None = None
    ) -> None:
        self._clock = clock
        self._publisher = publisher
        path = root / "history.sqlite3"
        with self._storage():
            root.mkdir(parents=True, exist_ok=True)
            os.chmod(root, 0o700)
            if not path.exists():
                os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
            os.chmod(path, 0o600)
            self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=FULL")
            self._db.executescript(_SCHEMA)

    # ------------------------------------------------------------------ plumbing

    @staticmethod
    @contextmanager
    def _storage() -> Generator[None]:
        try:
            yield
        except (sqlite3.Error, OSError) as exc:
            raise PLError(
                "storage_error",
                "De luistergeschiedenis kon niet worden opgeslagen.",
                reason="io_failure",
            ) from exc

    @contextmanager
    def _transaction(self) -> Generator[sqlite3.Connection]:
        with self._storage():
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def _mutate(self, change: Callable[[sqlite3.Connection, int], _T]) -> _T:
        """Run ``change`` with the next revision in one transaction, then publish."""
        with self._transaction() as db:
            revision = self._read_revision(db) + 1
            result = change(db, revision)
            db.execute(
                "INSERT INTO meta(key, value) VALUES('revision', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(revision),),
            )
        if self._publisher is not None:
            self._publisher.publish(self._snapshot(revision))
        return result

    @staticmethod
    def _read_revision(db: sqlite3.Connection) -> int:
        row = db.execute("SELECT value FROM meta WHERE key = 'revision'").fetchone()
        return int(row[0]) if row else 0

    def _now(self) -> str:
        return self._clock.now().isoformat()

    @staticmethod
    def _next_seq(db: sqlite3.Connection, table: str) -> int:
        row = db.execute(f"SELECT COALESCE(MAX(seq), 0) + 1 FROM {table}").fetchone()  # noqa: S608
        return int(row[0])

    def snapshot(self) -> HistorySnapshot:
        """Read the committed trusted projection without mutation or publication."""
        with self._storage():
            return self._snapshot(self._read_revision(self._db))

    def _snapshot(self, revision: int) -> HistorySnapshot:
        with self._storage():
            progress = self._db.execute(
                f"SELECT * FROM progress ORDER BY seq DESC LIMIT {SNAPSHOT_LIMIT}"  # noqa: S608
            ).fetchall()
            marks = self._db.execute(
                f"SELECT * FROM bookmarks ORDER BY seq DESC LIMIT {SNAPSHOT_LIMIT}"  # noqa: S608
            ).fetchall()
            projected: list[Json] = []
            for row in progress:
                record = self._record(row)
                item = record.to_json()
                correction = self._db.execute(
                    "SELECT correction_id, provenance FROM corrections WHERE entity_id = ? ORDER BY seq DESC LIMIT 1",
                    (record.identity.entity_id,),
                ).fetchone() if record.origin in {"user_mark", "correction"} else None
                item["correction_id"] = correction[0] if correction else None
                item["correction_provenance"] = _load(correction[1]) if correction else None
                projected.append(item)
        return HistorySnapshot(
            revision=revision,
            as_of=self._clock.now(),
            progress=tuple(projected),
            bookmarks=tuple(self._bookmark(row).to_json() for row in marks),
        )

    # ------------------------------------------------------------------ progress

    @staticmethod
    def _record(row: sqlite3.Row | tuple[Any, ...]) -> ProgressRecord:
        _, _, identity, seconds, anchor, completion, origin, updated_at, revision, _ = row
        return ProgressRecord(
            identity=Identity.from_json(json.loads(identity)),
            seconds=seconds,
            anchor=_load(anchor),
            completion=completion,
            origin=origin,
            updated_at=datetime.fromisoformat(updated_at),
            revision=revision,
        )

    @staticmethod
    def _get(db: sqlite3.Connection, entity_id: str) -> ProgressRecord | None:
        row = db.execute("SELECT * FROM progress WHERE entity_id = ?", (entity_id,)).fetchone()
        return HistoryStore._record(row) if row else None

    def _put(self, db: sqlite3.Connection, record: ProgressRecord) -> None:
        identity = record.identity
        db.execute(
            "INSERT OR REPLACE INTO progress VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                identity.entity_id,
                identity.owner_id,
                _dump(identity.to_json()),
                record.seconds,
                _dump(record.anchor),
                record.completion,
                record.origin,
                record.updated_at.isoformat(),
                record.revision,
                self._next_seq(db, "progress"),
            ),
        )

    @property
    def revision(self) -> int:
        with self._storage():
            return self._read_revision(self._db)

    def checkpoint(
        self, identity: Identity, seconds: float, *, anchor: Json | None = None
    ) -> ProgressRecord:
        if seconds < 0:
            raise PLError(
                "invalid_arguments", "Positie mag niet negatief zijn.", retry="after_user_action"
            )

        def change(db: sqlite3.Connection, revision: int) -> ProgressRecord:
            previous = self._get(db, identity.entity_id)
            completed = previous is not None and previous.completion == "completed"
            record = ProgressRecord(
                identity=identity,
                seconds=float(seconds),
                anchor=anchor,
                completion="completed" if completed else "partial",
                origin="playback",
                updated_at=self._clock.now(),
                revision=revision,
            )
            self._put(db, record)
            return record

        return self._mutate(change)

    def complete(self, identity: Identity, *, seconds: float) -> ProgressRecord:
        def change(db: sqlite3.Connection, revision: int) -> ProgressRecord:
            previous = self._get(db, identity.entity_id)
            record = ProgressRecord(
                identity=identity,
                seconds=float(seconds),
                anchor=previous.anchor if previous else None,
                completion="completed",
                origin="played_to_end",
                updated_at=self._clock.now(),
                revision=revision,
            )
            self._put(db, record)
            return record

        return self._mutate(change)

    def mark(
        self, identities: Sequence[Identity], state: MarkState, *, provenance: Json,
        expected_revision: int | None = None,
    ) -> list[ProgressRecord]:
        _check_provenance(provenance)
        if state not in ("completed", "not_completed", "unheard"):
            raise PLError("invalid_arguments", "Onbekende markering.", retry="after_user_action")

        def correct(db: sqlite3.Connection, entity_id: str, before: Any, after: Any) -> None:
            db.execute(
                "INSERT INTO corrections(correction_id, entity_id, before, after, provenance, at) "
                "VALUES(?,?,?,?,?,?)",
                (
                    f"cor_{uuid.uuid4().hex}",
                    entity_id,
                    _dump(before),
                    _dump(after),
                    _dump(provenance),
                    self._now(),
                ),
            )

        def change(db: sqlite3.Connection, revision: int) -> list[ProgressRecord]:
            if expected_revision is not None and (
                revision - 1 != expected_revision or any(
                    (current := self._get(db, identity.entity_id)) is None or current.identity != identity
                    for identity in identities
                )
            ):
                raise PLError("state_changed", "De exacte luistergeschiedenis is intussen gewijzigd.",
                              reason="history_changed")
            now = self._clock.now()
            results: list[ProgressRecord] = []
            for identity in identities:
                previous = self._get(db, identity.entity_id)
                if state == "unheard":
                    rows = db.execute(
                        "SELECT * FROM progress WHERE entity_id = ? OR owner_id = ?",
                        (identity.entity_id, identity.entity_id),
                    ).fetchall()
                    for row in rows:
                        cleared = self._record(row)
                        db.execute(
                            "DELETE FROM progress WHERE entity_id = ?",
                            (cleared.identity.entity_id,),
                        )
                        correct(db, cleared.identity.entity_id, cleared.to_json(), None)
                    results.append(
                        ProgressRecord(identity, None, None, "unheard", "user_mark", now, revision)
                    )
                    continue
                base = previous.identity if previous else identity
                seconds = previous.seconds if previous else None
                anchor = previous.anchor if previous else None
                if state == "completed":
                    completion: Completion = "completed"
                else:
                    completion = "partial" if seconds is not None else "unheard"
                record = ProgressRecord(
                    base, seconds, anchor, completion, "user_mark", now, revision
                )
                self._put(db, record)
                correct(
                    db,
                    identity.entity_id,
                    previous.to_json() if previous else None,
                    record.to_json(),
                )
                results.append(record)
            return results

        return self._mutate(change)

    def corrections(self, entity_id: str | None = None) -> list[Json]:
        query = "SELECT correction_id, entity_id, before, after, provenance, at FROM corrections"
        params: tuple[str, ...] = ()
        if entity_id is not None:
            query += " WHERE entity_id = ?"
            params = (entity_id,)
        with self._storage():
            rows = self._db.execute(query + " ORDER BY seq", params).fetchall()
        return [
            {
                "correction_id": cid,
                "entity_id": eid,
                "before": _load(before),
                "after": _load(after),
                "provenance": _load(prov),
                "at": at,
            }
            for cid, eid, before, after, prov, at in rows
        ]

    def get(self, entity_id: str) -> ProgressRecord | None:
        with self._storage():
            return self._get(self._db, entity_id)

    def records(
        self, entity_ids: Sequence[str] | None = None, *, owner_id: str | None = None
    ) -> list[ProgressRecord]:
        query = "SELECT * FROM progress"
        clauses: list[str] = []
        params: list[str] = []
        if entity_ids is not None:
            clauses.append(f"entity_id IN ({','.join('?' * len(entity_ids))})")
            params.extend(entity_ids)
        if owner_id is not None:
            clauses.append("owner_id = ?")
            params.append(owner_id)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        with self._storage():
            rows = self._db.execute(query + " ORDER BY seq DESC", params).fetchall()
        return [self._record(row) for row in rows]

    # ------------------------------------------------------------------ bookmarks

    @staticmethod
    def _bookmark(row: sqlite3.Row | tuple[Any, ...]) -> Bookmark:
        bookmark_id, name, _, owner_id, members, position, created_at, revision, _ = row
        return Bookmark(
            bookmark_id=bookmark_id,
            name=name,
            owner_id=owner_id,
            members=tuple(Identity.from_json(item) for item in json.loads(members)),
            position=_load(position),
            created_at=datetime.fromisoformat(created_at),
            revision=revision,
        )

    def add_bookmark(
        self, name: str | None, owner_id: str, members: Sequence[Identity], position: Json | None
    ) -> Bookmark:
        def change(db: sqlite3.Connection, revision: int) -> Bookmark:
            bookmark = Bookmark(
                bookmark_id=f"bm_{uuid.uuid4().hex}",
                name=name,
                owner_id=owner_id,
                members=tuple(members),
                position=position,
                created_at=self._clock.now(),
                revision=revision,
            )
            db.execute(
                "INSERT INTO bookmarks VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    bookmark.bookmark_id,
                    name,
                    normalize_name(name) if name is not None else None,
                    owner_id,
                    _dump([member.to_json() for member in bookmark.members]),
                    _dump(position),
                    bookmark.created_at.isoformat(),
                    revision,
                    self._next_seq(db, "bookmarks"),
                ),
            )
            return bookmark

        return self._mutate(change)

    @staticmethod
    def _require_bookmark(db: sqlite3.Connection, bookmark_id: str) -> Bookmark:
        row = db.execute("SELECT * FROM bookmarks WHERE bookmark_id = ?", (bookmark_id,)).fetchone()
        if row is None:
            raise Unavailable("expired_reference", bookmark_id=bookmark_id)
        return HistoryStore._bookmark(row)

    def rename_bookmark(self, bookmark_id: str, name: str) -> Bookmark:
        def change(db: sqlite3.Connection, revision: int) -> Bookmark:
            existing = self._require_bookmark(db, bookmark_id)
            db.execute(
                "UPDATE bookmarks SET name = ?, name_key = ?, revision = ? WHERE bookmark_id = ?",
                (name, normalize_name(name), revision, bookmark_id),
            )
            return Bookmark(
                bookmark_id,
                name,
                existing.owner_id,
                existing.members,
                existing.position,
                existing.created_at,
                revision,
            )

        return self._mutate(change)

    def delete_bookmark(self, bookmark_id: str) -> None:
        def change(db: sqlite3.Connection, revision: int) -> None:
            self._require_bookmark(db, bookmark_id)
            db.execute("DELETE FROM bookmarks WHERE bookmark_id = ?", (bookmark_id,))

        self._mutate(change)

    def bookmark(self, bookmark_id: str) -> Bookmark | None:
        with self._storage():
            row = self._db.execute(
                "SELECT * FROM bookmarks WHERE bookmark_id = ?", (bookmark_id,)
            ).fetchone()
        return self._bookmark(row) if row else None

    def bookmarks(self, owner_id: str | None = None) -> list[Bookmark]:
        query = "SELECT * FROM bookmarks"
        params: tuple[str, ...] = ()
        if owner_id is not None:
            query += " WHERE owner_id = ?"
            params = (owner_id,)
        with self._storage():
            rows = self._db.execute(query + " ORDER BY seq DESC", params).fetchall()
        return [self._bookmark(row) for row in rows]

    def find_bookmarks(self, name: str, owner_id: str | None = None) -> list[Bookmark]:
        key = normalize_name(name)
        return [
            b
            for b in self.bookmarks(owner_id)
            if b.name is not None and normalize_name(b.name) == key
        ]

    # ------------------------------------------------------------------ forget

    def forget(self, entity_ids: Sequence[str], *, provenance: Json) -> Json:
        _check_provenance(provenance)
        ids = set(entity_ids)
        if not ids:
            raise PLError("invalid_arguments", "Niets om te vergeten.", retry="after_user_action")

        def change(db: sqlite3.Connection, revision: int) -> Json:
            marks = ",".join("?" * len(ids))
            progress = db.execute(
                f"DELETE FROM progress WHERE entity_id IN ({marks})", tuple(ids)
            ).rowcount  # noqa: S608
            corrections = db.execute(
                f"DELETE FROM corrections WHERE entity_id IN ({marks})",
                tuple(ids),  # noqa: S608
            ).rowcount
            deleted = trimmed = 0
            for row in db.execute("SELECT * FROM bookmarks").fetchall():
                bookmark = self._bookmark(row)
                kept = [m for m in bookmark.members if m.entity_id not in ids]
                if not kept:
                    db.execute(
                        "DELETE FROM bookmarks WHERE bookmark_id = ?", (bookmark.bookmark_id,)
                    )
                    deleted += 1
                elif len(kept) != len(bookmark.members):
                    db.execute(
                        "UPDATE bookmarks SET members = ?, revision = ? WHERE bookmark_id = ?",
                        (_dump([m.to_json() for m in kept]), revision, bookmark.bookmark_id),
                    )
                    trimmed += 1
            plans = 0
            for kind, plan in db.execute("SELECT kind, plan FROM plans").fetchall():
                if _references(json.loads(plan), ids):
                    db.execute("DELETE FROM plans WHERE kind = ?", (kind,))
                    plans += 1
            return {
                "progress": progress,
                "corrections": corrections,
                "bookmarks_deleted": deleted,
                "bookmarks_trimmed": trimmed,
                "plans_cleared": plans,
            }

        return self._mutate(change)

    # ------------------------------------------------------------------ plans and settings
    # Playback state, checkpointed often: these do not bump the history revision.

    def save_plan(self, kind: PlanKind, plan: Json) -> None:
        with self._transaction() as db:
            db.execute("INSERT OR REPLACE INTO plans VALUES(?, ?)", (kind, _dump(plan)))

    def load_plan(self, kind: PlanKind) -> Json | None:
        with self._storage():
            row = self._db.execute("SELECT plan FROM plans WHERE kind = ?", (kind,)).fetchone()
        return cast(Json, json.loads(row[0])) if row else None

    def clear_plan(self, kind: PlanKind) -> None:
        with self._transaction() as db:
            db.execute("DELETE FROM plans WHERE kind = ?", (kind,))

    def _settings(self, scope: str) -> Json:
        with self._storage():
            row = self._db.execute("SELECT data FROM settings WHERE scope = ?", (scope,)).fetchone()
        return cast(Json, json.loads(row[0])) if row else {}

    def _merge_settings(self, scope: str, values: Json) -> None:
        with self._transaction() as db:
            row = db.execute("SELECT data FROM settings WHERE scope = ?", (scope,)).fetchone()
            stored: Json = json.loads(row[0]) if row else {}
            merged = {**stored, **values}
            db.execute("INSERT OR REPLACE INTO settings VALUES(?, ?)", (scope, _dump(merged)))

    def defaults(self, owner_type: OwnerType) -> Json:
        return self._settings(f"defaults:{owner_type}")

    def set_defaults(self, owner_type: OwnerType, values: Json) -> None:
        self._merge_settings(f"defaults:{owner_type}", values)

    def item_settings(self, entity_id: str) -> Json:
        return self._settings(f"item:{entity_id}")

    def set_item_settings(self, entity_id: str, values: Json) -> None:
        self._merge_settings(f"item:{entity_id}", values)

    def close(self) -> None:
        with self._storage():
            self._db.close()
