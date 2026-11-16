"""Opt-in activated-conversation PCM storage, isolated from audio producers.

Only the daemon performs writes. Synchronous inspection/control belongs on an
HTTP worker, never the event loop or PortAudio callback. Silence in the stereo
WAV is timeline padding, not evidence of speech or hearing.
"""
from __future__ import annotations

import asyncio
import fcntl
import heapq
import json
import math
import os
import re
import stat
import struct
import threading
import time
import uuid
from collections import deque
from collections.abc import Iterator
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TypeIs, cast

_ID = re.compile(r"[0-9a-f]{32}\Z")
_META = re.compile(r"recording-([0-9a-f]{32})\.json\Z")
_STATE = "archive-state.json"
_MARKER = ".conversation-archive"
_MAX_CHUNK = 64 * 1024
_META_LIMIT = 16 * 1024
_MAINTENANCE_SECONDS = 60.0
_DISCOVERY_LIMIT = 256
_DISCOVERY_TTL_SECONDS = 60.0
_DISCOVERY_CLIENTS = 8


@dataclass(frozen=True)
class ArchiveConfig:
    directory: Path
    mount_point: Path | None = None
    retention_days: int = 14
    max_total_bytes: int = 20 * 1024**3
    queue_capacity: int = 256
    max_session_seconds: int = 7200

    def __post_init__(self) -> None:
        if min(self.retention_days, self.max_total_bytes, self.queue_capacity,
               self.max_session_seconds) <= 0:
            raise ValueError("archive limits must be positive")
        if self.max_session_seconds > 12 * 3600:
            raise ValueError("WAV duration exceeds supported bound")
        if self.mount_point is not None and not Path(os.path.abspath(self.directory)).is_relative_to(
            os.path.abspath(self.mount_point)
        ):
            raise ValueError("archive must be inside its mount")


@dataclass(frozen=True)
class AudioAsset:
    fd: int
    size: int
    filename: str


class StorageRefusedError(Exception):
    pass


@dataclass
class _Clock:
    anchor: int
    last: int
    next_frame: int
    recent: deque[tuple[int, int, int]] = field(default_factory=lambda: deque(maxlen=64))
    shift: int = 0


@dataclass
class _Session:
    id: str
    activation_id: str
    origin: int
    timestamp: str
    outcome: str | None = None
    transcript: tuple[str, str] | None = None
    dropped: int = 0
    reasons: set[str] = field(default_factory=set[str])
    frames: int = 0
    observed_frames: int = 0
    counts: list[int] = field(default_factory=lambda: [0, 0])
    intervals: list[list[tuple[int, int]]] = field(default_factory=lambda: [[], []])
    clocks: list[_Clock | None] = field(default_factory=lambda: [None, None])
    backfill_clocks: list[_Clock | None] = field(default_factory=lambda: [None, None])
    timing_adjusted: int = 0
    max_adjustment: int = 0
    missing_frames: list[int] = field(default_factory=lambda: [0, 0])
    duplicates: int = 0
    hardware_loss_events: int = 0
    audio_identity: tuple[int, int] | None = None
    fd: int | None = None


@dataclass
class _Listing:
    entries: Iterator[os.DirEntry[str]]
    resources: ExitStack
    expires: float


@dataclass
class _Setting:
    enabled: bool
    revision: str
    fence: int
    done: threading.Event = field(default_factory=threading.Event)
    status: str = "outcome_uncertain"


def _is_text(value: object) -> TypeIs[str]:
    return isinstance(value, str)


def _is_pcm_bytes(value: object) -> TypeIs[bytes]:
    return isinstance(value, bytes)


def _identifier(value: str) -> None:
    if not _is_text(value) or not _ID.fullmatch(value):
        raise ValueError("invalid recording identity")


def _header(frames: int) -> bytes:
    size = frames * 4
    return struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", size + 36, b"WAVE", b"fmt ",
                       16, 1, 2, 16000, 64000, 4, 16, b"data", size)


def _write_all(fd: int, data: bytes | bytearray, offset: int) -> None:
    view = memoryview(data)
    while view:
        count = os.pwrite(fd, view, offset)
        if count <= 0:
            raise OSError("write made no progress")
        view = view[count:]
        offset += count


