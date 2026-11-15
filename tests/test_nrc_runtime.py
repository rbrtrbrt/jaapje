import asyncio
import contextlib
import copy
import json
import os
import struct
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from google.genai import types

from jaapje import agent as agent_module
from jaapje.agent import JaapjeAgent, _handle_tool_calls, _receive_loop
from jaapje.audio import PlaybackSpeechGate
from jaapje.capture import CapturedAudio
from jaapje.domain import AudioChunk, PCMFormat
from jaapje.gemini_events import FunctionCallRequest, ToolCall, ToolCancellation, decode
from jaapje.memory import MemoryStore, MemoryWorker
from jaapje.tools import create_registry
from providers.nrc.module.service import NRCProvider


def registry_for(reader=None):
    """These tests never call memory tools; the worker only completes the registry."""
    memory = MemoryWorker(MemoryStore(Path(os.environ["JAAPJE_MEMORY_ROOT"])))
    return create_registry(memory, reader)


class LocalReader:
    def __init__(self, order=None):
        self.events = asyncio.Queue()
        self.is_playing = False
        self.gates = []
        self.interrupted = asyncio.Event()
        self.calls = []
        self.cancelled = asyncio.Event()
        self.cancelled_calls = []
        self.called = asyncio.Event()
        self.order = order if order is not None else []

    def conversation(self, active):
        self.gates.append(active)
        if active:
            self.is_playing = False

    def interrupt(self):
        self.order.append("interrupt")
        self.is_playing = False
        self.interrupted.set()

    async def call(self, name, args, *, function_call_id=None):
        self.calls.append((name, args, function_call_id))
        self.called.set()
        return {"status": "accepted", "job_id": "job-one"}

    def cancel_calls(self, ids):
        self.cancelled_calls.append(ids)
        self.cancelled.set()

    async def close(self):
        self.order.append("provider-close")


class RuntimeAudio:
    def __init__(self, order=None):
        self.config = SimpleNamespace(output_gain=1.0)
        self.capture = asyncio.Queue()
        self.playing = False
        self.order = order if order is not None else []
        self.finished = asyncio.Event()

    def start_input_stream(self):
        self.order.append("input-start")

    async def receive_capture(self):
        return await self.capture.get()

    def is_playing(self):
        return self.playing

    def enqueue_audio(self, pcm, sample_rate):
        self.playing = True
        self.order.append("model-audio")

    def clear_playback(self):
        self.playing = False
        self.order.append("clear")

    def seconds_since_playback_start(self):
        return None

    def finish_turn(self):
        self.finished.set()

    def flush_audio(self):
        self.order.append("drain")

    def shutdown(self):
        self.order.append("hal-close")


class LiveWire:
    def __init__(self):
        self.inbound = asyncio.Queue()
        self.sent = []
        self.outbound = asyncio.Queue()
        self.entered = asyncio.Event()
        self.three_sent = asyncio.Event()
        self.concurrent = 0
        self.maximum_concurrent = 0

    async def receive(self):
        while True:
            yield await self.inbound.get()

    async def _send(self, kind, payload):
        self.concurrent += 1
        self.maximum_concurrent = max(self.maximum_concurrent, self.concurrent)
        self.entered.set()
        try:
            await asyncio.sleep(0.01)
            self.sent.append((kind, payload))
            self.outbound.put_nowait((kind, payload))
            if len(self.sent) >= 3:
                self.three_sent.set()
        finally:
            self.concurrent -= 1

    async def send_realtime_input(self, **kwargs):
        await self._send("mic", kwargs)

    async def send_tool_response(self, **kwargs):
        await self._send("tool", kwargs)

    async def send_client_content(self, **kwargs):
        await self._send("event", kwargs)


def capture(value=0, *, playback=False):
    return CapturedAudio(
        chunk=AudioChunk(
            data=struct.pack("<640h", *([value] * 640)),
            format=PCMFormat(16000, 1, 2),
            captured_at_ns=time.monotonic_ns(),
            sequence=0,
        ),
        playback_active=playback,
    )


async def cancel(*tasks):
    for task in tasks:
        task.cancel()
    for task in tasks:
        with contextlib.suppress(asyncio.CancelledError):
            await task


