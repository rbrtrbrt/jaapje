import asyncio
from types import SimpleNamespace

import pytest
from google.genai import types
from test_activation import frame
from test_activation_runtime import HAL, Detector
from test_content_host import rig

from jaapje import agent as runtime
from jaapje.agent import JaapjeAgent
from jaapje.content_host import ContentKind
from jaapje.tools import ToolRegistry


async def wake(hal):
    for n in range(10):
        await hal.capture.put(frame(n))
        await asyncio.sleep(.002)
    await hal.capture.put(frame(10, 10000))
    for n in range(11, 21):
        await hal.capture.put(frame(n))
        await asyncio.sleep(.002)


def connect(monkeypatch, session, closed, exit_session):
    class Context:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *args):
            await exit_session()
            closed.append('session')

    async def aclose():
        closed.append('async_client')

    client = SimpleNamespace(
        aio=SimpleNamespace(live=SimpleNamespace(connect=lambda **kwargs: Context()), aclose=aclose),
        close=lambda: closed.append('client'),
    )
    monkeypatch.setattr(runtime.genai, 'Client', lambda **kwargs: client)


@pytest.mark.parametrize("reply", ["speech", "silence", "gap"])
def test_ambiguous_start_invites_one_fresh_reply_without_rewaking(monkeypatch, reply):
    from jaapje.activation import LocalWakeListener
    from jaapje.announcements import AnnouncementKind

    async def run():
        hal = HAL()
        uploaded = []
        closed = []
        prompting = asyncio.Event()
        rendered = asyncio.Event()
        listening = asyncio.Event()
        original_wait = LocalWakeListener.wait_for_reply

        async def short_wait(listener):
            listening.set()
            await original_wait(listener, timeout=.2)

        monkeypatch.setattr(LocalWakeListener, "wait_for_reply", short_wait)

        async def announce(kind):
            hal.events.append(kind)
            prompting.set()
            await rendered.wait()

        async def exit_session():
            pass

        agent = JaapjeAgent(hal, ToolRegistry(), "test", detector=Detector(), announce=announce)

        class Session:
            async def send_realtime_input(self, *, audio):
                uploaded.append(audio.data)
                if len(uploaded) == 13:
                    agent.request_end()

            async def receive(self):
                await asyncio.Event().wait()
                yield

        connect(monkeypatch, Session(), closed, exit_session)
        task = asyncio.create_task(agent.run_session())
        try:
            hal.capture.put_nowait(frame(0, 10000))  # No preceding local quiet.
            async with asyncio.timeout(2):
                while "opening" not in hal.events:
                    await asyncio.sleep(.001)
                activation = agent.host.activation
                for n in range(1, 11):
                    hal.capture.put_nowait(frame(n))
                await prompting.wait()
                for n in range(11, 15):
                    hal.capture.put_nowait(frame(n, 9000))
                rendered.set()
                await listening.wait()
                assert agent.host.activation is activation and activation is not None
                if reply == "speech":
                    for n in range(15, 18):
                        hal.capture.put_nowait(frame(n, 650))
                    for n in range(18, 28):
                        hal.capture.put_nowait(frame(n))
                elif reply == "gap":
                    hal.capture.put_nowait(frame(16, 6000))
                else:
                    hal.capture.put_nowait(frame(15, 7000))  # Isolated click.
                    for n in range(16, 26):
                        hal.capture.put_nowait(frame(n))
                while agent.host.activation is not None:
                    await asyncio.sleep(.001)
            assert hal.events == ["capture", "opening", AnnouncementKind.CLARIFY, "closing"]
            if reply == "speech":
                assert uploaded == [frame(0, 650).chunk.data] * 3 + [bytes(1280)] * 10
                assert closed == ["session", "async_client", "client"]
            else:
                assert not uploaded and not closed
                assert ("activation_input_unavailable" in agent.health.snapshot()["faults"]) == (
                    reply == "gap"
                )
        finally:
            agent.request_shutdown()
            await asyncio.wait_for(task, 2)
            await agent.shutdown()

    asyncio.run(run())


