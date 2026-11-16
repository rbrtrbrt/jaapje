"""Privacy and lifecycle at the local-wake/conversation-recording seam."""

import asyncio
import os
import struct
import time
import wave
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

from google.genai import types
from test_activation import frame
from test_activation_runtime import HAL, Detector

from jaapje.activation import LocalWakeListener
from jaapje.agent import JaapjeAgent
from jaapje.content_host import ContentHost
from jaapje.tools import ToolRegistry


def test_recording_preroll_excludes_previous_room_speech_without_consuming_the_command():
    async def scenario():
        incoming = asyncio.Queue()
        listener = LocalWakeListener(incoming.get, Detector(), threshold_dbfs=-26)
        listener.start()
        try:
            await incoming.put(frame(0, 5000))
            for sequence in range(1, 11):
                await incoming.put(frame(sequence))
                await asyncio.sleep(0.002)
            await incoming.put(frame(11, 10000))
            wake = await asyncio.wait_for(listener.wait_wake(), 1)
            listener.activate(wake)
            retained = listener.recording_preroll()
            assert [captured.chunk.sequence for captured in retained] == [11]
            assert retained[0].chunk.data == frame(11, 10000).chunk.data
            assert (await listener.receive()).chunk.sequence == 11
            listener.release()
            assert listener.recording_preroll() == ()
        finally:
            await listener.close()

    asyncio.run(scenario())


def test_activation_archive_keeps_wake_and_gate_suppressed_speech_but_not_idle_room_audio(
    monkeypatch, tmp_path
):
    from jaapje import agent as runtime
    from jaapje.conversation_archive import ArchiveConfig, ConversationArchive

    class RecordingHAL(HAL):
        def set_conversation_audio_observers(self, *, capture, playback, loss=None):
            self.capture_observer = capture
            self.playback_observer = playback

        async def receive_capture(self):
            captured = await super().receive_capture()
            if self.capture_observer is not None:
                self.capture_observer(captured.chunk.data, captured.chunk.captured_at_ns)
            self.last_sequence = captured.chunk.sequence
            return captured

    async def scenario():
        from jaapje.audio import PlaybackSpeechGate

        config = ArchiveConfig(tmp_path / "recordings")
        archive = ConversationArchive(config)
        assert await asyncio.to_thread(archive.wait_ready)
        enabled = await asyncio.to_thread(
            archive.set_enabled, True, expected_revision=archive.snapshot()["revision"]
        )
        assert enabled["status"] == "ok"
        hal = RecordingHAL()
        hal.capture_observer = None
        hal.last_sequence = -1
        host = ContentHost()
        try:
            agent = JaapjeAgent(
                hal, ToolRegistry(), "test", detector=Detector(), host=host,
                gate=PlaybackSpeechGate(), recordings=archive,
            )
        except BaseException:
            await archive.close()
            raise
        initial_sent = asyncio.Event()
        followup_sent = asyncio.Event()
        end = asyncio.Event()
        uploaded = []

        class Session:
            async def send_realtime_input(self, *, audio):
                uploaded.append(audio.data)
                if len(uploaded) == 11:
                    initial_sent.set()
                if audio.data == struct.pack("<h", 2222) * 640:
                    followup_sent.set()

            async def send_tool_response(self, **kwargs):
                pass

            async def receive(self):
                await end.wait()
                yield types.LiveServerMessage(tool_call=types.LiveServerToolCall(
                    function_calls=[types.FunctionCall(
                        name="end_conversation", id="end", args={}
                    )]
                ))
                await asyncio.Event().wait()

        class Client:
            def __init__(self, **kwargs):
                self.aio = SimpleNamespace(
                    live=SimpleNamespace(connect=self.connect), aclose=self.aclose
                )

            @asynccontextmanager
            async def connect(self, **kwargs):
                yield Session()

            async def aclose(self):
                pass

            def close(self):
                pass

        monkeypatch.setattr(runtime.genai, "Client", Client)
        origin = time.monotonic_ns()

        async def put(sequence, value=0, *, playing=False):
            captured = frame(sequence, value)
            captured = replace(
                captured,
                chunk=replace(captured.chunk, captured_at_ns=origin + sequence * 40_000_000),
                playback_active=playing,
            )
            await hal.capture.put(captured)
            async with asyncio.timeout(1):
                while hal.last_sequence != sequence:
                    await asyncio.sleep(0.001)

        task = asyncio.create_task(agent.run_session())
        try:
            await put(0, 3333)
            for sequence in range(1, 11):
                await put(sequence)
            await put(11, 10000)
            for sequence in range(12, 22):
                await put(sequence)
            await asyncio.wait_for(initial_sent.wait(), 2)
            await put(22, 5000, playing=True)
            await put(23, 2222)
            await asyncio.wait_for(followup_sent.wait(), 2)
            assert struct.pack("<h", 5000) * 640 not in uploaded
            end.set()
            async with asyncio.timeout(2):
                while host.activation is not None:
                    await asyncio.sleep(0.001)
            await put(24, 9000)
        finally:
            agent.request_shutdown()
            await asyncio.wait_for(task, 3)
            await agent.shutdown()
            assert await archive.close()

        reopened = ConversationArchive(config)
        try:
            assert await asyncio.to_thread(reopened.wait_ready)
            rows = await asyncio.to_thread(reopened.list_recordings)
            assert len(rows["items"]) == 1
            item = rows["items"][0]
            assert item["outcome"] == "completed"
            assert item["transcript_run_id"] is not None
            assert item["transcript_session_id"] is not None
            asset = await asyncio.to_thread(reopened.open_audio, item["id"])
            assert asset is not None
            with os.fdopen(asset.fd, "rb") as handle, wave.open(handle, "rb") as recording:
                assert recording.getnchannels() == 2
                pcm = recording.readframes(recording.getnframes())
            left = struct.unpack(f"<{len(pcm) // 2}h", pcm)[::2]
            assert left[:640] == (10000,) * 640
            assert left[11 * 640:12 * 640] == (5000,) * 640
            assert left[12 * 640:13 * 640] == (2222,) * 640
            assert 3333 not in left
            assert 9000 not in left
        finally:
            assert await reopened.close()

    asyncio.run(scenario())
