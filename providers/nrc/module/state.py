"""Small durable local reading journal; no NRC account synchronization."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

from .contracts import Json, NRCError


class Journal:
    """Transactionally persist article progress, bookmarks and the resumable plan."""

    def __init__(self, root: Path) -> None:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = root / "reading.sqlite3"
        self._db = sqlite3.connect(self.path)
        os.chmod(self.path, 0o600)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS records (kind TEXT, id TEXT, value TEXT, "
            "PRIMARY KEY (kind, id))"
        )
        self._db.commit()

    def rows(self, kind: str) -> list[Json]:
        try:
            return [
                json.loads(row[0])
                for row in self._db.execute(
                    "SELECT value FROM records WHERE kind=? ORDER BY rowid DESC", (kind,)
                )
            ]
        except (sqlite3.Error, ValueError) as exc:
            raise NRCError(
                "nrc.storage", "Leesgeschiedenis kon niet worden gelezen.", reason="io_failure"
            ) from exc

    def get(self, kind: str, identifier: str) -> Json | None:
        try:
            row = self._db.execute(
                "SELECT value FROM records WHERE kind=? AND id=?", (kind, identifier)
            ).fetchone()
            return json.loads(row[0]) if row else None
        except (sqlite3.Error, ValueError) as exc:
            raise NRCError(
                "nrc.storage",
                "Opgeslagen leespositie kon niet worden gelezen.",
                reason="io_failure",
            ) from exc

    def apply(
        self, writes: list[tuple[str, str, Json]], deletes: list[tuple[str, str]] | None = None
    ) -> None:
        try:
            with self._db:
                self._db.executemany(
                    "INSERT INTO records(kind,id,value) VALUES(?,?,?) "
                    "ON CONFLICT(kind,id) DO UPDATE SET value=excluded.value",
                    [
                        (kind, identifier, json.dumps(value, ensure_ascii=False))
                        for kind, identifier, value in writes
                    ],
                )
                self._db.executemany("DELETE FROM records WHERE kind=? AND id=?", deletes or [])
        except (sqlite3.Error, OSError) as exc:
            raise NRCError(
                "nrc.storage",
                "Leespositie kon niet duurzaam worden opgeslagen.",
                reason="io_failure",
            ) from exc

    def close(self) -> None:
        self._db.close()
