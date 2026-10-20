"""Listening cues (#39): rising before microphone transmission, falling when it ends."""

import asyncio
import os
import signal
import struct
import subprocess
import sys
from pathlib import Path

import pyaudio
import pytest
from google.genai import types
from test_audio import FakePortAudio, capture_pcm
from test_convergence_runtime import RuntimeRig, eventually

from jaapje import agent as agent_module
from jaapje.agent import JaapjeAgent
from jaapje.audio import AudioConfig, AudioHAL, PlaybackSpeechGate, mono_pcm16_to_stereo
from jaapje.cues import CUE_HIGH_HZ, CUE_LOW_HZ, CuePlayer, closing_cue, opening_cue
from jaapje.tools import create_registry

OPENING = opening_cue(16000)
CLOSING = closing_cue(16000)
CUE_CALLBACKS = 5  # Two 100 ms notes in 40 ms production callbacks.


def stereo(mono):
    return mono_pcm16_to_stereo(mono, output_sample_width=2)


def make_hal(monkeypatch, *, duplex=True):
    hal = AudioHAL(AudioConfig(playback_prebuffer_ms=0))
    backend = FakePortAudio(hal.config.frames_per_buffer)
    monkeypatch.setattr(pyaudio, "PyAudio", lambda: backend)
    hal.set_input_device(1)
    hal.set_output_device(1 if duplex else 2)
    return hal, backend


async def play_cue(hal, backend, play, *, duplex=True, level=2000):
    """Run cue callbacks as the device would, with the user talking over them."""
    cue = asyncio.create_task(play(timeout=1))
    await asyncio.sleep(0)
    capture = backend.streams[0]
    output = backend.streams[-1]
    rendered = []
    for index in range(CUE_CALLBACKS + 1):
        assert not cue.done()
        hardware, _ = capture_pcm(hal, level + index, duplex=duplex)
        if duplex:
            rendered.append(output.emit(hardware)[0])
        else:
            capture.emit(hardware)
            rendered.append(output.emit()[0])
        await asyncio.sleep(0)
    await asyncio.wait_for(cue, 1)
    return rendered


@pytest.mark.parametrize(("pcm", "first_hz", "second_hz"), [
    (OPENING, CUE_LOW_HZ, CUE_HIGH_HZ),
    (CLOSING, CUE_HIGH_HZ, CUE_LOW_HZ),
])
def test_opening_cue_rises_and_closing_cue_falls(pcm, first_hz, second_hz):
    samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
    half = len(samples) // 2
    assert half == 1600  # Two 100 ms notes at 16 kHz.

    def frequency(note):
        crossings = sum((a < 0) != (b < 0) for a, b in zip(note, note[1:], strict=False))
        return crossings / 2 / (len(note) / 16000)

    assert frequency(samples[:half]) == pytest.approx(first_hz, rel=0.03)
    assert frequency(samples[half:]) == pytest.approx(second_hz, rel=0.03)


@pytest.mark.parametrize("duplex", [True, False])
def test_cues_use_playback_path_and_only_post_cue_capture_is_delivered(monkeypatch, duplex):
    hal, backend = make_hal(monkeypatch, duplex=duplex)
    emitted = []
    hal.set_model_audio_observer(lambda count, _format: emitted.append(count))

    def expected(mono):
        return stereo(mono) if duplex else mono

    async def scenario():
        try:
            hal.start_input_stream()
            startup, _ = capture_pcm(hal, 1111, duplex=duplex)
            backend.streams[0].emit(startup)  # Queued before the cue starts.
            rendered = await play_cue(hal, backend, hal.play_opening_cue, duplex=duplex)

            assert b"".join(rendered[:CUE_CALLBACKS]) == expected(OPENING)  # L = AEC ref = R.
            assert not any(rendered[CUE_CALLBACKS])
            fresh_hardware, fresh = capture_pcm(hal, 3333, duplex=duplex)
            backend.streams[0].emit(fresh_hardware)
            received = await asyncio.wait_for(hal.receive_capture(), 1)
            assert received.chunk.data == fresh
            assert received.chunk.dropped_before == 0
            assert received.playback_active  # The cue's acoustic tail engages the gate.

            rendered = await play_cue(hal, backend, hal.play_closing_cue, duplex=duplex)
            assert b"".join(rendered[:CUE_CALLBACKS]) == expected(CLOSING)

            health = hal.health_snapshot()
            assert health["opening_cues"] == 1
            assert health["closing_cues"] == 1
            assert health["cue_capture_discarded"] == 1 + 2 * (CUE_CALLBACKS + 1)
            assert health["capture_dropped"] == 0
            assert health["playback_underruns"] == 0
            assert health["cue_pending"] is False
            assert sum(emitted) == 0  # No convergence warm-up from either cue.
            assert not hal.is_playing()
        finally:
            hal.shutdown()

    asyncio.run(scenario())


