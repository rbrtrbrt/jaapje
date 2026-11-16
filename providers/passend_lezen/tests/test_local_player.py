"""Hermetic ffmpeg and fake-device receipts: never opens an audio device."""

import asyncio
import json
import subprocess
import wave
from collections.abc import Callable
from pathlib import Path

import pytest

from jaapje.audio_reading import HALReadingOutput
from providers.passend_lezen.module.local_player import LocalPlayer
from providers.passend_lezen.module.ports import PlayableMedia


class Output:
    def __init__(self) -> None:
        self.queue: list[tuple[bytes, Callable[[int], None]]] = []
        self.cleared = 0
        self.available = asyncio.Event()
        self.emitted_bytes = 0
        self.volume = 1.0
    @property
    def pending_bytes(self) -> int:
        return sum(len(pcm) for pcm, _ in self.queue)
    def enqueue(self, pcm: bytes, rendered: Callable[[int], None]) -> bool:
        if self.pending_bytes + len(pcm) > 16000:
            return False
        self.queue.append((pcm, rendered))
        self.available.set()
        return True
    def clear(self) -> None:
        self.cleared += 1
        self.queue.clear()
        self.available.clear()
    def set_volume(self, volume: float) -> None:
        self.volume = volume
    def emit(self) -> None:
        pcm, callback = self.queue.pop(0)
        if not self.queue:
            self.available.clear()
        self.emitted_bytes += len(pcm)
        callback(len(pcm))


class ReadingHALFake(Output):
    music_gain = .8
    @property
    def speech_gain(self) -> float:
        return self.volume
    def set_speech_gain(self, gain: float) -> None:
        self.volume = gain
    @property
    def local_reading_pending_bytes(self) -> int:
        return self.pending_bytes
    def enqueue_local_reading(self, pcm: bytes, rendered: Callable[[int], None]) -> bool:
        return self.enqueue(pcm, rendered)
    def clear_local_reading(self) -> None:
        self.clear()


class Listener:
    def __init__(self) -> None:
        self.positions: list[float] = []
        self.ends = 0
        self.errors: list[str] = []
        self.finished = asyncio.Event()
    def progress(self, seconds: float) -> None:
        self.positions.append(seconds)
    def ended(self) -> None:
        self.ends += 1
        self.finished.set()
    def failed(self, reason: str) -> None:
        self.errors.append(reason)
        self.finished.set()


