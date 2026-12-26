import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

from google.genai import types
from test_activation import frame

from jaapje import agent as runtime
from jaapje.agent import JaapjeAgent
from jaapje.content_host import ContentHost
from jaapje.tools import ToolRegistry


class HAL:
    def __init__(self):
        self.config = SimpleNamespace(input_sample_rate=16000, channels=1, sample_width=2,
                                      frames_per_buffer=640, output_gain=1)
        self.capture = asyncio.Queue()
        self.events = []
        self.playing = False
        self.model_output_loss_count = 0

    def start_input_stream(self): self.events.append('capture')
    def stop_input_stream(self): self.events.append('stop_capture')
    def stop_output_stream(self): pass
    async def receive_capture(self): return await self.capture.get()
    async def play_opening_cue(self, **kwargs): self.events.append('opening')
    async def play_closing_cue(self, **kwargs): self.events.append('closing')
    def flush_audio(self, **kwargs): self.playing = False
    def finish_turn(self): pass
    def clear_playback(self): self.playing = False
    def enqueue_audio(self, pcm, sample_rate): self.playing = True
    def is_playing(self): return self.playing
    def shutdown(self): self.events.append('shutdown')
    def model_audio_drained(self): return not self.playing
    def seconds_since_playback_start(self): return None


class Detector:
    def process(self, pcm): return 0 if pcm == frame(0, 10000).chunk.data else -1
    def reset(self): pass
    def close(self): pass


def test_idle_stays_local_then_one_wake_uses_assistant_voice_for_multiple_turns_and_explicit_end(monkeypatch):
    async def run():
        hal = HAL()
        host = ContentHost()
        registry = ToolRegistry()
        agent = JaapjeAgent(hal, registry, 'test', detector=Detector(), host=host)
        opened = []
        configs = []
        uploaded = []
        responses = []
        turns = asyncio.Event()

        class Session:
            async def send_realtime_input(self, *, audio): uploaded.append(audio.data)
            async def send_tool_response(self, *, function_responses): responses.extend(function_responses)
            async def receive(self):
                for text in ['Eerste antwoord', 'Tweede antwoord']:
                    yield types.LiveServerMessage(server_content=types.LiveServerContent(
                        output_transcription=types.Transcription(text=text), turn_complete=True))
                turns.set()
                yield types.LiveServerMessage(tool_call=types.LiveServerToolCall(
                    function_calls=[types.FunctionCall(name='end_conversation', id='end', args={})]))
                await asyncio.Event().wait()

        class Client:
            def __init__(self, **kwargs):
                self.aio = SimpleNamespace(live=SimpleNamespace(connect=self.connect), aclose=self.aclose)
            @asynccontextmanager
            async def connect(self, **kwargs):
                opened.append(host.activation)
                configs.append(kwargs["config"])
                yield Session()
                hal.events.append('sdk_closed')
            async def aclose(self): pass
            def close(self): pass
        monkeypatch.setattr(runtime.genai, 'Client', Client)
        task = asyncio.create_task(agent.run_session())
        try:
            await asyncio.sleep(.02)
            assert not opened and not uploaded
            for n in range(10):
                await hal.capture.put(frame(n))
                await asyncio.sleep(.002)
            await hal.capture.put(frame(10, 10000))
            await hal.capture.put(frame(11, 12000))
            for n in range(12, 22):
                await hal.capture.put(frame(n))
                await asyncio.sleep(.002)
            await asyncio.wait_for(turns.wait(), 1)
            while host.activation is not None:
                await asyncio.sleep(.001)
            assert len(opened) == 1
            speech = configs[0].speech_config
            assert speech is not None
            assert speech.language_code == "nl-NL"
            assert speech.voice_config.prebuilt_voice_config.voice_name == "en-us-tova"
            assert len(responses) == 1
            assert hal.events.index('closing') < hal.events.index('sdk_closed')
            assert uploaded[:2] == [frame(10, 10000).chunk.data, frame(11, 12000).chunk.data]
            await asyncio.sleep(.02)
            assert len(opened) == 1
        finally:
            agent.request_shutdown()
            await asyncio.wait_for(task, 2)
            await agent.shutdown()
    asyncio.run(run())


