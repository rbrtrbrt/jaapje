"""Bounded JSONL transcripts; filesystem work stays on a daemon thread.

Two profiles share one writer: #34's opt-in transcript (30 days/100 MiB) and the
#49 SSD diagnostic profile (12 months/5 GB), the only permitted learning input.
``read_transcripts`` is the offline reader for schema versions 1 to 3.

Text records describe model transcription/generation, never proof of physical
playback; only a schema-3 ``render_end`` records how a finished turn's audio
played out. Accepted records are best effort (no fsync/durability guarantee).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, cast

_RECORD_LIMIT = 64 * 1024
SCHEMA_VERSION = 3
DIAGNOSTIC_RETENTION_DAYS = 365
DIAGNOSTIC_MAX_TOTAL_BYTES = 5 * 1000**3

type TranscriptProfile = Literal["opt_in", "diagnostic"]
type Actor = Literal["user", "agent"]
type EventKind = Literal["content", "lifecycle"]
type TurnStatus = Literal["completed", "interrupted", "unfinished"]
type RenderStatus = Literal["completed", "interrupted", "unknown"]
"""How a terminal turn's generated audio played out (``render_end``)."""
type ToolOutcome = Literal["ok", "error", "unknown_tool", "cancelled"]
"""``cancelled``: the result was never observed; side effects may still have happened."""

# Each profile owns its segment namespace: retention never prunes, and readers
# never mix in, the other profile's segments sharing a directory. #34 names stay.
_SEGMENT_PREFIXES: dict[TranscriptProfile, str] = {
    "opt_in": "transcript",
    "diagnostic": "diagnostic",
}
_SEGMENTS = {
    profile: re.compile(rf"{prefix}-[0-9a-f]{{32}}-[0-9]{{8}}\.jsonl\Z")
    for profile, prefix in _SEGMENT_PREFIXES.items()
}
_SESSION_EVENTS = frozenset({"session_start", "session_end"})
# A turn's predecessor record may sit in a segment last written before ``since``.
_LOOKBACK = timedelta(days=1)


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class TranscriptConfig:
    """#34 opt-in defaults; ``diagnostic()`` builds the SSD learning profile.

    With ``mount_point`` set, the mount point and its ancestors must already
    exist, the mount point must be a filesystem boundary, and every directory
    below it must stay on that filesystem. Otherwise the writer fails closed:
    nothing is created elsewhere, in particular no SD-card fallback.
    """

    directory: Path
    max_segment_bytes: int = 10 * 1024 * 1024
    retention_days: int = 30
    max_total_bytes: int = 100 * 1024 * 1024
    queue_capacity: int = 256
    profile: TranscriptProfile = "opt_in"
    mount_point: Path | None = None

    def __post_init__(self) -> None:
        if (
            min(
                self.max_segment_bytes,
                self.retention_days,
                self.max_total_bytes,
                self.queue_capacity,
            )
            <= 0
        ):
            raise ValueError("transcript limits must be positive")
        if self.profile == "diagnostic" and self.mount_point is None:
            raise ValueError("the diagnostic profile requires a mount point")
        if self.mount_point is not None and not Path(
            os.path.abspath(self.directory)
        ).is_relative_to(os.path.abspath(self.mount_point)):
            raise ValueError("the transcript directory must be inside its mount point")

    @classmethod
    def diagnostic(cls, directory: Path, mount_point: Path) -> TranscriptConfig:
        return cls(
            directory,
            retention_days=DIAGNOSTIC_RETENTION_DAYS,
            max_total_bytes=DIAGNOSTIC_MAX_TOTAL_BYTES,
            profile="diagnostic",
            mount_point=mount_point,
        )

    @property
    def learning(self) -> bool:
        """Only the diagnostic profile is permitted habit-extraction input."""
        return self.profile == "diagnostic"


def disabled_snapshot() -> dict[str, object]:
    """Health view when persistence (and therefore learning) is disabled."""
    return {"enabled": False, "learning": False}


