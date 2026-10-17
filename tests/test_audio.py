import asyncio
import struct
from concurrent.futures import ThreadPoolExecutor
from typing import cast

import pyaudio
import pytest

from jaapje.audio import AudioHAL, _close_stream
from jaapje.capture import CaptureBridgeClosed
from jaapje.domain import PCMFormat
from jaapje.playback import InterruptiblePCMBuffer


class FakeStream:
    """PortAudio seam: callbacks may run during start, stop, and close."""

    def __init__(self, backend, options) -> None:
        self.backend = backend
        self.options = options
        self.active = False
        self.closed = False
        self.stop_error = False
        self.close_error = False
        self.close_calls = 0
        if options.get("start", True):
            self.start_stream()

    def emit(self, pcm=None):
        result = self.options["stream_callback"](pcm, self.backend.frames, {}, 0)
        if result[1] != pyaudio.paContinue:
            self.active = False
        return result

    def start_stream(self) -> None:
        self.active = True
        if self.options.get("input") and self.backend.start_pcm is not None:
            self.emit(self.backend.start_pcm)

    def is_active(self) -> bool:
        return self.active

    def _late_callback(self) -> None:
        if self.options.get("input") and self.backend.teardown_pcm is not None:
            # stop/close release the GIL; a callback can still execute before
            # either operation returns. Propagate callback failures to pytest.
            with ThreadPoolExecutor(max_workers=1) as executor:
                executor.submit(self.emit, self.backend.teardown_pcm).result(timeout=1)

    def stop_stream(self) -> None:
        self._late_callback()
        if self.stop_error:
            raise OSError("stop failed")
        self.active = False

    def close(self) -> None:
        self.close_calls += 1
        self._late_callback()
        if self.close_error:
            raise OSError("close failed")
        self.active = False
        self.closed = True


class FakePortAudio:
    def __init__(self, frames) -> None:
        self.frames = frames
        self.streams = []
        self.start_pcm = None
        self.teardown_pcm = None
        self.open_error = False
        self.terminated = False

    def open(self, **options):
        if self.open_error:
            raise OSError("open failed")
        stream = FakeStream(self, options)
        self.streams.append(stream)
        return stream

    def terminate(self) -> None:
        self.terminated = True


@pytest.fixture
def audio(monkeypatch):
    hal = AudioHAL()
    backend = FakePortAudio(hal.config.frames_per_buffer)
    monkeypatch.setattr(pyaudio, "PyAudio", lambda: backend)
    hal.set_input_device(1)
    hal.set_output_device(1)
    return hal, backend


def capture_pcm(hal, value, *, duplex):
    mono = struct.pack("<h", value) * hal.config.frames_per_buffer
    hardware = struct.pack("<hh", -value, value) * hal.config.frames_per_buffer
    return (hardware if duplex else mono), mono


@pytest.mark.parametrize("duplex", [True, False])
@pytest.mark.parametrize("playback_first", [False, True])
def test_capture_delivers_new_pcm_after_repeated_restart(audio, duplex, playback_first):
    hal, backend = audio
    if not duplex:
        hal.set_output_device(2)

    async def scenario():
        if playback_first:
            hal.enqueue_audio(b"\x34\x12" * 100, 16000)
        for cycle in range(3):
            hardware, expected = capture_pcm(hal, 1000 + cycle, duplex=duplex)
            backend.start_pcm = hardware
            hal.start_input_stream()
            hal.start_input_stream()  # No duplicate capture owner.
            captured = await asyncio.wait_for(hal.receive_capture(), timeout=1)
            assert captured.chunk.data == expected
            assert captured.chunk.sequence == 0
            assert len([s for s in backend.streams if s.options.get("input") and not s.closed]) == 1
            if duplex:
                assert len([s for s in backend.streams if not s.closed]) == 1
            hal.stop_input_stream()
            hal.stop_input_stream()
            assert all(s.closed for s in backend.streams if s.options.get("input"))
        hal.shutdown()
        hal.shutdown()
        assert all(s.closed and s.close_calls == 1 for s in backend.streams)
        assert backend.terminated

    asyncio.run(scenario())


