import asyncio
import struct
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import cast

import pyaudio
import pytest
from google.genai import types

from jaapje import audio as audio_module
from jaapje.agent import JaapjeAgent, _receive_messages
from jaapje.audio import AudioConfig, AudioHAL, PlaybackSpeechGate, _close_stream
from jaapje.capture import CaptureBridgeClosed
from jaapje.domain import PCMFormat
from jaapje.playback import InterruptiblePCMBuffer, PlaybackActivity
from jaapje.tools import create_registry
from jaapje.xvf import AECConvergenceMonitor, XVFHostAdapter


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
    hal = AudioHAL(AudioConfig(playback_prebuffer_ms=0))
    backend = FakePortAudio(hal.config.frames_per_buffer)
    monkeypatch.setattr(pyaudio, "PyAudio", lambda: backend)
    hal.set_input_device(1)
    hal.set_output_device(1)
    return hal, backend


def capture_pcm(hal, value, *, duplex):
    mono = struct.pack("<h", value) * hal.config.frames_per_buffer
    hardware = struct.pack("<hh", -value, value) * hal.config.frames_per_buffer
    return (hardware if duplex else mono), mono


@pytest.mark.parametrize(
    "initial_pcm", [None, b"\0\0" * 80], ids=["no_samples", "partial_capture"]
)
def test_record_stall_times_out_and_releases_device(audio, monkeypatch, initial_pcm):
    hal, backend = audio
    backend.start_pcm = initial_pcm
    release_read = Event()

    class StalledStream(FakeStream):
        def read(self, *args, **kwargs):
            release_read.wait()
            return b""

    def open_stream(**options):
        stream = StalledStream(backend, options)
        backend.streams.append(stream)
        return stream

    monkeypatch.setattr(backend, "open", open_stream)
    monkeypatch.setattr(audio_module, "CAPTURE_STALL_SECONDS", 0.01)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(hal.record, 0.01)
        try:
            with pytest.raises(TimeoutError):
                future.result(timeout=2)
            # A caller-side timeout alone does not release the blocked recorder.
            assert future.done()
            assert backend.streams[-1].closed
        finally:
            release_read.set()
    hal.shutdown()


def test_record_returns_requested_duration_of_silence_and_closes_stream(audio):
    hal, backend = audio
    backend.start_pcm = bytes(hal.config.frames_per_buffer * 2)
    assert hal.record(0.01) == bytes(160 * 2)
    assert backend.streams[-1].closed
    hal.shutdown()




def test_general_output_callback_does_not_contribute_to_convergence(audio):
    hal, backend = audio
    monitor = AECConvergenceMonitor(XVFHostAdapter(Path("/unused-xvf-host")))
    hal.set_model_audio_observer(monitor.observe)
    tone = struct.pack("<h", 1234) * hal.config.frames_per_buffer
    hal.start_output_stream(lambda: tone)
    stream = backend.streams[-1]
    for _ in range(125):
        assert stream.emit()[0] == tone
    assert monitor.emitted_seconds == 0.0
    assert monitor.next_query_second() is None
    hal.stop_output_stream()
    # Clearing an observer before the next model stream disables observation.
    hal.set_model_audio_observer(None)
    hal.enqueue_audio(tone, 16000)
    backend.streams[-1].emit()
    assert monitor.emitted_seconds == 0.0
    hal.shutdown()


@pytest.mark.parametrize("duplex", [True, False])
def test_convergence_warmup_counts_rendered_resampled_mono_once(audio, duplex):
    hal, backend = audio
    if not duplex:
        hal.set_output_device(2)

    async def read_convergence():
        return True

    monitor = AECConvergenceMonitor(
        XVFHostAdapter(Path("/unused-xvf-host")),
        poll_interval_seconds=0.001,
        read_convergence=read_convergence,
    )
    hal.set_model_audio_observer(monitor.observe)

    async def scenario():
        convergence = asyncio.create_task(monitor.run())
        await asyncio.sleep(0)
        if duplex:
            hal.start_input_stream()
        # Five seconds at Gemini's source rate become exactly 80,000 mono
        # hardware frames, not 120,000 source frames or 160,000 stereo frames.
        hal.enqueue_audio(struct.pack("<h", 1234) * 120000, 24000)
        stream = backend.streams[-1]
        assert monitor.emitted_seconds == 0.0
        assert monitor.next_query_second() is None
        for _ in range(124):
            output, _ = stream.emit()
            assert output == struct.pack("<h", 1234) * (1280 if duplex else 640)
        assert monitor.emitted_seconds == 4.96
        assert monitor.next_query_second() is None
        await asyncio.sleep(0)
        assert not convergence.done()
        stream.emit()
        assert monitor.emitted_seconds == 5.0
        assert await asyncio.wait_for(convergence, timeout=1) == 5.0
        # Empty callbacks render padding, not additional model duration.
        stream.emit()
        stream.emit()
        assert monitor.emitted_seconds == 5.0
        assert monitor.next_query_second() is None
        hal.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("duplex", [True, False])