def test_acknowledgement_precedes_quiet_and_slow_setup_and_preserves_overlapping_command(monkeypatch):
    from dataclasses import replace

    from jaapje.audio import PlaybackSpeechGate

    async def run():
        hal = HAL()
        heard = asyncio.Event()
        connect = asyncio.Event()
        uploaded = []
        complete = asyncio.Event()

        async def acknowledge(**kwargs):
            heard.set()

        hal.play_opening_cue = acknowledge
        agent = JaapjeAgent(hal, ToolRegistry(), "test", detector=Detector(),
                            gate=PlaybackSpeechGate())

        class Session:
            async def send_realtime_input(self, *, audio):
                uploaded.append(audio.data)
                if len(uploaded) == 14:
                    complete.set()

            async def receive(self):
                await asyncio.Event().wait()
                yield

        class Client:
            def __init__(self, **kwargs):
                self.aio = SimpleNamespace(live=SimpleNamespace(connect=self.open), aclose=self.aclose)

            @asynccontextmanager
            async def open(self, **kwargs):
                await connect.wait()
                yield Session()

            async def aclose(self): pass
            def close(self): pass

        monkeypatch.setattr(runtime.genai, "Client", Client)
        task = asyncio.create_task(agent.run_session())
        try:
            hal.capture.put_nowait(frame(0, 9000))  # Earlier, unrelated room speech.
            for n in range(1, 11):
                hal.capture.put_nowait(frame(n))
                await asyncio.sleep(.003)
            hal.capture.put_nowait(frame(11, 10000))
            await asyncio.wait_for(heard.wait(), 1)  # No silence or Live connection yet.
            for n, level in [(12, 7000), (13, 800)]:
                hal.capture.put_nowait(replace(frame(n, level), cue_overlap=True, playback_active=True))
            hal.capture.put_nowait(frame(14, 5000))
            for n in range(15, 25):
                hal.capture.put_nowait(frame(n))
            connect.set()
            await asyncio.wait_for(complete.wait(), 1)
            assert uploaded[0] == frame(11, 10000).chunk.data
            for pcm, level in zip(uploaded[1:3], (7000, 800), strict=True):
                assert abs(int.from_bytes(pcm[-2:], "little", signed=True) - level) < level * .05
            assert uploaded[3:] == [frame(14, 5000).chunk.data] + [bytes(1280)] * 10
        finally:
            agent.request_shutdown()
            await asyncio.wait_for(task, 2)
            await agent.shutdown()

    asyncio.run(run())


def test_completed_transcript_render_waits_for_physical_drain_and_timeout_starts_after_it():
    from jaapje.transcript import ConversationTranscript

    async def run():
        records = []
        transcript = ConversationTranscript(SimpleNamespace(submit=records.append))
        hal = HAL()
        hal.playing = True
        agent = JaapjeAgent(hal, ToolRegistry(), 'test', transcript=transcript,
                            inactivity_seconds=.05)
        transcript.start_session()
        completed = asyncio.Event()

        class Session:
            async def receive(self):
                yield types.LiveServerMessage(server_content=types.LiveServerContent(
                    output_transcription=types.Transcription(text='Antwoord'),
                    model_turn=types.Content(parts=[types.Part(inline_data=types.Blob(
                        data=b'\x01\x00' * 640, mime_type='audio/pcm;rate=16000'))]),
                    turn_complete=True))
                completed.set()
                await asyncio.Event().wait()

        receiver = asyncio.create_task(runtime._receive_messages(Session(), agent))
        clock = asyncio.create_task(agent._conversation_clock())
        try:
            await completed.wait()
            await asyncio.sleep(.08)
            assert not clock.done()
            assert not [r for r in records if r['event'] == 'render_end']
            hal.playing = False
            await asyncio.sleep(.025)
            assert [r['status'] for r in records if r['event'] == 'render_end'] == ['completed']
            assert not clock.done()
            await asyncio.wait_for(clock, .2)
        finally:
            receiver.cancel()
            clock.cancel()
            await asyncio.gather(receiver, clock, return_exceptions=True)
    asyncio.run(run())


