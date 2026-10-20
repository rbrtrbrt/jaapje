"""Local ffmpeg + simulated device clock; no credentials or audio device required."""

from __future__ import annotations

import asyncio
import math
import shutil
import struct
import subprocess
import wave
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from jaapje.domain import PCMFormat
from jaapje.playback import InterruptiblePCMBuffer
from providers.nrc.module import player as player_module
from providers.nrc.module.contracts import Json, NRCError
from providers.nrc.module.player import Player


class OutputSink:
    """AudioHAL-compatible sink advanced explicitly, never by wall-clock guesses."""

    def __init__(self, rate: int = 16_000) -> None:
        self.config = SimpleNamespace(playback_hardware_rate=rate, channels=1, sample_width=2)
        self.format = PCMFormat(rate, 1, 2)
        self.buffer = InterruptiblePCMBuffer(
            format=self.format,
            capacity_bytes=rate * 2,
            prebuffer_bytes=round(rate * 2 * 0.8),
        )
        self.chunks: list[bytes] = []
        self.rates: list[int] = []
        self.high_water = 0.0
        self.finish_count = 0
        self.clear_count = 0
        self.available = True

    def enqueue_local_audio(self, pcm_data: bytes, source_rate: int) -> None:
        if not self.available:
            raise OSError("Simulated disconnected output")
        self.rates.append(source_rate)
        self.chunks.append(pcm_data)
        self.buffer.append(pcm_data)
        self.buffer.release_prebuffer()
        self.high_water = max(self.high_water, self.buffer.snapshot().queued_duration_seconds)

    def clear_playback(self) -> None:
        self.clear_count += 1
        self.buffer.interrupt()

    def finish_turn(self) -> None:
        self.finish_count += 1
        self.buffer.finish_turn()

    def health_snapshot(self) -> Json:
        snapshot = self.buffer.snapshot()
        return {
            "playback_queue_bytes": snapshot.queued_bytes,
            "playback_queue_ms": snapshot.queued_duration_seconds * 1000,
            "playback_stream": "active" if self.available else "failed",
        }

    def render(self, seconds: float = 0.04) -> bytes:
        return self.buffer.render(round(self.format.sample_rate * seconds) * 2).data


async def until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.005)


async def drain(player: Player, sink: OutputSink) -> None:
    async with asyncio.timeout(5.0):
        while player.is_playing:
            sink.render()
            await asyncio.sleep(0.01)
    assert player.snapshot()["state"] == "ended", player.snapshot()