def test_completion_event_waits_for_physical_model_drain_and_keeps_origin():
    async def scenario():
        reader = LocalReader()
        audio = RuntimeAudio()
        agent = JaapjeAgent(audio, registry_for(reader), api_key="test")
        session = LiveWire()
        receiver = asyncio.create_task(_receive_loop(session, agent))
        events = asyncio.create_task(agent._nrc_events(session))
        try:
            await session.inbound.put(
                types.LiveServerMessage(
                    server_content=types.LiveServerContent(
                        model_turn=types.Content(
                            parts=[
                                types.Part(
                                    inline_data=types.Blob(
                                        data=b"\x01\x00" * 40, mime_type="audio/pcm;rate=24000"
                                    )
                                )
                            ]
                        ),
                        turn_complete=True,
                    )
                )
            )
            await asyncio.wait_for(audio.finished.wait(), 1)
            await reader.events.put(
                {
                    "kind": "nrc_job_completed",
                    "job_id": "job-one",
                    "operation_id": "operation-one",
                    "origin_function_call_id": "fc-one",
                    "result": {"status": "ready"},
                }
            )
            await asyncio.sleep(0.09)
            assert session.sent == []
            assert reader.gates[-1] is True
            audio.playing = False
            await asyncio.wait_for(session.entered.wait(), 1)
            await asyncio.sleep(0.02)
            kind, payload = session.sent[0]
            assert kind == "event"
            assert payload["turn_complete"] is True
            assert payload["turns"].role == "user"
            event = json.loads(payload["turns"].parts[0].text)
            assert event["origin_function_call_id"] == "fc-one"
            assert event["result"] == {"status": "ready"}
        finally:
            await cancel(receiver, events)

    asyncio.run(scenario())


def test_article_playback_does_not_pause_itself_or_accept_host_events():
    async def scenario():
        reader = LocalReader()
        reader.is_playing = True
        audio = RuntimeAudio()
        audio.playing = True
        agent = JaapjeAgent(audio, registry_for(reader), api_key="test")
        session = LiveWire()
        await reader.events.put({"kind": "nrc_job_completed", "job_id": "one"})
        events = asyncio.create_task(agent._nrc_events(session))
        try:
            await asyncio.sleep(0.09)
            assert reader.is_playing
            assert reader.gates and not any(reader.gates)
            assert session.sent == []
        finally:
            await cancel(events)

    asyncio.run(scenario())


def test_microphone_tool_and_host_event_sends_share_one_wire_lock():
    async def scenario():
        reader = LocalReader()
        audio = RuntimeAudio()
        agent = JaapjeAgent(audio, registry_for(reader), api_key="test")
        agent.transcript.start_session()
        session = LiveWire()
        await reader.events.put({"kind": "nrc_job_completed", "job_id": "one"})
        events = asyncio.create_task(agent._nrc_events(session))
        await asyncio.wait_for(session.entered.wait(), 1)
        await audio.capture.put(capture())
        sender = asyncio.create_task(agent._audio_sender(session))
        tool = asyncio.create_task(
            _handle_tool_calls(
                session, ToolCall((FunctionCallRequest("nrc_status", {}, "fc-original"),)), agent
            )
        )
        try:
            await asyncio.wait_for(session.three_sent.wait(), 1)
            assert session.maximum_concurrent == 1
            assert {kind for kind, _ in session.sent} == {"mic", "event", "tool"}
            assert reader.calls == [("nrc_status", {}, "fc-original")]
            response = next(payload for kind, payload in session.sent if kind == "tool")
            assert response["function_responses"][0].id == "fc-original"
            assert response["function_responses"][0].response["result"]["status"] == "accepted"
        finally:
            await cancel(sender, events, tool)

    asyncio.run(scenario())


