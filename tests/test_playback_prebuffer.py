"""Playback policy exercised through real HAL enqueue and PortAudio callbacks."""

import asyncio
import struct

import pyaudio
import pytest
from test_audio import FakePortAudio, capture_pcm

from jaapje.audio import AudioConfig, AudioHAL, PlaybackSpeechGate
from jaapje.config import ConfigurationError
from jaapje.playback import PlaybackActivity


def pcm(value, frames):
    return struct.pack("<h", value) * frames


@pytest.fixture(params=[False, True], ids=["separate", "duplex"])
def playback(monkeypatch, request):
    config = AudioConfig()
    backend = FakePortAudio(config.frames_per_buffer)
    monkeypatch.setattr(pyaudio, "PyAudio", lambda: backend)
    hal = AudioHAL(config)
    hal.set_input_device(1)
    hal.set_output_device(1 if request.param else 2)
    yield hal, backend, request.param
    hal.shutdown()


def render(backend, duplex):
    data, status = backend.streams[-1].emit()
    assert status == pyaudio.paContinue
    if duplex:
        samples = struct.unpack(f"<{len(data) // 2}h", data)
        assert samples[::2] == samples[1::2]
        return struct.pack(f"<{len(samples) // 2}h", *samples[::2])
    return data


def run_scenario(hal, scenario):
    async def managed():
        try:
            await scenario()
        finally:
            hal.shutdown()

    asyncio.run(managed())


def test_default_prebuffer_releases_at_800ms_in_original_order(playback):
    hal, backend, duplex = playback

    async def scenario():
        if duplex:
            hal.start_input_stream()
        # The streaming resampler holds one lookahead sample. These inputs
        # produce exactly 12,799 frames, one below the default 800 ms target.
        expected = pcm(1111, 640) + pcm(2222, 12159)
        hal.enqueue_audio(expected + pcm(2222, 1), 16000)
        for _ in range(3):
            assert render(backend, duplex) == bytes(1280)
        assert hal.health_snapshot()["playback_queue_bytes"] == len(expected)
        assert hal.seconds_since_playback_start() is None
        assert hal.health_snapshot()["playback_underruns"] == 0
        hal.enqueue_audio(pcm(2222, 1), 16000)
        actual = b"".join(render(backend, duplex) for _ in range(20))
        assert actual == expected + pcm(2222, 1)
        assert hal.seconds_since_playback_start() is not None
        hal.finish_turn()
        assert render(backend, duplex) == bytes(1280)
        assert hal.health_snapshot()["playback_underruns"] == 0

    run_scenario(hal, scenario)


def test_paced_local_chunks_bypass_jitter_wait_and_preserve_resampler(playback):
    hal, backend, duplex = playback

    async def scenario():
        if duplex:
            hal.start_input_stream()
        hal.enqueue_local_audio(pcm(1111, 641), 16000)
        assert render(backend, duplex) == pcm(1111, 640)
        hal.enqueue_local_audio(pcm(2222, 640), 16000)
        assert render(backend, duplex) == pcm(1111, 1) + pcm(2222, 639)
        hal.finish_turn()
        # Returning to conversational production restores the configured wait.
        hal.enqueue_audio(pcm(3333, 101), 16000)
        assert render(backend, duplex) == bytes(1280)
        assert hal.health_snapshot()["playback_queue_bytes"] == 200

    run_scenario(hal, scenario)


def test_confirmed_same_turn_starvation_restarts_prebuffer(playback):
    hal, backend, duplex = playback

    async def scenario():
        if duplex:
            hal.start_input_stream()
        hal.enqueue_audio(pcm(1234, 12801), 16000)
        for _ in range(20):
            assert render(backend, duplex) == pcm(1234, 640)
        # Merely exhausting an open turn is not yet a confirmed underrun.
        assert render(backend, duplex) == bytes(1280)
        assert hal.health_snapshot()["playback_underruns"] == 0
        hal.enqueue_audio(pcm(1234, 12799), 16000)
        assert hal.health_snapshot()["playback_underruns"] == 1
        for _ in range(3):
            assert render(backend, duplex) == bytes(1280)
        hal.enqueue_audio(pcm(1234, 1), 16000)
        assert render(backend, duplex) == pcm(1234, 640)
        assert hal.health_snapshot()["playback_underruns"] == 1
        hal.finish_turn()

    run_scenario(hal, scenario)


def test_completed_short_turn_releases_immediately_without_padding_underrun(playback):
    hal, backend, duplex = playback

    async def scenario():
        if duplex:
            hal.start_input_stream()
        hal.enqueue_audio(pcm(2345, 101), 16000)
        assert render(backend, duplex) == bytes(1280)
        hal.finish_turn()
        assert render(backend, duplex) == pcm(2345, 100) + bytes(1080)
        for _ in range(3):
            assert render(backend, duplex) == bytes(1280)
        hal.enqueue_audio(pcm(3456, 101), 16000)
        assert render(backend, duplex) == bytes(1280)
        hal.finish_turn()
        assert render(backend, duplex) == pcm(3456, 100) + bytes(1080)
        assert hal.health_snapshot()["playback_underruns"] == 0

    run_scenario(hal, scenario)


