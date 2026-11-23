"""Music-only CD-format output on the AudioHAL-owned PyAudio instance.

``start(render, on_error)`` authorizes source pulls only from the device callback.
``stop()`` fences in-flight callbacks without waiting for the player's lock; a
stopped stream keeps returning silence. ``close()`` releases this stream, never
PyAudio itself. Level is linear digital attenuation, initially 50 percent.
"""

import asyncio
import logging
import sys
import threading
import time
from array import array
from collections import deque
from collections.abc import Callable, Mapping
from contextlib import suppress
from typing import Protocol

import pyaudio

Callback = Callable[[bytes | None, int, Mapping[str, float], int], tuple[bytes, int]]
logger = logging.getLogger(__name__)


class OutputUnavailable(RuntimeError):  # noqa: N818 - public output contract
    """The music output cannot continue; the message is suitable for Dutch speech."""


class _Stream(Protocol):
    def start_stream(self) -> None: ...
    def is_active(self) -> bool: ...
    def close(self) -> None: ...


class _PyAudio(Protocol):
    def get_device_count(self) -> int: ...
    def get_device_info_by_index(self, index: int, /) -> Mapping[str, object]: ...
    def open(self, *, format: int, channels: int, rate: int, output: bool,
             output_device_index: int, frames_per_buffer: int,
             stream_callback: Callback, start: bool) -> _Stream: ...