def audio_artifact(tmp_path: Path, *, duration: float = 0.6, kind: str = "wav") -> Json:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("ffmpeg is required for real local decoder behavior")
    wav_path = tmp_path / "source.wav"
    rate = 22_050
    pcm = b"".join(
        struct.pack("<hh", sample, sample)
        for index in range(round(rate * duration))
        for sample in [round(14_000 * math.sin(index * 2 * math.pi * 440 / rate))]
    )
    with wave.open(str(wav_path), "wb") as output:
        output.setnchannels(2)
        output.setsampwidth(2)
        output.setframerate(rate)
        output.writeframes(pcm)
    path = wav_path
    if kind == "mp3":
        path = tmp_path / "source.mp3"
        result = subprocess.run(
            [ffmpeg, "-nostdin", "-v", "error", "-y", "-i", str(wav_path), str(path)],
            capture_output=True,
            check=False,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr.decode(errors="replace")
    return {
        "artifact_id": "artifact-local-test",
        "article_id": "a1234567",
        "path": str(path),
        "complete": True,
        "duration_seconds": duration,
        "source": "nrc",
    }


@pytest.mark.parametrize("kind", ["wav", "mp3"])
def test_real_local_decode_is_bounded_and_eof_waits_for_output(tmp_path: Path, kind: str) -> None:
    artifact = audio_artifact(tmp_path, duration=0.06, kind=kind)

    async def scenario() -> None:
        sink = OutputSink(rate=24_000)
        ended: list[bool] = []
        player = Player(sink, on_end=lambda: ended.append(True))
        try:
            player.start(artifact)
            await until(lambda: sink.finish_count > 0)
            assert sink.chunks
            assert not ended
            assert player.is_playing
            assert player.snapshot()["seconds"] == pytest.approx(0, abs=0.001)
            assert sink.high_water <= 0.08 + 1 / sink.format.sample_rate
            assert all(len(chunk) <= 0.04 * 2 * sink.format.sample_rate for chunk in sink.chunks)
            assert set(sink.rates) == {24_000}
            assert not sink.buffer.snapshot().prebuffering
            await drain(player, sink)
            assert ended == [True]
            assert player.snapshot()["seconds"] == pytest.approx(0.06, abs=0.035)
            assert player.snapshot()["position_accuracy"] == "approximate_output"
        finally:
            await player.close()

    asyncio.run(scenario())


def test_pause_stop_and_resume_preserve_only_rendered_source_seconds(tmp_path: Path) -> None:
    artifact = audio_artifact(tmp_path, duration=1.0)

    async def scenario() -> None:
        sink = OutputSink()
        ended: list[bool] = []
        player = Player(sink, on_end=lambda: ended.append(True))
        try:
            player.start(artifact)
            await until(lambda: sink.high_water >= 0.079)
            sink.render()
            assert player.snapshot()["seconds"] == pytest.approx(0.04, abs=0.001)
            position = player.pause()
            assert position == pytest.approx(0.04, abs=0.001)
            count = len(sink.chunks)
            assert sink.buffer.snapshot().queued_bytes == 0
            await asyncio.sleep(0.05)
            assert len(sink.chunks) == count
            assert not any(sink.render())
            assert not ended
            assert player.snapshot()["state"] == "paused"
            assert player.snapshot()["seconds"] == position
            player.resume()
            await until(lambda: len(sink.chunks) > count)
            assert player.stop() == pytest.approx(position, abs=0.001)
            assert player.snapshot()["state"] == "stopped"
            assert sink.buffer.snapshot().queued_bytes == 0
            assert not ended
        finally:
            await player.close()

    asyncio.run(scenario())


def test_seek_discards_old_pcm_and_does_not_start_paused_player(tmp_path: Path) -> None:
    artifact = audio_artifact(tmp_path, duration=1.0)

    async def scenario() -> None:
        sink = OutputSink()
        player = Player(sink)
        try:
            player.start(artifact)
            await until(lambda: len(sink.chunks) >= 2)
            assert player.seek(0.7) == 0.7
            assert sink.buffer.snapshot().queued_bytes == 0
            count = len(sink.chunks)
            await until(lambda: len(sink.chunks) > count)
            assert player.snapshot()["seconds"] == pytest.approx(0.7, abs=0.001)
            player.pause()
            count = len(sink.chunks)
            assert player.seek(-500) == 0
            await asyncio.sleep(0.05)
            assert len(sink.chunks) == count
            assert player.snapshot()["state"] == "paused"
            assert player.seek(500) == 1.0
            assert player.snapshot()["seconds"] == 1.0
        finally:
            await player.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("speed", [0.5, 2.0])
def test_speed_is_source_time_and_atempo_preserves_pitch(tmp_path: Path, speed: float) -> None:
    artifact = audio_artifact(tmp_path, duration=1.0)

    async def scenario() -> None:
        sink = OutputSink()
        player = Player(sink)
        try:
            player.start(artifact, speed=speed)
            await until(lambda: len(sink.chunks) >= 2)
            sink.render()
            assert player.snapshot()["seconds"] == pytest.approx(0.04 * speed, abs=0.001)
            await drain(player, sink)
            pcm = b"".join(sink.chunks)
            output_seconds = len(pcm) / (sink.format.sample_rate * 2)
            assert output_seconds == pytest.approx(1 / speed, abs=0.12)
            samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
            crossings = sum(
                left < 0 <= right for left, right in zip(samples, samples[1:], strict=False)
            )
            assert crossings / output_seconds == pytest.approx(440, abs=25)
        finally:
            await player.close()

    asyncio.run(scenario())


def test_settings_clear_old_output_and_apply_volume_immediately(tmp_path: Path) -> None:
    artifact = audio_artifact(tmp_path, duration=1.0)

    async def scenario() -> None:
        sink = OutputSink()
        player = Player(sink)
        try:
            player.start(artifact)
            await until(lambda: len(sink.chunks) >= 2)
            sink.render()
            anchor = player.snapshot()["seconds"]
            player.settings(speed=2.0, volume=0.0)
            assert sink.buffer.snapshot().queued_bytes == 0
            count = len(sink.chunks)
            await until(lambda: len(sink.chunks) > count)
            assert not any(b"".join(sink.chunks[count:]))
            snapshot = player.snapshot()
            assert snapshot["seconds"] == pytest.approx(anchor, abs=0.001)
            assert snapshot["speed"] == 2.0
            assert snapshot["volume"] == 0.0
            assert snapshot["remaining_wall_seconds"] == pytest.approx((1.0 - anchor) / 2)
        finally:
            await player.close()

    asyncio.run(scenario())


def test_periodic_progress_excludes_pending_pcm(tmp_path: Path) -> None:
    artifact = audio_artifact(tmp_path, duration=1.0)

    async def scenario() -> None:
        sink = OutputSink()
        progress: list[float] = []
        player = Player(sink, on_progress=progress.append)
        try:
            player.start(artifact)
            await until(lambda: len(sink.chunks) >= 2)
            await until(lambda: bool(progress))
            assert progress == [0.0]
            sink.render()
            await until(lambda: any(value > 0 for value in progress))
            assert progress[-1] == pytest.approx(0.04, abs=0.001)
        finally:
            await player.close()

    asyncio.run(scenario())


def test_output_failure_never_signals_successful_end(tmp_path: Path) -> None:
    artifact = audio_artifact(tmp_path)

    async def scenario() -> None:
        sink = OutputSink()
        ended: list[bool] = []
        progress: list[float] = []
        player = Player(sink, on_end=lambda: ended.append(True), on_progress=progress.append)
        try:
            player.start(artifact)
            await until(lambda: bool(sink.chunks))
            sink.render()
            anchor = player.snapshot()["seconds"]
            sink.available = False
            await until(lambda: player.snapshot()["state"] == "error")
            assert sink.buffer.snapshot().queued_bytes == 0
            assert player.snapshot()["seconds"] == anchor
            assert not ended
            assert progress
            error = player.snapshot()["error"]
            assert error["code"] == "nrc.playback"
            assert error["reason"] == "output_unavailable"
        finally:
            await player.close()

    asyncio.run(scenario())


def test_invalid_local_audio_reports_decode_failure_not_end(tmp_path: Path) -> None:
    artifact = audio_artifact(tmp_path)
    Path(artifact["path"]).write_text("not audio", encoding="utf-8")

    async def scenario() -> None:
        sink = OutputSink()
        ended: list[bool] = []
        player = Player(sink, on_end=lambda: ended.append(True))
        try:
            player.start(artifact)
            await until(lambda: player.snapshot()["state"] == "error")
            assert not ended
            assert not sink.chunks
            assert player.snapshot()["error"]["reason"] == "decode_failed"
        finally:
            await player.close()

    asyncio.run(scenario())


def test_no_hal_is_explicit_output_unavailable() -> None:
    player = Player(None)
    with pytest.raises(NRCError) as caught:
        player.start({})
    assert caught.value.code == "nrc.playback"
    assert caught.value.reason == "output_unavailable"
    assert not player.is_playing


@pytest.mark.parametrize(
    "settings",
    [
        {"speed": 0.49},
        {"speed": 2.01},
        {"volume": -0.1},
        {"volume": 1.1},
        {"speed": math.nan},
        {"volume": math.inf},
    ],
)
def test_invalid_settings_do_not_mutate_player(settings: dict[str, float]) -> None:
    player = Player(None)
    with pytest.raises(NRCError) as caught:
        player.settings(**settings)
    assert caught.value.code == "nrc.argument"
    assert player.snapshot()["speed"] == 1.0
    assert player.snapshot()["volume"] == 1.0


def test_shutdown_clears_output_and_prevents_late_decode(tmp_path: Path) -> None:
    artifact = audio_artifact(tmp_path, duration=1.0)

    async def scenario() -> None:
        sink = OutputSink()
        ended: list[bool] = []
        player = Player(sink, on_end=lambda: ended.append(True))
        player.start(artifact)
        await until(lambda: bool(sink.chunks))
        await player.close()
        count = len(sink.chunks)
        await asyncio.sleep(0.03)
        assert len(sink.chunks) == count
        assert sink.buffer.snapshot().queued_bytes == 0
        assert player.snapshot()["state"] == "closed"
        assert not ended
        await player.close()
        with pytest.raises(NRCError) as caught:
            player.resume()
        assert caught.value.reason == "output_unavailable"

    asyncio.run(scenario())


def test_late_decoder_completion_cannot_write_after_seek_or_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = audio_artifact(tmp_path, duration=1.0)

    async def scenario() -> None:
        sink = OutputSink()
        first_read = asyncio.Event()
        release_read = asyncio.Event()
        real_spawn = asyncio.create_subprocess_exec
        spawn_count = 0

        class DelayedReader:
            async def readexactly(self, count: int) -> bytes:
                first_read.set()
                # Deliberately emulate a decoder which completes an outstanding
                # read even after cancellation. Generation checks must reject it.
                try:
                    await release_read.wait()
                except asyncio.CancelledError:
                    await release_read.wait()
                return bytes([123, 0]) * (count // 2)

            async def read(self, count: int) -> bytes:
                del count
                return b""

        class DelayedProcess:
            stdout = DelayedReader()
            returncode: int | None = None

            def kill(self) -> None:
                self.returncode = -9

            async def wait(self) -> int:
                return self.returncode or 0

        async def spawn(*args: Any, **kwargs: Any) -> Any:
            nonlocal spawn_count
            spawn_count += 1
            if spawn_count == 1:
                return DelayedProcess()
            return await real_spawn(*args, **kwargs)

        monkeypatch.setattr(player_module.asyncio, "create_subprocess_exec", spawn)
        player = Player(sink)
        try:
            player.start(artifact)
            await first_read.wait()
            player.seek(0.5)
            player.stop()
            release_read.set()
            await asyncio.sleep(0.05)
            assert not sink.chunks
            assert player.snapshot()["state"] == "stopped"
            assert player.snapshot()["seconds"] == 0.5
        finally:
            release_read.set()
            await player.close()

    asyncio.run(scenario())


def test_incomplete_artifact_cannot_replace_current_audio(tmp_path: Path) -> None:
    artifact = audio_artifact(tmp_path, duration=1.0)

    async def scenario() -> None:
        sink = OutputSink()
        player = Player(sink)
        try:
            player.start(artifact)
            await until(lambda: bool(sink.chunks))
            clears = sink.clear_count
            with pytest.raises(NRCError) as caught:
                player.start({**artifact, "complete": False})
            assert caught.value.reason == "invalid_artifact"
            assert sink.clear_count == clears
            assert player.is_playing
            assert player.snapshot()["artifact_id"] == artifact["artifact_id"]
        finally:
            await player.close()

    asyncio.run(scenario())


def test_stalled_output_is_failure_not_faked_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = audio_artifact(tmp_path, duration=1.0)
    monkeypatch.setattr(player_module, "_OUTPUT_STALL_SECONDS", 0.05)

    async def scenario() -> None:
        sink = OutputSink()
        ended: list[bool] = []
        player = Player(sink, on_end=lambda: ended.append(True))
        try:
            player.start(artifact)
            await until(lambda: player.snapshot()["state"] == "error")
            assert player.snapshot()["error"]["reason"] == "output_unavailable"
            assert player.snapshot()["seconds"] == 0
            assert sink.buffer.snapshot().queued_bytes == 0
            assert not ended
        finally:
            await player.close()

    asyncio.run(scenario())