def test_convergence_excludes_partial_padding_and_interrupted_backlog(audio, duplex):
    hal, backend = audio
    if not duplex:
        hal.set_output_device(2)
    monitor = AECConvergenceMonitor(XVFHostAdapter(Path("/unused-xvf-host")))
    observations = []

    def observe(byte_count, format):
        observations.append((byte_count, format))
        monitor.observe(byte_count, format)

    hal.set_model_audio_observer(observe)

    async def scenario():
        if duplex:
            hal.start_input_stream()
        hal.enqueue_audio(struct.pack("<h", 1234) * 240, 24000)
        stream = backend.streams[-1]
        output, _ = stream.emit()
        channels = 2 if duplex else 1
        assert output == (struct.pack("<h", 1234) * 160 * channels + bytes(480 * 2 * channels))
        assert observations == [(320, PCMFormat(16000, 1, 2))]
        assert monitor.emitted_seconds == 0.01
        hal.enqueue_audio(struct.pack("<h", 2345) * 24000, 24000)
        hal.clear_playback()
        output, _ = stream.emit()
        assert output == bytes(640 * 2 * channels)
        assert observations == [
            (320, PCMFormat(16000, 1, 2)),
            (0, PCMFormat(16000, 1, 2)),
        ]
        assert monitor.emitted_seconds == 0.01
        assert monitor.next_query_second() is None
        hal.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("duplex", [True, False])
def test_convergence_excludes_overflow_discarded_backlog(audio, duplex):
    hal, backend = audio
    hal._playback = InterruptiblePCMBuffer(
        format=PCMFormat(sample_rate=16000, channels=1, sample_width=2),
        capacity_bytes=1280,
    )
    if not duplex:
        hal.set_output_device(2)
    monitor = AECConvergenceMonitor(XVFHostAdapter(Path("/unused-xvf-host")))
    hal.set_model_audio_observer(monitor.observe)

    async def scenario():
        if duplex:
            hal.start_input_stream()
        hal.enqueue_audio(struct.pack("<h", 1111) * 641, 16000)
        hal.finish_turn()
        # The new turn displaces all queued audio before physical rendering.
        hal.enqueue_audio(struct.pack("<h", 2222) * 641, 16000)
        assert hal.health_snapshot()["playback_overflow_bytes"] == 1280
        assert monitor.emitted_seconds == 0.0
        stream = backend.streams[-1]
        output, _ = stream.emit()
        assert output == struct.pack("<h", 2222) * (1280 if duplex else 640)
        assert monitor.emitted_seconds == 0.04
        hal.clear_playback()
        stream.emit()
        assert monitor.emitted_seconds == 0.04
        assert monitor.next_query_second() is None
        hal.shutdown()

    asyncio.run(scenario())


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