def test_server_interruption_marks_completed_but_undrained_turn_interrupted():
    from jaapje.transcript import ConversationTranscript

    async def run():
        records = []
        transcript = ConversationTranscript(SimpleNamespace(submit=records.append))
        hal = HAL()
        hal.playing = True
        agent = JaapjeAgent(hal, ToolRegistry(), 'test', transcript=transcript)
        transcript.start_session()

        class Session:
            async def receive(self):
                yield types.LiveServerMessage(server_content=types.LiveServerContent(
                    output_transcription=types.Transcription(text='Afgebroken'),
                    model_turn=types.Content(parts=[types.Part(inline_data=types.Blob(
                        data=b'\x01\x00' * 640, mime_type='audio/pcm;rate=16000'))]),
                    turn_complete=True))
                yield types.LiveServerMessage(server_content=types.LiveServerContent(
                    interrupted=True))
                agent.request_shutdown()

        await runtime._receive_messages(Session(), agent)
        assert [r['status'] for r in records if r['event'] == 'render_end'] == ['interrupted']
    asyncio.run(run())


def test_capture_start_failure_is_fatal_before_cloud_and_final_cleanup_still_runs(monkeypatch):
    import pytest

    async def run():
        hal = HAL()
        def fail():
            raise OSError('capture unavailable')
        hal.start_input_stream = fail
        agent = JaapjeAgent(hal, ToolRegistry(), 'test', detector=Detector())
        monkeypatch.setattr(runtime.genai, 'Client', lambda **kw: pytest.fail('no cloud before wake'))
        with pytest.raises(OSError, match='capture unavailable'):
            await agent.run_session()
        assert 'capture_start_failure' in agent.health.snapshot()['faults']
        await agent.shutdown()
        assert hal.events[-1] == 'shutdown'
    asyncio.run(run())


def test_slow_foreground_tool_does_not_block_interruption_or_cancelled_response():
    async def run():
        hal = HAL()
        hal.playing = True
        agent = JaapjeAgent(hal, ToolRegistry(), 'test')
        agent.transcript.start_session()
        agent.tool_queue = asyncio.Queue(maxsize=64)
        started = asyncio.Event()
        release = asyncio.Event()
        processed = asyncio.Event()
        responses = []

        async def slow(args, context):
            started.set()
            await release.wait()
            return 'late result'
        agent.registry.register('slow', slow)

        class Session:
            async def send_tool_response(self, **kwargs):
                responses.append(kwargs)
            async def receive(self):
                yield types.LiveServerMessage(tool_call=types.LiveServerToolCall(
                    function_calls=[types.FunctionCall(name='slow', id='slow-call', args={})]))
                await started.wait()
                yield types.LiveServerMessage(
                    server_content=types.LiveServerContent(interrupted=True),
                    tool_call_cancellation=types.LiveServerToolCallCancellation(ids=['slow-call']))
                processed.set()
                await asyncio.Event().wait()

        session = Session()
        receiver = asyncio.create_task(runtime._receive_messages(session, agent))
        worker = asyncio.create_task(agent._tool_worker(session))
        try:
            await asyncio.wait_for(processed.wait(), 1)
            assert not hal.playing
            assert not release.is_set()
            release.set()
            await asyncio.sleep(.02)
            assert responses == []
            assert agent.cancelled_tool_calls == {'slow-call'}
        finally:
            receiver.cancel()
            worker.cancel()
            await asyncio.gather(receiver, worker, return_exceptions=True)
    asyncio.run(run())


