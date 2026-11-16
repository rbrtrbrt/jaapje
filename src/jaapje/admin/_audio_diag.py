"""Explicit, bounded audio diagnostics for the two output routes (#92).

``AudioDiagnostics`` lives on the event loop. It renders an app-owned test
signal: a 440 Hz sine at ``TONE_LEVEL_DBFS`` (-20 dBFS peak) for
``TONE_SECONDS`` (2 s) with 20 ms fades, 16 kHz mono on the speech route
(Channel 1, XVF3800) and 44.1 kHz stereo on the hi-fi route (Channel 2,
PCM2704), 16-bit little-endian. Nothing here touches PyAudio; the injected
callables do:

- ``routes()`` reports each route's configured device identity and
  availability. An unavailable route refuses the test; there is never a
  fallback to the other route.
- ``conversation_active()`` is true while a wake activation/Live conversation
  owns the speech path (model speech, cues); a test is then ``busy``.
- ``pause_content()`` checkpoints and pauses host content through the host's
  normal arbitration (focus and position are kept; nothing resumes later).
- ``play_tone(route, pcm, fmt)`` renders the PCM on exactly that route,
  outside the model queue, cue and convergence paths, and returns a
  ``ToneReport`` from the output's own evidence (frames the output callback
  actually consumed). Cancelling it must silence the route before returning.

At most one test runs at a time (single flight); a test starts only from
``start_test`` (a confirmed POST), never from ``status``. Every stage rechecks
a generation fence, so a stop or a newer test makes a late pause/render
completion inert. No loop, retry or restart after output recovery: a test
ends as ``completed``, ``stopped``, ``failed`` or ``uncertain`` and stays so
until the next explicit test. The watchdog bounds a hung output at
``TONE_SECONDS + WATCHDOG_MARGIN_SECONDS``.
"""

import asyncio
import contextlib
import math
import struct
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Literal

type Route = Literal["speech", "hifi"]
ROUTES: tuple[Route, ...] = ("speech", "hifi")
ROUTE_LABELS: dict[Route, str] = {
    "speech": "Kanaal 1: XVF3800 (spraak)",
    "hifi": "Kanaal 2: PCM2704 (hi-fi)",
}
TONE_SECONDS = 2.0
TONE_FREQUENCY_HZ = 440.0
TONE_LEVEL_DBFS = -20.0
FADE_SECONDS = 0.02
WATCHDOG_MARGIN_SECONDS = 3.0
"""Beyond the tone length, how long a render may take before it is abandoned."""
PAUSE_TIMEOUT_SECONDS = 2.0


@dataclass(frozen=True)
class ToneFormat:
    sample_rate: int
    channels: int
    sample_width: int = 2


FORMATS: dict[Route, ToneFormat] = {
    "speech": ToneFormat(16_000, 1),
    "hifi": ToneFormat(44_100, 2),
}


@dataclass(frozen=True)
class RouteInfo:
    route: Route
    device: str | None
    """The configured output identity (device name/index), None if unconfigured."""
    available: bool
    reason: str | None = None
    """Short sanitized category when unavailable."""


@dataclass(frozen=True)
class ToneReport:
    outcome: Literal["completed", "stopped", "failed"]
    rendered_frames: int
    """Frames the output callback actually consumed for this signal."""
    reason: str | None = None


type StartResult = Literal["accepted", "busy", "unavailable"]
type DiagnosticState = Literal[
    "idle", "accepted", "rendering", "completed", "stopped", "failed", "uncertain"
]


@dataclass(frozen=True)
class DiagnosticStatus:
    state: DiagnosticState
    test_id: int
    route: Route | None
    rendered_seconds: float | None
    """From ``ToneReport.rendered_frames``; None before rendering reported."""
    reason: str | None
    started_monotonic: float | None
    ended_monotonic: float | None


def tone(route: Route) -> bytes:
    """The fixed diagnostic signal for ``route`` as interleaved PCM16 LE."""
    fmt = FORMATS[route]
    frames = int(TONE_SECONDS * fmt.sample_rate)
    fade = int(FADE_SECONDS * fmt.sample_rate)
    amplitude = 32767 * 10 ** (TONE_LEVEL_DBFS / 20)
    step = 2 * math.pi * TONE_FREQUENCY_HZ / fmt.sample_rate
    samples: list[int] = []
    for index in range(frames):
        gain = min(1.0, index / fade, (frames - 1 - index) / fade)
        value = round(amplitude * gain * math.sin(step * index))
        samples.extend((value,) * fmt.channels)
    return struct.pack(f"<{len(samples)}h", *samples)