def test_repeated_external_cancellation_during_sdk_exit_preserves_both_client_closes(monkeypatch):
    async def run():
        hal = HAL()
        agent = JaapjeAgent(hal, ToolRegistry(), 'test', detector=Detector())
        closing = asyncio.Event()
        release = asyncio.Event()
        closed = []

        async def exit_session():
            closing.set()
            await release.wait()

        class Session:
            async def send_realtime_input(self, **kwargs): pass
            async def send_tool_response(self, **kwargs): pass
            async def receive(self):
                yield types.LiveServerMessage(tool_call=types.LiveServerToolCall(
                    function_calls=[types.FunctionCall(name='end_conversation', id='end', args={})]))
                await asyncio.Event().wait()

        connect(monkeypatch, Session(), closed, exit_session)
        task = asyncio.create_task(agent.run_session())
        try:
            await wake(hal)
            await asyncio.wait_for(closing.wait(), 1)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            assert closed == ['session', 'async_client', 'client']
            assert agent.host.activation is None
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            await agent.shutdown()
    asyncio.run(run())


def test_retention_failure_ends_blocked_live_send_and_fences_pending_content(monkeypatch):
    async def run():
        hal = HAL()
        host, book, _ = rig()
        committed = asyncio.Event()
        release_network = asyncio.Event()
        guidance = asyncio.Event()
        closed = []

        async def repeat():
            guidance.set()

        agent = JaapjeAgent(hal, ToolRegistry(), 'test', detector=Detector(), host=host,
                            repeat_guidance=repeat)

        async def start(args, context):
            host.request_start(ContentKind.BOOK, host.activation).commit(book.start)
            committed.set()
            return {'status': 'deferred'}

        agent.registry.register('play', start)

        async def exit_session(): pass

        class Session:
            async def send_realtime_input(self, **kwargs):
                await release_network.wait()
            async def send_tool_response(self, **kwargs): pass
            async def receive(self):
                yield types.LiveServerMessage(tool_call=types.LiveServerToolCall(
                    function_calls=[types.FunctionCall(name='play', id='play', args={})]))
                await asyncio.Event().wait()

        connect(monkeypatch, Session(), closed, exit_session)
        task = asyncio.create_task(agent.run_session())
        try:
            await wake(hal)
            await asyncio.wait_for(committed.wait(), 1)
            for n in range(21, 522):
                await hal.capture.put(frame(n, 12000))
            await asyncio.wait_for(guidance.wait(), .5)
            async with asyncio.timeout(1):
                while host.activation is not None:
                    await asyncio.sleep(0)
            assert not release_network.is_set()
            assert closed == ['session', 'async_client', 'client']
            assert book.events == [] and not book.playing
        finally:
            release_network.set()
            agent.request_shutdown()
            await asyncio.wait_for(task, 2)
            await agent.shutdown()
    asyncio.run(run())


def test_failed_closing_cue_fences_deferred_start_without_operator_shutdown(monkeypatch):
    async def run():
        hal = HAL()
        async def failed_cue(**kwargs):
            raise TimeoutError('output did not render closing cue')
        hal.play_closing_cue = failed_cue
        host, book, _ = rig()
        closed = []
        agent = JaapjeAgent(hal, ToolRegistry(), 'test', detector=Detector(), host=host)

        async def start(args, context):
            host.request_start(ContentKind.BOOK, host.activation).commit(book.start)
            return {'status': 'deferred'}
        agent.registry.register('play', start)
        async def exit_session(): pass

        class Session:
            async def send_realtime_input(self, **kwargs): pass
            async def send_tool_response(self, **kwargs): pass
            async def receive(self):
                yield types.LiveServerMessage(tool_call=types.LiveServerToolCall(
                    function_calls=[types.FunctionCall(name='play', id='play', args={})]))
                await asyncio.Event().wait()

        connect(monkeypatch, Session(), closed, exit_session)
        task = asyncio.create_task(agent.run_session())
        try:
            await wake(hal)
            async with asyncio.timeout(1):
                while not closed or host.activation is not None:
                    await asyncio.sleep(0)
            assert not agent.is_shutdown
            assert 'closing_cue_failure' in agent.health.snapshot()['faults']
            assert closed == ['session', 'async_client', 'client']
            assert book.events == [] and not book.playing
        finally:
            agent.request_shutdown()
            await asyncio.wait_for(task, 2)
            await agent.shutdown()
    asyncio.run(run())


