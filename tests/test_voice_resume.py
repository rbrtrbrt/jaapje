"""One activation, scripted Live events, real host handoff. No audio devices."""

import asyncio
import threading
from contextlib import asynccontextmanager

import pytest
from google.genai import types
from test_activation import frame
from test_activation_review import connect, wake
from test_activation_runtime import HAL, Detector
from test_content_host import FakePlayer, rig
from test_music_player import make_player

from jaapje.agent import JaapjeAgent
from jaapje.announcements import AnnouncementKind as Clip
from jaapje.content_host import ContentHost, ContentKind
from jaapje.music.player import MusicPlayer
from jaapje.tools import ToolRegistry


def speech(text, finished=True, *, complete=False):
    return types.LiveServerMessage(server_content=types.LiveServerContent(
        input_transcription=types.Transcription(text=text, finished=finished), turn_complete=complete,
    ))


def answer(text):
    return types.LiveServerMessage(server_content=types.LiveServerContent(
        output_transcription=types.Transcription(text=text),
        model_turn=types.Content(parts=[types.Part(inline_data=types.Blob(
            data=b'\x01\x00' * 640, mime_type='audio/pcm;rate=16000'))]), turn_complete=True,
    ))


def call(name, **args):
    return types.LiveServerMessage(tool_call=types.LiveServerToolCall(
        function_calls=[types.FunctionCall(name=name, args=args, id='call')]))


class Session:
    def __init__(self):
        self.messages = asyncio.Queue()
        self.uploaded = []
        self.responses = asyncio.Queue()
        self.receiving = asyncio.Event()
        self.closed = []

    async def receive(self):
        self.receiving.set()
        while True:
            yield await self.messages.get()

    async def send_realtime_input(self, *, audio):
        self.uploaded.append(audio.data)

    async def send_tool_response(self, *, function_responses):
        for response in function_responses:
            self.responses.put_nowait(response.response['result'])


@asynccontextmanager
async def conversation(monkeypatch, host, *, bare=True, timeout=1, on_close=None, music=None,
                       detector=None):
    hal = HAL()
    session = Session()
    clips = asyncio.Queue()

    async def announce(kind):
        hal.events.append(kind)
        clips.put_nowait(kind)

    async def closed():
        if on_close:
            on_close()
        hal.events.append('session_exit')

    connect(monkeypatch, session, session.closed, closed)
    agent = JaapjeAgent(hal, ToolRegistry(), 'test', detector=detector or Detector(), host=host,
                        announce=announce, inactivity_seconds=timeout)
    if music is not None:
        agent.wait_music_started = music.wait_started
    runner = asyncio.create_task(agent.run_session())
    try:
        async with asyncio.timeout(3):
            if bare:
                await wake(hal)
            else:
                # Wake plus quieter command. Even the part overlapping setup is sent once.
                for n in range(10):
                    hal.capture.put_nowait(frame(n))
                    await asyncio.sleep(.002)
                hal.capture.put_nowait(frame(10, 10000))
                while host.activation is None:
                    await asyncio.sleep(.001)
                for n in range(11, 29):
                    hal.capture.put_nowait(frame(n, 900 if n < 19 else 0))
            yield agent, hal, session, clips
    finally:
        agent.request_shutdown()
        await asyncio.wait_for(runner, 2)
        await agent.shutdown()


async def reply(hal, session):
    # Post-drain speech, not the original wake or announcement.
    for n in range(21, 35):
        hal.capture.put_nowait(frame(n, 800 if n < 25 else 0))
    await session.receiving.wait()
    assert session.uploaded == [frame(0, 800).chunk.data] * 4 + [bytes(1280)] * 10


async def ended(host):
    while host.activation is not None:
        await asyncio.sleep(.001)


@pytest.mark.parametrize(('kind', 'clip'), [
    (ContentKind.BOOK, Clip.OFFER_BOOK), (ContentKind.NEWSPAPER, Clip.OFFER_NEWSPAPER),
    (ContentKind.MUSIC, Clip.OFFER_MUSIC),
])
def test_bare_wake_offers_the_paused_source_then_yes_resumes_after_sdk_cleanup(monkeypatch, kind, clip):
    async def run():
        host = ContentHost()
        player = FakePlayer(kind, playing=True)
        host.register(player)
        observations = []
        async with conversation(monkeypatch, host, on_close=lambda: observations.append(player.playing)) as env:
            _, hal, session, clips = env
            assert await clips.get() is clip
            assert not session.receiving.is_set() and not player.playing
            await reply(hal, session)
            session.messages.put_nowait(speech('Ja, ', False))
            session.messages.put_nowait(speech('graag.', False))
            session.messages.put_nowait(speech(''))  # Separate end-of-transcription marker.
            session.messages.put_nowait(answer('Ik ga verder.'))  # No resume tool.
            await ended(host)
            assert observations == [False]
            assert player.events == ['pause', 'resume']
            assert hal.events == ['capture', 'opening', clip, 'closing', 'session_exit']
            assert session.closed == ['session', 'async_client', 'client']
    asyncio.run(run())