@pytest.mark.parametrize("quiet_frames", [0, 8, 9, 25])
def test_production_capture_sender_gate_pcm_durations(audio, quiet_frames):
    """Real callback/channel extraction -> bounded bridge -> sender -> gate."""
    hal, backend = audio
    gate = PlaybackSpeechGate()
    agent = JaapjeAgent(hal, create_registry(), api_key="test", gate=gate)

    class Session:
        def __init__(self):
            self.sent = []
            self.delivered = asyncio.Event()

        async def send_realtime_input(self, *, audio):
            self.sent.append(audio.data)
            self.delivered.set()

    async def scenario():
        session = Session()
        agent._start_mic()
        stream = backend.streams[-1]
        # Keep physical playback active throughout, without touching a device.
        hal._playback.append(b"\x34\x12" * hal.config.input_sample_rate * 4)
        sender = asyncio.create_task(agent._audio_sender(session))
        captured_pcm = []
        opening_at = None
        released = []
        # Eight quiet frames keep the oldest active frame within 600 ms;
        # nine evict it. A long quiet prefix exercises the 800 ms pre-roll.
        levels = (
            [4000] * 6 + [100] * quiet_frames + [5000]
            if quiet_frames in (8, 9)
            else [100] * quiet_frames + [4000] * 7
        )
        try:
            for index, level in enumerate(levels):
                hardware, expected = capture_pcm(hal, level + index, duplex=True)
                captured_pcm.append(expected)
                before = len(session.sent)
                session.delivered.clear()
                stream.emit(hardware)
                await asyncio.wait_for(session.delivered.wait(), 1)
                if gate.is_open:
                    opening_at = index + 1
                    released = session.sent[before:]
                    break
                assert session.sent[before:] == [bytes(len(expected))]

            frame_ms = len(captured_pcm[0]) / (2 * hal.config.input_sample_rate) * 1000
            assert frame_ms == 40
            if quiet_frames == 9:
                assert opening_at is None  # Six active frames left in the window.
                return
            assert opening_at == len(levels)
            first_active = quiet_frames if quiet_frames == 25 else 0
            actual_confirmation_ms = (opening_at - first_active) * frame_ms
            assert gate.confirmation_latency_ms == actual_confirmation_ms
            assert actual_confirmation_ms == (600 if quiet_frames == 8 else 280)
            retained_frames = min(opening_at, 800 // int(frame_ms))
            assert released == captured_pcm[-retained_frames:]
            if quiet_frames == 25:
                assert sum(map(len, released)) / (2 * hal.config.input_sample_rate) == 0.8
            # No duplicate/reordered pre-roll after opening.
            hardware, expected = capture_pcm(hal, 6000, duplex=True)
            before = len(session.sent)
            session.delivered.clear()
            stream.emit(hardware)
            await asyncio.wait_for(session.delivered.wait(), 1)
            assert session.sent[before:] == [expected]
        finally:
            sender.cancel()
            await sender
            hal.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "overrides",
    [
        {"frames_per_buffer": 1024},
        {"input_sample_rate": 24000},
        {"channels": 2},
        {"sample_width": 4},
    ],
)
def test_gate_rejects_incompatible_capture_before_opening_device(monkeypatch, overrides):
    backend = FakePortAudio(640)
    monkeypatch.setattr(pyaudio, "PyAudio", lambda: backend)
    hal = AudioHAL(AudioConfig(**overrides))
    agent = JaapjeAgent(hal, create_registry(), api_key="test", gate=PlaybackSpeechGate())
    with pytest.raises(ValueError, match="40 ms mono PCM16 capture at 16 kHz"):
        agent._start_mic()
    assert backend.streams == []


