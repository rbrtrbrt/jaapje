import asyncio
import io
import json
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_agent import SimulatedPortAudio, make_agent, render_cues, trigger_wake

from jaapje import __main__ as entry
from jaapje import agent as agent_module
from jaapje.audio import PlaybackSpeechGate
from jaapje.capture import CapturedAudio
from jaapje.console import ConsoleSink
from jaapje.domain import AudioChunk, PCMFormat
from jaapje.health import RuntimeHealth
from jaapje.lifecycle import Cleanup, blocking, bounded
from jaapje.transcript import ConversationTranscript, TranscriptConfig, TranscriptWriter


def test_cleanup_preserves_primary_and_attempts_remaining_stages():
    primary = ValueError("original runtime failure")
    stages = []

    async def fail():
        raise OSError("cleanup failure")

    async def finish():
        stages.append("released")

    async def run():
        cleanup = Cleanup()
        await cleanup.run("first", fail())
        await cleanup.run("second", finish())
        with pytest.raises(ValueError) as caught:
            cleanup.finish(primary)
        assert caught.value is primary
        assert isinstance(caught.value.__cause__, ExceptionGroup)

    asyncio.run(run())
    assert stages == ["released"]


def test_bounded_native_cleanup_does_not_block_event_loop():
    release = threading.Event()
    started = threading.Event()

    def stuck():
        started.set()
        release.wait()

    async def run():
        try:
            with pytest.raises(TimeoutError):
                await blocking(stuck, timeout=0.03)
            assert started.is_set()
            assert not release.is_set()
        finally:
            release.set()

    asyncio.run(run())


def test_bounded_async_cleanup_cancels_owned_operation():
    cancelled = asyncio.Event()

    async def stuck():
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def run():
        with pytest.raises(TimeoutError):
            await bounded(stuck(), timeout=0.01)
        await asyncio.wait_for(cancelled.wait(), 1)

    asyncio.run(run())


@pytest.mark.parametrize("failed", [False, True])
def test_bad_console_does_not_prevent_core_cleanup(monkeypatch, failed):
    release = threading.Event()
    entered = threading.Event()

    class Sink:
        def write(self, _text):
            entered.set()
            if failed:
                raise OSError("terminal unavailable")
            release.wait()

        def flush(self):
            pass

    console = ConsoleSink(Sink(), capacity=1)
    pa = SimulatedPortAudio()
    agent = make_agent(monkeypatch, pa)
    agent.console = console

    async def run():
        agent._start_mic()
        console.write("one")
        assert await blocking(lambda: entered.wait(1))
        console.write("two")
        console.write("three")
        try:
            await agent.shutdown()
            assert pa.streams[0].closed
            assert pa.terminate_calls == 1
            assert not await console.aclose(timeout=0.02)
            assert agent.health_snapshot()["state"] == "degraded"
        finally:
            release.set()
            await console.aclose()

    asyncio.run(run())


def test_startup_failure_releases_audio_and_reports_final_health(monkeypatch):
    stream = io.StringIO()
    released = []
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    monkeypatch.setenv("PERSONALITY_PATH", "/nonexistent/jaapje-personality")
    monkeypatch.setattr(entry, "ConsoleSink", lambda: ConsoleSink(stream))
    monkeypatch.setattr(
        entry, "AudioHAL", lambda _config: SimpleNamespace(shutdown=lambda: released.append(1))
    )
    args = SimpleNamespace(playback_prebuffer_ms=800)
    with pytest.raises(FileNotFoundError):
        asyncio.run(entry._run(args))
    assert released == [1]
    final = json.loads(stream.getvalue().split("[Health] ")[1].splitlines()[0])
    assert final["final"] is True
    assert final["connection"] == "stopped"
    assert final["state"] == "degraded"


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_operator_signals_exit_cleanly_without_hardware(signum, tmp_path):
    # Real process signals exercise main's installed handlers and final ownership,
    # not a direct invocation of a signal callback.
    script = """
import asyncio, os, signal
from types import SimpleNamespace
from pathlib import Path
from jaapje.xvf import AECConvergenceMonitor, XVFHostAdapter
from jaapje import __main__ as m
from jaapje.agent import JaapjeAgent
os.environ["GEMINI_API_KEY"] = "test"
m.preflight_hardware = lambda _: SimpleNamespace(report=SimpleNamespace(firmware=(2,0,9), host_tool_revision="test"), convergence=AECConvergenceMonitor(XVFHostAdapter(Path("/simulated/xvf_host"))))
m.find_alsa_capture_device = lambda: "simulated"
m.probe_capture_health = lambda _: SimpleNamespace(healthy=True)
JaapjeAgent.print_devices = lambda _: None
async def session(self):
    asyncio.get_running_loop().call_later(.05, os.kill, os.getpid(), SIGNAL)
    await self._stop.wait()
JaapjeAgent.run_session = session
m.main()
""".replace("SIGNAL", str(int(signum)))
    result = subprocess.run(
        [sys.executable, "-c", script, "--no-transcripts"],
        cwd=Path(__file__).parents[1],
        text=True,
        capture_output=True,
        timeout=10,
        env={
            **os.environ,
            "PERSONALITY_PATH": str(Path(__file__).parents[1] / "personality.txt"),
            "NRC_DATA_DIR": str(tmp_path / "nrc"),
        },
    )
    assert result.returncode == 0, result.stderr
    finals = [
        json.loads(line.split("[Health] ")[1])
        for line in result.stderr.splitlines()
        if "[Health] " in line
    ]
    assert finals[-1]["final"] is True
    assert finals[-1]["connection"] == "stopped"