def test_local_barge_in_interrupts_reader_before_waiting_for_network_lock():
    async def scenario():
        order = []
        reader = LocalReader(order)
        reader.is_playing = True
        audio = RuntimeAudio(order)
        gate = PlaybackSpeechGate()
        frame = capture(4000, playback=True)
        for _ in range(gate.required_frames - 1):
            gate.process(frame.chunk.data, playback_active=True)
        agent = JaapjeAgent(audio, registry_for(reader), api_key="test", gate=gate)
        agent.model_turn_open = True
        session = LiveWire()
        await agent.send_lock.acquire()
        await audio.capture.put(frame)
        sender = asyncio.create_task(agent._audio_sender(session))
        try:
            await asyncio.wait_for(reader.interrupted.wait(), 1)
            assert order[:2] == ["interrupt", "clear"]
            assert agent.discard_model_audio
            assert session.sent == []
        finally:
            await cancel(sender)
            agent.send_lock.release()

    asyncio.run(scenario())


def test_slow_tool_does_not_block_server_interruption():
    async def scenario():
        reader = LocalReader()
        audio = RuntimeAudio()
        registry = registry_for(reader)
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow(_args, _context):
            started.set()
            await release.wait()
            return "ready"

        registry.register("slow", slow)
        agent = JaapjeAgent(audio, registry, api_key="test")
        agent.transcript.start_session()
        agent.tool_queue = asyncio.Queue(maxsize=64)
        session = LiveWire()
        receiver = asyncio.create_task(_receive_loop(session, agent))
        worker = asyncio.create_task(agent._tool_worker(session))
        try:
            await session.inbound.put(
                types.LiveServerMessage(
                    tool_call=types.LiveServerToolCall(
                        function_calls=[types.FunctionCall(name="slow", args={}, id="slow-one")]
                    )
                )
            )
            await asyncio.wait_for(started.wait(), 1)
            await session.inbound.put(
                types.LiveServerMessage(server_content=types.LiveServerContent(interrupted=True))
            )
            await asyncio.wait_for(reader.interrupted.wait(), 1)
            assert not release.is_set()
            assert "clear" in audio.order
            assert session.sent == []
        finally:
            await cancel(receiver, worker)

    asyncio.run(scenario())


def test_provider_closes_before_hal_teardown():
    async def scenario():
        order = []
        reader = LocalReader(order)
        audio = RuntimeAudio(order)
        agent = JaapjeAgent(audio, registry_for(reader), api_key="test")
        await agent.shutdown()
        await agent.shutdown()
        assert order.count("provider-close") == 1
        assert order.index("provider-close") < order.index("hal-close")

    asyncio.run(scenario())


@pytest.mark.parametrize("field", ["input_transcription", "output_transcription"])
def test_late_final_transcript_does_not_reopen_a_completed_conversation(field):
    async def scenario():
        reader = LocalReader()
        audio = RuntimeAudio()
        agent = JaapjeAgent(audio, registry_for(reader), api_key="test")
        agent.conversation_active = True
        agent.model_turn_open = True
        seen = []
        agent.transcript = SimpleNamespace(
            input=lambda text: seen.append(("input", text)),
            output=lambda text: seen.append(("output", text)),
            complete_turn=lambda: seen.append(("complete", None)),
        )
        session = LiveWire()
        await session.inbound.put(
            types.LiveServerMessage(server_content=types.LiveServerContent(turn_complete=True))
        )
        await session.inbound.put(
            types.LiveServerMessage(
                server_content=types.LiveServerContent(
                    **{field: types.Transcription(text="Late final text", finished=True)}
                )
            )
        )
        await session.inbound.put(types.LiveServerMessage(go_away=types.LiveServerGoAway()))
        await asyncio.wait_for(_receive_loop(session, agent), 1)

        assert not agent.conversation_active
        assert not agent.model_turn_open
        assert seen == [
            ("complete", None),
            ("input" if field == "input_transcription" else "output", "Late final text"),
        ]
        await reader.events.put({"kind": "nrc_job_completed", "job_id": "after-terminal"})
        events = asyncio.create_task(agent._nrc_events(session))
        try:
            # A late ASR update may hold the speech tail briefly, but no further
            # terminal event is required to release a ready host notification.
            kind, _payload = await asyncio.wait_for(session.outbound.get(), 1.5)
            assert kind == "event"
            assert False in reader.gates
        finally:
            await cancel(events)

    asyncio.run(scenario())