def test_gate_resets_pending_speech_across_capture_restart(audio):
    hal, backend = audio
    clock = [0.0]
    hal._playback_activity = PlaybackActivity(clock=lambda: clock[0])
    gate = PlaybackSpeechGate()
    agent = JaapjeAgent(hal, create_registry(), api_key="test", gate=gate)

    class Session:
        def __init__(self):
            self.sent = []
            self.delivered = asyncio.Event()

        async def send_realtime_input(self, *, audio):
            self.sent.append(audio.data)
            self.delivered.set()

    async def scenario():
        for cycle in range(2):
            session = Session()
            agent._start_mic()
            assert not gate.is_open
            assert gate.confirmation_latency_ms == 0
            hal._playback.append(b"\x34\x12" * hal.config.input_sample_rate)
            stream = backend.streams[-1]
            sender = asyncio.create_task(agent._audio_sender(session))
            try:
                frames = []
                for index in range(6 if cycle == 0 else 7):
                    hardware, expected = capture_pcm(hal, 4000 + cycle * 100 + index, duplex=True)
                    frames.append(expected)
                    session.delivered.clear()
                    stream.emit(hardware)
                    await asyncio.wait_for(session.delivered.wait(), 1)
                    assert gate.is_open == (index == 6)
                if cycle == 1:
                    assert session.sent[6:] == frames  # No previous session's pre-roll.
                    assert gate.confirmation_latency_ms == 280
            finally:
                sender.cancel()
                await sender
                hal.clear_playback()
                agent._stop_mic()
        # Ordinary speech still flows immediately on a fresh, silent session.
        clock[0] += 1  # Let the real 250 ms playback tail expire.
        agent._start_mic()
        hardware, expected = capture_pcm(hal, 5000, duplex=True)
        backend.streams[-1].emit(hardware)
        session = Session()
        sender = asyncio.create_task(agent._audio_sender(session))
        try:
            await asyncio.wait_for(session.delivered.wait(), 1)
            assert session.sent == [expected]
            assert not gate.is_open
        finally:
            sender.cancel()
            await sender
            hal.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "terminal", ["interrupted", "turn_complete", "already_complete", "reconnect"]
)
def test_local_barge_in_yields_before_network_and_preserves_next_reply(audio, terminal):
    hal, backend = audio
    gate = PlaybackSpeechGate()
    agent = JaapjeAgent(hal, create_registry(), api_key="test", gate=gate)

    def model_audio(value):
        return types.LiveServerMessage(
            server_content=types.LiveServerContent(
                model_turn=types.Content(
                    parts=[
                        types.Part(
                            inline_data=types.Blob(
                                data=struct.pack("<h", value) * 48000,
                                mime_type="audio/pcm;rate=24000",
                            )
                        )
                    ]
                )
            )
        )

    class Session:
        def __init__(self):
            self.responses = asyncio.Queue()
            self.received = asyncio.Event()
            self.delivered = asyncio.Event()
            self.preroll_waiting = asyncio.Event()
            self.release_network = asyncio.Event()
            self.speech_sent = asyncio.Event()
            self.sent = []

        async def send_realtime_input(self, *, audio):
            if any(audio.data) and not self.release_network.is_set():
                self.preroll_waiting.set()
                await self.release_network.wait()
            self.sent.append(audio.data)
            self.delivered.set()
            if len(self.sent) == 13:
                self.speech_sent.set()

        async def receive(self):
            while True:
                yield await self.responses.get()
                self.received.set()

        async def deliver(self, message):
            self.received.clear()
            await self.responses.put(message)
            await asyncio.wait_for(self.received.wait(), 1)

    async def scenario():
        session = Session()
        agent._start_mic()
        stream = backend.streams[-1]
        sender = asyncio.create_task(agent._audio_sender(session))
        receiver = asyncio.create_task(_receive_messages(session, agent))
        speech = []
        try:
            await session.deliver(model_audio(1200))
            if terminal == "already_complete":
                await session.deliver(
                    types.LiveServerMessage(
                        server_content=types.LiveServerContent(turn_complete=True)
                    )
                )
            for index in range(7):
                hardware, expected = capture_pcm(hal, 4000 + index, duplex=True)
                speech.append(expected)
                session.delivered.clear()
                stream.emit(hardware)
                if index < 6:
                    await asyncio.wait_for(session.delivered.wait(), 1)
            await asyncio.wait_for(session.preroll_waiting.wait(), 1)
            assert gate.is_open
            # Yield locally even when sending pre-roll is blocked and the
            # provider has not acknowledged the interruption.
            assert not hal.is_playing()
            silence = bytes(hal.config.frames_per_buffer * 4)
            rendered, _ = stream.emit(silence)
            assert rendered == silence
            if terminal != "already_complete":
                await session.deliver(model_audio(-1200))
                rendered, _ = stream.emit(silence)
                assert rendered == silence  # In-flight old audio cannot refill playback.
                if terminal == "reconnect":
                    sender.cancel()
                    receiver.cancel()
                    await asyncio.gather(sender, receiver, return_exceptions=True)
                    hal.clear_playback()
                    agent._stop_mic()
                    agent._start_mic()
                    session = Session()
                    receiver = asyncio.create_task(_receive_messages(session, agent))
                    stream = backend.streams[-1]
                    await session.deliver(model_audio(6000))
                    rendered, _ = stream.emit(silence)
                    assert rendered == struct.pack("<hh", 6000, 6000) * hal.config.frames_per_buffer
                    return
                await session.deliver(
                    types.LiveServerMessage(
                        server_content=types.LiveServerContent(**{terminal: True})
                    )
                )
            # A completed provider turn can leave seconds of queued playback.
            # In that case no Interrupted acknowledgement is required for new audio.
            await session.deliver(model_audio(6000))
            rendered, _ = stream.emit(silence)
            assert rendered == struct.pack("<hh", 6000, 6000) * hal.config.frames_per_buffer
            session.release_network.set()
            await asyncio.wait_for(session.speech_sent.wait(), 1)
            assert session.sent[:6] == [bytes(len(speech[0]))] * 6
            assert session.sent[6:13] == speech
        finally:
            sender.cancel()
            receiver.cancel()
            await asyncio.gather(sender, receiver, return_exceptions=True)
            hal.clear_playback()
            hal.shutdown()

    asyncio.run(scenario())
