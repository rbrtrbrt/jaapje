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
from google.genai import types
from test_agent import SimulatedPortAudio, make_agent, render_cues

from jaapje import __main__ as entry
from jaapje import agent as agent_module
from jaapje.console import ConsoleSink
from jaapje.lifecycle import Cleanup, blocking, bounded
from jaapje.tools import ToolRegistry
from jaapje.transcript import ConversationTranscript, TranscriptConfig, TranscriptWriter


def test_reconnect_preserves_capture_transcripts_tools_and_releases_clients(monkeypatch, tmp_path):
    pa = SimulatedPortAudio()
    agent = make_agent(monkeypatch, pa)
    writer = TranscriptWriter(TranscriptConfig(tmp_path / "transcripts"))
    agent.transcript = ConversationTranscript(writer)
    registry = ToolRegistry()
    registry.register("get_time", lambda _args, _context: "Het is twaalf uur.")
    agent.registry = registry
    instructions = iter(["Eerste instructie", "Tweede instructie"])

    async def system_instruction():
        return next(instructions)

    agent.system_instruction = system_instruction
    clients = []
    sessions = []

    class Session:
        def __init__(self, number):
            self.number = number
            self.sent = asyncio.Event()
            self.capture = []
            self.responses = []
            self.tool_done = asyncio.Event()

        async def send_realtime_input(self, *, audio):
            self.capture.append(audio.data)
            self.sent.set()

        async def send_tool_response(self, *, function_responses):
            self.responses.extend(function_responses)
            self.tool_done.set()

        async def receive(self):
            # Drive the real full-duplex callback and sender on every new session.
            pa.streams[-1].callback(b"\x00\x00\x34\x12" * 4, 4, {}, 0)
            await self.sent.wait()
            yield types.LiveServerMessage(
                server_content=types.LiveServerContent(
                    input_transcription=types.Transcription(text=f"Vraag {self.number}"),
                    output_transcription=types.Transcription(text="Eerste antwoord"),
                )
            )
            yield types.LiveServerMessage(
                server_content=types.LiveServerContent(turn_complete=True)
            )
            if self.number == 1:
                yield types.LiveServerMessage(go_away=types.LiveServerGoAway(time_left="0s"))
            else:
                yield types.LiveServerMessage(
                    tool_call=types.LiveServerToolCall(
                        function_calls=[types.FunctionCall(name="get_time", id="clock", args={})]
                    )
                )
                # BLOCKING Live tools resume model output after the response.
                await self.tool_done.wait()
                yield types.LiveServerMessage(
                    server_content=types.LiveServerContent(
                        input_transcription=types.Transcription(text="Nog een vraag"),
                        output_transcription=types.Transcription(text="Afgebroken antwoord"),
                    )
                )
                # New input in the interruption batch belongs to the next turn.
                yield types.LiveServerMessage(
                    server_content=types.LiveServerContent(
                        interrupted=True,
                        turn_complete=True,
                        input_transcription=types.Transcription(text="Stop, nieuwe vraag"),
                    )
                )
                yield types.LiveServerMessage(
                    server_content=types.LiveServerContent(
                        output_transcription=types.Transcription(text="Onvoltooid antwoord"),
                    )
                )
                agent.request_shutdown()
                await asyncio.Event().wait()

    class Client:
        def __init__(self, **_kwargs):
            self.number = len(clients) + 1
            self.closed = False
            self.async_closed = False
            self.session_closed = False
            self.aio = SimpleNamespace(
                live=SimpleNamespace(connect=self.connect), aclose=self.aclose
            )
            clients.append(self)

        def connect(self, **kwargs):
            self.config = kwargs["config"]
            return self

        async def __aenter__(self):
            session = Session(self.number)
            sessions.append(session)
            return session

        async def __aexit__(self, *_args):
            self.session_closed = True

        async def aclose(self):
            self.async_closed = True

        def close(self):
            self.closed = True

    monkeypatch.setattr(agent_module.genai, "Client", Client)

    async def run():
        clock = asyncio.create_task(render_cues(pa, agent.hal))
        try:
            await asyncio.wait_for(agent.run_session(), 8)
        finally:
            clock.cancel()
        await agent.shutdown()
        assert await writer.close()

    asyncio.run(run())
    assert len(clients) == 2
    # The provider is re-evaluated per connection, not frozen at first connect.
    assert [c.config.system_instruction.parts[0].text for c in clients] == [
        "Eerste instructie",
        "Tweede instructie",
    ]
    assert all(c.closed and c.async_closed and c.session_closed for c in clients)
    assert all(s.capture == [b"\x34\x12" * 4] for s in sessions)
    assert sessions[1].responses[0].response == {"result": "Het is twaalf uur."}
    assert all(s.closed and s.close_calls == 1 for s in pa.streams)
    assert pa.terminate_calls == 1
    records = [
        json.loads(line)
        for path in (tmp_path / "transcripts").glob("*.jsonl")
        for line in path.read_text().splitlines()
    ]
    assert [r["status"] for r in records if r["event"] == "turn_end"] == [
        "completed",
        "completed",
        "interrupted",
        "unfinished",
    ]
    assert len({r["session_id"] for r in records}) == 2
    assert [r["sequence"] for r in records] == list(range(1, len(records) + 1))
    # The tool call opened a turn whose user transcription arrived only afterwards;
    # the interruption then ended that same turn.
    tool = [r for r in records if r["event"] in {"tool_call", "tool_result"}]
    assert [(r["event"], r["actor"], r["call_id"]) for r in tool] == [
        ("tool_call", "agent", "clock"),
        ("tool_result", "agent", "clock"),
    ]
    assert (tool[1]["outcome"], tool[1]["result"]) == ("ok", "Het is twaalf uur.")
    asked = next(r for r in records if r.get("text") == "Nog een vraag")
    assert {r["turn_id"] for r in tool} == {r["caused_by_turn_id"] for r in tool}
    assert {r["turn_id"] for r in tool} == {asked["turn_id"]}
    assert tool[0]["session_id"] == asked["session_id"] != records[0]["session_id"]
    end = next(r for r in records if r["event"] == "turn_end" and r["turn_id"] == asked["turn_id"])
    assert end["status"] == "interrupted"
    assert tool[0]["sequence"] < tool[1]["sequence"] < asked["sequence"] < end["sequence"]
    assert {p.suffix for p in (tmp_path / "transcripts").iterdir()} == {".jsonl"}
    assert agent.health_snapshot(final=True)["connection"] == "stopped"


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


def test_operator_shutdown_does_not_hide_session_cleanup_failure(monkeypatch):
    pa = SimulatedPortAudio()
    agent = make_agent(monkeypatch, pa)
    closed = []

    class Context:
        async def __aenter__(self):
            return object()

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
        try:
            with pytest.raises(ExceptionGroup):
                await agent.run_session()
        finally:
            clock.cancel()
        await agent.shutdown()

    asyncio.run(run())
    assert closed == ["session", "async_client", "client"]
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