def test_correlated_content_completion_only_enters_current_idle_session_without_fake_asr(monkeypatch):
    from jaapje.transcript import ConversationTranscript

    async def run():
        hal = HAL()
        records = []
        agent = JaapjeAgent(hal, ToolRegistry(), 'test', detector=Detector(),
                            transcript=ConversationTranscript(SimpleNamespace(submit=records.append)))
        ready = asyncio.Event()
        sent = asyncio.Event()
        packets = []
        class Session:
            async def send_realtime_input(self, **kwargs): pass
            async def send_tool_response(self, **kwargs): pass
            async def send_client_content(self, **kwargs):
                packets.append(kwargs)
                sent.set()
            async def receive(self):
                ready.set()
                await sent.wait()
                yield types.LiveServerMessage(tool_call=types.LiveServerToolCall(
                    function_calls=[types.FunctionCall(name='end_conversation', id='end', args={})]))
                await asyncio.Event().wait()
        class Client:
            def __init__(self, **kwargs):
                self.aio = SimpleNamespace(live=SimpleNamespace(connect=self.connect), aclose=self.aclose)
            @asynccontextmanager
            async def connect(self, **kwargs): yield Session()
            async def aclose(self): pass
            def close(self): pass
        monkeypatch.setattr(runtime.genai, 'Client', Client)
        task = asyncio.create_task(agent.run_session())
        try:
            for n in range(10):
                await hal.capture.put(frame(n))
                await asyncio.sleep(.002)
            await hal.capture.put(frame(10, 10000))
            for n in range(11, 21):
                await hal.capture.put(frame(n))
                await asyncio.sleep(.002)
            await asyncio.wait_for(ready.wait(), 1)
            activation_id = agent.activation.id
            event = {'kind': 'pl_job_completed', 'origin_function_call_id': 'pl-one',
                     'result': {'status': 'ready'}}
            assert not await agent.deliver_content_completion(event, activation_id=activation_id+1)
            hal.playing = True
            assert not await agent.deliver_content_completion(event, activation_id=activation_id)
            hal.playing = False
            assert await agent.deliver_content_completion(event, activation_id=activation_id)
            while agent.activation is not None:
                await asyncio.sleep(.001)
            assert not await agent.deliver_content_completion(event, activation_id=activation_id)
            assert len(packets) == 1
            assert not [r for r in records if r.get('actor') == 'user']
        finally:
            agent.request_shutdown()
            await asyncio.wait_for(task, 2)
            await agent.shutdown()
    asyncio.run(run())


def test_music_volume_only_resume_requires_current_complete_exclusive_asr():
    from test_content_host import rig

    from jaapje.content_host import ContentKind

    async def scenario(case):
        host, _, music = rig(music_playing=True)
        agent = JaapjeAgent(HAL(), ToolRegistry(), 'test', host=host)
        agent.activation = host.begin_activation()
        agent.transcript.start_session()
        eligibility = []
        async def volume(args, context):
            eligible = agent.is_volume_only_request(context)
            eligibility.append(eligible)
            if eligible:
                host.resume_after_volume_only(agent.activation)
            return {'status': 'ok'}
        agent.registry.register('music_volume', volume)
        agent.registry.register('get_time', lambda args, context: 'tijd')

        class Session:
            async def send_tool_response(self, **kwargs): pass
            async def receive(self):
                if case != 'no_asr':
                    text = 'Zet de muziek wat zachter'
                    if case == 'mixed':
                        text += ' en hoe laat is het'
                    yield types.LiveServerMessage(server_content=types.LiveServerContent(
                        input_transcription=types.Transcription(text=text, finished=case != 'partial')))
                if case == 'older_turn':
                    yield types.LiveServerMessage(server_content=types.LiveServerContent(turn_complete=True))
                calls = [types.FunctionCall(name='music_volume', id='volume', args={'direction':'down'})]
                if case == 'other_tool':
                    calls.append(types.FunctionCall(name='get_time', id='time', args={}))
                yield types.LiveServerMessage(tool_call=types.LiveServerToolCall(function_calls=calls))
                yield types.LiveServerMessage(go_away=types.LiveServerGoAway(time_left='0s'))
        await runtime._receive_messages(Session(), agent)
        host.end_activation(agent.activation)
        assert eligibility == [case == 'volume_only']
        assert music.events == (['pause', 'resume'] if case == 'volume_only' else ['pause'])
        if case == 'volume_only':
            assert host.focus is ContentKind.MUSIC

    async def run():
        for case in ['volume_only', 'mixed', 'older_turn', 'no_asr', 'partial', 'other_tool']:
            await scenario(case)
    asyncio.run(run())


