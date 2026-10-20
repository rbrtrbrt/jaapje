"""Bounded playback storage and truthful physical playback activity."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

from .domain import (
    PCMFormat,
    PlaybackAppendResult,
    PlaybackFailureResult,
    PlaybackInterruptionResult,
    PlaybackRender,
    PlaybackSnapshot,
)

ACOUSTIC_TAIL_SECONDS = 0.250


class InterruptiblePCMBuffer:
    """Fixed-capacity, frame-aligned circular store for model playback PCM."""

    def __init__(
        self,
        *,
        format: PCMFormat,
        capacity_bytes: int,
        prebuffer_bytes: int = 0,
    ) -> None:
        format.validate_byte_count(capacity_bytes, "playback capacity")
        format.validate_byte_count(prebuffer_bytes, "playback prebuffer")
        if capacity_bytes <= 0:
            raise ValueError("playback capacity must be positive")
        if not 0 <= prebuffer_bytes <= capacity_bytes:
            raise ValueError("playback prebuffer must fit within capacity")
        self._format = format
        self._capacity = capacity_bytes
        self._prebuffer = prebuffer_bytes
        self._storage = bytearray(capacity_bytes)
        self._read_index = 0
        self._write_index = 0
        self._queued = 0
        self._discarded = 0
        self._producer_turn_open = False
        self._prebuffering = prebuffer_bytes > 0
        self._physical_playback_started = False
        self._starvation_pending = False
        self._lock = threading.Lock()

    def _write(self, data: bytes) -> None:
        first = min(len(data), self._capacity - self._write_index)
        self._storage[self._write_index : self._write_index + first] = data[:first]
        second = len(data) - first
        if second:
            self._storage[:second] = data[first:]
        self._write_index = (self._write_index + len(data)) % self._capacity

    def _read(self, byte_count: int) -> bytes:
        first = min(byte_count, self._capacity - self._read_index)
        if first == byte_count:
            result = bytes(self._storage[self._read_index : self._read_index + first])
        else:
            result = bytes(self._storage[self._read_index :]) + bytes(
                self._storage[: byte_count - first]
            )
        self._read_index = (self._read_index + byte_count) % self._capacity
        self._queued -= byte_count
        return result

    def _restart_prebuffer(self) -> None:
        self._prebuffering = self._prebuffer > 0

    def append(self, data: bytes) -> PlaybackAppendResult:
        """Append complete frames, retaining the newest frames on overflow."""
        self._format.validate_pcm(data)
        with self._lock:
            if not data:
                return PlaybackAppendResult(
                    format=self._format,
                    accepted_bytes=0,
                    discarded_bytes=0,
                    queued_bytes=self._queued,
                    underrun_confirmed=False,
                )

            underrun_confirmed = self._starvation_pending
            if underrun_confirmed:
                self._starvation_pending = False
                self._physical_playback_started = False
                self._restart_prebuffer()
            self._producer_turn_open = True
            discarded = max(0, self._queued + len(data) - self._capacity)
            if len(data) >= self._capacity:
                retained = data[-self._capacity :]
                self._read_index = 0
                self._write_index = 0
                self._queued = 0
            else:
                retained = data
                if discarded:
                    self._read_index = (self._read_index + discarded) % self._capacity
                    self._queued -= discarded

            self._write(retained)
            self._queued += len(retained)
            self._discarded += discarded
            if self._prebuffering and self._queued >= self._prebuffer:
                self._prebuffering = False
            return PlaybackAppendResult(
                format=self._format,
                accepted_bytes=len(retained),
                discarded_bytes=discarded,
                queued_bytes=self._queued,
                underrun_confirmed=underrun_confirmed,
            )

    def render(self, byte_count: int) -> PlaybackRender:
        """Render at most one callback request, padding unavailable audio."""
        self._format.validate_byte_count(byte_count, "playback render")
        with self._lock:
            if self._prebuffering:
                return PlaybackRender(
                    data=bytes(byte_count),
                    format=self._format,
                    emitted_model_bytes=0,
                    underrun_started=False,
                    queued_bytes=self._queued,
                )

            if self._starvation_pending:
                return PlaybackRender(
                    data=bytes(byte_count),
                    format=self._format,
                    emitted_model_bytes=0,
                    underrun_started=False,
                    queued_bytes=self._queued,
                )

            emitted = min(byte_count, self._queued)
            data = self._read(emitted) if emitted else b""
            if emitted:
                self._physical_playback_started = True
            starvation_candidate = (
                self._physical_playback_started
                and self._producer_turn_open
                and emitted < byte_count
            )
            if starvation_candidate:
                self._starvation_pending = True
            elif self._queued == 0 and not self._producer_turn_open:
                self._physical_playback_started = False
                self._restart_prebuffer()
            return PlaybackRender(
                data=data + bytes(byte_count - emitted),
                format=self._format,
                emitted_model_bytes=emitted,
                underrun_started=False,
                queued_bytes=self._queued,
            )

    def release_prebuffer(self) -> None:
        """Release a bounded local-file chunk without closing its producer turn."""
        with self._lock:
            self._prebuffering = False

    def finish_turn(self) -> None:
        """Close the producer turn and release any completed short audio."""
        with self._lock:
            self._producer_turn_open = False
            self._starvation_pending = False
            if self._queued:
                self._prebuffering = False
            else:
                self._physical_playback_started = False
                self._restart_prebuffer()

    def _clear(self) -> int:
        discarded = self._queued
        self._read_index = 0
        self._write_index = 0
        self._queued = 0
        self._producer_turn_open = False
        self._physical_playback_started = False
        self._starvation_pending = False
        self._restart_prebuffer()
        return discarded

    def interrupt(self) -> PlaybackInterruptionResult:
        """Atomically discard queued model audio and reset playback state."""
        with self._lock:
            discarded = self._clear()
            return PlaybackInterruptionResult(
                format=self._format,
                discarded_bytes=discarded,
            )

    def fail_turn(self) -> PlaybackFailureResult:
        """Abort a failed producer turn and resolve any starvation candidate."""
        with self._lock:
            underrun_confirmed = self._starvation_pending
            discarded = self._clear()
            return PlaybackFailureResult(
                format=self._format,
                discarded_bytes=discarded,
                underrun_confirmed=underrun_confirmed,
            )

    def snapshot(self) -> PlaybackSnapshot:
        """Return immutable public state without exposing ring bookkeeping."""
        with self._lock:
            return PlaybackSnapshot(
                format=self._format,
                capacity_bytes=self._capacity,
                prebuffer_bytes=self._prebuffer,
                queued_bytes=self._queued,
                discarded_bytes=self._discarded,
                producer_turn_open=self._producer_turn_open,
                prebuffering=self._prebuffering,
                physical_playback_started=self._physical_playback_started,
                starvation_pending=self._starvation_pending,
            )


class PlaybackActivity:
    """Tracks acoustic activity solely from physically emitted model bytes."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        self._active_until = 0.0
        self._lock = threading.Lock()

    def observe(self, render: PlaybackRender) -> None:
        if render.emitted_model_audio:
            deadline = self._clock() + ACOUSTIC_TAIL_SECONDS
            with self._lock:
                self._active_until = deadline

    def is_active(self) -> bool:
        now = self._clock()
        with self._lock:
            return now < self._active_until