@pytest.mark.parametrize("restart_capture", [False, True], ids=["new-turn", "new-session"])
def test_interruption_discards_buffered_audio_across_turn_or_session(playback, restart_capture):
    hal, backend, duplex = playback

    async def scenario():
        if duplex:
            hal.start_input_stream()
        hal.enqueue_audio(pcm(1111, 1001), 16000)
        assert render(backend, duplex) == bytes(1280)
        hal.clear_playback()
        assert hal.health_snapshot()["playback_queue_bytes"] == 0
        assert render(backend, duplex) == bytes(1280)
        if restart_capture:
            if duplex:
                hal.stop_input_stream()
                hal.start_input_stream()
            else:
                hal.stop_output_stream()
        hal.enqueue_audio(pcm(2222, 101), 16000)
        assert render(backend, duplex) == bytes(1280)
        hal.finish_turn()
        assert render(backend, duplex) == pcm(2222, 100) + bytes(1080)
        assert hal.health_snapshot()["playback_underruns"] == 0

    run_scenario(hal, scenario)


def test_capture_bypasses_gate_during_prebuffer_and_retains_physical_tail(playback):
    hal, backend, duplex = playback
    clock = [10.0]
    hal._playback_activity = PlaybackActivity(clock=lambda: clock[0])
    gate = PlaybackSpeechGate()

    async def scenario():
        hal.start_input_stream()
        capture_stream = backend.streams[-1]
        hal.enqueue_audio(pcm(1234, 101), 16000)
        hardware, near = capture_pcm(hal, 100, duplex=duplex)

        async def capture():
            capture_stream.emit(hardware)
            captured = await hal.receive_capture()
            return captured.playback_active, gate.process(
                captured.chunk.data, playback_active=captured.playback_active
            )

        if not duplex:
            assert render(backend, duplex) == bytes(1280)
        active, forwarded = await capture()
        assert active is False
        assert forwarded == [near]
        hal.finish_turn()
        if not duplex:
            render(backend, duplex)
        active, forwarded = await capture()
        assert active is True
        assert forwarded == [bytes(len(near))]
        # Clear queue immediately, but do not erase an already emitted tail.
        hal.clear_playback()
        clock[0] = 10.249
        assert (await capture())[0] is True
        clock[0] = 10.251
        active, forwarded = await capture()
        assert active is False
        assert forwarded == [near]

    run_scenario(hal, scenario)


@pytest.mark.parametrize("value", [-1, 1.5, "800", True, False, None])
def test_invalid_prebuffer_duration_is_configuration_error(value):
    with pytest.raises(ConfigurationError, match="prebuffer"):
        AudioConfig(playback_prebuffer_ms=value)


def test_zero_disables_initial_and_restart_prebuffer(monkeypatch):
    backend = FakePortAudio(640)
    monkeypatch.setattr(pyaudio, "PyAudio", lambda: backend)
    hal = AudioHAL(AudioConfig(playback_prebuffer_ms=0))
    try:
        hal.enqueue_audio(pcm(1234, 101), 16000)
        assert render(backend, False) == pcm(1234, 100) + bytes(1080)
        hal.enqueue_audio(pcm(1234, 100), 16000)
        assert render(backend, False) == pcm(1234, 100) + bytes(1080)
        assert hal.health_snapshot()["playback_underruns"] == 1
    finally:
        hal.shutdown()


def test_threshold_rounds_up_using_actual_hardware_rate(monkeypatch):
    backend = FakePortAudio(1)
    monkeypatch.setattr(pyaudio, "PyAudio", lambda: backend)
    hal = AudioHAL(
        AudioConfig(playback_prebuffer_ms=1, playback_hardware_rate=11025, frames_per_buffer=1)
    )
    try:
        # 1 ms at 11,025 Hz needs 12 whole mono frames, not 11 or 16.
        hal.enqueue_audio(pcm(1234, 12), 11025)
        assert render(backend, False) == bytes(2)
        assert hal.health_snapshot()["playback_queue_bytes"] == 22
        hal.enqueue_audio(pcm(1234, 1), 11025)
        assert render(backend, False) == pcm(1234, 1)
    finally:
        hal.shutdown()


def test_exact_capacity_prebuffer_releases_and_larger_duration_fails_before_backend(monkeypatch):
    backend = FakePortAudio(1)
    monkeypatch.setattr(pyaudio, "PyAudio", lambda: backend)
    # Bound the real ring's capacity to 32 mono frames so both sides of the
    # capacity boundary can be exercised without processing 26 minutes of PCM.
    monkeypatch.setattr("jaapje.audio.MAX_PLAYBACK_BYTES", 64)
    rate = 32000
    hal = AudioHAL(
        AudioConfig(playback_prebuffer_ms=1, playback_hardware_rate=rate, frames_per_buffer=1)
    )
    try:
        hal.enqueue_audio(pcm(1234, 32), rate)
        assert render(backend, False) == bytes(2)
        hal.enqueue_audio(pcm(1234, 1), rate)
        assert render(backend, False) == pcm(1234, 1)
        assert hal.health_snapshot()["playback_overflows"] == 0
    finally:
        hal.shutdown()

    def unexpected_backend():
        pytest.fail("invalid prebuffer must fail before constructing PortAudio")

    monkeypatch.setattr(pyaudio, "PyAudio", unexpected_backend)
    with pytest.raises(ConfigurationError, match="prebuffer"):
        AudioHAL(AudioConfig(playback_prebuffer_ms=2, playback_hardware_rate=rate))