def test_typed_cancellation_precedes_tool_dispatch_in_the_same_server_message():
    async def scenario():
        reader = LocalReader()
        agent = JaapjeAgent(RuntimeAudio(), registry_for(reader), api_key="test")
        agent.transcript.start_session()
        session = LiveWire()
        response = types.LiveServerMessage(
            tool_call_cancellation=types.LiveServerToolCallCancellation(ids=["listen-cancelled"]),
            tool_call=types.LiveServerToolCall(
                function_calls=[
                    types.FunctionCall(name="nrc_listen", args={}, id="listen-cancelled")
                ]
            ),
        )
        assert decode(response) == (
            ToolCancellation(("listen-cancelled",)),
            ToolCall((FunctionCallRequest("nrc_listen", {}, "listen-cancelled"),)),
        )
        await session.inbound.put(response)
        await session.inbound.put(types.LiveServerMessage(go_away=types.LiveServerGoAway()))
        await asyncio.wait_for(_receive_loop(session, agent), 1)
        assert agent.cancelled_tool_calls == {"listen-cancelled"}
        assert reader.cancelled_calls == [("listen-cancelled",)]
        assert reader.calls == []
        assert session.sent == []
        assert not agent.conversation_active

    asyncio.run(scenario())


@pytest.mark.parametrize("same_batch", [False, True])
def test_cancelled_listen_behind_a_slow_tool_never_executes(same_batch):
    async def scenario():
        reader = LocalReader()
        registry = registry_for(reader)
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow(_args, _context):
            started.set()
            await release.wait()
            return "news"

        registry.register("get_news", slow)
        agent = JaapjeAgent(RuntimeAudio(), registry, api_key="test")
        agent.transcript.start_session()
        agent.tool_queue = asyncio.Queue(maxsize=64)
        session = LiveWire()
        receiver = asyncio.create_task(_receive_loop(session, agent))
        worker = asyncio.create_task(agent._tool_worker(session))
        following = [
            types.FunctionCall(
                name="nrc_listen",
                args={"mode": "play", "target": {"article_ids": ["a1"]}},
                id="listen-two",
            ),
            types.FunctionCall(name="nrc_status", args={}, id="status-survivor"),
        ]
        try:
            await session.inbound.put(
                types.LiveServerMessage(
                    tool_call=types.LiveServerToolCall(
                        function_calls=[
                            types.FunctionCall(name="get_news", args={}, id="news-one"),
                            *(following if same_batch else []),
                        ]
                    )
                )
            )
            await asyncio.wait_for(started.wait(), 1)
            if not same_batch:
                await session.inbound.put(
                    types.LiveServerMessage(
                        tool_call=types.LiveServerToolCall(function_calls=following)
                    )
                )
            await session.inbound.put(
                types.LiveServerMessage(
                    tool_call_cancellation=types.LiveServerToolCallCancellation(
                        ids=["news-one", "listen-two"]
                    )
                )
            )
            await asyncio.wait_for(reader.cancelled.wait(), 1)
            assert not release.is_set()
            assert reader.calls == []
            assert reader.cancelled_calls == [("news-one", "listen-two")]
            release.set()
            kind, payload = await asyncio.wait_for(session.outbound.get(), 1)
            assert kind == "tool"
            assert [response.id for response in payload["function_responses"]] == [
                "status-survivor"
            ]
            assert reader.calls == [("nrc_status", {}, "status-survivor")]
            assert agent.tool_call_count == 2
        finally:
            await cancel(receiver, worker)

    asyncio.run(scenario())


def test_cancellation_while_waiting_for_the_wire_suppresses_the_response():
    async def scenario():
        reader = LocalReader()
        agent = JaapjeAgent(RuntimeAudio(), registry_for(reader), api_key="test")
        agent.transcript.start_session()
        session = LiveWire()
        await agent.send_lock.acquire()
        receiver = asyncio.create_task(_receive_loop(session, agent))
        tool = asyncio.create_task(
            _handle_tool_calls(
                session, ToolCall((FunctionCallRequest("nrc_status", {}, "status-one"),)), agent
            )
        )
        try:
            await asyncio.wait_for(reader.called.wait(), 1)
            await session.inbound.put(
                types.LiveServerMessage(
                    tool_call_cancellation=types.LiveServerToolCallCancellation(ids=["status-one"])
                )
            )
            await asyncio.wait_for(reader.cancelled.wait(), 1)
            agent.send_lock.release()
            await asyncio.wait_for(tool, 1)
            assert reader.calls == [("nrc_status", {}, "status-one")]
            assert reader.cancelled_calls == [("status-one",)]
            assert session.sent == []
        finally:
            await cancel(receiver, tool)
            if agent.send_lock.locked():
                agent.send_lock.release()

    asyncio.run(scenario())


