"""Hermetic tests at the music output/PyAudio callback seam."""

import threading
import time
from collections.abc import Callable, Mapping
from typing import cast

import pyaudio
import pytest

from jaapje.audio_hifi import HiFiOutput, OutputUnavailable

Callback = Callable[[bytes | None, int, Mapping[str, float], int], tuple[bytes, int]]


class FakeStream:
    def __init__(self, callback: Callback) -> None:
        self.callback = callback
        self.active = False
        self.closed = False

    def start_stream(self) -> None:
        self.active = True

    def is_active(self) -> bool:
        return self.active

    def close(self) -> None:
        self.closed = True
        self.active = False

    def emit(self, frames: int, status: int = 0) -> tuple[bytes, int]:
        return self.callback(None, frames, {}, status)


class FakePyAudio:
    def __init__(self) -> None:
        self.devices: list[Mapping[str, object]] = [
            {"name": "XVF3800", "maxOutputChannels": 2},
            {"name": "USB PCM2704", "maxOutputChannels": 2},
        ]
        self.options: dict[str, object] = {}
        self.streams: list[FakeStream] = []

    def get_device_count(self) -> int:
        return len(self.devices)

    def get_device_info_by_index(self, index: int) -> Mapping[str, object]:
        return self.devices[index]

    def open(self, **kwargs: object) -> FakeStream:
        self.options = kwargs
        callback = cast(Callback, kwargs["stream_callback"])
        stream = FakeStream(callback)
        self.streams.append(stream)
        return stream


def test_start_opens_only_stereo_cd_output_and_renders_only_from_callback() -> None:
    pa = FakePyAudio()
    output = HiFiOutput(pa)
    calls: list[int] = []
    errors: list[str] = []

    def render(frames: int) -> bytes:
        calls.append(frames)
        return b"\xe8\x03\x18\xfc" * frames

    try:
        output.start(render, errors.append)
        assert calls == []
        assert pa.options == {
            "format": pyaudio.paInt16,
            "channels": 2,
            "rate": 44100,
            "output": True,
            "output_device_index": 1,
            "frames_per_buffer": 1024,
            "stream_callback": pa.streams[0].callback,
            "start": False,
        }
        assert pa.streams[0].emit(2) == (b"\xf4\x01\x0c\xfe" * 2, pyaudio.paContinue)
        assert calls == [2]
        assert errors == []
    finally:
        output.close()
    assert pa.streams[0].closed


@pytest.mark.parametrize("failure", ["missing", "mono", "open", "start"])
def test_unavailable_output_reports_dutch_error_without_source_pull(failure: str) -> None:
    class BrokenPyAudio(FakePyAudio):
        def open(self, **kwargs: object) -> FakeStream:
            if failure == "open":
                raise OSError("device gone")
            stream = super().open(**kwargs)
            if failure == "start":
                def broken_start() -> None:
                    raise OSError("device gone")
                stream.start_stream = broken_start
            return stream

    pa = BrokenPyAudio()
    if failure == "missing":
        pa.devices = [{"name": "XVF3800", "maxOutputChannels": 2}]
    elif failure == "mono":
        pa.devices[1] = {"name": "PCM2704", "maxOutputChannels": 1}
    output = HiFiOutput(pa)
    errors: list[str] = []
    try:
        with pytest.raises(OutputUnavailable, match="muziek"):
            output.start(lambda frames: pytest.fail("must not render"), errors.append)
        assert len(errors) == 1
        assert "muziek" in errors[0]
        assert all(stream.closed for stream in pa.streams)
    finally:
        output.close()


