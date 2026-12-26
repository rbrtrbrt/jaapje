"""Local-only capture owner and bounded, activation-scoped command retention.

The classifier has no word alignment. A wake authorizes only an explicitly
silence-delimited utterance beginning inside its two-second detector window.
Ambiguous boundaries, capture loss, inference backlog and overflow fail closed.
"""

from __future__ import annotations

import asyncio
import queue
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Protocol

from .audio import CueNotchFilter, pcm16_rms_dbfs
from .capture import CapturedAudio

DETECTOR_FRAMES = 50  # 2 s at the calibrated 640 samples / 40 ms.
COMMAND_FRAMES = 500  # 20 s, 640,000 bytes, never persisted.
QUIET_FRAMES = 10  # 400 ms for utterance boundaries, not for acknowledgement.
# A freshly reset classifier can fire on room noise alone. Require at least
# one audible frame for a repeat prompt, not the louder command boundary.
REPEAT_FLOOR_DBFS = -40.0


class Detector(Protocol):
    def process(self, pcm_frame: bytes) -> int: ...
    def reset(self) -> None: ...
    def close(self) -> None: ...


class CommandUnavailableError(RuntimeError):
    """Retained input cannot safely be uploaded; request a fresh utterance."""


@dataclass(frozen=True)
class Wake:
    generation: int
    start: int | None
    detected: int
    detected_at: float = field(default_factory=time.monotonic)