def test_starting_capture_clears_previous_live_session_cancellations():
    agent = JaapjeAgent(RuntimeAudio(), registry_for(), api_key="test")
    agent.cancelled_tool_calls.add("old-session-call")
    agent._start_mic()
    assert agent.cancelled_tool_calls == set()


def test_no_gate_asr_interruption_keeps_its_anchor_and_requires_explicit_resume(
    tmp_path, monkeypatch
):
    async def scenario():
        audio = RuntimeAudio()
        clock = [100.0]
        monkeypatch.setattr(agent_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))

        class ArticlePlayer:
            def __init__(self):
                self.hal = audio
                self.is_playing = True
                self.seconds = 31.25
                self.resumes = 0
                self.resumed = asyncio.Event()

            def pause(self):
                self.is_playing = False
                audio.playing = False
                return self.seconds

            def resume(self):
                self.is_playing = True
                audio.playing = True
                self.resumes += 1
                self.resumed.set()

            def snapshot(self):
                return {
                    "state": "playing" if self.is_playing else "paused",
                    "seconds": self.seconds,
                    "duration_seconds": 120,
                    "artifact_id": "immutable-a1-v1",
                }

            async def close(self):
                self.pause()

        async def close():
            pass

        player = ArticlePlayer()
        reader = NRCProvider(
            SimpleNamespace(close=close), SimpleNamespace(close=close), player, tmp_path
        )
        reader.current = {
            "article_id": "a1",
            "artifact_id": "immutable-a1-v1",
            "article": {"article_id": "a1", "title": "Original title"},
            "artifact": {"artifact_id": "immutable-a1-v1", "duration_seconds": 120},
        }
        reader.autoplay = True
        audio.playing = True
        agent = JaapjeAgent(audio, registry_for(reader), api_key="test", gate=None)
        session = LiveWire()
        events = None
        try:
            # The article is local audio; its model turn has already ended, so
            # no server Interrupted event accompanies this new spoken question.
            await session.inbound.put(
                types.LiveServerMessage(
                    server_content=types.LiveServerContent(
                        input_transcription=types.Transcription(
                            text="Wat bedoelt de schrijver?", finished=True
                        )
                    )
                )
            )
            await session.inbound.put(
                types.LiveServerMessage(
                    server_content=types.LiveServerContent(
                        output_transcription=types.Transcription(text="Een antwoord"),
                        turn_complete=True,
                    )
                )
            )
            await session.inbound.put(types.LiveServerMessage(go_away=types.LiveServerGoAway()))
            await asyncio.wait_for(_receive_loop(session, agent), 1)
            assert not reader.is_playing
            assert not reader.autoplay
            assert reader.interruption["article_id"] == "a1"
            assert reader.interruption["artifact_id"] == "immutable-a1-v1"
            assert reader.interruption["seconds"] == 31.25
            anchor = copy.deepcopy(reader.interruption)
            reader.current["article"]["title"] = "Changed live metadata"
            assert reader.interruption == anchor

            clock[0] = 101.0  # Both ASR's bounded speech tail and the answer ended.
            events = asyncio.create_task(agent._nrc_events(session))
            await asyncio.sleep(0.09)
            assert not reader.conversing
            assert not reader.is_playing
            assert player.resumes == 0
            assert reader.interruption == anchor

            result = await reader.call("nrc_control", {"command": "resume"})
            assert result["status"] == "ready"
            await asyncio.wait_for(player.resumed.wait(), 1)
            assert reader.is_playing
            assert reader.autoplay
            assert player.seconds == 31.25
            assert reader.interruption == anchor
        finally:
            if events is not None:
                await cancel(events)
            await reader.close()

    asyncio.run(scenario())