@pytest.mark.parametrize("duplex", [True, False])
def test_callbacks_during_stop_and_close_keep_their_bridge(audio, duplex):
    hal, backend = audio
    if not duplex:
        hal.set_output_device(2)

    async def scenario():
        hal.start_input_stream()
        bridge = hal._capture_bridge
        assert bridge is not None
        backend.teardown_pcm, expected = capture_pcm(hal, 2345, duplex=duplex)
        hal.stop_input_stream()
        # The callbacks from both teardown operations published before closure.
        for sequence in range(2):
            captured = await asyncio.wait_for(bridge.receive(), timeout=1)
            assert captured.chunk.data == expected
            assert captured.chunk.sequence == sequence
        with pytest.raises(CaptureBridgeClosed):
            await bridge.receive()
        hal.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("duplex", [True, False])
@pytest.mark.parametrize("failure", ["stop", "close"])
def test_failed_teardown_preserves_callback_state_and_prevents_restart(audio, duplex, failure):
    hal, backend = audio
    if not duplex:
        hal.set_output_device(2)

    async def scenario():
        hal.start_input_stream()
        stream = backend.streams[-1]
        stream.stop_error = failure == "stop"
        stream.close_error = failure == "close"
        with pytest.raises(OSError, match=f"{failure} failed"):
            hal.stop_input_stream()
        assert stream.close_calls == 1
        hardware, expected = capture_pcm(hal, 3456, duplex=duplex)
        stream.emit(hardware)  # Quiescence is unknown; callback state stays valid.
        captured = await asyncio.wait_for(hal.receive_capture(), timeout=1)
        assert captured.chunk.data == expected
        with pytest.raises(RuntimeError, match="teardown"):
            hal.start_input_stream()
        assert len(backend.streams) == 1

    asyncio.run(scenario())


def test_open_failure_does_not_prevent_later_capture(audio):
    hal, backend = audio

    async def scenario():
        backend.open_error = True
        with pytest.raises(OSError, match="open failed"):
            hal.start_input_stream()
        backend.open_error = False
        backend.start_pcm, expected = capture_pcm(hal, 4567, duplex=True)
        hal.start_input_stream()
        captured = await asyncio.wait_for(hal.receive_capture(), timeout=1)
        assert captured.chunk.data == expected
        hal.shutdown()
        assert all(s.closed for s in backend.streams)

    asyncio.run(scenario())


def test_idle_output_is_closed_before_playback_reopens(audio, monkeypatch):
    hal, backend = audio
    hal.set_output_device(2)
    monkeypatch.setattr("jaapje.audio.time.time", lambda: 100.0)
    hal.enqueue_audio(b"\x34\x12" * 100, 16000)
    first = backend.streams[-1]
    first.emit()
    monkeypatch.setattr("jaapje.audio.time.time", lambda: 101.0)
    first.emit()  # paComplete leaves an owned, inactive stream.
    assert not first.is_active()
    hal.enqueue_audio(b"\x78\x56" * 100, 16000)
    assert first.closed
    rendered, _ = backend.streams[-1].emit()
    assert b"\x78\x56" * 99 in rendered
    hal.shutdown()
    assert all(s.closed and s.close_calls == 1 for s in backend.streams)


def test_close_stream_attempts_close_and_surfaces_stop_failure():
    backend = FakePortAudio(640)
    stream = FakeStream(backend, {})
    stream.stop_error = True
    with pytest.raises(OSError, match="stop failed"):
        _close_stream(cast(pyaudio.Stream, stream))
    assert stream.closed
    assert stream.close_calls == 1