def test_late_asr_after_turn_complete_resets_activity_without_disabling_timeout():
    async def run():
        agent = JaapjeAgent(HAL(), ToolRegistry(), 'test', inactivity_seconds=.03)
        agent.transcript.start_session()
        class Session:
            async def receive(self):
                yield types.LiveServerMessage(server_content=types.LiveServerContent(
                    output_transcription=types.Transcription(text='Antwoord'), turn_complete=True))
                yield types.LiveServerMessage(server_content=types.LiveServerContent(
                    input_transcription=types.Transcription(text='Late final', finished=True)))
                yield types.LiveServerMessage(go_away=types.LiveServerGoAway(time_left='0s'))
        await runtime._receive_messages(Session(), agent)
        await asyncio.wait_for(agent._conversation_clock(), .2)
        assert not agent.model_turn_open
    asyncio.run(run())


def test_deferred_content_warning_and_start_follow_response_closing_cue_and_sdk_cleanup(monkeypatch):
    from test_content_host import rig

    from jaapje.announcements import AnnouncementKind
    from jaapje.content_host import ContentKind

    async def run():
        hal = HAL()
        host, _, music = rig()
        events = hal.events
        async def announce(kind):
            assert kind is AnnouncementKind.MUSIC_INCOMPLETE
            events.append('warning_drained')
        agent = JaapjeAgent(hal, ToolRegistry(), 'test', detector=Detector(), host=host,
                            announce=announce)
        async def start(args, context):
            ticket = host.request_start(ContentKind.MUSIC, host.activation)
            ticket.require_announcement(AnnouncementKind.MUSIC_INCOMPLETE)
            def play():
                events.append('content_start')
                music.start()
            ticket.commit(play)
            return {'status': 'deferred'}
        agent.registry.register('play', start)
        class Session:
            async def send_realtime_input(self, **kwargs): pass
            async def send_tool_response(self, **kwargs): events.append('response')
            async def receive(self):
                yield types.LiveServerMessage(tool_call=types.LiveServerToolCall(
                    function_calls=[types.FunctionCall(name='play', id='play', args={})]))
                await asyncio.Event().wait()
        class Client:
            def __init__(self, **kwargs):
                self.aio = SimpleNamespace(live=SimpleNamespace(connect=self.connect), aclose=self.aclose)
            @asynccontextmanager
            async def connect(self, **kwargs):
                yield Session()
                events.append('sdk_closed')
            async def aclose(self): events.append('async_client_closed')
            def close(self): events.append('client_closed')
        monkeypatch.setattr(runtime.genai, 'Client', Client)
        task = asyncio.create_task(agent.run_session())
        try:
            for n in range(10):
                await hal.capture.put(frame(n))
                await asyncio.sleep(.002)
            await hal.capture.put(frame(10, 10000))
            for n in range(11, 21):
                await hal.capture.put(frame(n))
                await asyncio.sleep(.002)
            async with asyncio.timeout(1):
                while not music.playing:
                    await asyncio.sleep(.001)
            assert [event for event in events if event not in ['capture', 'opening']] == [
                'response', 'closing', 'sdk_closed', 'async_client_closed',
                'client_closed', 'warning_drained', 'content_start']
        finally:
            agent.request_shutdown()
            await asyncio.wait_for(task, 2)
            await agent.shutdown()
    asyncio.run(run())