@pytest.mark.parametrize("failure", ["status", "render", "alignment", "oversize"])
def test_callback_failure_silences_and_requires_explicit_restart(failure: str) -> None:
    pa = FakePyAudio()
    output = HiFiOutput(pa)
    errors: list[str] = []
    notified = threading.Event()
    calls: list[int] = []

    def on_error(message: str) -> None:
        output.stop()
        errors.append(message)
        notified.set()

    def render(frames: int) -> bytes:
        calls.append(frames)
        if failure == "render":
            raise RuntimeError("decoder failed")
        if failure == "alignment":
            return b"x"
        if failure == "oversize":
            return bytes((frames + 1) * 4)
        return bytes(frames * 4)

    try:
        output.start(render, on_error)
        stream = pa.streams[-1]
        assert stream.emit(2, 4 if failure == "status" else 0) == (
            bytes(8), pyaudio.paAbort
        )
        assert notified.wait(1)
        before = list(calls)
        assert stream.emit(2)[0] == bytes(8)
        assert calls == before
        assert len(errors) == 1
        assert "muziek" in errors[0]
        if failure == "status":
            assert calls == []
        output.set_level(100)
        output.start(lambda frames: b"\x01\x00\x02\x00" * frames, errors.append)
        assert pa.streams[-1].emit(1) == (b"\x01\x00\x02\x00", pyaudio.paContinue)
        assert stream.closed
        assert stream.emit(1)[0] == bytes(4)
    finally:
        output.close()


@pytest.mark.parametrize("failure", ["inactive", "probe", "stalled"])
def test_watchdog_pauses_when_device_callbacks_stop(failure: str) -> None:
    class FailingStream(FakeStream):
        probe_fails = False

        def is_active(self) -> bool:
            if self.probe_fails:
                raise OSError("disconnected")
            return self.active

    class FailingPyAudio(FakePyAudio):
        def open(self, **kwargs: object) -> FakeStream:
            stream = FailingStream(cast(Callback, kwargs["stream_callback"]))
            self.streams.append(stream)
            return stream

    pa = FailingPyAudio()
    output = HiFiOutput(pa)
    notified = threading.Event()
    calls: list[int] = []
    try:
        output.start(lambda frames: calls.append(frames) or bytes(frames * 4),
                     lambda message: notified.set())
        stream = cast(FailingStream, pa.streams[0])
        if failure == "inactive":
            stream.active = False
        elif failure == "probe":
            stream.probe_fails = True
        assert notified.wait(1.5)
        assert stream.emit(2)[0] == bytes(8)
        assert calls == []
    finally:
        output.close()


def test_source_frames_and_nonzero_device_frames_are_separate_from_padding_and_mute() -> None:
    pa = FakePyAudio()
    activity: list[int] = []
    output = HiFiOutput(pa, on_emit=activity.append)
    errors: list[str] = []
    source = b"\xff\x7f\x00\x80\x00\x00\x00\x00"
    try:
        output.set_level(100)
        output.start(lambda frames: source, errors.append)
        assert output.emitted_frames == 0
        assert pa.streams[0].emit(3)[0] == source + bytes(4)
        assert output.emitted_frames == 2
        assert activity == [1]
        output.set_level(0)
        assert pa.streams[0].emit(3)[0] == bytes(12)
        assert output.emitted_frames == 4
        assert activity == [1]
        output.stop()
        assert pa.streams[0].emit(3)[0] == bytes(12)
        assert output.emitted_frames == 4
        output.start(lambda frames: b"", errors.append)
        assert output.emitted_frames == 0
        assert pa.streams[0].emit(3)[0] == bytes(12)
        assert output.emitted_frames == 0
        assert len(pa.streams) == 1
        assert errors == []
    finally:
        output.close()


@pytest.mark.parametrize("level", [-1, 101])
def test_level_outside_attenuation_range_is_rejected(level: int) -> None:
    output = HiFiOutput(FakePyAudio())
    try:
        with pytest.raises(ValueError):
            output.set_level(level)
    finally:
        output.close()


def test_stop_never_waits_for_a_callback_waiting_on_the_player_lock() -> None:
    pa = FakePyAudio()
    output = HiFiOutput(pa)
    player_lock = threading.Lock()
    entered = threading.Event()
    result: list[tuple[bytes, int]] = []

    def render(frames: int) -> bytes:
        entered.set()
        with player_lock:
            return b"\x02\x00\x04\x00" * frames

    callback: threading.Thread | None = None
    try:
        output.start(render, lambda message: None)
        with player_lock:
            callback = threading.Thread(target=lambda: result.append(pa.streams[0].emit(2)),
                                        daemon=True)
            callback.start()
            assert entered.wait(1)
            started = time.monotonic()
            output.stop()
            assert time.monotonic() - started < 0.1
        callback.join(1)
        assert not callback.is_alive()
        assert result == [(bytes(8), pyaudio.paContinue)]
        assert output.emitted_frames == 0
    finally:
        output.close()