def test_hit_two_silent_frames_after_name_still_gets_local_offer(monkeypatch):
    class LateDetector(Detector):
        remaining = None

        def process(self, pcm):
            if super().process(pcm) >= 0:
                self.remaining = 2
            elif self.remaining:
                self.remaining -= 1
                if not self.remaining:
                    return 0
            return -1

    async def run():
        host, book, _ = rig(book_playing=True)
        async with conversation(monkeypatch, host, detector=LateDetector()) as (_, hal, session, clips):
            for n in (21, 22):
                hal.capture.put_nowait(frame(n))
            assert await clips.get() is Clip.OFFER_BOOK
            assert not session.receiving.is_set() and book.events == ['pause']
    asyncio.run(run())


def test_silence_after_offer_never_opens_live_or_starts_content(monkeypatch):
    async def run():
        host, book, _ = rig(book_playing=True)
        async with conversation(monkeypatch, host, timeout=.035) as (_, hal, session, clips):
            assert await clips.get() is Clip.OFFER_BOOK
            await ended(host)
            assert not session.receiving.is_set() and not session.uploaded
            assert book.events == ['pause'] and hal.events[-1] == 'closing'
    asyncio.run(run())


@pytest.mark.parametrize('text', ['Nee.', 'Ja, maar niet nu.', 'Hoe laat is het?', 'x' * 513])
def test_other_reply_consumes_offer_and_later_yes_or_model_promise_cannot_start(monkeypatch, text):
    async def run():
        host, _, music = rig(music_playing=True)
        async with conversation(monkeypatch, host) as (agent, hal, session, clips):
            assert await clips.get() is Clip.OFFER_MUSIC
            await reply(hal, session)
            session.messages.put_nowait(speech(text))
            session.messages.put_nowait(answer('Ik ga verder.'))
            session.messages.put_nowait(speech('Ja.'))
            session.messages.put_nowait(call('resume_content'))
            assert (await session.responses.get())['status'] == 'not_eligible'
            agent.request_end()
            await ended(host)
            assert music.events == ['pause']
    asyncio.run(run())


def test_partial_yes_then_refusal_cannot_be_authorized_by_the_model(monkeypatch):
    async def run():
        host, _, music = rig(music_playing=True)
        async with conversation(monkeypatch, host) as (agent, hal, session, clips):
            assert await clips.get() is Clip.OFFER_MUSIC
            await reply(hal, session)
            session.messages.put_nowait(speech('Ja', False))
            session.messages.put_nowait(call('resume_content'))
            assert (await session.responses.get())['status'] == 'not_eligible'
            session.messages.put_nowait(speech(', maar nu niet.'))
            session.messages.put_nowait(call('end_conversation'))
            await ended(host)
            assert not agent.live_failed and music.events == ['pause']
    asyncio.run(run())


def test_one_breath_request_takes_precedence_and_no_tool_is_needed_to_continue(monkeypatch):
    async def run():
        host, book, _ = rig(book_playing=True)
        async with conversation(monkeypatch, host, bare=False) as (_, hal, session, clips):
            await session.receiving.wait()
            assert session.uploaded[0] == frame(10, 10000).chunk.data
            assert session.uploaded.count(frame(11, 900).chunk.data) == 8
            session.messages.put_nowait(speech('Jo Jaapje, hoe laat is het?'))
            session.messages.put_nowait(answer('Het is vijf uur.'))
            session.messages.put_nowait(speech('Ga maar verder.', None, complete=True))
            await ended(host)
            assert clips.empty() and book.events == ['pause', 'resume']
            assert 'closing' in hal.events
    asyncio.run(run())


def test_bare_final_asr_replaces_competing_greeting_and_accepts_a_fresh_reply(monkeypatch):
    async def run():
        host, _, music = rig(music_playing=True)
        async with conversation(monkeypatch, host, bare=False) as (_, hal, session, clips):
            await session.receiving.wait()
            session.messages.put_nowait(speech('Jo ', False))
            session.messages.put_nowait(speech('Jaapje!'))
            session.messages.put_nowait(answer('Hallo!'))
            assert await clips.get() is Clip.OFFER_MUSIC
            assert not hal.playing and music.events == ['pause']
            # Delayed recognition of old audio cannot answer the new question.
            session.messages.put_nowait(speech('Ja.'))
            session.messages.put_nowait(call('resume_content'))
            assert (await session.responses.get())['status'] == 'not_eligible'
            for n in range(29, 33):
                hal.capture.put_nowait(frame(n, 800))
            while len(session.uploaded) < 23:
                await asyncio.sleep(.001)
            session.messages.put_nowait(speech('Ja.'))
            session.messages.put_nowait(call('resume_content'))
            assert (await session.responses.get())['status'] == 'deferred'
            await ended(host)
            assert music.events == ['pause', 'resume'] and clips.empty()
    asyncio.run(run())