def test_interrupted_transcription_tail_cannot_hold_conversation_or_capture_shutdown(monkeypatch):
    from test_agent import SimulatedPortAudio, make_agent, render_cues, trigger_wake

    from jaapje.transcript import ConversationTranscript

    async def run():
        pa = SimulatedPortAudio()
        agent = make_agent(monkeypatch, pa)
        agent.hal.config.frames_per_buffer = 640
        agent.inactivity_seconds = .03
        records = []
        closed = []
        agent.transcript = ConversationTranscript(SimpleNamespace(submit=records.append))
        async def exit_session(): pass
        class Session:
            async def send_realtime_input(self, **kwargs): pass
            async def receive(self):
                yield types.LiveServerMessage(server_content=types.LiveServerContent(
                    output_transcription=types.Transcription(text='Begonnen antwoord'),
                    model_turn=types.Content(parts=[types.Part(inline_data=types.Blob(
                        data=b'\x01\x00' * 640, mime_type='audio/pcm;rate=16000'))])))
                yield types.LiveServerMessage(server_content=types.LiveServerContent(
                    interrupted=True, turn_complete=True,
                    output_transcription=types.Transcription(text='Afgebroken staart')))
                await asyncio.Event().wait()
        connect(monkeypatch, Session(), closed, exit_session)
        task = asyncio.create_task(agent.run_session())
        clock = asyncio.create_task(render_cues(pa, agent.hal))
        try:
            await trigger_wake(agent, pa)
            try:
                async with asyncio.timeout(1):
                    while not closed or agent.host.activation is not None:
                        await asyncio.sleep(.001)
            except TimeoutError:
                pytest.fail(
                    f"open={agent.model_turn_open}, playing={agent.hal.is_playing()}, "
                    f"closed={closed}, task_done={task.done()}, "
                    f"health={agent.health.snapshot()}, cue={agent.hal._cues.pending}"
                )
            assert not agent.model_turn_open
            assert not agent.hal.is_playing()
            assert 'Afgebroken staart' not in [record.get('text') for record in records]
        finally:
            agent.request_shutdown()
            await asyncio.wait_for(task, 2)
            await agent.shutdown()
            clock.cancel()
            await asyncio.gather(clock, return_exceptions=True)
        assert all(stream.closed and stream.stop_calls == 1 for stream in pa.streams)
    asyncio.run(run())


def test_native_hifi_close_failure_retains_stream_and_refuses_shared_pyaudio_termination(monkeypatch):
    from test_audio_hifi import FakePyAudio

    from jaapje import audio as audio_module
    from jaapje.audio import AudioHAL

    pa = FakePyAudio()
    terminated = []
    pa.terminate = lambda: terminated.append(True)
    monkeypatch.setattr(audio_module.pyaudio, 'PyAudio', lambda: pa)
    hal = AudioHAL()
    output = hal.create_hifi_output()
    output.start(lambda frames: b'\x01\x00' * (frames * 2), lambda error: None)
    stream = pa.streams[0]
    close_calls = []

    def failed_close():
        close_calls.append(True)
        raise OSError('native close did not establish callback quiescence')

    stream.close = failed_close
    with pytest.raises(OSError, match='callback quiescence'):
        hal.shutdown()
    assert terminated == []
    assert not stream.closed
    assert output.teardown_failed
    assert output.snapshot()['reason'] == 'unsafe_teardown'
    with pytest.raises(OSError, match='callback quiescence'):
        hal.shutdown()
    with pytest.raises(OSError, match='callback quiescence'):
        output.start(lambda frames: b'', lambda error: None)
    assert close_calls == [True]
    assert len(pa.streams) == 1 and terminated == []