def test_pause_during_device_open_fences_pending_start() -> None:
    opened = threading.Event()
    release = threading.Event()

    class SlowPyAudio(FakePyAudio):
        def open(self, **kwargs: object) -> FakeStream:
            opened.set()
            assert release.wait(1)
            return super().open(**kwargs)

    pa = SlowPyAudio()
    output = HiFiOutput(pa)
    calls: list[int] = []
    worker = threading.Thread(
        target=lambda: output.start(
            lambda frames: calls.append(frames) or bytes(frames * 4), lambda message: None
        ),
        daemon=True,
    )
    try:
        worker.start()
        assert opened.wait(1)
        output.stop()
        release.set()
        worker.join(1)
        assert not worker.is_alive()
        assert pa.streams[0].emit(2)[0] == bytes(8)
        assert calls == []
    finally:
        release.set()
        output.close()


def test_device_match_skips_mono_input_and_close_does_not_reopen_output() -> None:
    pa = FakePyAudio()
    pa.devices.insert(1, {"name": "PCM2704 mono", "maxOutputChannels": 1})
    output = HiFiOutput(pa, "pcm2704")
    errors: list[str] = []
    output.start(lambda frames: bytes(frames * 4), errors.append)
    assert pa.options["output_device_index"] == 2
    output.close()
    output.close()
    with pytest.raises(OutputUnavailable, match="gesloten"):
        output.start(lambda frames: bytes(frames * 4), errors.append)
    assert len(pa.streams) == 1


def test_bounded_diagnostic_reports_callback_frames_and_restores_music_mute() -> None:
    import asyncio

    async def scenario() -> None:
        pa = FakePyAudio()
        output = HiFiOutput(pa)
        output.set_level(0)
        try:
            assert output.snapshot()["matched_device"] == "USB PCM2704"
            assert output.snapshot()["available"] is True
            task = asyncio.create_task(output.render_diagnostic(b"\xe8\x03\x18\xfc" * 4))
            await asyncio.sleep(0)
            assert not task.done()
            assert pa.streams[0].emit(3)[0] == b"\xe8\x03\x18\xfc" * 3
            assert pa.streams[0].emit(3)[0] == b"\xe8\x03\x18\xfc" + bytes(8)
            assert await task == 4
            output.start(lambda frames: b"\xe8\x03\x18\xfc" * frames, lambda _: None)
            assert pa.streams[0].emit(2)[0] == bytes(8)
        finally:
            output.close()
    asyncio.run(scenario())


def test_diagnostic_cancellation_fences_remaining_tone_without_resuming_music() -> None:
    import asyncio

    async def scenario() -> None:
        pa = FakePyAudio()
        output = HiFiOutput(pa)
        try:
            task = asyncio.create_task(output.render_diagnostic(b"\xe8\x03\x18\xfc" * 4000))
            await asyncio.sleep(0)
            pa.streams[0].emit(3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert pa.streams[0].emit(3)[0] == bytes(12)
        finally:
            output.close()
    asyncio.run(scenario())


def test_activity_deadline_includes_full_callback_and_dac_queue_but_ignores_mute() -> None:
    pa = FakePyAudio()
    durations: list[float] = []
    output = HiFiOutput(pa, on_activity=durations.append)
    try:
        output.start(lambda _: bytes(4000 * 4) + b"\xe8\x03\x18\xfc", lambda _: None)
        stream = pa.streams[0]
        stream.callback(None, 4410, {"output_buffer_dac_time": 12.04, "current_time": 12.0}, 0)
        assert durations == [pytest.approx(.14)]
        assert output.emitted_frames == 4001
        output.set_level(0)
        stream.callback(None, 4410, {"output_buffer_dac_time": 12.04, "current_time": 12.0}, 0)
        assert len(durations) == 1
        output.set_level(100)
        stream.callback(None, 4410, {"output_buffer_dac_time": 11.0, "current_time": 12.0}, 0)
        assert durations == [pytest.approx(.14), pytest.approx(.1)]
    finally:
        output.close()
