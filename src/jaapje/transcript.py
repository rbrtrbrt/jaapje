"""Opt-in, bounded JSONL transcripts; filesystem work stays on a daemon thread.

Text records describe model transcription/generation, never proof of physical
playback. Accepted records are best effort (no fsync/durability guarantee).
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
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

_SEGMENT = re.compile(r"transcript-[0-9a-f]{32}-[0-9]{8}\.jsonl\Z")
_RECORD_LIMIT = 64 * 1024


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class TranscriptConfig:
    directory: Path
    max_segment_bytes: int = 10 * 1024 * 1024
    retention_days: int = 30
    max_total_bytes: int = 100 * 1024 * 1024
    queue_capacity: int = 256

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
        except Exception:
            with self._condition:
                self._state = "failed"
                self._reason = "storage_failed"
                self._write_errors += 1
                self._dropped += len(self._queue) + int(in_flight)
                self._queue.clear()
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

    def _prepare_directory(self) -> None:
        # Traverse each component using directory descriptors: neither parent
        # symlinks nor replacement of the configured pathname redirects I/O.
        parts = Path(os.path.abspath(self._config.directory)).parts
        descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            for index, part in enumerate(parts[1:], start=1):
                with suppress(FileExistsError):
                    os.mkdir(part, mode=0o700, dir_fd=descriptor)
                child = os.open(
                    part,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=descriptor,
                )
                try:
                    info = os.fstat(child)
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
            if not _SEGMENT.fullmatch(name):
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
            name = f"transcript-{self._prefix}-{self._segment_number:08d}.jsonl"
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
    new input. The caller must skip TurnComplete in an interrupted event batch,
    since this ledger cannot distinguish an old completion from a new turn's.
    Reconnecting ends any unfinished turn and starts a unique session. Turn
    identity and timing are tracked even when persistence is disabled.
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

    def start_session(self) -> str:
        self.end_session()
        self._session_id = uuid.uuid4().hex
        self._turn_id = None
        self._terminal = False
        self._interrupted = False
        self._emit("session_start")
        return self._session_id

    def snapshot(self) -> dict[str, object]:
        return self._writer.snapshot() if self._writer is not None else {"enabled": False}

    def input(self, text: str) -> None:
        if not text or self._session_id is None:
            return
        self._ensure_turn()
        if self._input_at is None:
            self._input_at = self._clock()
        self._emit("text_delta", actor="user", text=text, text_source="input_transcription")

    def output(self, text: str) -> None:
        if not text or self._session_id is None or self._interrupted:
            return
        self._ensure_turn()
        self._emit("text_delta", actor="agent", text=text, text_source="generated_not_heard")

    def tool_call_origin(self) -> TurnOrigin:
        """Return the current turn's identity; a tool call outside a turn opens one."""
        if self._session_id is None:
            raise RuntimeError("tool call outside a Gemini session")
        self._ensure_turn()
        if self._input_at is None:
            self._input_at = self._clock()
        assert self._turn_id is not None
        return TurnOrigin(self._run_id, self._session_id, self._turn_id, self._input_at)

    def complete_turn(self) -> None:
        self._finish("completed")

    def interrupt(self) -> None:
        if self._turn_id is not None and not self._terminal:
            self._finish("interrupted")
            self._interrupted = True

    def end_session(self) -> None:
        if self._session_id is None:
            return
        self._finish("unfinished")
        self._emit("session_end")
        self._session_id = None
        self._turn_id = None

    def _ensure_turn(self) -> None:
        if self._turn_id is None or self._terminal:
            self._turn_id = uuid.uuid4().hex
            self._input_at = None
            self._terminal = False
            self._interrupted = False

    def _finish(self, status: str) -> None:
        if self._turn_id is None or self._terminal:
            return
        self._emit("turn_end", actor="agent", status=status, text_source="generated_not_heard")
        self._terminal = True

    def _emit(self, event: str, **fields: object) -> None:
        self._sequence += 1
        if self._writer is None:
            return
        self._writer.submit(
            {
                "schema_version": 1,
                "run_id": self._run_id,
                "session_id": self._session_id,
                "turn_id": self._turn_id,
                "sequence": self._sequence,
                "timestamp_utc": self._clock().isoformat(timespec="milliseconds"),
                "event": event,
                "actor": None,
                **fields,
            }
        )