def open_private_root(path: Path, mount: Path | None, *, create: bool) -> int:
    """Walk without links, enforce private final root and mounted-SSD boundary."""
    parts = Path(os.path.abspath(path)).parts
    if len(parts) < 2:
        raise StorageRefusedError("unsafe_root")
    depth = len(Path(os.path.abspath(mount)).parts) if mount is not None else 0
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        device = os.fstat(fd).st_dev
        mounted = device if depth == 1 else None
        for index, part in enumerate(parts[1:], 1):
            if create and index >= depth:
                with suppress(FileExistsError):
                    os.mkdir(part, 0o700, dir_fd=fd)
            try:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                dir_fd=fd)
            except FileNotFoundError:
                raise StorageRefusedError("mount_unavailable" if index < depth else "storage_unavailable") from None
            try:
                info = os.fstat(child)
                if index == depth - 1:
                    if info.st_dev == device:
                        raise StorageRefusedError("mount_unavailable")
                    mounted = info.st_dev
                elif mounted is not None and info.st_dev != mounted:
                    raise StorageRefusedError("mount_mismatch")
                final = index == len(parts) - 1
                if info.st_uid not in {0, os.getuid()} or (final and info.st_uid != os.getuid()):
                    raise StorageRefusedError("unsafe_root")
                if info.st_mode & (0o077 if final else 0o022) and not (
                    not final and info.st_mode & stat.S_ISVTX
                ):
                    raise StorageRefusedError("unsafe_root")
                device = info.st_dev
            except BaseException:
                os.close(child)
                raise
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_private_file(root: int, name: str, *, write: bool = False) -> int:
    before = os.stat(name, dir_fd=root, follow_symlinks=False)
    fd = os.open(name, (os.O_RDWR if write else os.O_RDONLY) | os.O_NOFOLLOW |
                 os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=root)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
                info.st_nlink != 1 or info.st_mode & 0o077 or
                info.st_dev != os.fstat(root).st_dev or
                (before.st_dev, before.st_ino) != (info.st_dev, info.st_ino)):
            raise StorageRefusedError("unsafe_file")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON key")
        value[key] = item
    return value


def _read_json(root: int, name: str) -> dict[str, object]:
    fd = open_private_file(root, name)
    try:
        if os.fstat(fd).st_size > _META_LIMIT:
            raise StorageRefusedError("unsafe_state")
        value: object = json.loads(os.read(fd, _META_LIMIT + 1), object_pairs_hook=_unique_object)
        if not isinstance(value, dict):
            raise StorageRefusedError("unsafe_state")
        return cast(dict[str, object], value)
    finally:
        os.close(fd)