class _StorageRefusedError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class TranscriptWriter:
    """Nonblocking producers with bounded memory and failure-isolated storage.

    Construction starts storage setup asynchronously. ``submit`` performs only
    bounded JSON encoding and queue operations, never filesystem I/O. ``close``
    stops admission, drains accepted records, and waits at most its timeout;
    a stuck filesystem may leave only a daemon thread alive. Snapshot values
    contain no paths, transcript contents, or exception messages.
    """

    def __init__(self, config: TranscriptConfig) -> None:
        self._config = config
        self._record_limit = min(_RECORD_LIMIT, config.max_segment_bytes, config.max_total_bytes)
        self._condition = threading.Condition()
        self._queue: deque[bytes] = deque()
        self._done = threading.Event()
        self._closing = False
        self._state = "starting"
        self._reason: str | None = None
        self._accepted = 0
        self._written = 0
        self._rejected = 0
        self._queue_full = 0
        self._oversized = 0
        self._invalid = 0
        self._dropped = 0
        self._write_errors = 0
        self._close_errors = 0
        self._close_timeouts = 0
        self._pruned = 0
        self._directory_fd: int | None = None
        self._file_fd: int | None = None
        self._current: str | None = None
        self._segments: dict[str, tuple[int, float]] = {}
        self._segment_number = 0
        self._prefix = uuid.uuid4().hex
        self._thread = threading.Thread(target=self._run, name="transcript-writer", daemon=True)
        try:
            self._thread.start()
        except RuntimeError:
            self._state = "failed"
            self._reason = "storage_failed"
            self._write_errors += 1
            self._done.set()

    def submit(self, record: dict[str, object]) -> bool:
        """Return False on rejection; never raise persistence/encoding failures."""
        with self._condition:
            if self._closing or self._state == "failed":
                self._rejected += 1
                return False
            if len(self._queue) >= self._config.queue_capacity:
                self._rejected += 1
                self._queue_full += 1
                self._reason = "queue_full"
                return False
        try:
            _check_record_size(record, self._record_limit)
            encoded = (
                json.dumps(record, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
                + "\n"
            ).encode("utf-8")
            if len(encoded) > self._record_limit:
                raise OverflowError
        except OverflowError:
            with self._condition:
                self._rejected += 1
                self._oversized += 1
                self._reason = "record_too_large"
            return False
        except TypeError, ValueError, RecursionError:
            with self._condition:
                self._rejected += 1
                self._invalid += 1
                self._reason = "invalid_record"
            return False
        with self._condition:
            if self._closing or self._state == "failed":
                self._rejected += 1
                return False
            if len(self._queue) >= self._config.queue_capacity:
                self._rejected += 1
                self._queue_full += 1
                self._reason = "queue_full"
                return False
            self._queue.append(encoded)
            self._accepted += 1
            self._condition.notify()
            return True

    async def close(self, timeout: float = 2) -> bool:
        """Idempotently request draining without needing space in the queue."""
        with self._condition:
            self._closing = True
            if self._state not in {"closed", "failed"}:
                self._state = "closing"
            self._condition.notify_all()
        deadline = time.monotonic() + max(0, timeout)
        while not self._done.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                with self._condition:
                    self._close_timeouts += 1
                    if self._state != "failed":
                        self._reason = "close_timeout"
                return False
            await asyncio.sleep(min(0.01, remaining))
        with self._condition:
            return self._state == "closed"

    def snapshot(self) -> dict[str, object]:
        with self._condition:
            return {
                "state": self._state,
                "failure_reason": self._reason,
                "accepted": self._accepted,
                "written": self._written,
                "rejected": self._rejected,
                "queue_depth": len(self._queue),
                "queue_capacity": self._config.queue_capacity,
                "queue_full": self._queue_full,
                "oversized_records": self._oversized,
                "invalid_records": self._invalid,
                "dropped": self._dropped,
                "write_errors": self._write_errors,
                "close_errors": self._close_errors,
                "close_timeouts": self._close_timeouts,
                "pruned_segments": self._pruned,
                "record_limit_bytes": self._record_limit,
                "profile": self._config.profile,
                "learning": self._config.learning and self._state != "failed",
            }

    def _run(self) -> None:
        in_flight = False
        try:
            self._prepare_directory()
            self._scan_segments()
            self._prune(0)
            with self._condition:
                if not self._closing:
                    self._state = "ready"
            while True:
                with self._condition:
                    self._condition.wait_for(lambda: bool(self._queue) or self._closing)
                    if not self._queue:
                        break
                    encoded = self._queue.popleft()
                in_flight = True
                self._write_record(encoded)
                with self._condition:
                    self._written += 1
                in_flight = False
        except _StorageRefusedError as refused:
            self._fail(refused.reason, in_flight)
        except Exception:
            self._fail("storage_failed", in_flight)
        finally:
            for descriptor in (self._file_fd, self._directory_fd):
                if descriptor is not None:
                    try:
                        os.close(descriptor)
                    except OSError:
                        with self._condition:
                            self._close_errors += 1
                            self._state = "failed"
                            self._reason = "close_failed"
            self._file_fd = None
            self._directory_fd = None
            with self._condition:
                if self._state != "failed":
                    self._state = "closed"
            self._done.set()

    def _fail(self, reason: str, in_flight: bool) -> None:
        with self._condition:
            self._state = "failed"
            self._reason = reason
            if reason == "storage_failed":
                self._write_errors += 1
            self._dropped += len(self._queue) + int(in_flight)
            self._queue.clear()

    def _prepare_directory(self) -> None:
        # Traverse each component using directory descriptors: neither parent
        # symlinks nor replacement of the configured pathname redirects I/O.
        parts = Path(os.path.abspath(self._config.directory)).parts
        mount = self._config.mount_point
        # The mount point and its ancestors are never created: an absent device
        # must not be replaced by directories on the parent (SD-card) filesystem.
        mount_depth = len(Path(os.path.abspath(mount)).parts) if mount is not None else 0
        descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            device = os.fstat(descriptor).st_dev
            mount_device = device if mount_depth == 1 else None
            for index, part in enumerate(parts[1:], start=1):
                if index >= mount_depth:
                    with suppress(FileExistsError):
                        os.mkdir(part, mode=0o700, dir_fd=descriptor)
                try:
                    child = os.open(
                        part,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                        dir_fd=descriptor,
                    )
                except FileNotFoundError:
                    if index < mount_depth:
                        raise _StorageRefusedError("mount_unavailable") from None
                    raise
                try:
                    info = os.fstat(child)
                    if index == mount_depth - 1:
                        # An unmounted device leaves an ordinary directory on
                        # its parent's filesystem.
                        if info.st_dev == device:
                            raise _StorageRefusedError("mount_unavailable")
                        mount_device = info.st_dev
                    elif mount_device is not None and info.st_dev != mount_device:
                        raise _StorageRefusedError("mount_mismatch")
                    device = info.st_dev
                    final = index == len(parts) - 1
                    if info.st_uid not in {0, os.getuid()} or (
                        final and info.st_uid != os.getuid()
                    ):
                        raise PermissionError("unsafe transcript directory owner")
                    if not final and info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
                        raise PermissionError("unsafe transcript parent permissions")
                    if final:
                        os.fchmod(child, 0o700)
                except BaseException:
                    os.close(child)
                    raise
                os.close(descriptor)
                descriptor = child
            if len(parts) == 1:
                raise PermissionError("root is not a transcript directory")
            self._directory_fd = descriptor
        except BaseException:
            os.close(descriptor)
            raise

    def _scan_segments(self) -> None:
        assert self._directory_fd is not None
        for name in os.listdir(self._directory_fd):
            if not _SEGMENTS[self._config.profile].fullmatch(name):
                continue
            info = os.stat(name, dir_fd=self._directory_fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                raise PermissionError("unsafe transcript segment")
            descriptor = os.open(
                name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=self._directory_fd,
            )
            try:
                opened = os.fstat(descriptor)
                if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                    raise PermissionError("transcript segment changed")
                os.fchmod(descriptor, 0o600)
            finally:
                os.close(descriptor)
            self._segments[name] = (info.st_size, info.st_mtime)

    def _close_segment(self) -> None:
        if self._file_fd is not None:
            descriptor, self._file_fd = self._file_fd, None
            os.close(descriptor)
        self._current = None

    def _remove_segment(self, name: str) -> None:
        assert self._directory_fd is not None
        if name == self._current:
            self._close_segment()
        # unlink is relative to the pinned directory and never follows links.
        os.unlink(name, dir_fd=self._directory_fd)
        del self._segments[name]
        with self._condition:
            self._pruned += 1

    def _prune(self, incoming: int) -> None:
        cutoff = time.time() - self._config.retention_days * 86400
        for name, (_, modified) in list(self._segments.items()):
            if modified < cutoff:
                self._remove_segment(name)
        total = sum(size for size, _ in self._segments.values())
        for name in sorted(self._segments, key=lambda item: self._segments[item][1]):
            if total + incoming <= self._config.max_total_bytes:
                break
            total -= self._segments[name][0]
            self._remove_segment(name)

    def _write_record(self, encoded: bytes) -> None:
        assert self._directory_fd is not None
        if self._current is not None:
            size, _ = self._segments[self._current]
            if size + len(encoded) > self._config.max_segment_bytes:
                self._close_segment()
                self._scan_segments()
        self._prune(len(encoded))
        if self._file_fd is None:
            self._segment_number += 1
            namespace = _SEGMENT_PREFIXES[self._config.profile]
            name = f"{namespace}-{self._prefix}-{self._segment_number:08d}.jsonl"
            descriptor = os.open(
                name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=self._directory_fd,
            )
            self._file_fd = descriptor
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                raise PermissionError("unsafe new transcript segment")
            os.fchmod(descriptor, 0o600)
            self._current = name
            self._segments[name] = (0, time.time())
        view = memoryview(encoded)
        while view:
            count = os.write(self._file_fd, view)
            if count <= 0:
                raise OSError("transcript write made no progress")
            view = view[count:]
        assert self._current is not None
        size, _ = self._segments[self._current]
        self._segments[self._current] = (size + len(encoded), time.time())


def _check_record_size(value: object, limit: int) -> None:
    """Reject obviously oversized inputs before JSON creates large strings."""
    remaining = limit
    pending = [value]
    while pending:
        item = pending.pop()
        remaining -= 1
        if isinstance(item, str):
            remaining -= len(item)
        elif isinstance(item, dict):
            mapping = cast(dict[object, object], item)
            if len(mapping) * 2 > remaining:
                raise OverflowError
            pending.extend(mapping.keys())
            pending.extend(mapping.values())
        elif isinstance(item, (list, tuple)):
            sequence = cast(list[object] | tuple[object, ...], item)
            if len(sequence) > remaining:
                raise OverflowError
            pending.extend(sequence)
        if remaining < 0:
            raise OverflowError


@dataclass(frozen=True)
class TurnOrigin:
    """Ledger identity of the turn a tool call belongs to.

    ``input_at`` is the UTC time of the turn's first user input delta; a turn
    without input transcription freezes it at its first tool call instead.
    """

    run_id: str
    session_id: str
    turn_id: str
    input_at: datetime


class ConversationTranscript:
    """Assign stable identities and terminal semantics without retaining text.

    Calls belong on the agent event-loop thread. User deltas open a turn; its
    generated assistant deltas share that identity. Interruption is terminal:
    completion without a new turn is a no-op, as are late output deltas until
    new input or a tool call (which opens a new turn). The caller must skip
    TurnComplete in an interrupted event batch, since this ledger cannot
    distinguish an old completion from a new turn's.
    Reconnecting ends any unfinished turn and starts a unique session. Turn
    identity and timing are tracked even when persistence is disabled.

    Content records (text, tool calls/results) carry ``actor``; lifecycle
    records carry ``actor: null``. Gemini-issued tool calls and their results
    are ``actor: agent`` and keep the identity of the turn that issued them via
    ``caused_by_turn_id``: correlation with that turn's user input, never
    authorization by it.
    """

    def __init__(
        self, writer: TranscriptWriter | None, clock: Callable[[], datetime] = _utc_now
    ) -> None:
        self._writer = writer
        self._clock = clock
        self._run_id = uuid.uuid4().hex
        self._session_id: str | None = None
        self._turn_id: str | None = None
        self._input_at: datetime | None = None
        self._sequence = 0
        self._terminal = False
        self._interrupted = False
        self._rendered = False

    def start_session(self) -> str:
        self.end_session()
        self._session_id = uuid.uuid4().hex
        self._turn_id = None
        self._terminal = False
        self._interrupted = False
        self._rendered = False
        self._emit("session_start", "lifecycle")
        return self._session_id

    def snapshot(self) -> dict[str, object]:
        return self._writer.snapshot() if self._writer is not None else disabled_snapshot()

    def input(self, text: str) -> None:
        if not text or self._session_id is None:
            return
        self._ensure_turn()
        if self._input_at is None:
            self._input_at = self._clock()
        self._emit(
            "text_delta", "content", actor="user", text=text, text_source="input_transcription"
        )

    def output(self, text: str) -> None:
        if not text or self._session_id is None or self._interrupted:
            return
        self._ensure_turn()
        self._emit(
            "text_delta", "content", actor="agent", text=text, text_source="generated_not_heard"
        )

    def tool_call_origin(self) -> TurnOrigin:
        """Return the current turn's identity; a tool call outside a turn opens one."""
        if self._session_id is None:
            raise RuntimeError("tool call outside a Gemini session")
        self._ensure_turn()
        if self._input_at is None:
            self._input_at = self._clock()
        assert self._turn_id is not None
        return TurnOrigin(self._run_id, self._session_id, self._turn_id, self._input_at)

    def tool_call(
        self, origin: TurnOrigin, call_id: str | None, name: str, arguments: dict[str, object]
    ) -> None:
        """Record Gemini's generated arguments; never the user's words."""
        self._emit(
            "tool_call",
            "content",
            origin=origin,
            actor="agent",
            call_id=call_id,
            name=name,
            arguments=arguments,
            caused_by_turn_id=origin.turn_id,
        )

    def tool_result(
        self,
        origin: TurnOrigin,
        call_id: str | None,
        name: str,
        result: object,
        outcome: ToolOutcome,
    ) -> None:
        self._emit(
            "tool_result",
            "content",
            origin=origin,
            actor="agent",
            call_id=call_id,
            name=name,
            result=result,
            outcome=outcome,
            caused_by_turn_id=origin.turn_id,
        )

    def complete_turn(self) -> None:
        self._finish("completed")

    def interrupt(self) -> None:
        if self._turn_id is not None and not self._terminal:
            self._finish("interrupted")
            self._interrupted = True

    def rendered(self, status: RenderStatus) -> None:
        """Record how the just-finished turn's generated audio was played out.

        ``completed``: every generated sample of that turn physically left the
        speaker queue without being cut. Call after ``complete_turn`` once
        playback has drained, ``interrupted`` when it was cut, or ``unknown``.
        Only the first call for a terminal turn counts; it is a no-op while the
        turn is still open or after a newer turn began, so a late drain never
        attaches to the wrong turn. Rendering proves no hearing or consent.
        """
        if self._session_id is None or self._turn_id is None or not self._terminal:
            return
        if self._rendered:
            return
        self._rendered = True
        self._emit("render_end", "lifecycle", status=status)

    def end_session(self) -> None:
        if self._session_id is None:
            return
        self._finish("unfinished")
        self._emit("session_end", "lifecycle")
        self._session_id = None
        self._turn_id = None

    def _ensure_turn(self) -> None:
        if self._turn_id is None or self._terminal:
            self._turn_id = uuid.uuid4().hex
            self._input_at = None
            self._terminal = False
            self._interrupted = False
            self._rendered = False

    def _finish(self, status: TurnStatus) -> None:
        if self._turn_id is None or self._terminal:
            return
        self._emit("turn_end", "lifecycle", status=status)
        self._terminal = True

    def _emit(
        self,
        event: str,
        kind: EventKind,
        *,
        origin: TurnOrigin | None = None,
        actor: Actor | None = None,
        **fields: object,
    ) -> None:
        self._sequence += 1
        if self._writer is None:
            return
        # Tool events keep the identity of the turn that issued them.
        session_id, turn_id = (
            (origin.session_id, origin.turn_id) if origin else (self._session_id, self._turn_id)
        )
        self._writer.submit(
            {
                "schema_version": SCHEMA_VERSION,
                "run_id": self._run_id,
                "session_id": session_id,
                "turn_id": turn_id,
                "sequence": self._sequence,
                "timestamp_utc": self._clock().isoformat(timespec="milliseconds"),
                "event": event,
                "kind": kind,
                "actor": actor,
                **fields,
            }
        )


_EVENT_KINDS: dict[int, dict[str, EventKind]] = {
    1: {
        "session_start": "lifecycle",
        "session_end": "lifecycle",
        "text_delta": "content",
        "turn_end": "lifecycle",
    },
}
_EVENT_KINDS[2] = {**_EVENT_KINDS[1], "tool_call": "content", "tool_result": "content"}
_EVENT_KINDS[3] = {**_EVENT_KINDS[2], "render_end": "lifecycle"}
_ACTORS = frozenset({"user", "agent"})
_TURN_STATUSES = frozenset({"completed", "interrupted", "unfinished"})
_RENDER_STATUSES = frozenset({"completed", "interrupted", "unknown"})
_TOOL_OUTCOMES = frozenset({"ok", "error", "unknown_tool", "cancelled"})


@dataclass(frozen=True, kw_only=True)
class TranscriptEvent:
    """One record normalized across schema versions.

    ``schema_version`` is preserved. Version-1 ``turn_end`` records carried
    ``actor: agent``; like version 2 they are normalized to lifecycle records
    with ``actor=None``. Fields not applicable to ``event`` are ``None``.
    """

    schema_version: int
    run_id: str
    session_id: str | None
    turn_id: str | None
    sequence: int
    timestamp: datetime
    event: str
    kind: EventKind
    actor: Actor | None
    text: str | None = None
    text_source: str | None = None
    status: TurnStatus | None = None
    render: RenderStatus | None = None
    """``render_end`` only: the playback terminal of its turn."""
    call_id: str | None = None
    name: str | None = None
    arguments: dict[str, object] | None = None
    result: object = None
    outcome: ToolOutcome | None = None
    caused_by_turn_id: str | None = None


@dataclass(frozen=True)
class TranscriptLog:
    events: tuple[TranscriptEvent, ...]
    skipped_lines: int
    """Unparseable, truncated, or unknown-version lines: incompleteness, not absence."""
    sequence_gaps: int | None = None
    """Window-relevant ledger breaks before filtering; None for caller-built logs."""
    damaged_turns: int = 0
    """Window-relevant turns excluded because their opening predecessor is missing."""


def read_transcripts(
    directory: Path,
    *,
    profile: TranscriptProfile = "diagnostic",
    since: datetime | None = None,
    until: datetime | None = None,
) -> TranscriptLog:
    """Read one profile's writer-owned segments, either schema version; never writes.

    Only regular files in ``profile``'s segment namespace are read; learning
    consumers keep the default, since only diagnostic segments are learning
    input. The window applies per turn: a turn is returned whole (including
    events after ``until``) when its first event lies in ``[since, until)``,
    otherwise not at all. A turn is returned only if its start is provably
    whole: the record preceding its first event in the run must be present.
    Session records are filtered by their own timestamps. Segments last
    modified more than a day before ``since`` are not opened. Events are
    grouped per run in ``sequence`` order (never wall-clock order); runs are
    ordered by their first returned event. ``sequence_gaps`` and ``damaged_turns``
    retain window-relevant loss diagnostics even when affected turns are excluded.
    Raises ``OSError`` when the directory itself cannot be opened.
    """
    pattern = _SEGMENTS[profile]
    opened_after = None if since is None else since - _LOOKBACK
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    runs: dict[str, list[TranscriptEvent]] = {}
    skipped = 0
    try:
        for name in sorted(os.listdir(descriptor)):
            if not pattern.fullmatch(name):
                continue
            data = _read_segment(descriptor, name, opened_after)
            for line in data.split(b"\n") if data else ():
                if not line:
                    continue
                event = _parse_record(line)
                if event is None:
                    skipped += 1
                else:
                    runs.setdefault(event.run_id, []).append(event)
    finally:
        os.close(descriptor)
    windowed = [
        _window(sorted(events, key=lambda event: event.sequence), since, until)
        for events in runs.values()
    ]
    ordered = sorted(
        (log.events for log in windowed if log.events),
        key=lambda events: (events[0].timestamp, events[0].run_id),
    )
    return TranscriptLog(
        tuple(event for events in ordered for event in events),
        skipped,
        sum(log.sequence_gaps or 0 for log in windowed),
        sum(log.damaged_turns for log in windowed),
    )


def _window(
    events: list[TranscriptEvent], since: datetime | None, until: datetime | None
) -> TranscriptLog:
    """Filter one sequence-ordered run without erasing window-relevant loss."""

    def inside(moment: datetime) -> bool:
        return (since is None or moment >= since) and (until is None or moment < until)

    def turn_of(event: TranscriptEvent) -> str | None:
        # session_end carries the last turn's identity but is not part of it.
        return None if event.event in _SESSION_EVENTS else event.turn_id

    sequences = {event.sequence for event in events}
    starts: dict[str, TranscriptEvent] = {}
    for event in events:
        turn = turn_of(event)
        if turn is not None:
            starts.setdefault(turn, event)
    selected = {turn for turn, start in starts.items() if inside(start.timestamp)}
    kept = {
        turn
        for turn in selected
        if (start := starts[turn]).sequence == 1 or start.sequence - 1 in sequences
    }
    gaps = 0
    previous = 0
    for event in events:
        # A missing opening predecessor is a break even when no earlier record
        # survived retention. Selection uses original events, not filtered neighbors.
        if event.sequence != previous + 1 and (
            turn_of(event) in selected or inside(event.timestamp)
        ):
            gaps += 1
        previous = event.sequence
    return TranscriptLog(
        tuple(
            event
            for event in events
            if (turn := turn_of(event)) in kept or (turn is None and inside(event.timestamp))
        ),
        0,
        gaps,
        len(selected - kept),
    )


def _read_segment(directory_fd: int, name: str, opened_after: datetime | None) -> bytes | None:
    try:
        descriptor = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=directory_fd
        )
    except OSError:
        # Pruned concurrently, or a symlink planted in the namespace.
        return None
    with open(descriptor, "rb") as segment:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            return None
        if opened_after is not None and info.st_mtime < opened_after.timestamp():
            return None
        return segment.read()


def _parse_record(line: bytes) -> TranscriptEvent | None:
    try:
        raw: object = json.loads(line)
        if not isinstance(raw, dict):
            raise ValueError
        record = cast(dict[str, object], raw)
        version = record.get("schema_version")
        if type(version) is not int or version not in _EVENT_KINDS:
            raise ValueError
        event = record.get("event")
        if not isinstance(event, str) or event not in _EVENT_KINDS[version]:
            raise ValueError
        kind = _EVENT_KINDS[version][event]
        if version >= 2 and record.get("kind") != kind:
            raise ValueError
        sequence = record.get("sequence")
        if type(sequence) is not int or sequence < 1:
            raise ValueError
        timestamp = datetime.fromisoformat(_required(record, "timestamp_utc"))
        if timestamp.tzinfo is None:
            raise ValueError
        actor = record.get("actor")
        if kind == "lifecycle":
            # Version 1 tagged turn_end with the agent; it carries no content.
            if actor is not None and not (version == 1 and event == "turn_end"):
                raise ValueError
            actor = None
        elif (
            not isinstance(actor, str)
            or actor not in _ACTORS
            or (event.startswith("tool_") and actor != "agent")
        ):
            raise ValueError
        is_tool = event.startswith("tool_")
        arguments = record.get("arguments") if event == "tool_call" else None
        if event == "tool_call" and not isinstance(arguments, dict):
            raise ValueError
        return TranscriptEvent(
            schema_version=version,
            run_id=_required(record, "run_id"),
            session_id=_optional(record, "session_id"),
            turn_id=_optional(record, "turn_id"),
            sequence=sequence,
            timestamp=timestamp.astimezone(UTC),
            event=event,
            kind=kind,
            actor=cast(Actor | None, actor),
            text=_required(record, "text") if event == "text_delta" else None,
            text_source=_required(record, "text_source") if event == "text_delta" else None,
            status=(
                cast(TurnStatus, _member(record, "status", _TURN_STATUSES))
                if event == "turn_end"
                else None
            ),
            render=(
                cast(RenderStatus, _member(record, "status", _RENDER_STATUSES))
                if event == "render_end"
                else None
            ),
            call_id=_optional(record, "call_id") if is_tool else None,
            name=_required(record, "name") if is_tool else None,
            arguments=cast(dict[str, object] | None, arguments),
            result=record.get("result") if event == "tool_result" else None,
            outcome=(
                cast(ToolOutcome, _member(record, "outcome", _TOOL_OUTCOMES))
                if event == "tool_result"
                else None
            ),
            caused_by_turn_id=_optional(record, "caused_by_turn_id") if is_tool else None,
        )
    except ValueError, RecursionError:
        # Malformed JSON, UTF-8, timestamps, or fields of the wrong shape.
        return None


def _required(record: dict[str, object], key: str) -> str:
    value = record.get(key)
    if not isinstance(value, str):
        raise ValueError
    return value


def _optional(record: dict[str, object], key: str) -> str | None:
    value = record.get(key)
    if value is not None and not isinstance(value, str):
        raise ValueError
    return value


def _member(record: dict[str, object], key: str, allowed: frozenset[str]) -> str:
    value = _required(record, key)
    if value not in allowed:
        raise ValueError
    return value