class AudioDiagnostics:
    """Single-flight diagnostic tone controller; every method runs on the event loop."""

    def __init__(
        self,
        *,
        routes: Callable[[], Sequence[RouteInfo]],
        conversation_active: Callable[[], bool],
        pause_content: Callable[[], Awaitable[None]],
        play_tone: Callable[[Route, bytes, ToneFormat], Awaitable[ToneReport]],
        activation_lock: asyncio.Lock | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._routes = routes
        self._conversation_active = conversation_active
        self._pause_content = pause_content
        self._play_tone = play_tone
        self._monotonic = monotonic
        self._activation_lock = activation_lock if activation_lock is not None else asyncio.Lock()
        self._tones = {route: tone(route) for route in ROUTES}
        self._task: asyncio.Task[None] | None = None
        self._stop_task: asyncio.Task[None] | None = None
        self._status = DiagnosticStatus("idle", 0, None, None, None, None, None)
        self._closed = False

    def routes(self) -> tuple[RouteInfo, ...]:
        """Exactly one entry per route; a missing entry is reported unavailable."""
        reported = {info.route: info for info in self._routes()}
        return tuple(
            reported.get(route, RouteInfo(route, None, False, "not_configured"))
            for route in ROUTES
        )

    def status(self) -> DiagnosticStatus:
        return self._status

    def start_test(self, route: Route) -> StartResult:
        if route not in ROUTES or self._closed:
            return "unavailable"
        if self._task is not None and not self._task.done():
            return "busy"
        info = next(info for info in self.routes() if info.route == route)
        if not info.available:
            return "unavailable"
        if self._conversation_active():
            return "busy"
        self._stop_task = None
        test_id = self._status.test_id + 1
        self._status = DiagnosticStatus(
            "accepted", test_id, route, None, None, self._monotonic(), None
        )
        self._task = asyncio.get_running_loop().create_task(
            self._run(test_id, route), name=f"audio-diagnostic-{test_id}"
        )
        return "accepted"

    async def stop(self) -> DiagnosticStatus:
        """Request cancellation once; caller cancellation never interrupts output cleanup."""
        task = self._task
        if task is not None and not task.done() and self._stop_task is None:
            # Cancel synchronously, including before the render task's first turn.
            task.cancel()
            self._stop_task = asyncio.create_task(
                self._wait_stopped(task, self._status.test_id), name="audio-diagnostic-stop"
            )
        if self._stop_task is not None:
            await asyncio.shield(self._stop_task)
        return self._status

    async def _wait_stopped(self, task: asyncio.Task[None], test_id: int) -> None:
        with contextlib.suppress(asyncio.CancelledError):
            await task
        # Cancellation before the task's first turn never enters _run.
        if self._current(test_id) and self._status.state == "accepted":
            self._finish(test_id, "stopped", reason="stopped_by_administrator")

    async def close(self) -> None:
        self._closed = True
        await self.stop()

    def _current(self, test_id: int) -> bool:
        return self._status.test_id == test_id

    def _finish(
        self,
        test_id: int,
        state: DiagnosticState,
        *,
        rendered: float | None = None,
        reason: str | None = None,
    ) -> None:
        if not self._current(test_id):
            return
        status = self._status
        self._status = DiagnosticStatus(
            state,
            test_id,
            status.route,
            rendered if rendered is not None else status.rendered_seconds,
            reason,
            status.started_monotonic,
            self._monotonic(),
        )

    async def _run(self, test_id: int, route: Route) -> None:
        try:
            async with self._activation_lock:
                # Admission may have raced with a wake activation owning the lock.
                if not self._current(test_id) or self._conversation_active():
                    self._finish(test_id, "failed", reason="conversation_started")
                    return
                # Keep the lease through pause, render and cancellation cleanup.
                await self._render(test_id, route)
        except asyncio.CancelledError:
            if self._status.state != "stopped":
                self._finish(test_id, "stopped", reason="stopped_by_administrator")
            raise

    async def _render(self, test_id: int, route: Route) -> None:
        fmt = FORMATS[route]
        expected = int(TONE_SECONDS * fmt.sample_rate)
        try:
            try:
                await asyncio.wait_for(self._pause_content(), PAUSE_TIMEOUT_SECONDS)
            except TimeoutError:
                self._finish(test_id, "failed", reason="pause_timeout")
                return
            except Exception:
                self._finish(test_id, "failed", reason="pause_failed")
                return
            if not self._current(test_id) or self._conversation_active():
                self._finish(test_id, "failed", reason="conversation_started")
                return
            self._status = DiagnosticStatus(
                "rendering",
                test_id,
                route,
                None,
                None,
                self._status.started_monotonic,
                None,
            )
            try:
                report = await asyncio.wait_for(
                    self._play_tone(route, self._tones[route], fmt),
                    TONE_SECONDS + WATCHDOG_MARGIN_SECONDS,
                )
            except TimeoutError:
                # The output did not return in time: what was audible is unknown.
                self._finish(test_id, "uncertain", reason="output_timeout")
                return
            except Exception as exc:
                self._finish(test_id, "failed", reason=f"output_error:{type(exc).__name__}")
                return
            rendered = report.rendered_frames / fmt.sample_rate
            match report.outcome:
                case "completed" if report.rendered_frames >= expected:
                    self._finish(test_id, "completed", rendered=rendered)
                case "completed":
                    self._finish(
                        test_id, "uncertain", rendered=rendered, reason="incomplete_render"
                    )
                case "stopped":
                    self._finish(test_id, "stopped", rendered=rendered, reason=report.reason)
                case "failed":
                    self._finish(
                        test_id, "failed", rendered=rendered, reason=report.reason or "output"
                    )
        except asyncio.CancelledError:
            self._finish(test_id, "stopped", reason="stopped_by_administrator")
            raise