@pytest.mark.parametrize("duplex", [True, False])
def test_capture_health_counts_loss_without_receive_and_survives_restart(audio, duplex):
    hal, backend = audio
    if not duplex:
        hal.set_output_device(2)

    async def scenario():
        for cycle in range(3):
            hal.start_input_stream()
            stream = backend.streams[-1]
            hardware, _ = capture_pcm(hal, 1000, duplex=duplex)
            for _ in range(12):
                stream.emit(hardware)
            snapshot = hal.health_snapshot()
            assert snapshot["capture_published"] == (cycle + 1) * 12
            assert snapshot["capture_dropped"] == (cycle + 1) * 4
            assert snapshot["capture_queue_depth"] == 8
            assert snapshot["capture_queue_high_water"] == 8
            assert snapshot["state"] == "degraded"
            await hal.receive_capture()
            hal.stop_input_stream()
        final = hal.health_snapshot()
        assert final["capture_published"] == 36
        assert final["capture_dropped"] == 12
        assert final["capture_delivered"] == 3
        assert final["capture_queue_depth"] == 0
        assert final["capture_stream"] == "closed"
        assert final["capture_stale"] is False
        assert final["capture_stalled"] is False
        hal.shutdown()

    asyncio.run(scenario())


def test_health_detects_capture_age_and_stall_without_receive(audio, monkeypatch):
    hal, backend = audio
    now = [0]
    monkeypatch.setattr("jaapje.audio.time.monotonic_ns", lambda: now[0])

    async def scenario():
        hal.start_input_stream()
        assert hal.health_snapshot()["state"] == "healthy"
        now[0] = 200_000_000
        snapshot = hal.health_snapshot()
        assert snapshot["capture_stale"] is True
        assert snapshot["capture_stalled"] is False
        now[0] = 2_000_000_000
        assert hal.health_snapshot()["capture_stalled"] is True
        backend.streams[-1].active = False
        assert hal.health_snapshot()["capture_stream"] == "inactive"
        hal.stop_input_stream()
        assert hal.health_snapshot()["capture_stale"] is False
        assert hal.health_snapshot()["capture_stalled"] is False
        hal.shutdown()

    asyncio.run(scenario())


def test_capture_activity_poll_failure_is_sanitized(audio, monkeypatch):
    hal, backend = audio

    async def scenario():
        hal.start_input_stream()

        def fail():
            raise OSError("private device error")

        monkeypatch.setattr(backend.streams[-1], "is_active", fail)
        snapshot = hal.health_snapshot()
        assert snapshot["capture_stream"] == "failed"
        assert snapshot["state"] == "degraded"
        assert "private" not in str(snapshot)
        hal.shutdown()

    asyncio.run(scenario())


def test_callback_status_reports_real_faults_but_not_priming(audio):
    hal, backend = audio

    async def scenario():
        hal.start_input_stream()
        callback = backend.streams[-1].options["stream_callback"]
        callback(None, backend.frames, {}, 0x10)
        snapshot = hal.health_snapshot()
        assert snapshot["state"] == "healthy"
        assert snapshot["callback_status_events"] == 1
        assert snapshot["callback_status_flags"]["priming_output"] == 1
        callback(None, backend.frames, {}, 0x02)
        snapshot = hal.health_snapshot()
        assert snapshot["state"] == "degraded"
        assert snapshot["callback_status_flags"]["input_overflow"] == 1
        hal.stop_input_stream()
        hal.start_input_stream()
        assert hal.health_snapshot()["callback_status_events"] == 2
        hal.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("completion", ["finish", "interrupt", "prebuffer"])
def test_playback_health_does_not_count_expected_padding(audio, completion):
    hal, backend = audio
    hal.set_output_device(2)
    hal._playback = InterruptiblePCMBuffer(
        format=PCMFormat(sample_rate=16000, channels=1, sample_width=2),
        capacity_bytes=64,
        prebuffer_bytes=16 if completion == "prebuffer" else 0,
    )
    hal.enqueue_audio(b"\x34\x12" * 4, 16000)
    if completion == "finish":
        hal.finish_turn()
    elif completion == "interrupt":
        hal.clear_playback()
    stream = backend.streams[-1]
    stream.emit()
    stream.emit()
    hal.enqueue_audio(b"\x34\x12" * 4, 16000)
    snapshot = hal.health_snapshot()
    assert snapshot["playback_underruns"] == 0
    assert snapshot["playback_overflows"] == 0
    assert snapshot["state"] == "healthy"
    hal.shutdown()