def test_discarded_model_samples_cannot_become_completed_render_evidence():
    from jaapje.transcript import ConversationTranscript

    async def run():
        records = []
        hal = HAL()
        hal.playing = True
        hal.model_output_loss_count = 0
        agent = JaapjeAgent(hal, ToolRegistry(), 'test', inactivity_seconds=.02,
                            transcript=ConversationTranscript(SimpleNamespace(submit=records.append)))
        agent.transcript.start_session()
        class Session:
            async def receive(self):
                yield types.LiveServerMessage(server_content=types.LiveServerContent(
                    output_transcription=types.Transcription(text='Niet volledig afgespeeld'),
                    model_turn=types.Content(parts=[types.Part(inline_data=types.Blob(
                        data=b'\x01\x00' * 640, mime_type='audio/pcm;rate=16000'))]),
                    turn_complete=True))
                yield types.LiveServerMessage(go_away=types.LiveServerGoAway(time_left='0s'))
        await runtime._receive_messages(Session(), agent)
        hal.model_output_loss_count = 1
        hal.playing = False
        await asyncio.wait_for(agent._conversation_clock(), .2)
        assert [r['status'] for r in records if r['event'] == 'render_end'] == ['interrupted']
    asyncio.run(run())


def test_lost_live_marks_undrained_completed_turn_unknown_without_reopening(monkeypatch):
    from jaapje.transcript import ConversationTranscript

    async def run():
        hal = HAL()
        records = []
        closed = []
        clients = []
        agent = JaapjeAgent(hal, ToolRegistry(), 'test', detector=Detector(),
                            transcript=ConversationTranscript(SimpleNamespace(submit=records.append)))
        class Session:
            async def send_realtime_input(self, **kwargs): pass
            async def receive(self):
                yield types.LiveServerMessage(server_content=types.LiveServerContent(
                    output_transcription=types.Transcription(text='Onbewezen weergave'),
                    model_turn=types.Content(parts=[types.Part(inline_data=types.Blob(
                        data=b'\x01\x00' * 640, mime_type='audio/pcm;rate=16000'))]),
                    turn_complete=True))
                yield types.LiveServerMessage(go_away=types.LiveServerGoAway(time_left='0s'))
        class Client:
            def __init__(self, **kwargs):
                clients.append(self)
                self.aio = SimpleNamespace(live=SimpleNamespace(connect=self.connect), aclose=self.aclose)
            @asynccontextmanager
            async def connect(self, **kwargs):
                try:
                    yield Session()
                finally:
                    closed.append('session')
            async def aclose(self): closed.append('async_client')
            def close(self): closed.append('client')
        monkeypatch.setattr(runtime.genai, 'Client', Client)
        task = asyncio.create_task(agent.run_session())
        try:
            for n in range(10):
                await hal.capture.put(frame(n))
                await asyncio.sleep(.002)
            await hal.capture.put(frame(10, 10000))
            for n in range(11, 21):
                await hal.capture.put(frame(n))
                await asyncio.sleep(.002)
            async with asyncio.timeout(1):
                while not closed or agent.activation is not None:
                    await asyncio.sleep(.001)
            assert [r['status'] for r in records if r['event'] == 'render_end'] == ['unknown']
            assert closed == ['session', 'async_client', 'client']
            await asyncio.sleep(.02)
            assert len(clients) == 1
        finally:
            agent.request_shutdown()
            await asyncio.wait_for(task, 2)
            await agent.shutdown()
    asyncio.run(run())
