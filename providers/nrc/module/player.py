"""Interruptible, local-only article playback through the existing audio HAL.

Controls run on the owning asyncio loop. Positions are source seconds estimated
from submitted PCM minus HAL-queued PCM; they do not claim DAC/acoustic timing.
The HAL remains runtime-owned and is never closed by this module.
"""

from __future__ import annotations

import asyncio
import math
import shutil
from collections.abc import Callable, Coroutine
from contextlib import suppress
from pathlib import Path
from typing import Any

from .contracts import Json, NRCError

_CHUNK_SECONDS = 0.04
_MAX_QUEUE_SECONDS = 0.08
_POLL_SECONDS = 0.01
_PROGRESS_SECONDS = 0.5
_OUTPUT_STALL_SECONDS = 3.0


def _number(value: object, name: str, minimum: float, maximum: float) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not minimum <= value <= maximum
    ):
        raise NRCError("nrc.argument", f"Invalid playback {name}.")
    return float(value)


def _output_error() -> NRCError:
    return NRCError("nrc.playback", "Audio output is unavailable.", reason="output_unavailable")


class Player:
    """Decode one immutable local artifact, with at most 80 ms queued in HAL.

    A simulated sink may implement the same ``enqueue_local_audio``, ``clear_playback``,
    ``finish_turn`` and ``health_snapshot`` methods as AudioHAL. Queue telemetry
    is required: an unobservable sink cannot prove bounded output or drained EOF.
    """

    def __init__(
        self,
        hal: Any | None,
        *,
        on_end: Callable[[], None] | None = None,
        on_progress: Callable[[float], None] | None = None,
    ) -> None:
        self._hal = hal
        self.on_end = on_end
        self.on_progress = on_progress
        self._state = "idle"
        self._artifact: Json | None = None
        self._path: Path | None = None
        self._duration: float | None = None
        self._base = 0.0
        self._last_position = 0.0
        self._submitted = 0.0
        self._speed = 1.0
        self._volume = 1.0
        self._rate = 16_000
        self._generation = 0
        self._decoder: asyncio.Task[None] | None = None
        self._progress: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._process: asyncio.subprocess.Process | None = None
        self._error: NRCError | None = None
        self._closed = False

    @property
    def hal(self) -> Any | None:
        """Return the runtime-owned output sink for coordinated audio handoff."""
        return self._hal

    @property
    def is_playing(self) -> bool:
        return self._state == "playing"

    def start(
        self,
        artifact: Json,
        *,
        seconds: float = 0,
        speed: float = 1,
        volume: float = 1,
    ) -> None:
        """Start a complete local MP3/WAV, never a URL or partial download."""
        new_speed = _number(speed, "speed", 0.5, 2.0)
        new_volume = _number(volume, "volume", 0.0, 1.0)
        position = _number(seconds, "position", 0.0, math.inf)
        self._require_output()
        duration = artifact.get("duration_seconds")
        raw_path = artifact.get("path")
        if (
            artifact.get("complete") is not True
            or not isinstance(raw_path, (str, Path))
            or isinstance(duration, bool)
            or not isinstance(duration, (int, float))
            or not math.isfinite(duration)
            or duration <= 0
        ):
            raise NRCError(
                "nrc.storage",
                "A complete validated audio artifact is required.",
                reason="invalid_artifact",
            )
        try:
            path = Path(raw_path).resolve(strict=True)
            if not path.is_file() or path.stat().st_size == 0:
                raise OSError("Not a nonempty local file")
        except OSError, ValueError:
            raise NRCError(
                "nrc.storage",
                "The local audio artifact cannot be read.",
                reason="invalid_artifact",
            ) from None
        self._cancel()
        self._artifact = artifact.copy()
        self._path = path
        self._duration = float(duration)
        self._base = min(position, self._duration)
        self._last_position = self._base
        self._submitted = 0.0
        self._speed = new_speed
        self._volume = new_volume
        self._error = None
        self._launch()

    def pause(self) -> float:
        return self._halt("paused")

    def stop(self) -> float:
        return self._halt("stopped")

    def resume(self) -> None:
        if self.is_playing or self._artifact is None:
            return
        self._require_output()
        self._cancel()
        self._error = None
        self._launch()

    def seek(self, seconds: float) -> float:
        position = _number(seconds, "position", -math.inf, math.inf)
        if self._artifact is None or self._duration is None:
            raise NRCError("nrc.argument", "No current playback artifact.")
        position = min(self._duration, max(0.0, position))
        playing = self.is_playing
        self._cancel()
        self._base = position
        self._last_position = position
        self._submitted = 0.0
        self._error = None
        if playing:
            self._launch()
        elif self._state in {"ended", "error"}:
            self._state = "paused"
        return position

    def settings(self, *, speed: float | None = None, volume: float | None = None) -> None:
        new_speed = self._speed if speed is None else _number(speed, "speed", 0.5, 2.0)
        new_volume = self._volume if volume is None else _number(volume, "volume", 0.0, 1.0)
        if new_speed == self._speed and new_volume == self._volume:
            return
        playing = self.is_playing
        if playing:
            self._halt("paused")
        self._speed = new_speed
        self._volume = new_volume
        if playing:
            self._launch()

    def snapshot(self) -> Json:
        queued = 0.0
        if self.is_playing:
            try:
                queued = self._queued_seconds()
            except NRCError as error:
                self._fail(error)
        position = self._position(queued)
        remaining = max(0.0, self._duration - position) if self._duration is not None else None
        result: Json = {
            "state": self._state,
            "is_playing": self.is_playing,
            "artifact_id": self._artifact.get("artifact_id") if self._artifact else None,
            "seconds": position,
            "duration_seconds": self._duration,
            "remaining_source_seconds": remaining,
            "remaining_wall_seconds": remaining / self._speed if remaining is not None else None,
            "speed": self._speed,
            "volume": self._volume,
            "position_accuracy": "approximate_output",
            "queued_seconds": queued,
        }
        if self._error is not None:
            result.update(self._error.envelope())
        return result

    async def close(self) -> None:
        try:
            if not self._closed:
                self._halt("closed")
        finally:
            self._closed = True
            pending = tuple(self._tasks)
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    def _require_output(self) -> None:
        if self._closed or self._hal is None:
            raise _output_error()
        for method in ("enqueue_local_audio", "clear_playback", "finish_turn", "health_snapshot"):
            if not callable(getattr(self._hal, method, None)):
                raise _output_error()
        self._queued_seconds()
        config = getattr(self._hal, "config", None)
        rate = getattr(config, "playback_hardware_rate", 16_000)
        if (
            not isinstance(rate, int)
            or isinstance(rate, bool)
            or not 1 <= rate <= 384_000
            or getattr(config, "channels", 1) != 1
            or getattr(config, "sample_width", 2) != 2
        ):
            raise _output_error()
        self._rate = rate
        if shutil.which("ffmpeg") is None:
            raise NRCError(
                "nrc.playback", "The local audio decoder is unavailable.", reason="decode_failed"
            )
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            raise _output_error() from None

    def _queued_seconds(self) -> float:
        if self._hal is None:
            raise _output_error()
        try:
            health: Json = self._hal.health_snapshot()
            queued: object = health.get("playback_queue_ms")
            if health.get("playback_stream") == "failed":
                raise _output_error()
            if (
                isinstance(queued, bool)
                or not isinstance(queued, (int, float))
                or not math.isfinite(queued)
                or queued < 0
            ):
                raise _output_error()
            return queued / 1000.0
        except NRCError:
            raise
        except Exception:
            raise _output_error() from None

    def _position(self, queued: float) -> float:
        position = self._base + max(0.0, self._submitted - queued) * self._speed
        self._last_position = (
            min(position, self._duration) if self._duration is not None else position
        )
        return self._last_position

    def _halt(self, state: str) -> float:
        position = self._last_position
        if self.is_playing:
            with suppress(NRCError):
                position = self._position(self._queued_seconds())
        self._state = state if self._artifact is not None or state == "closed" else "idle"
        self._base = position
        self._submitted = 0.0
        self._cancel()
        return position

    def _cancel(self) -> None:
        self._generation += 1
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        for task in (self._decoder, self._progress):
            if (
                task is not None
                and task is not current
                and not task.done()
                and not task.cancelling()
            ):
                task.cancel()
        process = self._process
        if process is not None and process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
        if self._hal is not None:
            try:
                self._hal.clear_playback()
            except Exception:
                self._state = "error"
                self._error = _output_error()
                raise self._error from None

    def _track(self, coroutine: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task: asyncio.Task[None] = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _launch(self) -> None:
        previous = self._decoder
        self._state = "playing"
        generation = self._generation
        self._decoder = self._track(self._run(generation, previous))
        self._progress = self._track(self._report(generation))

    def _active(self, generation: int) -> bool:
        return self.is_playing and generation == self._generation

    def _notify(self, callback: Callable[[], None]) -> None:
        try:
            callback()
        except Exception as error:
            asyncio.get_running_loop().call_exception_handler(
                {"message": "NRC playback callback failed", "exception": error}
            )

    async def _report(self, generation: int) -> None:
        while self._active(generation):
            await asyncio.sleep(_PROGRESS_SECONDS)
            if self._active(generation) and self.on_progress is not None:
                position = self.snapshot()["seconds"]
                callback = self.on_progress
                self._notify(lambda value=position, handler=callback: handler(value))

    def _fail(self, error: NRCError) -> None:
        position = self._last_position
        with suppress(NRCError):
            position = self._position(self._queued_seconds())
        self._state = "error"
        self._base = position
        self._submitted = 0.0
        self._error = error
        with suppress(NRCError):
            self._cancel()
        if self.on_progress is not None:
            self._notify(lambda: self.on_progress(position) if self.on_progress else None)

    async def _capacity(self, generation: int, needed: float) -> None:
        loop = asyncio.get_running_loop()
        last_queue = self._queued_seconds()
        last_change = loop.time()
        while self._active(generation):
            queued = self._queued_seconds()
            self._position(queued)
            if queued + needed <= _MAX_QUEUE_SECONDS + 0.000_001:
                return
            if queued < last_queue:
                last_change = loop.time()
            elif loop.time() - last_change >= _OUTPUT_STALL_SECONDS:
                raise _output_error()
            last_queue = queued
            await asyncio.sleep(_POLL_SECONDS)

    async def _run(self, generation: int, previous: asyncio.Task[None] | None) -> None:
        process: asyncio.subprocess.Process | None = None
        try:
            if previous is not None:
                with suppress(asyncio.CancelledError):
                    await asyncio.shield(previous)
            if not self._active(generation) or self._path is None:
                return
            if self._hal is None:
                raise _output_error()
            chunk_bytes = max(1, round(self._rate * _CHUNK_SECONDS)) * 2
            process = await asyncio.create_subprocess_exec(
                "ffmpeg",
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-xerror",
                "-protocol_whitelist",
                "file,pipe",
                "-format_whitelist",
                "mp3,wav",
                "-ss",
                str(self._base),
                "-i",
                str(self._path),
                "-map",
                "0:a:0",
                "-vn",
                "-sn",
                "-dn",
                "-af",
                f"atempo={self._speed},volume={self._volume}",
                "-ac",
                "1",
                "-ar",
                str(self._rate),
                "-f",
                "s16le",
                "pipe:1",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=chunk_bytes * 2,
            )
            if not self._active(generation):
                return
            self._process = process
            reader = process.stdout
            if reader is None:
                raise NRCError("nrc.playback", "Audio decoding failed.", reason="decode_failed")
            while self._active(generation):
                try:
                    pcm = await reader.readexactly(chunk_bytes)
                except asyncio.IncompleteReadError as error:
                    pcm = error.partial
                if not self._active(generation):
                    return
                if not pcm:
                    break
                if len(pcm) % 2:
                    raise NRCError("nrc.playback", "Audio decoding failed.", reason="decode_failed")
                seconds = len(pcm) / (self._rate * 2)
                await self._capacity(generation, seconds)
                if not self._active(generation):
                    return
                try:
                    self._hal.enqueue_local_audio(pcm, self._rate)
                except Exception:
                    raise _output_error() from None
                self._submitted += seconds
            if not self._active(generation):
                return
            if await process.wait() != 0:
                raise NRCError("nrc.playback", "Audio decoding failed.", reason="decode_failed")
            if not self._active(generation):
                return
            try:
                self._hal.finish_turn()
            except Exception:
                raise _output_error() from None
            await self._capacity(generation, _MAX_QUEUE_SECONDS)
            if not self._active(generation):
                return
            self._base = self._position(0.0)
            self._submitted = 0.0
            self._state = "ended"
            if self.on_progress is not None:
                self._notify(lambda: self.on_progress(self._base) if self.on_progress else None)
            if (
                generation == self._generation
                and self._state == "ended"
                and self.on_end is not None
            ):
                self._notify(self.on_end)
        except asyncio.CancelledError:
            raise
        except NRCError as error:
            if self._active(generation):
                self._fail(error)
        except Exception:
            if self._active(generation):
                self._fail(
                    NRCError("nrc.playback", "Audio decoding failed.", reason="decode_failed")
                )
        finally:
            if process is not None:
                if process.returncode is None:
                    with suppress(ProcessLookupError):
                        process.kill()
                with suppress(OSError, asyncio.TimeoutError):
                    async with asyncio.timeout(1.0):
                        # A killed child may still have a paused stdout transport.
                        # Drain only its bounded pipe before reaping, not an article.
                        if process.stdout is not None:
                            while await process.stdout.read(8192):
                                pass
                        await process.wait()
                if self._process is process:
                    self._process = None
