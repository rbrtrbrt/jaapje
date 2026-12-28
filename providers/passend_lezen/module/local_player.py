"""Bounded local ffmpeg reading; only HAL render receipts advance source time.

The provider retains history/selection ownership. This adapter never networks, opens
an audio device, writes history or routes content through Gemini/model convergence.
Public controls run on the owning asyncio loop; receipts may arrive on a HAL thread.
"""
from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Mapping
from typing import Protocol

from .daisy_playback import Clip, Timeline, load_timeline
from .ports import PlayableMedia, PlayerListener


class SpeechOutput(Protocol):
    """16kHz mono PCM16. False means no bytes accepted; never drop queued audio.

    rendered(n) acknowledges only actual emitted bytes of that enqueue, including
    partial chunks. clear synchronously discards queued audio/receipts. A late
    callback is permitted: player epochs fence it. pending_bytes excludes silence.
    """
    @property
    def pending_bytes(self) -> int: ...
    @property
    def volume(self) -> float: ...
    def set_volume(self, volume: float) -> None: ...
    def enqueue(self, pcm: bytes, rendered: Callable[[int], None]) -> bool: ...
    def clear(self) -> None: ...


class LocalPlayer:
    """PlayerPort with bounded ffmpeg pipes and injected SpeechOutput.

    ``volume`` is the shared speech/reading gain. The provider synchronizes
    canonical preferences before start/restore; output applies gain once at
    emission. This player never pre-scales PCM or owns a second volume value.
    """

    def __init__(self, output: SpeechOutput, *, ffmpeg: str = "ffmpeg") -> None:
        self._output = output
        self._ffmpeg = ffmpeg
        self._listener: PlayerListener | None = None
        self._media: PlayableMedia | None = None
        self._timeline: Timeline | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._epoch = 0
        self._position = 0.0
        self._last_progress = 0.0
        self._end = 0.0
        self._speed = 1.0
        self._playing = False
        self._waiting_for_validation = False
        self._closed = False

    def bind(self, listener: PlayerListener) -> None:
        self._listener = listener

    @staticmethod
    def _settings(speed: float, volume: float) -> None:
        if not math.isfinite(speed) or not .5 <= speed <= 2:
            raise ValueError("unsupported_speed")
        if not math.isfinite(volume) or not 0 <= volume <= 1:
            raise ValueError("unsupported_volume")

    def _progress(self) -> None:
        self._last_progress = self._position
        if self._listener is not None:
            self._listener.progress(self._position)

    def _interrupt(self) -> None:
        self._epoch += 1
        self._playing = False
        self._waiting_for_validation = False
        for task in self._tasks:
            if not task.cancelling():
                task.cancel()
        self._output.clear()

    def start(self, media: PlayableMedia, *, seconds: float, speed: float, volume: float) -> None:
        self._settings(speed, volume)
        if self._closed:
            raise ValueError("player_closed")
        self._interrupt()
        self._timeline = None
        timeline = load_timeline(media)
        end = media.end_seconds if media.end_seconds is not None else media.duration_seconds
        timeline.ranges(seconds, end)
        self._media, self._timeline = media, timeline
        self._position, self._end = seconds, end
        self._speed = speed
        self._output.set_volume(volume)
        self._progress()
        self._launch()

    def _launch(self) -> None:
        if self._timeline is None or self._closed:
            raise ValueError("no_resumable_media")
        if not self._timeline.unchanged():
            self._fail("artifact_changed")
            raise ValueError("artifact_changed")
        self._playing = True
        epoch = self._epoch
        task = asyncio.create_task(self._run(epoch))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def pause(self) -> None:
        self._interrupt()
        self._progress()

    def resume(self) -> None:
        if not self._playing:
            self._launch()

    def stop(self) -> None:
        self.pause()

    def seek(self, seconds: float) -> None:
        if self._timeline is None:
            raise ValueError("no_resumable_media")
        self._timeline.ranges(seconds, self._end)
        playing = self._playing
        self._interrupt()
        self._position = seconds
        self._progress()
        if playing:
            self._launch()

    def set_speed(self, speed: float) -> None:
        self._settings(speed, self._output.volume)
        if speed != self._speed:
            playing = self._playing
            self.pause()
            self._speed = speed
            if playing:
                self._launch()

    def set_volume(self, volume: float) -> None:
        self._settings(self._speed, volume)
        self._output.set_volume(volume)

    def position(self) -> float:
        return self._position

    def is_playing(self) -> bool:
        return self._playing

    def snapshot(self) -> Mapping[str, object]:
        state = "playing" if self._playing else "paused"
        if self._waiting_for_validation:
            state = "waiting_for_validation"
        return {"state": state, "position_seconds": self._position,
                "duration_seconds": self._media.duration_seconds if self._media else None,
                "end_seconds": self._end, "speed": self._speed, "volume": self._output.volume,
                "artifact_id": self._media.artifact_id if self._media else None,
                "alignment": "source_seconds_only"}

    def _fail(self, reason: str) -> None:
        self._interrupt()
        self._progress()
        if self._listener is not None:
            self._listener.failed(reason)

    async def _decode(self, clip: Clip, epoch: int) -> None:
        filters: list[str] = []
        if self._speed != 1:
            filters.append(f"atempo={self._speed}")
        filter_args = ("-af", ",".join(filters)) if filters else ()
        process = await asyncio.create_subprocess_exec(self._ffmpeg, "-nostdin", "-v", "error",
            "-xerror", "-ss", str(clip.begin), "-t", str(clip.end - clip.begin), "-i", str(clip.path),
            "-vn", *filter_args, "-ar", "16000", "-ac", "1",
            "-f", "s16le", "pipe:1", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            limit=8192)
        assert process.stdout is not None
        speed = self._speed
        clip_end = clip.source_start + clip.end - clip.begin
        pending = 0
        decoded = 0
        loop = asyncio.get_running_loop()
        last_emission = loop.time()

        def make_receipt(size: int) -> Callable[[int], None]:
            left = size
            def acknowledge(count: int) -> None:
                nonlocal left, pending, last_emission
                if epoch != self._epoch or not self._playing:
                    return
                if count < 0 or count > left or count % 2:
                    self._fail("invalid_output_receipt")
                    return
                left -= count
                pending -= count
                last_emission = loop.time()
                self._position = min(clip_end, self._position + count / 32000 * speed)
                # Receipts contain at most .2 source seconds (100 ms at 2x).
                # Report within one source second so Reader's four-second save
                # interval composes to an abrupt-replay bound of at most five.
                if self._position - self._last_progress >= .8:
                    self._progress()
            def receipt(count: int) -> None:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(acknowledge, count)
            return receipt

        try:
            while epoch == self._epoch:
                pcm = await asyncio.wait_for(process.stdout.read(3200), 15)
                if not pcm:
                    break
                if len(pcm) % 2:
                    raise ValueError("invalid_pcm")
                decoded += len(pcm)
                pending += len(pcm)
                callback = make_receipt(len(pcm))
                while epoch == self._epoch:
                    if self._output.pending_bytes <= 12800 and self._output.enqueue(pcm, callback):
                        break
                    if loop.time() - last_emission > 15:
                        raise ValueError("output_stalled")
                    await asyncio.sleep(.005)
            status = await asyncio.wait_for(process.wait(), 15)
            expected_bytes = (clip.end - clip.begin) / speed * 32000
            if status or not decoded or decoded < expected_bytes - 3200:
                raise ValueError("decode_failed")
            while pending and epoch == self._epoch:
                if loop.time() - last_emission > 15:
                    raise ValueError("output_stalled")
                await asyncio.sleep(.005)
            if epoch == self._epoch:
                self._position = clip_end
                self._progress()
        finally:
            if process.returncode is None:
                process.kill()
            # A killed process may still have a paused, full stdout transport.
            # Drain its bounded pipe before wait(), otherwise failure/stop can
            # deadlock even after the OS child has exited.
            while await asyncio.wait_for(process.stdout.read(8192), 5):
                pass
            await asyncio.wait_for(process.wait(), 5)

    async def _run(self, epoch: int) -> None:
        try:
            assert self._timeline is not None and self._media is not None
            validation = self._media.validation
            clips = self._timeline.ranges(self._position, self._end)
            for clip in clips:
                if epoch != self._epoch:
                    return
                if validation is not None:
                    # Keep playback intent live for pause, seek and speed changes.
                    self._waiting_for_validation = True
                    await validation.wait_for(clip.path.name)
                    if epoch != self._epoch:
                        return
                    self._waiting_for_validation = False
                if not self._timeline.unchanged():
                    raise ValueError("artifact_changed")
                await self._decode(clip, epoch)
            if epoch == self._epoch:
                self._playing = False
                self._progress()
                if epoch == self._epoch and self._listener is not None:
                    self._listener.ended()
        except asyncio.CancelledError:
            raise
        except Exception:
            if epoch == self._epoch:
                self._fail("validation_failed" if self._waiting_for_validation else "local_decode_or_output_failed")

    async def close(self) -> None:
        self._closed = True
        self.pause()
        if self._tasks:
            await asyncio.gather(*tuple(self._tasks), return_exceptions=True)