class HiFiOutput:
    """Strict stereo 44.1 kHz PCM16 output; no fallback or resampling.

    Failure notification runs on a daemon monitor, never under the state lock
    or on the PortAudio thread. A failed stream stays fenced until ``start``.
    The watchdog detects inactive streams, probe errors and callback starvation.
    """

    def __init__(
        self,
        pyaudio_instance: _PyAudio,
        device_name_fragment: str = "PCM2704",
        *,
        on_emit: Callable[[int], None] | None = None,
        on_activity: Callable[[float], None] | None = None,
    ) -> None:
        self._pa = pyaudio_instance
        self._device_name = device_name_fragment
        self._lock = threading.Lock()
        self._lifecycle = threading.Lock()
        self._stream: _Stream | None = None
        self._teardown_error: Exception | None = None
        self._token = object()
        self._active = False
        self._starting = False
        self._broken = False
        self._closed = False
        self._generation = 0
        self._level = 50
        self._on_emit = on_emit
        self._on_activity = on_activity
        self._emitted_frames = 0
        self._render: Callable[[int], bytes] | None = None
        self._on_error: Callable[[str], None] | None = None
        self._on_emitted: Callable[[int], None] | None = None
        self._last_callback = 0.0
        self._notifications: deque[tuple[Callable[[str], None], str]] = deque()
        self._wake = threading.Event()
        self._monitor = threading.Thread(target=self._watch, name="music-output", daemon=True)
        self._monitor.start()

    def start(self, render: Callable[[int], bytes], on_error: Callable[[str], None], *,
              on_emitted: Callable[[int], None] | None = None) -> None:
        """Explicitly authorize playback; unavailable output raises a Dutch error."""
        failure: OutputUnavailable | None = None
        with self._lifecycle:
            with self._lock:
                self._generation += 1
                generation = self._generation
                self._active = False
                closed = self._closed
                unsafe = self._teardown_error
                self._emitted_frames = 0
            try:
                if unsafe is not None:
                    raise unsafe
                if closed:
                    raise OutputUnavailable("De muziekuitgang is gesloten.")
                stream = self._stream
                reusable = False
                if stream is not None and not self._broken:
                    with suppress(Exception):
                        reusable = stream.is_active()
                if not reusable:
                    self._release_stream()
                    stream = self._open_stream()
                assert stream is not None
                with self._lock:
                    if generation != self._generation:
                        return  # A concurrent pause fences a pending start.
                    self._render = render
                    self._on_error = on_error
                    self._on_emitted = on_emitted
                    self._active = True
                    self._starting = True
                    self._broken = False
                    self._last_callback = time.monotonic()
                if not reusable:
                    stream.start_stream()
                with self._lock:
                    self._starting = False
            except Exception as exc:
                with self._lock:
                    self._active = False
                    self._starting = False
                    self._generation += 1
                try:
                    self._release_stream()
                except Exception as cleanup_error:
                    if cleanup_error is exc:
                        raise
                    exc.add_note("Music stream teardown also failed; restart required")
                    raise exc from cleanup_error
                failure = (
                    exc if isinstance(exc, OutputUnavailable)
                    else OutputUnavailable("De muziekuitgang is niet beschikbaar. Controleer de hifi-aansluiting.")
                )
        if failure is not None:
            self._notify(on_error, str(failure))
            raise failure

    def _open_stream(self) -> _Stream:
        index: int | None = None
        for candidate in range(self._pa.get_device_count()):
            info = self._pa.get_device_info_by_index(candidate)
            channels = info.get("maxOutputChannels", 0)
            if (
                self._device_name
                and self._device_name.casefold() in str(info.get("name", "")).casefold()
                and isinstance(channels, (int, float))
                and channels >= 2
            ):
                index = candidate
                break
        if index is None:
            raise OutputUnavailable("De stereo muziekuitgang is niet gevonden. Controleer de hifi-aansluiting.")
        token = object()

        def callback(
            data: bytes | None, frames: int, timing: Mapping[str, float], status: int
        ) -> tuple[bytes, int]:
            return self._callback(token, frames, timing, status)

        stream = self._pa.open(
            format=pyaudio.paInt16,
            channels=2,
            rate=44100,
            output=True,
            output_device_index=index,
            frames_per_buffer=1024,
            stream_callback=callback,
            start=False,
        )
        with self._lock:
            self._token = token
            self._stream = stream
        return stream

    @property
    def emitted_frames(self) -> int:
        """Source stereo frames returned to the DAC since start, including mute.

        Excludes output padding and fenced callbacks; not a DAC clock timestamp.
        """
        with self._lock:
            return self._emitted_frames

    def stop(self) -> None:
        """Fence callbacks without waiting on PortAudio or the player's lock."""
        with self._lock:
            self._active = False
            self._generation += 1

    def close(self) -> None:
        """Release only this output's stream, not the shared PyAudio owner."""
        with self._lifecycle:
            self.stop()
            with self._lock:
                self._closed = True
            self._wake.set()
            self._release_stream()
        # Never join: an error handler may be waiting on the caller's player lock.

    @property
    def teardown_failed(self) -> bool:
        with self._lock:
            return self._teardown_error is not None

    def _release_stream(self) -> None:
        with self._lock:
            stream = self._stream
            self._token = object()  # fence source pulls before attempting native release
            if self._teardown_error is not None:
                raise self._teardown_error
        if stream is None:
            return
        try:
            stream.close()
        except Exception as error:
            with self._lock:
                self._teardown_error = error
                self._broken = True
                self._active = False
                self._starting = False
            # Ownership survives failed close; no retry/replacement or shared
            # PyAudio termination can establish callback quiescence by assertion.
            raise
        with self._lock:
            if self._stream is stream:
                self._stream = None

    def set_level(self, level: int) -> None:
        """Set linear attenuation: initial 50, 0 mute, 100 unchanged source."""
        if type(level) is not int or not 0 <= level <= 100:
            raise ValueError("Het muziekniveau moet tussen 0 en 100 liggen.")
        with self._lock:
            self._level = level

    def snapshot(self) -> Mapping[str, object]:
        """Configured route presence; inspection never opens audio or selects fallback."""
        with self._lock:
            closed, emitted = self._closed, self._emitted_frames
            unsafe = self._teardown_error is not None
        matched: str | None = None
        reason: str | None = "unsafe_teardown" if unsafe else ("closed" if closed else None)
        if not closed and not unsafe:
            try:
                for index in range(self._pa.get_device_count()):
                    info = self._pa.get_device_info_by_index(index)
                    channels = info.get("maxOutputChannels", 0)
                    name = str(info.get("name", ""))
                    if self._device_name and self._device_name.casefold() in name.casefold() and isinstance(channels, (int, float)) and channels >= 2:
                        matched = name
                        break
                if matched is None:
                    reason = "device_missing"
            except Exception:
                reason = "probe_failed"
        return {"device": self._device_name, "matched_device": matched,
                "available": matched is not None and not closed, "reason": reason,
                "emitted_frames": emitted}

    async def render_diagnostic(self, pcm: bytes, *, sample_rate: int = 44100,
                                channels: int = 2, sample_width: int = 2) -> int:
        """Render <=2 seconds on this route, without music state/recency.

        The caller owns process-wide diagnostic arbitration and pauses content first.
        A diagnostic uses its pre-bounded signal unchanged, then restores music gain.
        Cancellation always fences output; a returned count is callback evidence only.
        """
        if (sample_rate, channels, sample_width) != (44100, 2, 2):
            raise ValueError("De hi-fi-test vereist stereo 44100 Hz PCM16.")
        if not pcm or len(pcm) % 4 or len(pcm) > 44100 * 4 * 2:
            raise ValueError("De hi-fi-test moet één tot twee seconden begrensde stereo-PCM bevatten.")
        with self._lock:
            previous_level = self._level
        offset = 0
        errors: list[str] = []
        def render(frames: int) -> bytes:
            nonlocal offset
            end = min(len(pcm), offset + frames * 4)
            part = pcm[offset:end]
            offset = end
            return part
        self.set_level(100)
        try:
            self.start(render, errors.append)
            with self._lock:
                generation = self._generation
            deadline = time.monotonic() + len(pcm) / (44100 * 4) + 1
            while True:
                if errors:
                    raise OutputUnavailable(errors[0])
                if self.emitted_frames >= len(pcm) // 4:
                    return self.emitted_frames
                with self._lock:
                    interrupted = generation != self._generation
                if interrupted or time.monotonic() >= deadline:
                    raise OutputUnavailable("De hi-fi-test is onderbroken.")
                await asyncio.sleep(0.005)
        finally:
            self.stop()
            self.set_level(previous_level)

    def _callback(self, token: object, frames: int, timing: Mapping[str, float], status: int) -> tuple[bytes, int]:
        with self._lock:
            if not self._active or token is not self._token:
                return bytes(frames * 4), pyaudio.paContinue
            render, level, generation = self._render, self._level, self._generation
            self._last_callback = time.monotonic()
        if status:
            self._fail(generation, "De muziekuitgang meldt een afspeelfout. De muziek is gepauzeerd.")
            return bytes(frames * 4), pyaudio.paAbort
        try:
            assert render is not None
            pcm = render(frames)  # No output lock while acquiring the player's lock.
            if len(pcm) % 4 or len(pcm) > frames * 4:
                raise ValueError("invalid stereo PCM frame count")
            source_frames = len(pcm) // 4
            if level == 0:
                pcm = bytes(len(pcm))
            elif level != 100 and pcm:
                samples: array[int] = array("h")
                samples.frombytes(pcm)
                if sys.byteorder != "little":
                    samples.byteswap()
                for index, sample in enumerate(samples):
                    samples[index] = int(sample * level / 100)
                if sys.byteorder != "little":
                    samples.byteswap()
                pcm = samples.tobytes()
            nonzero_frames = (
                sum(frame != 0 for frame in memoryview(pcm).cast("I"))
                if self._on_emit is not None or self._on_activity is not None else 0
            )
        except Exception:
            self._fail(generation, "De muziek kon niet worden afgespeeld. De muziek is gepauzeerd.")
            return bytes(frames * 4), pyaudio.paAbort
        with self._lock:
            if generation != self._generation:
                return bytes(frames * 4), pyaudio.paContinue
        if nonzero_frames:
            try:
                if self._on_emit is not None:
                    self._on_emit(nonzero_frames)
                if self._on_activity is not None:
                    queued = max(0.0, timing.get("output_buffer_dac_time", 0.0) - timing.get("current_time", 0.0))
                    self._on_activity(queued + frames / 44100)
            except Exception:
                self._fail(generation, "De muziekuitgang meldt een afspeelfout. De muziek is gepauzeerd.")
                return bytes(frames * 4), pyaudio.paAbort
        with self._lock:
            if generation != self._generation:
                return bytes(frames * 4), pyaudio.paContinue
            self._emitted_frames += source_frames
            on_emitted = self._on_emitted
        if on_emitted is not None:
            try:
                on_emitted(source_frames)
            except Exception:
                self._fail(generation, "De muziekpositie kon niet worden verwerkt; de muziek is gepauzeerd.")
                return bytes(frames * 4), pyaudio.paAbort
        if len(pcm) < frames * 4:
            pcm += bytes(frames * 4 - len(pcm))
        return pcm, pyaudio.paContinue

    def _fail(self, generation: int, message: str) -> None:
        with self._lock:
            if not self._active or generation != self._generation:
                return
            self._active = False
            self._broken = True
            self._generation += 1
            if self._on_error is not None:
                self._notifications.append((self._on_error, message))
        self._wake.set()

    @staticmethod
    def _notify(handler: Callable[[str], None], message: str) -> None:
        try:
            handler(message)
        except Exception:
            logger.exception("Het melden van de muziekuitgangfout is mislukt")

    def _watch(self) -> None:
        while True:
            self._wake.wait(0.05)
            self._wake.clear()
            with self._lock:
                notifications = tuple(self._notifications)
                self._notifications.clear()
                closed = self._closed
                stream = self._stream
                active = self._active and not self._starting
                generation = self._generation
                last_callback = self._last_callback
            for handler, message in notifications:
                self._notify(handler, message)
            if closed:
                return
            if active and stream is not None:
                try:
                    healthy = stream.is_active() and time.monotonic() - last_callback < 0.5
                except Exception:
                    healthy = False
                if not healthy:
                    self._fail(generation, "De muziekuitgang is uitgevallen. De muziek is gepauzeerd.")
