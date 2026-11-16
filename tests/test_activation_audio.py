import asyncio
import struct

from test_agent import SimulatedPortAudio, make_agent

from jaapje import audio as audio_module


def test_local_announcements_emit_without_model_convergence_credit(monkeypatch):
    pa = SimulatedPortAudio()
    agent = make_agent(monkeypatch, pa)
    monkeypatch.setattr(audio_module.time, "monotonic_ns", lambda: int(pa.now * 1_000_000_000))
    observed = []
    agent.hal.set_model_audio_observer(lambda count, fmt: observed.append(count))

    async def run():
        agent.hal.start_input_stream()
        agent.hal.enqueue_local_audio(struct.pack('<9h', *range(100, 109)), 16000)
        pa.streams[0].render()
        assert any(pa.streams[0].rendered)
        assert sum(observed) == 0
        assert agent.hal.output_silent_for() == 0
        await agent.shutdown()
    asyncio.run(run())


def test_reading_receipts_count_rendered_partial_chunks_and_clear_discards_remainder(monkeypatch):
    pa = SimulatedPortAudio()
    agent = make_agent(monkeypatch, pa)
    receipts = []

    async def run():
        agent.hal.start_input_stream()
        assert agent.hal.enqueue_local_reading(b'\x01\x00' * 6, receipts.append)
        assert receipts == []
        pa.streams[0].render()
        assert receipts == [8]
        assert agent.hal.local_reading_pending_bytes == 4
        agent.hal.clear_local_reading()
        pa.streams[0].render()
        assert receipts == [8]
        assert agent.hal.local_reading_pending_bytes == 0
        await agent.shutdown()
    asyncio.run(run())


def test_speech_diagnostic_reports_rendered_frames_and_cancellation_clears_only_local(monkeypatch):
    pa = SimulatedPortAudio()
    agent = make_agent(monkeypatch, pa)

    async def run():
        agent.hal.start_input_stream()
        rendering = asyncio.create_task(agent.hal.render_diagnostic(b'\x01\x00' * 8))
        await asyncio.sleep(0)
        pa.streams[0].render()
        pa.streams[0].render()
        report = await asyncio.wait_for(rendering, 1)
        assert report.outcome == 'completed' and report.rendered_frames == 8
        rendering = asyncio.create_task(agent.hal.render_diagnostic(b'\x01\x00' * 8))
        await asyncio.sleep(0)
        agent.hal.enqueue_audio(b'\x02\x00' * 9, 16000)
        rendering.cancel()
        await asyncio.gather(rendering, return_exceptions=True)
        assert agent.hal.local_reading_pending_bytes == 0
        assert agent.hal.is_playing()  # model reply was not cleared
        await agent.shutdown()
    asyncio.run(run())


def test_shared_speech_gain_applies_once_at_emission_to_queued_model_and_local_audio(monkeypatch):
    pa = SimulatedPortAudio()
    agent = make_agent(monkeypatch, pa)
    async def run():
        agent.hal.start_input_stream()
        agent.hal.enqueue_audio(struct.pack('<9h', *([1000] * 9)), 16000)
        agent.hal.finish_turn()
        agent.hal.set_speech_gain(.5)
        pa.streams[0].render()
        assert struct.unpack('<8h', pa.streams[0].rendered[-16:]) == (500,) * 8
        agent.hal.clear_playback()
        agent.hal.enqueue_local_reading(struct.pack('<4h', *([1000] * 4)), lambda count: None)
        pa.streams[0].render()
        assert struct.unpack('<8h', pa.streams[0].rendered[-16:]) == (500,) * 8
        await agent.shutdown()
    asyncio.run(run())


def test_speech_output_status_requires_selected_present_output_without_opening_stream(monkeypatch):
    pa = SimulatedPortAudio()
    pa.get_device_info_by_index = lambda index: {'name': 'XVF3800', 'maxOutputChannels': 2}
    agent = make_agent(monkeypatch, pa)
    snapshot = agent.hal.speech_output_snapshot()
    assert snapshot['available'] and snapshot['matched_device'] == 'XVF3800'
    assert pa.streams == []
    agent.hal.set_output_device(None)
    snapshot = agent.hal.speech_output_snapshot()
    assert not snapshot['available'] and snapshot['reason'] == 'not_configured'
    assert pa.streams == []
    agent.hal.shutdown()