class LocalWakeListener:
    """Own capture continuously; infer on one bounded daemon worker, never callbacks."""

    def __init__(
        self,
        receive: Callable[[], Awaitable[CapturedAudio]],
        detector: Detector,
        *,
        threshold_dbfs: float,
    ) -> None:
        self._receive = receive
        self._detector = detector
        self._threshold = threshold_dbfs
        self._repeat_floor = min(threshold_dbfs, REPEAT_FLOOR_DBFS)
        self._last_audible: int | None = None
        self._frames: deque[CapturedAudio] = deque()
        self._work: queue.Queue[tuple[int, CapturedAudio] | None] = queue.Queue(maxsize=8)
        self._wake: asyncio.Queue[Wake] = asyncio.Queue(maxsize=1)
        self._changed = asyncio.Event()
        self._closed = threading.Event()
        self._active = False
        self._generation = 0
        self._quiet = 0
        self._boundary = False
        self._start: int | None = None
        self._starts: dict[int, int | None] = {}
        self._failure: str | None = None
        self._fatal: str | None = None
        self._last_sequence: int | None = None
        self._cue_filter: CueNotchFilter | None = None
        self._pump: asyncio.Task[None] | None = None
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._thread = threading.Thread(target=self._infer, name="local-wake", daemon=True)
        self._thread.start()
        self._pump = asyncio.create_task(self._capture(), name="local-capture")

    def _infer(self) -> None:
        generation = -1
        try:
            while not self._closed.is_set():
                item = self._work.get()
                if item is None:
                    return
                current, captured = item
                if current != generation:
                    self._detector.reset()
                    generation = current
                detected = self._detector.process(captured.chunk.data) >= 0
                if detected and self._loop is not None:
                    self._loop.call_soon_threadsafe(
                        self._detected, current, captured.chunk.sequence, time.monotonic()
                    )
        except Exception:
            if self._loop is not None and not self._closed.is_set():
                self._loop.call_soon_threadsafe(self._fatal_failure, "wake detector failed")
        finally:
            self._detector.close()

    def _fail(self, reason: str) -> None:
        self._failure = reason
        self._changed.set()
        if not self._active and self._wake.empty():
            self._wake.put_nowait(Wake(self._generation, None, -1))

    def _fatal_failure(self, reason: str) -> None:
        self._fatal = reason
        self._fail(reason)

    def _detected(self, generation: int, sequence: int, detected_at: float) -> None:
        if self._closed.is_set() or self._active or generation != self._generation:
            return
        # A missing entry is a noise-only window or expired inference. An
        # explicit None is audible but ambiguous and still needs guidance.
        if self._wake.empty() and sequence in self._starts:
            self._wake.put_nowait(Wake(generation, self._starts[sequence], sequence, detected_at))

    async def _capture(self) -> None:
        try:
            while True:
                captured = await self._receive()
                sequence = captured.chunk.sequence
                if self._last_sequence is not None and sequence != self._last_sequence + 1:
                    if self._active:
                        self._fail("capture gap during activation")
                    else:
                        self._boundary = False
                        self._quiet = 0
                        self._start = None
                        self._last_audible = None
                        self._generation += 1
                self._last_sequence = sequence
                if captured.cue_overlap:
                    if not self._active:
                        continue  # Do not feed the closing tail to wake inference.
                    chunk = captured.chunk
                    if self._cue_filter is None:
                        self._cue_filter = CueNotchFilter(chunk.format.sample_rate)
                    data = self._cue_filter.process(chunk.data)
                    captured = replace(captured, chunk=replace(chunk, data=data))
                else:
                    self._cue_filter = None
                level = pcm16_rms_dbfs(captured.chunk.data)
                if level >= self._repeat_floor:
                    self._last_audible = sequence
                if level >= self._threshold:
                    self._quiet = 0
                    if self._start is None and self._boundary:
                        self._start = sequence
                else:
                    self._quiet += 1
                    if self._quiet >= QUIET_FRAMES:
                        self._boundary = True
                        if not self._active:
                            self._start = None
                if not self._active and len(self._frames) >= DETECTOR_FRAMES:
                    expired = self._frames.popleft()
                    self._starts.pop(expired.chunk.sequence, None)
                if self._active and len(self._frames) >= COMMAND_FRAMES:
                    self._fail("activation retention limit exceeded")
                    continue
                self._frames.append(captured)
                if (
                    not self._active and self._last_audible is not None
                    and sequence - self._last_audible < DETECTOR_FRAMES
                ):
                    self._starts[sequence] = self._start
                self._changed.set()
                if not self._active:
                    try:
                        self._work.put_nowait((self._generation, captured))
                    except queue.Full:
                        # A discontinuous classifier window cannot authorize
                        # any preceding PCM. Re-prime after the backlog drains.
                        self._generation += 1
                        self._boundary = False
                        self._quiet = 0
                        self._start = None
                        self._last_audible = None
        except asyncio.CancelledError:
            raise
        except Exception:
            self._fatal_failure("local capture stopped")

    async def wait_wake(self) -> Wake:
        if self._fatal is not None:
            raise RuntimeError(self._fatal)
        wake = await self._wake.get()
        if self._fatal is not None:
            raise RuntimeError(self._fatal)
        return wake

    def activate(self, wake: Wake) -> None:
        self._active = True
        self._generation += 1  # fence late worker completions immediately
        self._failure = None
        start = wake.start
        if (
            wake.generation != self._generation - 1
            or start is None
            or not self._frames
            or start < self._frames[0].chunk.sequence
            or wake.detected - start >= DETECTOR_FRAMES
        ):
            self._fail("wake utterance boundary is ambiguous")
            raise CommandUnavailableError("wake utterance boundary is ambiguous")
        while self._frames and self._frames[0].chunk.sequence < start:
            self._frames.popleft()
        self._starts.clear()

    @property
    def retained_through(self) -> int:
        return self._frames[-1].chunk.sequence if self._frames else -1

    def recording_preroll(self) -> tuple[CapturedAudio, ...]:
        """Snapshot only the validated active utterance, without consuming it."""
        if not self._active:
            return ()
        self.check()
        return tuple(self._frames)

    def check(self) -> None:
        if self._fatal is not None:
            raise RuntimeError(self._fatal)
        if self._failure is not None:
            raise CommandUnavailableError(self._failure)

    async def wait_initial_quiet(self, *, timeout: float = 20.0) -> None:
        async with asyncio.timeout(timeout):
            while self._quiet < QUIET_FRAMES:
                self.check()
                self._changed.clear()
                await self._changed.wait()
        self.check()

    async def receive(self) -> CapturedAudio:
        while True:
            self.check()
            if self._frames:
                return self._frames.popleft()
            self._changed.clear()
            await self._changed.wait()

    def release(self) -> None:
        self._active = False
        self._generation += 1
        self._frames.clear()
        self._starts.clear()
        self._failure = None
        self._cue_filter = None
        self._last_audible = None
        self._start = None
        self._boundary = False
        self._quiet = 0
        while not self._wake.empty():
            self._wake.get_nowait()

    async def close(self) -> None:
        self._closed.set()
        if self._pump is not None:
            self._pump.cancel()
            await asyncio.gather(self._pump, return_exceptions=True)
        while not self._work.empty():
            self._work.get_nowait()
        self._work.put_nowait(None)
        # Never wait unboundedly for native inference. A wedged worker is daemon
        # owned, fenced, and cannot touch capture or open a new connection.
        if self._thread is not None:
            await asyncio.to_thread(self._thread.join, 1.0)
        self.release()