def test_playback_starvation_only_counts_after_same_turn_resumes(audio):
    hal, backend = audio
    hal.set_output_device(2)
    hal.enqueue_audio(b"\x34\x12" * 4, 16000)
    backend.streams[-1].emit()
    backend.streams[-1].emit()
    assert hal.health_snapshot()["playback_underruns"] == 0
    hal.enqueue_audio(b"\x34\x12" * 4, 16000)
    assert hal.health_snapshot()["playback_underruns"] == 1
    assert hal.health_snapshot()["state"] == "degraded"
    backend.streams[-1].emit()
    hal.finish_turn()
    hal.stop_output_stream()
    hal.enqueue_audio(b"\x34\x12" * 4, 16000)
    assert hal.health_snapshot()["playback_underruns"] == 1
    hal.shutdown()


def test_playback_overflow_metrics_survive_output_restart(audio):
    hal, backend = audio
    hal.set_output_device(2)
    hal._playback = InterruptiblePCMBuffer(
        format=PCMFormat(sample_rate=16000, channels=1, sample_width=2),
        capacity_bytes=8,
    )
    for cycle in range(2):
        hal.enqueue_audio(b"\x34\x12" * 16, 16000)
        snapshot = hal.health_snapshot()
        assert snapshot["playback_overflows"] == cycle + 1
        assert snapshot["playback_overflow_bytes"] == hal._playback.snapshot().discarded_bytes
        assert snapshot["playback_overflow_bytes"] > 0
        hal.finish_turn()
        backend.streams[-1].emit()
        hal.stop_output_stream()
    assert hal.health_snapshot()["playback_overflows"] == 2
    hal.shutdown()


@pytest.mark.parametrize("failure", ["stop", "close"])
def test_shutdown_attempts_independent_output_after_capture_failure(audio, failure):
    hal, backend = audio
    hal.set_output_device(2)

    async def scenario():
        hal.start_input_stream()
        input_stream = backend.streams[-1]
        hal.enqueue_audio(b"\x34\x12" * 4, 16000)
        output_stream = backend.streams[-1]
        input_stream.stop_error = failure == "stop"
        input_stream.close_error = failure == "close"
        with pytest.raises(OSError, match=f"{failure} failed"):
            hal.shutdown()
        assert output_stream.closed
        assert output_stream.close_calls == 1
        assert input_stream.close_calls == 1
        assert backend.terminated is False
        assert hal.health_snapshot()["cleanup_failures"] == 1
        assert hal.health_snapshot()["capture_stream"] == "failed"
        with pytest.raises(OSError, match=f"{failure} failed"):
            hal.shutdown()
        assert input_stream.close_calls == 1
        assert output_stream.close_calls == 1
        assert hal.health_snapshot()["cleanup_failures"] == 1
        hardware, expected = capture_pcm(hal, 1234, duplex=False)
        input_stream.emit(hardware)
        assert (await hal.receive_capture()).chunk.data == expected

    asyncio.run(scenario())


def test_shutdown_preserves_first_failure_when_both_streams_fail(audio):
    hal, backend = audio
    hal.set_output_device(2)

    async def scenario():
        hal.start_input_stream()
        input_stream = backend.streams[-1]
        hal.enqueue_audio(b"\x34\x12" * 4, 16000)
        output_stream = backend.streams[-1]
        input_stream.stop_error = True
        output_stream.close_error = True
        with pytest.raises(OSError, match="stop failed"):
            hal.shutdown()
        assert input_stream.close_calls == output_stream.close_calls == 1
        assert hal.health_snapshot()["cleanup_failures"] == 2
        assert backend.terminated is False

    asyncio.run(scenario())


def test_close_stream_preserves_stop_failure_when_close_also_fails():
    backend = FakePortAudio(640)
    stream = FakeStream(backend, {})
    stream.stop_error = True
    stream.close_error = True
    with pytest.raises(OSError, match="stop failed"):
        _close_stream(cast(pyaudio.Stream, stream))
    assert stream.close_calls == 1
