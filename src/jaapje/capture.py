"""Bounded thread-to-asyncio capture delivery."""

from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace

from .domain import AudioChunk, CapturePublishResult, PCMFormat

CAPTURE_BRIDGE_CAPACITY = 8


class CaptureBridgeClosed(RuntimeError):  # noqa: N818 -- verbatim name from aec-jaapje's capture.py
    """Raised after a closed bridge has delivered every pending frame."""


@dataclass(frozen=True)
class CaptureReservation:
    """Ordering metadata reserved at callback entry, before conversion."""

    sequence: int
    captured_at_ns: int


@dataclass(frozen=True)
class CapturedAudio:
    """One delivered capture chunk plus callback-time playback state."""

    chunk: AudioChunk
    playback_active: bool
    cue_overlap: bool = False


@dataclass(frozen=True)
class CaptureBridgeSnapshot:
    capacity: int
    queued_chunks: int
    high_water_chunks: int
    published_chunks: int
    dropped_chunks: int
    wake_outstanding: bool
    closed: bool


@dataclass(frozen=True)
class _PendingCapture:
    chunk: AudioChunk
    playback_active: bool
    cue_overlap: bool


class CaptureBridge:
    """An eight-frame ring with one event-loop notification per pending epoch."""

    def __init__(
        self,
        *,
        schedule: Callable[[Callable[[], None]], None],
        clock_ns: Callable[[], int] = time.monotonic_ns,
        capacity: int = CAPTURE_BRIDGE_CAPACITY,
    ) -> None:
        if capacity <= 0:
            raise ValueError("capture bridge capacity must be positive")
        self._schedule = schedule
        self._clock_ns = clock_ns
        self._capacity = capacity
        self._pending: deque[_PendingCapture] = deque()
        self._next_sequence = 0
        self._last_delivered_sequence = -1
        self._high_water = 0
        self._published = 0
        self._dropped = 0
        self._wake_outstanding = False
        self._wake_scheduled = False
        self._closed = False
        self._event = asyncio.Event()
        self._lock = threading.Lock()

    def reserve(self) -> CaptureReservation:
        """Reserve sequence and timestamp immediately on callback entry."""
        captured_at_ns = self._clock_ns()
        with self._lock:
            sequence = self._next_sequence
            self._next_sequence += 1
        return CaptureReservation(sequence=sequence, captured_at_ns=captured_at_ns)

    def publish(
        self,
        *,
        data: bytes,
        format: PCMFormat,
        reservation: CaptureReservation,
        playback_active: bool,
        cue_overlap: bool = False,
    ) -> CapturePublishResult:
        """Publish converted capture PCM, retaining the newest eight chunks."""
        chunk = AudioChunk(
            data=data,
            format=format,
            captured_at_ns=reservation.captured_at_ns,
            sequence=reservation.sequence,
        )
        should_schedule = False
        with self._lock:
            if self._closed:
                raise CaptureBridgeClosed("capture bridge is closed")
            dropped = 0
            if len(self._pending) == self._capacity:
                self._pending.popleft()
                self._dropped += 1
                dropped = 1
            self._pending.append(
                _PendingCapture(chunk=chunk, playback_active=playback_active, cue_overlap=cue_overlap)
            )
            self._published += 1
            self._high_water = max(self._high_water, len(self._pending))
            if not self._wake_outstanding:
                self._wake_outstanding = True
                if not self._wake_scheduled and not self._event.is_set():
                    self._wake_scheduled = True
                    should_schedule = True
            queued = len(self._pending)
        if should_schedule:
            self._schedule(self._wake_loop)
        return CapturePublishResult(
            sequence=reservation.sequence,
            dropped_before=dropped,
            queued_chunks=queued,
        )

    def _wake_loop(self) -> None:
        with self._lock:
            self._event.set()
            self._wake_scheduled = False

    async def receive(self) -> CapturedAudio:
        """Receive the oldest retained chunk and expose any preceding gap."""
        while True:
            with self._lock:
                if self._pending:
                    pending = self._pending.popleft()
                    gap = max(
                        0,
                        pending.chunk.sequence - self._last_delivered_sequence - 1,
                    )
                    self._last_delivered_sequence = pending.chunk.sequence
                    if not self._pending:
                        self._wake_outstanding = False
                        self._event.clear()
                    return CapturedAudio(
                        chunk=replace(pending.chunk, dropped_before=gap),
                        playback_active=pending.playback_active,
                        cue_overlap=pending.cue_overlap,
                    )
                if self._closed:
                    self._wake_outstanding = False
                    self._event.clear()
                    raise CaptureBridgeClosed("capture bridge is closed")
                self._wake_outstanding = False
                self._event.clear()
            await self._event.wait()

    def clear(self) -> int:
        """Discard pending capture intentionally and reset delivery-gap tracking."""
        with self._lock:
            count = len(self._pending)
            if self._pending:
                self._last_delivered_sequence = self._pending[-1].chunk.sequence
            else:
                self._last_delivered_sequence = self._next_sequence - 1
            self._pending.clear()
            self._wake_outstanding = False
            self._event.clear()
            return count

    def close(self) -> None:
        """Stop publishing, wake a waiter, and retain pending frames for draining."""
        should_schedule = False
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if not self._wake_outstanding:
                self._wake_outstanding = True
                if not self._wake_scheduled and not self._event.is_set():
                    self._wake_scheduled = True
                    should_schedule = True
        if should_schedule:
            self._schedule(self._wake_loop)

    def snapshot(self) -> CaptureBridgeSnapshot:
        with self._lock:
            return CaptureBridgeSnapshot(
                capacity=self._capacity,
                queued_chunks=len(self._pending),
                high_water_chunks=self._high_water,
                published_chunks=self._published,
                dropped_chunks=self._dropped,
                wake_outstanding=self._wake_outstanding,
                closed=self._closed,
            )
