"""Dutch farewells through the activation, Live receiver and closing cue."""

import asyncio
import threading

import pytest
from google.genai import types
from test_activation import frame
from test_activation_review import wake
from test_content_host import rig
from test_voice_resume import answer, call, conversation, ended, reply, speech

from jaapje import agent as runtime
from jaapje.announcements import AnnouncementKind
from jaapje.content_host import ContentHost


@pytest.mark.parametrize(('farewell', 'final', 'response'), [
    ('Dankjewel, tot ziens.', True, 'Graag gedaan, tot de volgende keer.'),
    ('Dank je, tot ziens.', None, 'Graag gedaan. Tot de volgende keer.'),
    ('Dag Jaapje.', True, 'Tot ziens!'),
])
def test_spoken_farewell_without_tool_drains_then_closes_once(monkeypatch, farewell, final, response):
    async def run():
        host = ContentHost()
        async with conversation(monkeypatch, host, timeout=30) as (agent, hal, session, _):
            await session.receiving.wait()
            session.messages.put_nowait(speech('Pauzeer de muziek even.'))
            session.messages.put_nowait(answer('Ik heb de muziek voor je gepauzeerd.'))
            session.messages.put_nowait(speech(farewell[:4], False))
            session.messages.put_nowait(speech(farewell[4:], False if final else None))
            if final:
                session.messages.put_nowait(speech(''))
            draining = threading.Event()
            release = threading.Event()
            flush = hal.flush_audio

            def wait_for_speaker(**kwargs):
                assert hal.playing
                draining.set()
                assert release.wait(2)
                flush(**kwargs)

            hal.flush_audio = wait_for_speaker
            try:
                session.messages.put_nowait(answer(response))
                assert await asyncio.to_thread(draining.wait, 1)
                assert 'closing' not in hal.events and not session.closed
            finally:
                release.set()
                hal.flush_audio = flush
            await ended(host)
            assert hal.events == ['capture', 'opening', 'closing', 'session_exit']
            assert session.closed == ['session', 'async_client', 'client']
            assert not agent.live_failed and not agent.is_shutdown
    asyncio.run(run())


@pytest.mark.parametrize('text', [
    'Jo Jaapje, beëindig het gesprek.', 'Bedankt, sluit het gesprek af.',
    'Dank je wel, dat was alles. Tot ziens.', 'Doei Jaapje!',
    'Laat maar, ik heb geen vraag meer. Beëindig het gesprek.',
])
def test_silent_live_cannot_hold_an_explicit_goodbye_until_inactivity(monkeypatch, text):
    monkeypatch.setattr(runtime, 'GOODBYE_REPLY_SECONDS', .04)

    async def run():
        host = ContentHost()
        async with conversation(monkeypatch, host, timeout=30) as (_, hal, session, _):
            await session.receiving.wait()
            session.messages.put_nowait(speech(text))
            await ended(host)
            assert hal.events.count('closing') == 1 and session.closed[-1] == 'client'
    asyncio.run(run())


def test_goodbye_after_offer_seals_upload_and_rejects_late_resume_until_next_wake(monkeypatch):
    async def run():
        host, book, _ = rig(book_playing=True)
        async with conversation(monkeypatch, host, timeout=30) as (_, hal, session, clips):
            assert await clips.get() is AnnouncementKind.OFFER_BOOK
            await reply(hal, session)
            session.messages.put_nowait(speech('Tot ziens.'))
            session.messages.put_nowait(call('resume_content'))
            assert (await session.responses.get())['status'] == 'ending'
            uploaded = len(session.uploaded)
            for i in range(35, 40):
                hal.capture.put_nowait(frame(i, 6000))
            while not hal.capture.empty():
                await asyncio.sleep(.001)
            session.messages.put_nowait(speech('Ja, graag.'))
            session.messages.put_nowait(call('end_conversation'))
            assert (await session.responses.get())['status'] == 'ending'
            await ended(host)
            assert book.events == ['pause'] and len(session.uploaded) == uploaded
            assert hal.events.count('closing') == 1

            session.receiving.clear()
            session.uploaded.clear()
            await wake(hal)
            assert await clips.get() is AnnouncementKind.OFFER_BOOK
            await reply(hal, session)
            session.messages.put_nowait(speech('Ja, graag.'))
            await ended(host)
            assert book.events == ['pause', 'resume'] and hal.events.count('closing') == 2
    asyncio.run(run())


@pytest.mark.parametrize(('text', 'finished'), [
    ('Bedankt.', True), ('Stop!', True), ('Dag Jaapje.', True),
    ('Hoe zeg je tot ziens in het Italiaans?', True), ('Beëindig het gesprek niet.', True),
    ('Tot ziens, maar eerst nog één vraag.', True), ('Tot ziens.', False),
    ('x' * 513 + ' tot ziens', True),
])
def test_nonterminal_speech_and_generated_farewell_allow_followup(monkeypatch, text, finished):
    async def run():
        host = ContentHost()
        async with conversation(monkeypatch, host, timeout=30) as (agent, hal, session, _):
            await session.receiving.wait()
            activation = host.activation
            session.messages.put_nowait(speech(text, finished))
            session.messages.put_nowait(answer('Tot ziens!'))
            agent.registry.register('get_time', lambda args, context: 'Het is vier uur.')
            session.messages.put_nowait(speech('Hoe laat is het?'))
            session.messages.put_nowait(call('get_time'))
            assert await session.responses.get() == 'Het is vier uur.'
            assert host.activation is activation and 'closing' not in hal.events
            session.messages.put_nowait(call('end_conversation'))
            await ended(host)
    asyncio.run(run())


def test_interruption_discards_unfinished_goodbye_and_foreground_response_precedes_close(monkeypatch):
    async def run():
        host = ContentHost()
        entered, release = asyncio.Event(), asyncio.Event()

        async def handler(args, context):
            entered.set()
            await release.wait()
            return 'Klaar.'

        async with conversation(monkeypatch, host, timeout=30) as (agent, hal, session, _):
            await session.receiving.wait()
            agent.registry.register('work', handler)
            session.messages.put_nowait(speech('Tot ziens.', None))
            session.messages.put_nowait(types.LiveServerMessage(server_content=types.LiveServerContent(
                interrupted=True, turn_complete=True)))
            session.messages.put_nowait(speech('Nog een vraag.'))
            session.messages.put_nowait(call('work'))
            await entered.wait()
            session.messages.put_nowait(speech('Tot morgen.', complete=True))
            while not session.messages.empty():
                await asyncio.sleep(.001)
            assert not session.closed and 'closing' not in hal.events
            release.set()
            assert await session.responses.get() == 'Klaar.'
            await ended(host)
            assert hal.events.count('closing') == 1
    asyncio.run(run())