@pytest.mark.parametrize('decision', ['Ja', 'Het boek'])
def test_ambiguous_focus_needs_a_source_not_yes(monkeypatch, decision):
    async def run():
        host, book, music = rig()
        book.resumable = music.resumable = True
        async with conversation(monkeypatch, host) as (agent, hal, session, clips):
            assert await clips.get() is Clip.CHOOSE_SOURCE
            await reply(hal, session)
            session.messages.put_nowait(speech(decision))
            if decision == 'Ja':
                session.messages.put_nowait(call('resume_content'))
                assert (await session.responses.get())['status'] == 'not_eligible'
                agent.request_end()
            await ended(host)
            assert book.events == ([] if decision == 'Ja' else ['resume'])
            assert not music.events
    asyncio.run(run())


@pytest.mark.parametrize('failure', ['stale', 'player', 'connection'])
def test_consent_does_not_override_changed_focus_refusal_or_lost_session(monkeypatch, failure):
    async def run():
        host, book, music = rig(book_playing=True)
        async with conversation(monkeypatch, host) as (_, hal, session, clips):
            assert await clips.get() is Clip.OFFER_BOOK
            await reply(hal, session)
            if failure == 'stale':
                music.resumable = True
                host.select(ContentKind.MUSIC)
            elif failure == 'player':
                book.resume_error = 'Niet beschikbaar.'
            session.messages.put_nowait(speech('Ja.'))
            if failure == 'connection':
                session.messages.put_nowait(types.LiveServerMessage(go_away=types.LiveServerGoAway(time_left='0s')))
            else:
                assert await clips.get() is Clip.PLAYBACK_FAILED
            await ended(host)
            assert book.events == ['pause'] and not music.events
    asyncio.run(run())


@pytest.mark.parametrize(('text', 'position', 'allowed'), [
    ('Jo Jaapje, lees verder vanaf de opgeslagen positie.', 'saved', True),
    ('Ga verder vanaf de laatste onderbreking.', 'interruption', True),
    ('Ga verder vanaf de laatste onderbreking.', 'saved', False),
    ('Waar is mijn positie opgeslagen?', 'saved', False),
    ('Nee, ga niet verder vanaf de onderbreking.', 'interruption', False),
])
def test_model_cannot_substitute_a_reader_resume_position(monkeypatch, text, position, allowed):
    async def run():
        host, book, _ = rig(book_playing=True)
        async with conversation(monkeypatch, host, bare=False) as (agent, _, session, _):
            requests = []

            async def control(args, context):
                requests.append(args['position']['kind'])
                return {'status': 'ready'}

            agent.registry.register('pl_control', control)
            await session.receiving.wait()
            session.messages.put_nowait(speech(text))
            session.messages.put_nowait(call('pl_control', command='resume', position={'kind': position}))
            result = await session.responses.get()
            assert result['status'] == ('ready' if allowed else 'not_eligible')
            assert requests == ([position] if allowed else [])
            agent.request_end()
            await ended(host)
            assert book.events == ['pause']
    asyncio.run(run())


def test_failed_music_open_is_reported_without_holding_activation_or_blocking_capture(monkeypatch, tmp_path):
    player, output, selection, _, _, _ = make_player(tmp_path, MusicPlayer)
    entered, release = threading.Event(), threading.Event()

    def opening(*args, **kwargs):
        entered.set()
        assert release.wait(2)
        raise OSError('private driver detail')

    player.replace(selection)
    output.start = opening
    host = ContentHost()
    host.register(player)

    async def run():
        try:
            async with conversation(monkeypatch, host, music=player) as (agent, hal, session, clips):
                assert await clips.get() is Clip.OFFER_MUSIC
                await reply(hal, session)
                session.messages.put_nowait(speech('Ja.'))
                assert await asyncio.to_thread(entered.wait, 1)
                assert host.activation is None and not agent.activation_lock.locked()
                for n in range(35, 52):
                    hal.capture.put_nowait(frame(n))
                    await asyncio.sleep(.002)
                assert not release.is_set() and hal.capture.empty()
                release.set()
                assert await clips.get() is Clip.PLAYBACK_FAILED
                assert not player.is_playing() and host.background()[-1].kind is ContentKind.MUSIC
        finally:
            release.set()
            await asyncio.to_thread(player.close)
    asyncio.run(run())
