"""Audible listening cues: rising when the microphone opens, falling when it closes."""

from __future__ import annotations

import asyncio
import math
import struct
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass

from .playback import ACOUSTIC_TAIL_SECONDS

CUE_NOTE_MS = 100
CUE_LOW_HZ = 660
CUE_HIGH_HZ = 880  # A perfect fourth above the low note.
CUE_AMPLITUDE = 8_192  # -12 dBFS peak; never a system/speaker gain change.


def _note(sample_rate: int, frequency_hz: int) -> list[int]:
    """One sine note with 10 ms attack/release ramps, so adjacent notes stay distinct."""
    frame_count = sample_rate * CUE_NOTE_MS // 1000
    ramp = max(1, sample_rate // 100)
    return [
        round(
            CUE_AMPLITUDE
            * min(1.0, index / ramp, (frame_count - 1 - index) / ramp)
            * math.sin(2.0 * math.pi * frequency_hz * index / sample_rate)
        )
        for index in range(frame_count)
    ]


def two_note_cue(sample_rate: int, first_hz: int, second_hz: int) -> bytes:
    """Mono little-endian PCM16: two consecutive notes."""
    samples = _note(sample_rate, first_hz) + _note(sample_rate, second_hz)
    if not samples:
        raise ValueError("cue must contain at least one frame")
    return struct.pack(f"<{len(samples)}h", *samples)


def opening_cue(sample_rate: int) -> bytes:
    """Rising two-note cue: the microphone is now listening."""
    return two_note_cue(sample_rate, CUE_LOW_HZ, CUE_HIGH_HZ)


def closing_cue(sample_rate: int) -> bytes:
    """Falling two-note cue: the microphone has stopped listening."""
    return two_note_cue(sample_rate, CUE_HIGH_HZ, CUE_LOW_HZ)


@dataclass(frozen=True)
class CueRender:
    """One output callback's view of the cue.

    ``data`` replaces model playback for this callback when not ``None``.
    ``discard_capture`` means this callback's input overlaps cue output.
    """

    data: bytes | None
    discard_capture: bool


_IDLE = CueRender(data=None, discard_capture=False)
_COMPLETE = CueRender(data=None, discard_capture=True)


class CuePlayer:
    """Callback-thread cue renderer with one awaiting owner per cue.

    A cue is complete when the output callback *after* the one carrying its
    final sample is entered: PortAudio has consumed that buffer. Device output
    latency remains, so a playback tail of ``ACOUSTIC_TAIL_SECONDS`` follows
    completion and is reported through ``tail_active()``.
    """

    def __init__(self, *, clock_ns: Callable[[], int] = time.monotonic_ns) -> None:
        self._clock_ns = clock_ns
        self._lock = threading.Lock()
        self._future: asyncio.Future[None] | None = None
        self._pcm = b""
        self._offset = 0
        self._opening = False
        self._tail_until_ns = 0

    @property
    def pending(self) -> bool:
        with self._lock:
            return self._future is not None

    def start(
        self, pcm: bytes, loop: asyncio.AbstractEventLoop, *, opening: bool
    ) -> asyncio.Future[None]:
        """Arm one cue. Its future resolves on the loop once the cue completes."""
        if not pcm:
            raise ValueError("cue PCM must not be empty")
        with self._lock:
            if self._future is not None:
                raise RuntimeError("a cue is already pending")
            future: asyncio.Future[None] = loop.create_future()
            self._future = future
            self._pcm = pcm
            self._offset = 0
            self._opening = opening
            return future

    def render(self, byte_count: int, on_complete: Callable[[bool], None]) -> CueRender:
        """Render one output callback request; call ``on_complete(opening)`` once.

        ``on_complete`` runs under the cue lock, so a concurrent input callback
        observes either a pending cue or the completed handoff.
        """
        with self._lock:
            future = self._future
            if future is None:
                return _IDLE
            if self._offset < len(self._pcm):
                end = min(self._offset + byte_count, len(self._pcm))
                data = self._pcm[self._offset : end]
                self._offset = end
                return CueRender(data=data + bytes(byte_count - len(data)), discard_capture=True)
            opening = self._opening
            self._reset()
            self._tail_until_ns = self._clock_ns() + round(ACOUSTIC_TAIL_SECONDS * 1_000_000_000)
            on_complete(opening)
        with suppress(RuntimeError):  # The owning loop already closed.
            future.get_loop().call_soon_threadsafe(_resolve, future)
        return _COMPLETE

    def tail_active(self) -> bool:
        """Whether cue output may still be audible after completion."""
        now = self._clock_ns()
        with self._lock:
            return now < self._tail_until_ns

    def cancel(self) -> None:
        """Owner-side cancellation on the event loop: discard state and future."""
        with self._lock:
            future = self._future
            self._reset()
        if future is not None and not future.done():
            future.cancel()

    def abort(self, error: Exception) -> None:
        """Stream-side termination from any thread: fail the owner's wait."""
        with self._lock:
            future = self._future
            self._reset()
        if future is not None:
            with suppress(RuntimeError):
                future.get_loop().call_soon_threadsafe(_fail, future, error)

    def _reset(self) -> None:
        self._future = None
        self._pcm = b""
        self._offset = 0
        self._opening = False


def _resolve(future: asyncio.Future[None]) -> None:
    if not future.done():
        future.set_result(None)


def _fail(future: asyncio.Future[None], error: Exception) -> None:
    if not future.done():
        future.set_exception(error)
