import asyncio
import struct
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

from google.genai import types
from test_activation import frame
from test_activation_runtime import HAL, Detector

from jaapje import agent as runtime
from jaapje.activation import CommandUnavailableError, LocalWakeListener
from jaapje.agent import JaapjeAgent
from jaapje.content_host import ContentHost
from jaapje.conversation_archive import ArchiveConfig, ConversationArchive
from jaapje.tools import ToolRegistry


def test_enabling_during_failed_setup_records_only_the_next_activation(monkeypatch, tmp_path):
    class ObservedHAL(HAL):
        def set_conversation_audio_observers(self, *, capture, playback, loss=None):
            self.capture_observer = capture
            self.playback_observer = playback

        async def receive_capture(self):
            captured = await super().receive_capture()
            self.capture_observer(captured.chunk.data, captured.chunk.captured_at_ns)
            self.last_sequence = captured.chunk.sequence
            return captured

    async def scenario():
        config = ArchiveConfig(tmp_path / "audio")
        archive = ConversationArchive(config)
        assert await asyncio.to_thread(archive.wait_ready)
        assert archive.snapshot()["enabled"] is False
        hal = ObservedHAL()
        hal.last_sequence = -1
        host = ContentHost()
        setup_waiting, fail_setup = asyncio.Event(), asyncio.Event()
        repeated, second_connected = asyncio.Event(), asyncio.Event()
        repeat_admission = []
        connection_admissions = []
        original_wait = LocalWakeListener.wait_initial_quiet
        waits = 0

        async def wait_or_fail(listener, **kwargs):
            nonlocal waits
            waits += 1
            if waits == 1:
                setup_waiting.set()
                await fail_setup.wait()
                raise CommandUnavailableError("isolated retained-input failure")
            await original_wait(listener, **kwargs)

        async def repeat_guidance():
            repeat_admission.append(archive.snapshot()["active_recording"])
            hal.playback_observer(struct.pack("<h", -2000) * 640, time.monotonic_ns())
            repeated.set()

        agent = JaapjeAgent(
            hal, ToolRegistry(), "test", detector=Detector(), host=host,
            recordings=archive, repeat_guidance=repeat_guidance,
        )

        class Session:
            async def send_realtime_input(self, **kwargs):
                pass

            async def send_tool_response(self, **kwargs):
                pass

            async def receive(self):
                second_connected.set()
                yield types.LiveServerMessage(tool_call=types.LiveServerToolCall(
                    function_calls=[types.FunctionCall(name="end_conversation", id="end", args={})]
                ))
                await asyncio.Event().wait()

        class Client:
            def __init__(self, **kwargs):
                self.aio = SimpleNamespace(
                    live=SimpleNamespace(connect=self.connect), aclose=self.aclose
                )

            @asynccontextmanager
            async def connect(self, **kwargs):
                connection_admissions.append(archive.snapshot()["active_recording"])
                yield Session()

            async def aclose(self):
                pass

            def close(self):
                pass

        monkeypatch.setattr(runtime.genai, "Client", Client)
        monkeypatch.setattr(LocalWakeListener, "wait_initial_quiet", wait_or_fail)

        async def put(sequence, value=0):
            await hal.capture.put(frame(sequence, value))
            async with asyncio.timeout(1):
                while hal.last_sequence != sequence:
                    await asyncio.sleep(0.001)

        async def idle():
            async with asyncio.timeout(2):
                while host.activation is not None:
                    await asyncio.sleep(0.001)

        task = asyncio.create_task(agent.run_session())
        try:
            for sequence in range(10):
                await put(sequence)
            await put(10, 10000)
            await asyncio.wait_for(setup_waiting.wait(), 2)
            enabled = await asyncio.to_thread(
                archive.set_enabled, True, archive.snapshot()["revision"]
            )
            assert enabled["status"] == "ok"
            fail_setup.set()
            await asyncio.wait_for(repeated.wait(), 2)
            await idle()
            assert repeat_admission == [None], "Enabling cannot revive the failed activation"
            for sequence in range(11, 21):
                await put(sequence)
            await put(21, 10000)
            for sequence in range(22, 32):
                await put(sequence)
            await asyncio.wait_for(second_connected.wait(), 2)
            await idle()
            assert len(connection_admissions) == 2
            assert connection_admissions[0] is None
            assert connection_admissions[1] is not None
        finally:
            fail_setup.set()
            agent.request_shutdown()
            await asyncio.wait_for(task, 3)
            await agent.shutdown()
            assert await archive.close()

        reopened = ConversationArchive(config)
        try:
            assert await asyncio.to_thread(reopened.wait_ready)
            rows = await asyncio.to_thread(reopened.list_recordings)
            assert len(rows["items"]) == 1
            assert rows["items"][0]["id"] == connection_admissions[1]
        finally:
            assert await reopened.close()

    asyncio.run(scenario())
