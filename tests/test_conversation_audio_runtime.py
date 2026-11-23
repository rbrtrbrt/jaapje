"""Conversation recording crosses actual HAL callbacks, not generated/queued PCM."""

import asyncio
import os
import struct
import time

import pyaudio
import pytest
from test_audio import FakePortAudio

from jaapje.audio import AudioConfig, AudioHAL


@pytest.mark.parametrize("duplex", [True, False], ids=["duplex", "split"])
def test_recording_observes_asr_input_and_post_gain_output_only_when_callbacks_render(
    monkeypatch, duplex
):
    async def scenario():
        hal = AudioHAL(AudioConfig(playback_prebuffer_ms=0))
        backend = FakePortAudio(hal.config.frames_per_buffer)
        monkeypatch.setattr(pyaudio, "PyAudio", lambda: backend)
        hal.set_input_device(1)
        hal.set_output_device(1 if duplex else 2)
        inputs = []
        outputs = []
        hal.set_conversation_audio_observers(
            capture=lambda pcm, at_ns: inputs.append((pcm, at_ns)),
            playback=lambda pcm, at_ns: outputs.append((pcm, at_ns)),
        )
        hal.set_speech_gain(0.5)
        frames = hal.config.frames_per_buffer
        # The streaming interpolator retains one look-ahead sample.
        source = struct.pack("<h", 2000) * (frames + 1)
        microphone = struct.pack("<h", 321) * frames
        device_input = struct.pack("<hh", -123, 321) * frames if duplex else microphone
        try:
            hal.start_input_stream()
            hal.enqueue_audio(source, 16000)
            assert inputs == []
            assert outputs == [], "Queued but unrendered model audio must not be archived"
            if duplex:
                rendered, _ = backend.streams[0].emit(device_input)
            else:
                backend.streams[0].emit(device_input)
                rendered, _ = backend.streams[-1].emit()
            captured = await hal.receive_capture()
            assert inputs == [(microphone, captured.chunk.captured_at_ns)]
            assert len(outputs) == 1
            assert outputs[0][0] == struct.pack("<h", 1000) * frames
            expected_device = (
                struct.pack("<hh", 1000, 1000) * frames
                if duplex else struct.pack("<h", 1000) * frames
            )
            assert rendered == expected_device
        finally:
            hal.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("duplex", [True, False], ids=["duplex", "split"])
@pytest.mark.parametrize(
    "status, reason",
    [(pyaudio.paInputOverflow, "input_overflow"),
     (pyaudio.paOutputUnderflow, "output_underflow")],
)
def test_hardware_loss_marks_recording_incomplete_without_stopping_audio_callbacks(
    monkeypatch, tmp_path, duplex, status, reason
):
    from jaapje.conversation_archive import ArchiveConfig, ConversationArchive

    async def scenario():
        config = ArchiveConfig(tmp_path / "audio")
        archive = ConversationArchive(config)
        assert await asyncio.to_thread(archive.wait_ready)
        assert (await asyncio.to_thread(
            archive.set_enabled, True, archive.snapshot()["revision"]
        ))["status"] == "ok"
        hal = AudioHAL(AudioConfig(playback_prebuffer_ms=0))
        backend = FakePortAudio(hal.config.frames_per_buffer)
        monkeypatch.setattr(pyaudio, "PyAudio", lambda: backend)
        hal.set_input_device(1)
        hal.set_output_device(1 if duplex else 2)
        try:
            hal.set_conversation_audio_observers(
                capture=archive.capture_input, playback=archive.capture_output,
                loss=archive.mark_incomplete,
            )
            recording = archive.begin(
                "hardware-loss", started_at_ns=time.monotonic_ns(),
                timestamp_utc="2026-11-16T10:00:00Z",
            )
            assert recording is not None
            hal.start_input_stream()
            source = struct.pack("<h", 1000) * (hal.config.frames_per_buffer + 1)
            hal.enqueue_audio(source, 16000)
            hardware = (
                struct.pack("<hh", -123, 321) * hal.config.frames_per_buffer
                if duplex else struct.pack("<h", 321) * hal.config.frames_per_buffer
            )
            stream = (
                backend.streams[0] if duplex or status == pyaudio.paInputOverflow
                else backend.streams[-1]
            )
            rendered, callback_status = stream.options["stream_callback"](
                hardware if stream.options.get("input") else None,
                backend.frames, {}, status,
            )
            assert callback_status == pyaudio.paContinue
            if duplex or status == pyaudio.paInputOverflow:
                capture = await hal.receive_capture()
                assert capture.chunk.data == struct.pack("<h", 321) * backend.frames
            if duplex or status == pyaudio.paOutputUnderflow:
                assert rendered is not None and any(rendered)
            archive.finish(recording)
        finally:
            hal.shutdown()
            assert await archive.close()
        reopened = ConversationArchive(config)
        try:
            assert await asyncio.to_thread(reopened.wait_ready)
            detail = await asyncio.to_thread(reopened.recording, recording)
            assert detail["complete"] is False
            assert reason in detail["gap_reasons"]
            asset = await asyncio.to_thread(reopened.open_audio, recording)
            assert asset is not None
            os.close(asset.fd)
        finally:
            assert await reopened.close()

    asyncio.run(scenario())
