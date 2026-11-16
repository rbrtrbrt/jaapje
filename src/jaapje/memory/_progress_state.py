"""Projection-only ordering evidence; never provider history or playback state.

The configured operational directory holds only exact identities, revision,
snapshot digest and immutable source bindings. A root marker survives loss of
that directory. Publish evidence before the disposable projection, so failed
projection writes cannot let a delayed snapshot roll back trusted ordering.
"""

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import cast

from ._progress import BookProgressSnapshot, ProgressSnapshot, ProjectionResult
from ._state import open_state
from ._storage import RecordChangedError, StorageError, publish_root, read_file

STATE_NAME = "progress.md"
MARKER = ".progress-initialized"
MARKER_TEXT = b"# Voortgangsprojectie in gebruik\n- schema: 1\n"
HEADER = "# Voortgangsprojectie - uitsluitend ordeningsadministratie\n\n```json\n"
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


@dataclass(frozen=True)
class _Entry:
    identity: tuple[str, ...]
    revision: int
    digest: str
    bindings: dict[str, str]


def _parse(data: bytes) -> dict[tuple[str, ...], _Entry]:
    try:
        text = data.decode("utf-8")
        if not text.startswith(HEADER) or not text.endswith("\n```\n"):
            raise ValueError
        value: object = json.loads(text[len(HEADER):-5])
        if not isinstance(value, dict):
            raise ValueError
        payload = cast(dict[str, object], value)
        if set(payload) != {"schema", "entries"} or type(payload["schema"]) is not int or payload["schema"] != 1:
            raise ValueError
        rows = payload["entries"]
        if not isinstance(rows, list):
            raise ValueError
        entries: dict[tuple[str, ...], _Entry] = {}
        for row in cast(list[object], rows):
            if not isinstance(row, dict):
                raise ValueError
            fields = cast(dict[str, object], row)
            if set(fields) != {"identity", "revision", "digest", "bindings"}:
                raise ValueError
            identity, revision, digest, bindings = (fields[key] for key in ("identity", "revision", "digest", "bindings"))
            if not isinstance(identity, list) or not all(isinstance(item, str) and item for item in cast(list[object], identity)):
                raise ValueError
            key = tuple(cast(list[str], identity))
            if not key or len(key) != {"book": 4, "chapter": 5, "newspaper": 5}.get(key[0]) or key in entries:
                raise ValueError
            if type(revision) is not int or revision < 0 or not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
                raise ValueError
            if not isinstance(bindings, dict) or any(
                not isinstance(k, str) or not isinstance(v, str) for k, v in cast(dict[object, object], bindings).items()
            ):
                raise ValueError
            entries[key] = _Entry(key, revision, digest, cast(dict[str, str], bindings))
        return entries
    except (ValueError, TypeError, KeyError, UnicodeError):
        raise StorageError("progress_state_corrupt") from None


def _date(value: object) -> str:
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError


def _entry(snapshot: ProgressSnapshot) -> _Entry:
    bindings: dict[str, str] = {}
    if isinstance(snapshot, BookProgressSnapshot):
        identity = ("book", snapshot.provider, snapshot.book_id, snapshot.edition_id)
        if snapshot.scope == "chapter":
            assert snapshot.owner_book_id is not None
            identity = ("chapter", snapshot.provider, snapshot.book_id, snapshot.edition_id, snapshot.owner_book_id)
        if snapshot.artifact_id is not None and snapshot.source_version is not None:
            bindings[snapshot.artifact_id] = snapshot.source_version
    else:
        identity = ("newspaper", snapshot.provider, snapshot.publication, snapshot.format, snapshot.edition_id)
        if snapshot.source_version is not None:
            bindings["edition"] = snapshot.source_version
        for article in snapshot.articles:
            if article.artifact_id is not None:
                bindings["article:" + article.artifact_id] = json.dumps([article.article_id, article.source_version])
    payload = asdict(snapshot)
    if isinstance(snapshot, BookProgressSnapshot) and snapshot.scope == "book":
        # Keep existing whole-book ledger fingerprints byte-for-byte stable.
        del payload["scope"]
        del payload["owner_book_id"]
    canonical = json.dumps(payload, default=_date, sort_keys=True, separators=(",", ":"))
    return _Entry(identity, snapshot.revision, hashlib.sha256(canonical.encode()).hexdigest(), bindings)


def prepare(
    root_fd: int, state_dir: Path, snapshot: ProgressSnapshot
) -> Callable[[], None] | ProjectionResult:
    """Check ordering, then return its reservation for the publication boundary.

    Logical projection conflicts can refuse without any writes. The returned
    callback must run under the same writer lock before publishing projection
    bytes, so a failed native write cannot permit a later ordering rollback.
    """
    marker = read_file(root_fd, MARKER)
    if marker is not None and marker != MARKER_TEXT:
        raise StorageError("progress_state_corrupt")
    with open_state(state_dir, create=False) as files:
        data = None if files is None else files.read(STATE_NAME)
        if data is None and marker is not None:
            raise StorageError("progress_state_missing")
        entries = {} if data is None else _parse(data)
        incoming = _entry(snapshot)
        previous = entries.get(incoming.identity)
        if previous is not None:
            if incoming.revision < previous.revision:
                return ProjectionResult(status="stale", reason="older_revision")
            if incoming.revision == previous.revision and incoming.digest != previous.digest:
                return ProjectionResult(status="conflict", reason="same_revision_differs")
            if any(key in previous.bindings and previous.bindings[key] != value for key, value in incoming.bindings.items()):
                return ProjectionResult(status="cross_version", reason="source_version_changed")
            incoming = _Entry(incoming.identity, incoming.revision, incoming.digest, previous.bindings | incoming.bindings)
        entries[incoming.identity] = incoming
        rows = [asdict(entries[key]) for key in sorted(entries)]
        rendered = (HEADER + json.dumps({"schema": 1, "entries": rows}, ensure_ascii=True, sort_keys=True) + "\n```\n").encode()

    def reserve() -> None:
        if read_file(root_fd, MARKER) != marker:
            raise RecordChangedError
        with open_state(state_dir, create=True) as files:
            assert files is not None
            if files.read(STATE_NAME) != data:
                raise RecordChangedError
            if marker is None:
                publish_root(root_fd, MARKER, MARKER_TEXT, expected=None)
            if rendered != data:
                files.publish(STATE_NAME, rendered, expected=data)

    return reserve