def media(tmp_path: Path) -> PlayableMedia:
    with wave.open(str(tmp_path / "audio.wav"), "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        audio.writeframes(b"\x01\x00" * 32000)
    return PlayableMedia("synthetic", tmp_path, ("audio.wav",), 2, "newspaper")


async def queued(output: Output) -> None:
    await asyncio.wait_for(output.available.wait(), 15)
    assert output.queue


async def render_to_completion(output: Output, listener: Listener) -> None:
    async def device() -> None:
        while True:
            await output.available.wait()
            output.emit()
            await asyncio.sleep(0)
    task = asyncio.create_task(device())
    try:
        await asyncio.wait_for(listener.finished.wait(), 30)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_actual_emission_pause_seek_speed_and_stale_receipts(tmp_path: Path) -> None:
    async def run() -> None:
        output, listener = Output(), Listener()
        player = LocalPlayer(output)
        player.bind(listener)
        player.start(media(tmp_path), seconds=0, speed=1, volume=1)
        await queued(output)
        assert player.position() == 0
        stale = output.queue[0][1]
        output.emit()
        await asyncio.sleep(0)
        assert 0 < player.position() <= .1
        player.pause()
        anchor = player.position()
        assert not output.queue
        stale(3200)
        await asyncio.sleep(0)
        assert player.position() == anchor
        player.seek(1)
        assert player.position() == 1
        player.set_speed(2)
        player.resume()
        await queued(output)
        output.emit()
        await asyncio.sleep(0)
        assert 1 < player.position() <= 1.2
        player.stop()
        assert not output.queue
        assert listener.positions[-1] == player.position()
        assert not listener.errors
        await player.close()
    asyncio.run(run())


def test_selected_range_ends_only_after_actual_emission(tmp_path: Path) -> None:
    async def run() -> None:
        output, listener = Output(), Listener()
        player = LocalPlayer(output)
        player.bind(listener)
        original = media(tmp_path)
        selected = PlayableMedia(original.artifact_id, original.path, original.files, 2, "newspaper", end_seconds=.3)
        player.start(selected, seconds=.1, speed=1, volume=1)
        await queued(output)
        assert listener.ends == 0
        await render_to_completion(output, listener)
        assert listener.ends == 1
        assert abs(player.position() - .3) < 1 / 16000
        assert not player.is_playing()
        assert not listener.errors
        await player.close()
    asyncio.run(run())


def test_backpressure_partial_receipts_changed_file_and_unsupported_speed(tmp_path: Path) -> None:
    async def run() -> None:
        output, listener = Output(), Listener()
        player = LocalPlayer(output)
        player.bind(listener)
        original = media(tmp_path)
        with pytest.raises(ValueError, match="unsupported_speed"):
            player.start(original, seconds=0, speed=3, volume=1)
        player.start(original, seconds=0, speed=1, volume=1)
        await queued(output)
        await asyncio.sleep(.1)
        assert output.pending_bytes <= 16000
        assert player.position() == 0
        pcm, rendered = output.queue.pop(0)
        rendered(len(pcm) // 2)
        await asyncio.sleep(0)
        assert player.position() == len(pcm) / 64000
        rendered(len(pcm) // 2)
        await asyncio.sleep(0)
        assert player.position() == len(pcm) / 32000
        player.pause()
        (tmp_path / "audio.wav").write_bytes(b"changed")
        with pytest.raises(ValueError, match="artifact_changed"):
            player.resume()
        assert listener.errors == ["artifact_changed"]
        assert not output.queue
        await player.close()
    asyncio.run(run())


def test_output_failure_clears_queued_audio_without_advancing(tmp_path: Path) -> None:
    class BrokenOutput(Output):
        def enqueue(self, pcm: bytes, rendered: Callable[[int], None]) -> bool:
            raise OSError("synthetic device failure")
    async def run() -> None:
        output, listener = BrokenOutput(), Listener()
        player = LocalPlayer(output)
        player.bind(listener)
        player.start(media(tmp_path), seconds=.5, speed=1, volume=1)
        await asyncio.wait_for(listener.finished.wait(), 15)
        assert listener.errors == ["local_decode_or_output_failed"]
        assert player.position() == .5
        assert not player.is_playing()
        assert not output.queue
        await player.close()
    asyncio.run(run())


def test_progress_checkpoints_are_within_four_source_seconds(tmp_path: Path) -> None:
    with wave.open(str(tmp_path / "long.wav"), "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        audio.writeframes(b"\x01\x00" * 160000)
    async def run() -> None:
        output, listener = Output(), Listener()
        player = LocalPlayer(output)
        player.bind(listener)
        player.start(PlayableMedia("long", tmp_path, ("long.wav",), 10, "newspaper"),
                     seconds=0, speed=2, volume=1)
        await render_to_completion(output, listener)
        assert listener.ends == 1
        assert not listener.errors
        assert max(right - left for left, right in zip(listener.positions, listener.positions[1:], strict=False)) <= 4
        assert listener.positions[-1] == 10
        await player.close()
    asyncio.run(run())


def test_synthetic_daisy_multiple_mp3_clips_end_at_selected_range(tmp_path: Path) -> None:
    for name, frequency in (("one.mp3", 220), ("two.mp3", 440)):
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi",
                        "-i", f"sine=frequency={frequency}:sample_rate=16000", "-t", "1",
                        "-ac", "1", str(tmp_path / name)], check=True, capture_output=True)
    (tmp_path / "original.zip").write_bytes(b"synthetic-original-watermark")
    (tmp_path / "daisy-playback.json").write_text(json.dumps({
        "schema": 1, "archive": "original.zip", "source_version": "synthetic", "duration_seconds": .8,
        "nodes": [{"node_key": "chapter", "label": "Synthetic", "kind": "chapter", "path": ["chapter"], "start_seconds": 0}],
        "clips": [{"file": "one.mp3", "clip_begin": .1, "clip_end": .4, "source_start": 0, "source_end": .3},
                  {"file": "two.mp3", "clip_begin": .2, "clip_end": .7, "source_start": .3, "source_end": .8}]}))
    async def run() -> None:
        output, listener = Output(), Listener()
        player = LocalPlayer(output)
        player.bind(listener)
        player.start(PlayableMedia("daisy", tmp_path, ("original.zip", "one.mp3", "two.mp3", "daisy-playback.json"),
                                   .8, "book", end_seconds=.55), seconds=.2, speed=1, volume=1)
        await render_to_completion(output, listener)
        assert listener.ends == 1
        assert not listener.errors
        assert abs(player.position() - .55) < .00001
        assert abs(output.emitted_bytes / 32000 - .35) < .002
        assert (tmp_path / "original.zip").read_bytes() == b"synthetic-original-watermark"
        await player.close()
    asyncio.run(run())


def test_reading_volume_uses_shared_output_gain_without_rescaling_or_restarting(tmp_path: Path) -> None:
    async def run() -> None:
        output, listener = ReadingHALFake(), Listener()
        output.volume = .4  # Model speech previously set the shared gain.
        player = LocalPlayer(HALReadingOutput(output))
        player.bind(listener)
        player.start(media(tmp_path), seconds=0, speed=1, volume=.4)
        await queued(output)
        assert output.volume == .4
        assert output.queue[0][0][:2] == b"\x01\x00"
        cleared = output.cleared
        player.set_volume(.6)
        assert output.volume == .6  # Not .4 * .6, and the decoder never scales.
        assert output.cleared == cleared
        output.volume = .7  # Another speech consumer changes the same shared gain.
        assert player.snapshot()["volume"] == .7
        assert output.music_gain == .8
        output.emit()
        await asyncio.sleep(0)
        assert player.position() > 0
        await player.close()
    asyncio.run(run())