def test_operator_shutdown_does_not_hide_session_cleanup_failure(monkeypatch, caplog):
    pa = SimulatedPortAudio()
    agent = make_agent(monkeypatch, pa)
    agent.hal.config.frames_per_buffer = 640
    closed = []
    async def send_realtime_input(**kwargs):
        pass


    class Context:
        async def __aenter__(self):
            return SimpleNamespace(send_realtime_input=send_realtime_input)

        async def __aexit__(self, *_args):
            closed.append("session")
            raise OSError("session close failed")

    async def aclose():
        closed.append("async_client")

    client = SimpleNamespace(
        aio=SimpleNamespace(
            live=SimpleNamespace(connect=lambda **_kwargs: Context()), aclose=aclose
        ),
        close=lambda: closed.append("client"),
    )
    monkeypatch.setattr(agent_module.genai, "Client", lambda **_kwargs: client)

    async def receive(_session, current):
        current.request_shutdown()
        await asyncio.Event().wait()

    monkeypatch.setattr(agent_module, "_receive_messages", receive)

    async def run():
        clock = asyncio.create_task(render_cues(pa, agent.hal))
        wake = asyncio.create_task(trigger_wake(agent, pa))
        try:
            with pytest.raises(ExceptionGroup):
                await agent.run_session()
        finally:
            clock.cancel()
            await wake
        await agent.shutdown()

    asyncio.run(run())
    assert closed == ["session", "async_client", "client"]
    assert "session close (OSError)" in caplog.text
    assert "session close failed" not in caplog.text
    assert all(s.closed for s in pa.streams)
    assert pa.terminate_calls == 1


def test_full_blocked_transcripts_do_not_stall_voice_or_core_shutdown(monkeypatch, tmp_path):
    release = threading.Event()
    entered = threading.Event()
    original = TranscriptWriter._write_record

    def stuck(self, encoded):
        entered.set()
        release.wait()
        original(self, encoded)

    monkeypatch.setattr(TranscriptWriter, "_write_record", stuck)
    writer = TranscriptWriter(TranscriptConfig(tmp_path, queue_capacity=1))
    pa = SimulatedPortAudio()
    agent = make_agent(monkeypatch, pa)
    agent.transcript = ConversationTranscript(writer)
    received = []

    async def send_realtime_input(*, audio):
        received.append(audio.data)
        agent.request_shutdown()

    async def run():
        agent._start_mic()
        agent.transcript.start_session()
        assert await blocking(lambda: entered.wait(1))
        agent.transcript.input("new input")
        agent.transcript.output("queue is now full")
        pa.streams[0].callback(b"\x00\x00\x34\x12" * 4, 4, {}, 0)
        try:
            await asyncio.wait_for(
                agent._audio_sender(SimpleNamespace(send_realtime_input=send_realtime_input)), 1
            )
            await agent.shutdown()
            assert pa.streams[0].closed
            assert pa.terminate_calls == 1
            assert not await writer.close(timeout=0.02)
            assert agent.health_snapshot()["state"] == "degraded"
        finally:
            release.set()
            assert await writer.close()

    asyncio.run(run())
    assert received == [b"\x34\x12" * 4]
    assert writer.snapshot()["queue_full"] == 1


@pytest.mark.parametrize("authorized_listener", [True, False])
def test_sender_only_exempts_authorized_initial_retention(monkeypatch, authorized_listener):
    agent = make_agent(monkeypatch, SimulatedPortAudio())
    agent.health = RuntimeHealth(clock_ns=lambda: 200_000_000)
    agent.gate = PlaybackSpeechGate()
    agent._initial_command_through = 10
    # A listener must classify before accounting, not reuse the previous flag.
    # Conversely, the legacy initial-command flag alone is not authorization.
    agent._initial_command = not authorized_listener
    sent = []
    snapshots = []
    pcm = b"\x34\x12" * 640

    async def run():
        incoming = asyncio.Queue()
        for sequence in (9, 10, 11):
            incoming.put_nowait(
                CapturedAudio(
                    AudioChunk(
                        data=pcm,
                        format=PCMFormat(sample_rate=16000, channels=1, sample_width=2),
                        captured_at_ns=0,
                        sequence=sequence,
                    ),
                    playback_active=True,
                )
            )
        if authorized_listener:
            monkeypatch.setattr(agent, "listener", SimpleNamespace(receive=incoming.get))
        else:
            monkeypatch.setattr(agent.hal, "receive_capture", incoming.get)

        async def send_realtime_input(*, audio):
            sent.append((audio.data, audio.mime_type))
            snapshots.append(agent.health.snapshot())
            if len(sent) == 3:
                agent.request_shutdown()

        await asyncio.wait_for(
            agent._audio_sender(SimpleNamespace(send_realtime_input=send_realtime_input)), 1
        )

    asyncio.run(run())
    assert [snapshot["capture_delivery_age_ms"] for snapshot in snapshots] == [200.0] * 3
    assert [snapshot["capture_max_age_ms"] for snapshot in snapshots] == [200.0] * 3
    assert snapshots[-1]["counters"]["capture_delivered"] == 3
    assert snapshots[-1]["counters"]["capture_delivery_gaps"] == 0
    if authorized_listener:
        assert [snapshot["faults"] for snapshot in snapshots] == [[], [], ["stale_capture"]]
        assert snapshots[-1]["counters"]["capture_retained"] == 2
        assert snapshots[-1]["counters"]["faults"] == 1
        assert [data for data, _mime in sent] == [pcm, pcm, bytes(len(pcm))]
        assert agent._initial_command is False
    else:
        assert all(snapshot["faults"] == ["stale_capture"] for snapshot in snapshots)
        assert "capture_retained" not in snapshots[-1]["counters"]
        assert snapshots[-1]["counters"]["faults"] == 3
        assert [data for data, _mime in sent] == [pcm] * 3
    assert [mime for _data, mime in sent] == ["audio/pcm;rate=16000"] * 3