def test_cues_are_refused_before_capture_starts(monkeypatch):
    hal, backend = make_hal(monkeypatch)

    async def scenario():
        for play in (hal.play_opening_cue, hal.play_closing_cue):
            with pytest.raises(RuntimeError, match="capture must be started"):
                await play(timeout=1)
        assert backend.streams == []
        assert not hal._cues.pending

    asyncio.run(scenario())


def test_cancelled_or_stopped_cue_leaves_no_wait_and_next_cue_restarts(monkeypatch):
    hal, backend = make_hal(monkeypatch)

    async def scenario():
        try:
            hal.start_input_stream()
            first = asyncio.create_task(hal.play_opening_cue(timeout=5))
            await asyncio.sleep(0)
            backend.streams[-1].emit(None)
            with pytest.raises(RuntimeError, match="already pending"):
                await hal.play_closing_cue(timeout=5)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            assert not hal._cues.pending

            # A stream stopped from a worker thread fails the owner's wait.
            stopped = asyncio.create_task(hal.play_opening_cue(timeout=5))
            await asyncio.sleep(0)
            chunk = backend.streams[-1].emit(None)[0]
            assert chunk == stereo(OPENING[: len(chunk) // 2])
            await asyncio.to_thread(hal.stop_input_stream)
            with pytest.raises(RuntimeError, match="capture stopped"):
                await asyncio.wait_for(stopped, 1)
            assert not hal._cues.pending

            hal.start_input_stream()
            rendered = await play_cue(hal, backend, hal.play_opening_cue)
            assert b"".join(rendered[:CUE_CALLBACKS]) == stereo(OPENING)
            assert hal.health_snapshot()["opening_cues"] == 1
        finally:
            hal.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("after_cue", ["echo", "speech"])
def test_post_cue_tail_holds_echo_but_releases_immediate_speech_unclipped(monkeypatch, after_cue):
    hal, backend = make_hal(monkeypatch)
    now = [0]
    hal._cues = CuePlayer(clock_ns=lambda: now[0])
    agent = JaapjeAgent(hal, create_registry(), api_key="test", gate=PlaybackSpeechGate())

    class Session:
        def __init__(self):
            self.sent = []
            self.delivered = asyncio.Event()

        async def send_realtime_input(self, *, audio):
            self.sent.append(audio.data)
            self.delivered.set()

    async def send(level):
        hardware, expected = capture_pcm(hal, level, duplex=True)
        session.delivered.clear()
        backend.streams[0].emit(hardware)
        await asyncio.wait_for(session.delivered.wait(), 1)
        return expected

    session = Session()

    async def scenario():
        agent._start_mic()
        # Loud talk during the cue is discarded.
        await play_cue(hal, backend, hal.play_opening_cue, level=6000)
        sender = asyncio.create_task(agent._audio_sender(session))
        try:
            if after_cue == "echo":
                # A residual cue burst inside the 250 ms tail is not a user turn.
                for level in (5000, 5000, 5000, 100, 100, 100):
                    frame = await send(level)
                assert session.sent == [bytes(len(frame))] * 6
                now[0] += 250_000_000
                after = [await send(100), await send(5000)]
                assert session.sent[6:] == after
            else:
                speech = [await send(4000 + index) for index in range(7)]
                assert agent.gate is not None and agent.gate.is_open
                assert session.sent[6:] == speech  # Every post-cue speech frame.
        finally:
            sender.cancel()
            await sender
            hal.shutdown()

    asyncio.run(scenario())


def test_each_connection_opens_and_closes_audibly_around_fresh_capture(monkeypatch):
    rig = RuntimeRig(monkeypatch)
    hal = rig.agent.hal

    def sender_running():
        return any(t.get_name() == "audio-sender" and not t.done() for t in asyncio.all_tasks())

    async def render_pending_cue(stream, capture=None):
        await eventually(lambda: hal._cues.pending)
        rendered = bytearray()
        while hal._cues.pending:
            in_data = None if capture is None else b"\x00\x00" + capture
            output, _ = stream.callback(in_data, stream.frames, {}, 0)
            rendered.extend(output)
            await asyncio.sleep(0.005)
        return bytes(rendered)

    def assert_cue(rendered, mono):
        assert rendered[: len(stereo(mono))] == stereo(mono)
        assert not any(rendered[len(stereo(mono)) :])

    async def run():
        try:
            await rig.start(manual_cues=True)
            for number in (1, 2):
                session, stream = rig.sessions[-1], rig.pa.streams[-1]
                assert rig.agent.health.snapshot()["connection"] == "connected"
                assert not sender_running()
                # The user talks over the cue; none of it is sent.
                assert_cue(await render_pending_cue(stream, b"\x66\x66"), OPENING)
                assert session.capture == []
                await eventually(lambda: rig.agent.health.snapshot()["connection"] == "listening")
                fresh = struct.pack("<h", number * 1000)
                await rig.capture(fresh)
                assert session.capture == [fresh]
                if number == 1:
                    await rig.deliver(
                        types.LiveServerMessage(go_away=types.LiveServerGoAway(time_left="0s"))
                    )
                    # The closing cue plays on the old stream before it closes.
                    assert_cue(await render_pending_cue(stream), CLOSING)
                    await eventually(lambda: len(rig.pa.streams) == 2)
                    assert stream.closed
                    assert stream.rendered_at_close is not None
            assert rig.sessions[0].capture == [struct.pack("<h", 1000)]
            snapshot = rig.agent.health_snapshot()
            assert snapshot["audio"]["opening_cues"] == 2
            assert snapshot["audio"]["closing_cues"] == 1
            assert snapshot["audio"]["playback_underruns"] == 0
            assert snapshot["audio"]["capture_dropped"] == 0
            assert snapshot["counters"]["reconnects"] == 1
            assert snapshot["faults"] == []
            assert rig.monitor.emitted_seconds == 0
            # Operator stop also ends listening audibly.
            rig.agent.request_shutdown()
            assert_cue(await render_pending_cue(rig.pa.streams[-1]), CLOSING)
            await asyncio.wait_for(rig.runtime, 3)
            assert rig.agent.health_snapshot()["audio"]["closing_cues"] == 2
        finally:
            await rig.close()

    asyncio.run(run())


def test_blocked_output_fails_closed_and_releases_session_resources(monkeypatch):
    monkeypatch.setattr(agent_module, "CUE_TIMEOUT_SECONDS", 0.05)
    rig = RuntimeRig(monkeypatch)

    async def run():
        try:
            await rig.start(manual_cues=True)
            await eventually(lambda: rig.agent.hal._cues.pending)
            rig.pa.streams[-1].render()  # Output stops mid-cue.
            with pytest.raises(TimeoutError, match="listening cue"):
                await asyncio.wait_for(rig.runtime, 3)
            assert rig.agent.is_shutdown
            assert not rig.agent.hal._cues.pending
            assert "opening_cue_failure" in rig.agent.health_snapshot()["faults"]
            assert rig.agent.health_snapshot()["connection"] != "listening"
            assert rig.agent.health_snapshot()["audio"]["closing_cues"] == 0
            assert rig.sessions[0].capture == []
            assert len(rig.clients) == 1
            rig.assert_released()
        finally:
            await rig.close()

    asyncio.run(run())


def test_silent_closing_cue_is_a_fault_but_session_still_releases(monkeypatch):
    monkeypatch.setattr(agent_module, "CUE_TIMEOUT_SECONDS", 0.05)
    rig = RuntimeRig(monkeypatch)

    async def run():
        try:
            await rig.start(manual_cues=True)
            await eventually(lambda: rig.agent.hal._cues.pending)
            while rig.agent.hal._cues.pending:
                rig.pa.streams[-1].render()
            await eventually(lambda: rig.agent.health.snapshot()["connection"] == "listening")
            rig.agent.request_shutdown()  # Nothing renders the closing cue.
            await asyncio.wait_for(rig.runtime, 3)
            assert "closing_cue_failure" in rig.agent.health_snapshot()["faults"]
            assert not rig.agent.hal._cues.pending
            rig.assert_released()
        finally:
            await rig.close()

    asyncio.run(run())


def test_operator_stop_during_opening_cue_ends_wait_promptly_without_closing_cue(monkeypatch):
    rig = RuntimeRig(monkeypatch)

    async def run():
        try:
            await rig.start(manual_cues=True)
            await eventually(lambda: rig.agent.hal._cues.pending)
            rig.pa.streams[-1].render()
            rig.agent.request_shutdown()
            # Well inside the 2 s cue bound: the stop, not a timeout, ends the wait.
            await asyncio.wait_for(rig.runtime, 1)
            assert not rig.agent.hal._cues.pending
            assert rig.agent.health_snapshot()["faults"] == []
            assert rig.agent.health_snapshot()["audio"]["closing_cues"] == 0
            assert rig.sessions[0].capture == []
            rig.assert_released()
            await rig.agent.shutdown()
        finally:
            await rig.close()

    asyncio.run(run())


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_operator_signal_while_listening_plays_closing_cue_and_exits_cleanly(signum, tmp_path):
    # The real entrypoint and signal handlers; only device and SDK are simulated.
    script = r"""
import asyncio, os, sys
from types import SimpleNamespace
from pathlib import Path
sys.path.insert(0, "tests")
from test_agent import SimulatedPortAudio, render_cues
from jaapje import __main__ as m, audio, agent
from jaapje.cues import closing_cue, opening_cue
from jaapje.xvf import AECConvergenceMonitor, XVFHostAdapter
os.environ["GEMINI_API_KEY"] = "test"
pa = SimulatedPortAudio()
audio.pyaudio.PyAudio = lambda: pa
original_hal = audio.AudioHAL
hal = None
def make_hal(config):
    global hal
    hal = original_hal(audio.AudioConfig(playback_prebuffer_ms=config.playback_prebuffer_ms))
    return hal
m.AudioHAL = make_hal
m.preflight_hardware = lambda _: SimpleNamespace(
    report=SimpleNamespace(firmware=(2,0,9), host_tool_revision="test"),
    convergence=AECConvergenceMonitor(XVFHostAdapter(Path("/simulated/xvf_host"))))
m.find_alsa_capture_device = lambda: "simulated"
m.probe_capture_health = lambda _: SimpleNamespace(healthy=True)
agent.JaapjeAgent.print_devices = lambda _: None
agent.JaapjeAgent.set_input_device = lambda self, _: self.hal.set_input_device(1)
agent.JaapjeAgent.set_output_device = lambda self, _: self.hal.set_output_device(1)
class Session:
    async def send_realtime_input(self, **kw): pass
    async def receive(self):
        # Receive starts only once listening; then the operator presses Ctrl+C.
        asyncio.get_running_loop().call_later(.05, os.kill, os.getpid(), SIGNAL)
        await asyncio.Event().wait()
        yield
class Client:
    def __init__(self, **kw):
        self.aio = SimpleNamespace(live=SimpleNamespace(connect=lambda **kw: self), aclose=self.aclose)
    async def __aenter__(self):
        self.clock = asyncio.create_task(render_cues(pa, hal))
        return Session()
    async def __aexit__(self, *args): pass
    async def aclose(self): pass
    def close(self): pass
agent.genai.Client = Client
m.main()
rendered = pa.streams[0].rendered_at_close
stereo = lambda pcm: audio.mono_pcm16_to_stereo(pcm, output_sample_width=2)
opened, closed = rendered.find(stereo(opening_cue(16000))), rendered.find(stereo(closing_cue(16000)))
print("CUES", opened, closed, flush=True)
""".replace("SIGNAL", str(int(signum)))
    root = Path(__file__).parents[1]
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            "--no-transcripts",
            "--input-device",
            "1",
            "--output-device",
            "1",
        ],
        cwd=root,
        text=True,
        capture_output=True,
        timeout=15,
        env={
            **os.environ,
            "PERSONALITY_PATH": str(root / "personality.txt"),
            "NRC_DATA_DIR": str(tmp_path / "nrc"),
        },
    )
    assert result.returncode == 0, result.stderr
    opened, closed = map(int, result.stdout.split("CUES ", 1)[1].split())
    assert 0 <= opened < closed  # Rising first; falling rendered before the stream closed.
    assert "Afsluittoon afgespeeld" in result.stderr