class ConversationArchive:
    def __init__(self, config: ArchiveConfig) -> None:
        self._config = config
        self._condition = threading.Condition()
        self._read_lock = threading.Lock()
        self._queue: deque[tuple[_Session, int, bytes, int, int, int]] = deque()
        self._session: _Session | None = None
        self._setting: _Setting | None = None
        self._bindings: dict[str, tuple[str, str]] = {}
        self._listing_lock = threading.Lock()
        self._listings: dict[str, _Listing] = {}
        self._state = "starting"
        self._reason: str | None = None
        self._enabled = False
        self._persisted: bool | None = False
        self._revision = ""
        self._dropped = 0
        self._off_fence = 0
        self._closing = False
        self._root: int | None = None
        self._lock_fd: int | None = None
        self._root_identity: tuple[int, int] | None = None
        self._budget = 0
        self._free_check_bytes = 0
        self._ready = threading.Event()
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._run, name="conversation-archive", daemon=True)
        try:
            self._thread.start()
        except RuntimeError:
            self._state, self._reason = "failed", "storage_failed"
            self._ready.set()
            self._done.set()

    def wait_ready(self, timeout: float = 3) -> bool:
        return self._ready.wait(max(0, timeout)) and self.snapshot()["state"] == "ready"

    def snapshot(self) -> dict[str, object]:
        with self._condition:
            return {"state": self._state, "enabled": self._enabled,
                    "persisted_enabled": self._persisted, "revision": self._revision,
                    "active_recording": self._session.id if self._session else None,
                    "retention_days": self._config.retention_days,
                    "max_total_bytes": self._config.max_total_bytes,
                    "dropped_chunks": self._dropped, "failure_reason": self._reason}

    def set_enabled(self, enabled: bool, expected_revision: str) -> dict[str, object]:
        if type(enabled) is not bool or not _is_text(expected_revision):
            raise ValueError("invalid setting")
        with self._condition:
            if expected_revision != self._revision:
                return {**self.snapshot(), "status": "conflict"}
            if not enabled:
                self._off_fence += 1
                self._enabled = False
                if self._session is not None and self._session.outcome is None:
                    self._session.outcome = "disabled"
                self._condition.notify_all()
            if self._state != "ready" or self._closing or self._setting is not None:
                if not enabled and self._state == "ready":
                    self._reason = "off_not_durable"
                return {**self.snapshot(), "status": "unavailable"}
            request = _Setting(enabled, uuid.uuid4().hex, self._off_fence)
            self._setting = request
            self._condition.notify_all()
        request.done.wait(3)
        return {**self.snapshot(), "status": request.status}

    def begin(self, activation_id: str, *, started_at_ns: int, timestamp_utc: str) -> str | None:
        if (not _is_text(activation_id) or not 0 < len(activation_id) <= 128 or
                type(started_at_ns) is not int or started_at_ns < 0 or
                not _is_text(timestamp_utc) or len(timestamp_utc) > 64):
            return None
        try:
            if datetime.fromisoformat(timestamp_utc).tzinfo is None:
                return None
        except ValueError:
            return None
        with self._condition:
            if not self._enabled or self._state != "ready" or self._closing or self._session:
                return None
            session = _Session(uuid.uuid7().hex, activation_id, started_at_ns, timestamp_utc)
            self._session = session
            self._condition.notify()
            return session.id

    def capture_input(self, pcm: bytes, captured_at_ns: int) -> None:
        self._capture(0, pcm, captured_at_ns)

    def capture_output(self, pcm: bytes, rendered_at_ns: int) -> None:
        self._capture(1, pcm, rendered_at_ns)

    def _capture(self, channel: int, pcm: bytes, timestamp: int) -> None:
        with self._condition:
            session = self._session
            if not self._enabled or self._state != "ready" or self._closing or session is None or session.outcome:
                return
            reason = None
            start = 0
            shift_from = 0
            shift_frames = 0
            if (not _is_pcm_bytes(pcm) or not pcm or len(pcm) % 2 or len(pcm) > _MAX_CHUNK or
                    type(timestamp) is not int):
                reason = "invalid_pcm"
            elif timestamp < session.origin:
                reason = "before_origin"
            else:
                # Assign positions before queue admission: rejected frames still
                # advance the sample clock, leaving an honest hole in the WAV.
                start = self._position(session, channel, timestamp, len(pcm) // 2)
                if start + len(pcm) // 2 > self._config.max_session_seconds * 16000:
                    reason = "duration_limit"
                    session.outcome = "limited"
                else:
                    session.observed_frames = max(session.observed_frames, start + len(pcm) // 2)
                    live_clock = session.clocks[channel]
                    if (len(self._queue) < self._config.queue_capacity and live_clock is not None and
                            timestamp < live_clock.anchor):
                        first = (live_clock.anchor - session.origin) * 16000 // 1_000_000_000 + live_clock.shift
                        overlap = start + len(pcm) // 2 - first
                        if start < first and 0 < overlap <= 320:
                            # Preroll establishes the continuous mic clock.
                            # Relocate live mic, never overwrite it or output.
                            shift_from, shift_frames = first, overlap
                            live_clock.shift += overlap
                            live_clock.next_frame += overlap
                            live_clock.recent = deque(
                                ((stamp, frame + overlap, count)
                                 for stamp, frame, count in live_clock.recent), maxlen=64
                            )
                            session.observed_frames = max(session.observed_frames, live_clock.next_frame)
                            session.timing_adjusted += 1
                            session.max_adjustment = max(session.max_adjustment, overlap)
                    if len(self._queue) >= self._config.queue_capacity:
                        reason = "queue_full"
            if reason:
                session.dropped += 1
                session.reasons.add(reason)
                self._dropped += 1
            else:
                self._queue.append((session, channel, pcm, start, shift_from, shift_frames))
            self._condition.notify()

    @staticmethod
    def _position(session: _Session, channel: int, timestamp: int, frames: int) -> int:
        raw = (timestamp - session.origin) * 16000 // 1_000_000_000
        clock = session.clocks[channel]
        clocks = session.clocks
        if clock is not None and timestamp < clock.anchor:
            # Initial authorized history may arrive after fresh callback PCM.
            # Its independent, bounded clock never moves the live clock back.
            clocks = session.backfill_clocks
            clock = clocks[channel]
        if clock is None:
            clock = _Clock(timestamp, timestamp, raw)
            clocks[channel] = clock
        for previous_timestamp, previous_start, previous_frames in clock.recent:
            if previous_timestamp == timestamp and previous_frames == frames:
                return previous_start
        start = raw
        if timestamp >= clock.last:
            difference = raw - clock.next_frame
            # PortAudio arrival/DAC timestamps are approximate, not sample-clock
            # readings. Up to 20 ms of arrival jitter must not erase speech.
            if abs(difference) <= 320 or difference < 0:
                start = clock.next_frame
                if difference:
                    session.timing_adjusted += 1
                    session.max_adjustment = max(session.max_adjustment, abs(difference))
                    if difference < -320:
                        session.reasons.add("timing_discontinuity")
            elif difference > 320:
                session.missing_frames[channel] += difference
                session.reasons.add("timestamp_gap")
            clock.last = timestamp
            clock.next_frame = start + frames
        clock.recent.append((timestamp, start, frames))
        return start

    def mark_incomplete(self, reason: str) -> None:
        """Record fixed hardware-loss categories without producer filesystem work."""
        if reason not in {"input_overflow", "output_underflow"}:
            return
        with self._condition:
            session = self._session
            if (self._enabled and self._state == "ready" and not self._closing and
                    session is not None and session.outcome is None):
                session.reasons.add(reason)
                session.hardware_loss_events += 1
                self._condition.notify()

    def bind_transcript(self, recording_id: str, run_id: str, session_id: str) -> None:
        if not all(_is_text(value) and _ID.fullmatch(value) for value in (recording_id, run_id, session_id)):
            return
        with self._condition:
            if self._closing or self._state != "ready":
                return
            if recording_id not in self._bindings and len(self._bindings) >= self._config.queue_capacity:
                self._reason = "metadata_queue_full"
                return
            self._bindings[recording_id] = (run_id, session_id)
            if self._session is not None and self._session.id == recording_id:
                self._session.transcript = (run_id, session_id)
            self._condition.notify()

    def finish(self, recording_id: str, outcome: str = "completed") -> None:
        with self._condition:
            if self._session is not None and self._session.id == recording_id and self._session.outcome is None:
                self._session.outcome = outcome if outcome in {
                    "completed", "failed", "interrupted", "cancelled", "disabled", "shutdown",
                    "activation_failed", "error", "limited"
                } else "failed"
                self._condition.notify()

    async def close(self, timeout: float = 3) -> bool:
        with self._condition:
            self._closing = True
            self._enabled = False
            if self._session is not None and self._session.outcome is None:
                self._session.outcome = "shutdown"
            self._condition.notify_all()
        deadline = time.monotonic() + max(0, timeout)
        while not self._done.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                with self._condition:
                    self._reason = "close_timeout"
                return False
            await asyncio.sleep(min(0.01, remaining))
        return self.snapshot()["state"] == "closed"

    def _atomic(self, name: str, value: dict[str, object]) -> None:
        assert self._root is not None
        temp = f".archive-{uuid.uuid4().hex}.tmp"
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=self._root)
        published = False
        try:
            data = json.dumps(value, separators=(",", ":"), allow_nan=False).encode()
            _write_all(fd, data, 0)
            os.fsync(fd)
            os.replace(temp, name, src_dir_fd=self._root, dst_dir_fd=self._root)
            published = True
            os.fsync(self._root)
        except OSError:
            if published:
                raise StorageRefusedError("outcome_uncertain") from None
            raise
        finally:
            os.close(fd)
            with suppress(FileNotFoundError):
                os.unlink(temp, dir_fd=self._root)

    def _metadata(self, session: _Session, *, finalized: bool) -> dict[str, object]:
        with self._condition:
            return {"version": 1, "id": session.id, "activation_id": session.activation_id,
                    "timestamp_utc": session.timestamp, "duration_seconds": session.frames / 16000,
                    "frames": session.frames,
                    "outcome": session.outcome if finalized else "recording",
                    "has_audio": finalized and session.frames > 0,
                    "finalized": finalized, "complete": finalized and not session.reasons and session.outcome == "completed",
                    "dropped_chunks": session.dropped, "gap_reasons": sorted(session.reasons),
                    "input_chunks": session.counts[0], "output_chunks": session.counts[1],
                    "input_covered_frames": sum(right - left for left, right in session.intervals[0]),
                    "output_covered_frames": sum(right - left for left, right in session.intervals[1]),
                    "timing": "sample_continuity_with_approximate_callback_anchors",
                    "timing_adjusted_chunks": session.timing_adjusted,
                    "max_timing_adjustment_frames": session.max_adjustment,
                    "input_missing_frames": session.missing_frames[0],
                    "output_missing_frames": session.missing_frames[1],
                    "duplicate_chunks": session.duplicates,
                    "hardware_loss_events": session.hardware_loss_events,
                    "channels": "microphone_left_device_output_right", "sample_rate": 16000,
                    "silence": "timeline_padding_not_proof_of_capture_or_hearing",
                    "audio_unavailable_reason": None if finalized and session.frames else ("active" if not finalized else "empty"),
                    "transcript_run_id": session.transcript[0] if session.transcript else None,
                    "transcript_session_id": session.transcript[1] if session.transcript else None,
                    "audio_identity": list(session.audio_identity) if session.audio_identity else None}

    def _load_metadata(self, root: int, recording_id: str) -> dict[str, object]:
        try:
            value = _read_json(root, f"recording-{recording_id}.json")
            timestamp = value.get("timestamp_utc")
            duration = value.get("duration_seconds")
            activation = value.get("activation_id")
            frames = value.get("frames")
            if (type(value.get("version")) is not int or value["version"] != 1 or
                    value.get("id") != recording_id or
                    any(type(value.get(key)) is not bool for key in ("finalized", "has_audio", "complete")) or
                    not isinstance(timestamp, str) or len(timestamp) > 64 or
                    datetime.fromisoformat(timestamp).tzinfo is None or
                    not isinstance(activation, str) or not 0 < len(activation) <= 128 or
                    not isinstance(duration, (int, float)) or not math.isfinite(duration) or
                    type(frames) is not int or not 0 <= frames <= 12 * 3600 * 16000 or
                    duration != frames / 16000 or
                    value.get("channels") != "microphone_left_device_output_right" or
                    value.get("sample_rate") != 16000):
                raise ValueError
            for key in ("dropped_chunks", "input_chunks", "output_chunks",
                        "input_covered_frames", "output_covered_frames",
                        "timing_adjusted_chunks", "max_timing_adjustment_frames",
                        "input_missing_frames", "output_missing_frames", "duplicate_chunks"):
                count = value.get(key)
                if type(count) is not int or count < 0:
                    raise ValueError
            reasons = value.get("gap_reasons")
            if not isinstance(reasons, list):
                raise ValueError
            reasons = cast(list[object], reasons)
            if len(reasons) > 16 or any(
                not isinstance(reason, str) or reason not in {
                    "invalid_pcm", "before_origin", "duration_limit", "queue_full",
                    "overlapping_chunk", "timing_fragment_limit", "space_limit", "restart_recovery",
                    "timing_discontinuity", "timestamp_gap", "input_overflow", "output_underflow"
                } for reason in reasons
            ):
                raise ValueError
            outcome = value.get("outcome")
            if not isinstance(outcome, str) or outcome not in {
                "recording", "completed", "failed", "interrupted", "cancelled", "disabled",
                "shutdown", "activation_failed", "error", "limited"
            }:
                raise ValueError
            for key in ("transcript_run_id", "transcript_session_id"):
                identity = value.get(key)
                if identity is not None and (not isinstance(identity, str) or not _ID.fullmatch(identity)):
                    raise ValueError
            if (value.get("transcript_run_id") is None) != (value.get("transcript_session_id") is None):
                raise ValueError
            audio_identity = value.get("audio_identity")
            if not isinstance(audio_identity, list):
                raise ValueError
            audio_identity = cast(list[object], audio_identity)
            if (len(audio_identity) != 2 or
                    not all(type(part) is int and part >= 0 for part in audio_identity)):
                raise ValueError
            if value["has_audio"] != (value["finalized"] and frames > 0):
                raise ValueError
            if value["complete"] and (not value["finalized"] or outcome != "completed" or reasons or value["dropped_chunks"]):
                raise ValueError
            return value
        except (ValueError, TypeError, StorageRefusedError):
            raise StorageRefusedError("unsafe_metadata") from None

    def _prepare(self) -> None:
        self._root = open_private_root(self._config.directory, self._config.mount_point, create=True)
        info = os.fstat(self._root)
        self._root_identity = (info.st_dev, info.st_ino)
        lock_name = ".archive.lock"
        descriptor = os.open(lock_name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                             0o600, dir_fd=self._root)
        os.close(descriptor)
        self._lock_fd = open_private_file(self._root, lock_name, write=True)
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise StorageRefusedError("storage_busy") from None
        try:
            os.stat(_STATE, dir_fd=self._root, follow_symlinks=False)
            initialized = True
        except FileNotFoundError:
            initialized = False
        if not initialized:
            with os.scandir(self._root) as entries:
                unsafe = any(entry.name == _MARKER or entry.name.startswith("recording-")
                             for entry in entries)
            if unsafe:
                raise StorageRefusedError("unsafe_state")
            self._revision = uuid.uuid4().hex
            self._atomic(_STATE, {"version": 1, "enabled": False, "revision": self._revision})
            self._atomic(_MARKER, {"version": 1})
        else:
            try:
                saved = _read_json(self._root, _STATE)
                marker = _read_json(self._root, _MARKER)
                if (saved.get("version") != 1 or marker != {"version": 1} or
                        type(saved.get("enabled")) is not bool or
                        not isinstance(saved.get("revision"), str) or
                        not _ID.fullmatch(cast(str, saved["revision"]))):
                    raise ValueError
            except (ValueError, OSError, StorageRefusedError):
                raise StorageRefusedError("unsafe_state") from None
            self._enabled = self._persisted = cast(bool, saved["enabled"])
            self._revision = cast(str, saved["revision"])
        for name in self._metadata_names(self._root):
            match = _META.fullmatch(name)
            if not match:
                continue
            value = self._load_metadata(self._root, match[1])
            if not value["finalized"]:
                fd = self._audio_fd(self._root, value, write=True)
                try:
                    frames = max(0, (os.fstat(fd).st_size - 44) // 4)
                    _write_all(fd, _header(frames), 0)
                    os.ftruncate(fd, 44 + frames * 4)
                    os.fsync(fd)
                finally:
                    os.close(fd)
                value.update(finalized=True, complete=False, outcome="interrupted",
                             duration_seconds=frames / 16000, frames=frames, has_audio=frames > 0,
                             audio_unavailable_reason=None if frames else "empty",
                             gap_reasons=["restart_recovery"])
                self._atomic(name, value)
        self._prune(0)

    @staticmethod
    def _metadata_names(root: int) -> Iterator[str]:
        with os.scandir(root) as entries:
            for entry in entries:
                if _META.fullmatch(entry.name):
                    yield entry.name

    def _prune(self, incoming: int) -> None:
        assert self._root is not None
        cutoff = time.time() - self._config.retention_days * 86400
        while True:
            # Keep only a bounded batch of deletion candidates, not an
            # ever-growing per-recording manifest in the long-lived process.
            oldest: list[tuple[float, str, int]] = []
            total = 0
            for name in self._metadata_names(self._root):
                match = _META.fullmatch(name)
                assert match is not None
                value = self._load_metadata(self._root, match[1])
                size = os.stat(name, dir_fd=self._root, follow_symlinks=False).st_size
                fd = self._audio_fd(self._root, value)
                try:
                    info = os.fstat(fd)
                    size += info.st_size
                    modified = info.st_mtime
                finally:
                    os.close(fd)
                total += size
                if self._session is None or match[1] != self._session.id:
                    heapq.heappush(oldest, (-modified, match[1], size))
                    if len(oldest) > 64:
                        heapq.heappop(oldest)
            removed = 0
            for negative_modified, recording_id, size in sorted(oldest, reverse=True):
                if -negative_modified >= cutoff and total + incoming <= self._config.max_total_bytes:
                    break
                # Revalidate both owned objects immediately before unlinking.
                value = self._load_metadata(self._root, recording_id)
                fd = self._audio_fd(self._root, value)
                os.close(fd)
                os.unlink(f"recording-{recording_id}.wav", dir_fd=self._root)
                os.unlink(f"recording-{recording_id}.json", dir_fd=self._root)
                total -= size
                removed += 1
            if removed == 64:
                continue
            if total + incoming > self._config.max_total_bytes:
                raise StorageRefusedError("space_limit")
            break
        available = os.fstatvfs(self._root)
        if available.f_bavail * available.f_frsize < incoming + 1024 * 1024:
            raise StorageRefusedError("space_limit")
        self._budget = self._config.max_total_bytes - total - incoming
        self._free_check_bytes = 0

    def _start(self, session: _Session) -> None:
        assert self._root is not None
        # Reserve bounded metadata growth (binding, counters, gap categories),
        # not the entire maximum JSON input size for every tiny recording.
        initial = self._metadata(session, finalized=False)
        reserve = len(json.dumps(initial, separators=(",", ":")).encode()) + 1024 + 44
        self._prune(reserve)
        fd = os.open(f"recording-{session.id}.wav", os.O_RDWR | os.O_CREAT | os.O_EXCL |
                     os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=self._root)
        session.fd = fd
        info = os.fstat(fd)
        session.audio_identity = (info.st_dev, info.st_ino)
        _write_all(fd, _header(0), 0)
        os.fsync(fd)
        self._atomic(f"recording-{session.id}.json", self._metadata(session, finalized=False))

    def _shift_channel(self, session: _Session, channel: int, first: int, frames: int) -> None:
        """Move one channel back-to-front in bounded blocks, preserving its peer."""
        assert session.fd is not None
        intervals = session.intervals[channel]
        if not intervals:
            return
        last = max(right for _, right in intervals)
        growth = max(0, last + frames - session.frames) * 4
        if growth > self._budget:
            self._prune(growth)
        else:
            self._budget -= growth
        end = last
        while end > first:
            start = max(first, end - 8192)
            source = os.pread(session.fd, (end - start) * 4, 44 + start * 4)
            destination = bytearray(os.pread(session.fd, len(source), 44 + (start + frames) * 4))
            destination.extend(bytes(len(source) - len(destination)))
            destination[channel * 2::4] = source[channel * 2::4]
            destination[channel * 2 + 1::4] = source[channel * 2 + 1::4]
            _write_all(session.fd, destination, 44 + (start + frames) * 4)
            end = start
        old = bytearray(os.pread(session.fd, frames * 4, 44 + first * 4))
        old[channel * 2::4] = bytes(len(old[channel * 2::4]))
        old[channel * 2 + 1::4] = bytes(len(old[channel * 2 + 1::4]))
        _write_all(session.fd, old, 44 + first * 4)
        session.intervals[channel] = [
            (left + frames, right + frames) if left >= first else (left, right)
            for left, right in intervals
        ]
        session.frames = max(session.frames, last + frames)
        _write_all(session.fd, _header(session.frames), 0)

    def _chunk(self, session: _Session, channel: int, pcm: bytes, start: int,
               shift_from: int, shift_frames: int) -> None:
        assert session.fd is not None
        info = os.fstat(session.fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o077 or
                (info.st_dev, info.st_ino) != session.audio_identity):
            raise StorageRefusedError("unsafe_audio")
        if shift_frames:
            self._shift_channel(session, channel, shift_from, shift_frames)
        end = start + len(pcm) // 2
        intervals = session.intervals[channel]
        if end > self._config.max_session_seconds * 16000:
            reason = "duration_limit"
        elif any(start < right and end > left for left, right in intervals):
            existing = os.pread(session.fd, len(pcm) * 2, 44 + start * 4)
            if (any(left <= start and end <= right for left, right in intervals) and
                    existing[channel * 2::4] == pcm[0::2] and
                    existing[channel * 2 + 1::4] == pcm[1::2]):
                with self._condition:
                    session.duplicates += 1
                return
            reason = "overlapping_chunk"
        elif len(intervals) >= 1024:
            reason = "timing_fragment_limit"
        else:
            reason = None
        if reason:
            with self._condition:
                session.reasons.add(reason)
                session.dropped += 1
                self._dropped += 1
            return
        growth = max(0, end - session.frames) * 4
        if growth > self._budget:
            self._prune(growth)
        else:
            self._budget -= growth
        self._free_check_bytes += growth
        if self._free_check_bytes >= 1024 * 1024:
            assert self._root is not None
            available = os.fstatvfs(self._root)
            if available.f_bavail * available.f_frsize < 1024 * 1024:
                raise StorageRefusedError("space_limit")
            self._free_check_bytes = 0
        data = bytearray(os.pread(session.fd, len(pcm) * 2, 44 + start * 4))
        if len(data) < len(pcm) * 2:
            data.extend(bytes(len(pcm) * 2 - len(data)))
        data[channel * 2::4] = pcm[0::2]
        data[channel * 2 + 1::4] = pcm[1::2]
        _write_all(session.fd, data, 44 + start * 4)
        session.frames = max(session.frames, end)
        session.counts[channel] += 1
        _write_all(session.fd, _header(session.frames), 0)
        merged: list[tuple[int, int]] = []
        for left, right in sorted([*intervals, (start, end)]):
            if merged and left == merged[-1][1]:
                merged[-1] = (merged[-1][0], right)
            else:
                merged.append((left, right))
        session.intervals[channel] = merged

    def _persist_binding(self, recording_id: str, identity: tuple[str, str]) -> None:
        assert self._root is not None
        session = self._session
        if session is not None and session.id == recording_id:
            if session.fd is None:
                self._start(session)
            with self._condition:
                session.transcript = identity
            self._atomic(f"recording-{recording_id}.json", self._metadata(session, finalized=False))
            return
        try:
            value = self._load_metadata(self._root, recording_id)
        except FileNotFoundError:
            return
        # Binding cannot manufacture a recording, restart capture or redirect
        # storage. Validate the exact owned audio even for a finalized session.
        fd = self._audio_fd(self._root, value)
        os.close(fd)
        value["transcript_run_id"], value["transcript_session_id"] = identity
        self._atomic(f"recording-{recording_id}.json", value)

    def _expire_listings(self) -> None:
        with self._listing_lock:
            for token, listing in list(self._listings.items()):
                if listing.expires <= time.monotonic():
                    del self._listings[token]
                    listing.resources.close()

    def _run(self) -> None:
        try:
            self._prepare()
            with self._condition:
                self._state = "ready"
            self._ready.set()
            maintenance_at = time.monotonic() + _MAINTENANCE_SECONDS
            while True:
                with self._condition:
                    self._condition.wait_for(
                        lambda: self._setting is not None or bool(self._bindings) or self._session is not None or self._closing,
                        timeout=max(0, maintenance_at - time.monotonic()),
                    )
                    setting = self._setting
                    session = self._session
                    binding = next(iter(self._bindings), None)
                    identity = self._bindings.pop(binding) if binding is not None else None
                if time.monotonic() >= maintenance_at:
                    self._prune(0)
                    self._expire_listings()
                    maintenance_at = time.monotonic() + _MAINTENANCE_SECONDS
                if binding is not None and identity is not None:
                    self._persist_binding(binding, identity)
                if setting is not None:
                    try:
                        self._atomic(_STATE, {"version": 1, "enabled": setting.enabled, "revision": setting.revision})
                    except Exception as error:
                        setting.status = "outcome_uncertain" if isinstance(error, StorageRefusedError) and str(error) == "outcome_uncertain" else ("partial_failure" if not setting.enabled else "unavailable")
                        if setting.status == "outcome_uncertain":
                            with self._condition:
                                self._persisted = None
                        raise
                    with self._condition:
                        self._persisted = setting.enabled
                        self._revision = setting.revision
                        self._enabled = setting.enabled and not self._closing and setting.fence == self._off_fence
                        self._reason = "off_not_durable" if setting.enabled and setting.fence != self._off_fence else None
                        self._setting = None
                        setting.status = "ok"
                    setting.done.set()
                if session is None:
                    if self._closing and not self._bindings:
                        break
                    continue
                if session.fd is None:
                    self._start(session)
                with self._condition:
                    chunk = self._queue.popleft() if self._queue else None
                    finish = chunk is None and session.outcome is not None
                    if chunk is None and not finish:
                        self._condition.wait_for(
                            lambda session=session: bool(self._queue) or bool(self._bindings) or session.outcome is not None or self._setting is not None or self._closing,
                            timeout=max(0, maintenance_at - time.monotonic()),
                        )
                        continue
                if chunk is not None:
                    try:
                        self._chunk(*chunk)
                    except StorageRefusedError as error:
                        if str(error) != "space_limit":
                            raise
                        with self._condition:
                            session.reasons.add("space_limit")
                            session.dropped += 1
                            self._dropped += 1
                            session.outcome = "limited"
                    continue
                if finish:
                    assert session.fd is not None and self._root is not None
                    if session.observed_frames > session.frames:
                        growth = (session.observed_frames - session.frames) * 4
                        try:
                            self._prune(growth)
                            os.ftruncate(session.fd, 44 + session.observed_frames * 4)
                            session.frames = session.observed_frames
                            _write_all(session.fd, _header(session.frames), 0)
                        except StorageRefusedError as error:
                            if str(error) != "space_limit":
                                raise
                            with self._condition:
                                session.reasons.add("space_limit")
                                session.outcome = "limited"
                    os.fsync(session.fd)
                    os.close(session.fd)
                    session.fd = None
                    self._atomic(f"recording-{session.id}.json", self._metadata(session, finalized=True))
                    with self._condition:
                        self._session = None
        except Exception as error:
            with self._condition:
                self._state = "failed"
                self._enabled = False
                self._reason = str(error) if isinstance(error, StorageRefusedError) else "storage_failed"
                self._dropped += len(self._queue)
                self._queue.clear()
        finally:
            with self._condition:
                if self._setting is not None:
                    self._setting.done.set()
                session = self._session
            if session is not None and session.fd is not None:
                with suppress(OSError):
                    os.close(session.fd)
                session.fd = None
            if self._lock_fd is not None:
                with suppress(OSError):
                    os.close(self._lock_fd)
                self._lock_fd = None
            with self._listing_lock:
                for listing in self._listings.values():
                    listing.resources.close()
                self._listings.clear()
            # Readers own duplicated roots; serialize only descriptor lifetime.
            with self._read_lock:
                if self._root is not None:
                    with suppress(OSError):
                        os.close(self._root)
                    self._root = None
            with self._condition:
                if self._state != "failed":
                    self._state = "closed"
            self._ready.set()
            self._done.set()

    def _reader_root(self) -> int | None:
        with self._read_lock:
            if self._root is None or self.snapshot()["state"] != "ready":
                return None
            fd = open_private_root(self._config.directory, self._config.mount_point, create=False)
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) != self._root_identity:
                os.close(fd)
                raise StorageRefusedError("root_changed")
            return fd

    def _audio_fd(self, root: int, metadata: dict[str, object], *, write: bool = False) -> int:
        recording_id = cast(str, metadata["id"])
        fd = open_private_file(root, f"recording-{recording_id}.wav", write=write)
        try:
            info = os.fstat(fd)
            if ([info.st_dev, info.st_ino] != metadata["audio_identity"] or info.st_size < 44 or
                    info.st_size > 44 + 12 * 3600 * 64000 or
                    (metadata["finalized"] and (
                        info.st_size != 44 + cast(int, metadata["frames"]) * 4 or
                        os.pread(fd, 44, 0) != _header(cast(int, metadata["frames"]))
                    ))):
                raise StorageRefusedError("unsafe_audio")
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _public_metadata(self, root: int, value: dict[str, object]) -> dict[str, object]:
        if value["finalized"] and value["has_audio"]:
            try:
                fd = self._audio_fd(root, value)
            except (OSError, StorageRefusedError):
                value["has_audio"] = False
                value["audio_unavailable_reason"] = "unsafe_audio"
            else:
                os.close(fd)
        value.pop("audio_identity", None)
        return value

    def recording(self, recording_id: str) -> dict[str, object] | None:
        _identifier(recording_id)
        root = None
        try:
            root = self._reader_root()
            if root is None:
                return None
            value = self._load_metadata(root, recording_id)
            return self._public_metadata(root, value)
        except (OSError, ValueError, StorageRefusedError):
            return None
        finally:
            if root is not None:
                os.close(root)

    def list_recordings(self, *, cursor: str | None = None, limit: int = 25) -> dict[str, object]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("invalid page size")
        if cursor is not None:
            _identifier(cursor)
        root = None
        listing: _Listing | None = None
        retained = False
        try:
            root = self._reader_root()
            if root is None:
                return {"items": [], "next_cursor": None, "unavailable": True}
            self._expire_listings()
            with self._listing_lock:
                if cursor is None:
                    if len(self._listings) >= _DISCOVERY_CLIENTS:
                        return {"items": [], "next_cursor": None, "unavailable": True,
                                "coverage": "reader_capacity"}
                    resources = ExitStack()
                    try:
                        entries = resources.enter_context(os.scandir(root))
                        listing = _Listing(iter(entries), resources, time.monotonic() + _DISCOVERY_TTL_SECONDS)
                    except BaseException:
                        resources.close()
                        raise
                else:
                    listing = self._listings.pop(cursor, None)
                    if listing is None:
                        raise ValueError("expired or invalid recording cursor")
                items: list[dict[str, object]] = []
                scanned = 0
                exhausted = False
                while scanned < _DISCOVERY_LIMIT and len(items) < limit:
                    try:
                        entry = next(listing.entries)
                    except StopIteration:
                        exhausted = True
                        break
                    scanned += 1
                    match = _META.fullmatch(entry.name)
                    if match is None:
                        continue
                    try:
                        value = self._load_metadata(root, match[1])
                    except FileNotFoundError:
                        continue
                    items.append(self._public_metadata(root, value))
                token = None
                if not exhausted:
                    token = uuid.uuid4().hex
                    listing.expires = time.monotonic() + _DISCOVERY_TTL_SECONDS
                    self._listings[token] = listing
                    retained = True
                return {"items": items, "next_cursor": token, "unavailable": False,
                        "coverage": "partial" if token else "available_history",
                        "scanned_entries": scanned, "order": "directory_continuation",
                        "navigation": "continuation", "cursor_expires_seconds": _DISCOVERY_TTL_SECONDS}
        except (OSError, StorageRefusedError):
            return {"items": [], "next_cursor": None, "unavailable": True}
        finally:
            if listing is not None and not retained:
                listing.resources.close()
            if root is not None:
                os.close(root)

    def open_audio(self, recording_id: str) -> AudioAsset | None:
        _identifier(recording_id)
        root = None
        try:
            root = self._reader_root()
            if root is None:
                return None
            value = self._load_metadata(root, recording_id)
            if not value["finalized"] or not value["has_audio"]:
                return None
            fd = self._audio_fd(root, value)
            return AudioAsset(fd, os.fstat(fd).st_size, f"conversation-{recording_id}.wav")
        except (OSError, ValueError, StorageRefusedError):
            return None
        finally:
            if root is not None:
                os.close(root)
