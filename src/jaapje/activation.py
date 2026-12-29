"""Local-only capture owner and bounded, activation-scoped command retention.

The classifier has no word alignment. A wake authorizes only an explicitly
silence-delimited utterance beginning within two seconds before detection,
independent of how much history the streaming model uses.
A current hit with an ambiguous start can authorize a fresh, prompted reply,
never the original audio. Capture loss, backlog and overflow fail closed.
"""

from __future__ import annotations

import asyncio
import queue
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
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
SOFT_COMMAND_DBFS = -36.0
REPLY_WINDOW_FRAMES = 8  # 320 ms of post-prompt pre-roll.
REPLY_ACTIVE_FRAMES = 3  # Reject isolated clicks without requiring loud speech.


class Detector(Protocol):
    def process(self, pcm_frame: bytes) -> int: ...
    def reset(self) -> None: ...
    def close(self) -> None: ...


class NoReplyError(TimeoutError):
    """The local clarification window closed without a fresh utterance."""


class CommandUnavailableError(RuntimeError):
    """Retained input cannot safely be uploaded; request a fresh utterance."""


@dataclass(frozen=True)
class Wake:
    generation: int
    start: int | None
    detected: int
    detected_at: float = field(default_factory=time.monotonic)


@dataclass(slots=True)
class _Boundary:
    """Track a silence-delimited onset independently at one speech level."""

    threshold: float
    quiet: int = 0
    start: int | None = None

    def observe(self, sequence: int, level: float) -> None:
        if level >= self.threshold:
            if self.quiet >= QUIET_FRAMES:
                self.start = sequence
            self.quiet = 0
        else:
            self.quiet += 1
            if self.quiet >= QUIET_FRAMES:
                self.start = None

    def reset(self) -> None:
        self.quiet = 0
        self.start = None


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
        self._normal = _Boundary(threshold_dbfs)
        self._soft = _Boundary(min(threshold_dbfs, SOFT_COMMAND_DBFS))
        self._command_threshold = threshold_dbfs
        self._repeat_floor = min(threshold_dbfs, REPEAT_FLOOR_DBFS)
        self._last_audible: int | None = None
        # None discards the ambiguous utterance and prompt. A positive
        # timestamp fences even queued callbacks captured before prompt drain.
        self._accept_from_ns: int | None = 0
        self._reply_hits: deque[int] | None = None
        self._frames: deque[CapturedAudio] = deque()
        self._work: queue.Queue[tuple[int, CapturedAudio] | None] = queue.Queue(maxsize=8)
        self._wake: asyncio.Queue[Wake] = asyncio.Queue(maxsize=1)
        self._changed = asyncio.Event()
        self._closed = threading.Event()
        self._active = False
        self._announcements = 0
        self._listen_from_ns = 0
        self._generation = 0
        self._quiet = 0
        self._starts: dict[int, tuple[int | None, _Boundary]] = {}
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

    @contextmanager
    def announcement(self) -> Generator[None]:
        """Keep host speech out of wake inference, including late capture deliveries."""
        if not self._active:
            self.release()  # Fence queued hits and reset streaming history.
        self._announcements += 1
        try:
            yield
        finally:
            self._listen_from_ns = time.monotonic_ns()
            self._announcements -= 1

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
            start, _ = self._starts[sequence]
            self._wake.put_nowait(Wake(generation, start, sequence, detected_at))

    def _reset_onsets(self) -> None:
        self._normal.reset()
        self._soft.reset()
        self._last_audible = None
        self._starts.clear()

    async def _capture(self) -> None:
        try:
            while True:
                captured = await self._receive()
                sequence = captured.chunk.sequence
                if self._last_sequence is not None and sequence != self._last_sequence + 1:
                    if self._active:
                        self._fail("capture gap during activation")
                    else:
                        self._reset_onsets()
                        self._generation += 1
                self._last_sequence = sequence
                if not self._active and (
                    self._announcements or captured.chunk.captured_at_ns < self._listen_from_ns
                ):
                    continue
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
                if self._accept_from_ns and captured.chunk.captured_at_ns < self._accept_from_ns:
                    continue
                level = pcm16_rms_dbfs(captured.chunk.data)
                if level >= self._repeat_floor:
                    self._last_audible = sequence
                if self._active:
                    threshold = (
                        self._command_threshold if self._accept_from_ns == 0 else self._repeat_floor
                    )
                    self._quiet = 0 if level >= threshold else self._quiet + 1
                else:
                    self._normal.observe(sequence, level)
                    self._soft.observe(sequence, level)
                if self._accept_from_ns is None:
                    self._changed.set()
                    continue
                if self._reply_hits is not None:
                    if len(self._frames) >= REPLY_WINDOW_FRAMES:
                        self._frames.popleft()
                    if level >= self._repeat_floor:
                        self._reply_hits.append(sequence)
                        if (
                            len(self._reply_hits) == REPLY_ACTIVE_FRAMES
                            and sequence - self._reply_hits[0] < REPLY_WINDOW_FRAMES
                        ):
                            self._reply_hits = None  # Retain the whole command from here.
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
                    # Prefer the normal onset over a soft one merged with music.
                    # Freeze the start at inference input, not completion time.
                    boundary = self._normal if self._normal.start is not None else self._soft
                    self._starts[sequence] = boundary.start, boundary
                self._changed.set()
                if not self._active:
                    try:
                        self._work.put_nowait((self._generation, captured))
                    except queue.Full:
                        # A discontinuous capture stream cannot authorize
                        # any preceding PCM. Re-prime after the backlog drains.
                        self._generation += 1
                        self._reset_onsets()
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

    def activate(self, wake: Wake) -> Wake:
        """Return the effective wake; a lost onset requires a fresh reply."""
        self._active = True
        self._generation += 1  # fence late worker completions immediately
        self._failure = None
        if (
            wake.generation != self._generation - 1
            or not self._frames
            or wake.detected < self._frames[0].chunk.sequence
        ):
            self._fail("wake utterance expired or capture was interrupted")
            raise CommandUnavailableError("wake utterance expired or capture was interrupted")
        _, boundary = self._starts[wake.detected]
        self._command_threshold = boundary.threshold
        self._quiet = boundary.quiet
        self._starts.clear()
        if wake.start is not None and wake.start < self._frames[0].chunk.sequence:
            wake = replace(wake, start=None)
        if wake.start is None:
            self._accept_from_ns = None
            self._frames.clear()
            self._quiet = 0
        else:
            while self._frames and self._frames[0].chunk.sequence < wake.start:
                self._frames.popleft()
        return wake

    async def bare_wake(self, wake: Wake) -> bool:
        """Wait for quiet *after detection*, not after the last loud syllable.

        The hit can lag the end of the name. Even one audible continuation
        frame (including during the cue) takes the normal Live path immediately.
        """
        def continued() -> bool:
            return self._last_audible is not None and self._last_audible > wake.detected

        await self._wait_until(
            lambda: continued() or self.retained_through >= wake.detected + QUIET_FRAMES,
            timeout=2.0,
        )
        return not continued()

    @contextmanager
    def prompt(self) -> Generator[None]:
        """Do not upload an active local question or its queued microphone echo."""
        self.check()
        self._frames.clear()
        self._accept_from_ns = None
        try:
            yield
        finally:
            self._accept_from_ns = time.monotonic_ns()
            self._quiet = 0
            self._reply_hits = deque(maxlen=REPLY_ACTIVE_FRAMES)

    @property
    def awaiting_reply(self) -> bool:
        """A transcript queued before the prompt is not a fresh answer."""
        return self._reply_hits is not None

    async def wait_for_reply(self, *, timeout: float = 6.0) -> None:
        """After prompt drain, retain only the fresh reply with short local pre-roll."""
        self.check()
        self._accept_from_ns = time.monotonic_ns()
        self._quiet = 0
        self._reply_hits = deque(maxlen=REPLY_ACTIVE_FRAMES)
        try:
            await self._wait_until(lambda: self._reply_hits is None, timeout)
        except TimeoutError:
            raise NoReplyError from None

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

    async def _wait_until(self, ready: Callable[[], bool], timeout: float) -> None:
        async with asyncio.timeout(timeout):
            while True:
                self.check()
                if ready():
                    return
                self._changed.clear()
                await self._changed.wait()

    async def wait_initial_quiet(self, *, timeout: float = 20.0) -> None:
        await self._wait_until(lambda: self._quiet >= QUIET_FRAMES, timeout)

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
        self._reset_onsets()
        self._failure = None
        self._cue_filter = None
        self._accept_from_ns = 0
        self._reply_hits = None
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
