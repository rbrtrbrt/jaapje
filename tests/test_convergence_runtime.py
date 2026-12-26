"""Hardware-free assurance at the model PCM -> PortAudio -> XVF runtime seam."""

import asyncio
import json
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from google.genai import types
from test_agent import SimulatedPortAudio, make_agent, render_cues, trigger_wake
from test_xvf import AdapterHarness

from jaapje import __main__ as entry
from jaapje import agent as agent_module
from jaapje.health import FAULT_RECOVERY_SECONDS, RuntimeHealth
from jaapje.xvf import AECConvergenceMonitor, XVFHostAdapter, XVFPreflightError


async def eventually(predicate, *, timeout=3):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.001)


class RuntimeRig:
    """Only the physical device, host subprocess and remote SDK are simulated."""

    def __init__(self, monkeypatch, *, converged=False, close_failure=None):
        self.pa = SimulatedPortAudio()
        self.agent = make_agent(monkeypatch, self.pa)
        # Render 100 ms callbacks, so 15 seconds of real PCM takes 150 callbacks,
        # not wall-clock playback or tens of thousands of four-frame callbacks.
        self.agent.hal.config.frames_per_buffer = 1600
        self.harness = AdapterHarness()
        self.harness.commands["AEC_AECCONVERGED"]["stdout"] = f"AEC_AECCONVERGED {int(converged)}\n"
        self.read_threads = []
        self.read_hook = None

        def runner(argv, *, cwd, timeout):
            self.read_threads.append(threading.get_ident())
            if self.read_hook is not None:
                self.read_hook(argv, timeout)
            return self.harness.runner(argv, cwd=cwd, timeout=timeout)

        self.adapter = XVFHostAdapter(
            self.harness.path,
            runner=runner,
            monotonic=self.harness.clock.monotonic,
            sleep=self.harness.clock.sleep,
        )
        self.monitor = AECConvergenceMonitor(self.adapter, poll_interval_seconds=0.001)
        self.clients = []
        self.sessions = []
        self.runtime = None
        self.clock = None
        rig = self

        class Session:
            def __init__(self):
                self.messages = asyncio.Queue()
                self.capture = []

            async def send_realtime_input(self, *, audio):
                self.capture.append(audio.data)

            async def receive(self):
                while True:
                    message, processed = await self.messages.get()
                    try:
                        yield message
                    finally:
                        processed.set()

        class Client:
            def __init__(self, **_kwargs):
                self.released = []
                self.session = Session()
                self.aio = SimpleNamespace(
                    live=SimpleNamespace(connect=lambda **_kwargs: self),
                    aclose=self.aclose,
                )
                rig.clients.append(self)

            async def __aenter__(self):
                rig.sessions.append(self.session)
                return self.session

            def release(self, stage):
                self.released.append(stage)
                if stage == close_failure:
                    raise OSError(f"simulated {stage} close failure")

            async def __aexit__(self, *_args):
                self.release("session")

            async def aclose(self):
                self.release("async_client")

            def close(self):
                self.release("client")

        monkeypatch.setattr(agent_module.genai, "Client", Client)

    @property
    def queries(self):
        return len(self.harness.runner.calls)

    async def start(self, *, manual_cues=False):
        self.runtime = asyncio.create_task(
            entry._run_monitored_session(self.agent, self.monitor), name="test-runtime-owner"
        )
        await eventually(lambda: bool(self.pa.streams))
        assert self.agent.health_snapshot()["aec_convergence"]["state"] == "monitoring"
        await trigger_wake(self.agent, self.pa)
        if not manual_cues:
            self.run_clock()
            await self.ready()

    def run_clock(self):
        """Act as the device clock whenever a listening cue is pending."""
        if self.clock is None:
            self.clock = asyncio.create_task(render_cues(self.pa, self.agent.hal))

    async def ready(self):
        """Wait until the current connection's opening cue has handed off."""
        hal = self.agent.hal
        await eventually(
            lambda: (
                not hal._cues.pending
                and hal.health_snapshot()["opening_cues"] == len(self.sessions)
                and self.agent.health.snapshot()["connection"] == "listening"
            )
        )
        # Cue-tail input is uncertain, not clean user capture.
        await asyncio.sleep(.26)

    async def deliver(self, message):
        processed = asyncio.Event()
        await self.sessions[-1].messages.put((message, processed))
        await asyncio.wait_for(processed.wait(), 1)

    async def enqueue_model(self, seconds, *, sample=b"\x34\x12"):
        # Equal-rate streaming interpolation retains one sample. Supply that
        # lookahead so exactly `seconds` of PCM reaches the real playback ring.
        pcm = sample * (round(seconds * 16000) + 1)
        await self.deliver(
            types.LiveServerMessage(
                server_content=types.LiveServerContent(
                    model_turn=types.Content(
                        parts=[
                            types.Part(
                                inline_data=types.Blob(data=pcm, mime_type="audio/pcm;rate=16000")
                            )
                        ]
                    )
                )
            )
        )
        await self.deliver(
            types.LiveServerMessage(server_content=types.LiveServerContent(turn_complete=True))
        )

    async def render(self, seconds):
        callbacks = round(seconds * 10)
        assert callbacks / 10 == seconds
        stream = self.pa.streams[-1]
        for _ in range(callbacks):
            stream.render()
            await asyncio.sleep(0)

    async def model(self, seconds, *, sample=b"\x34\x12"):
        await self.enqueue_model(seconds, sample=sample)
        await self.render(seconds)

    async def capture(self, sample=b"\x78\x56"):
        session = self.sessions[-1]
        before = len(session.capture)
        stream = self.pa.streams[-1]
        stream.callback(b"\x00\x00" + sample, stream.frames, {}, 0)
        await eventually(lambda: len(session.capture) > before)
        assert session.capture[-1] == sample

    def assert_released(self):
        assert all(c.released == ["session", "async_client", "client"] for c in self.clients)
        assert all(s.closed and s.stop_calls == 1 and s.close_calls == 1 for s in self.pa.streams)

    async def close(self):
        try:
            self.run_clock()
            self.agent.request_shutdown()
            if self.runtime is not None:
                await asyncio.wait_for(asyncio.gather(self.runtime, return_exceptions=True), 4)
            await self.agent.shutdown()
            self.assert_released()
            assert self.pa.terminate_calls == 1
            # Include nested voice ownership, not just the two supervisor tasks.
            owned = {
                "aec-convergence",
                "voice-runtime",
                "gemini-session",
                "session-stop",
                "audio-sender",
                "gemini-receiver",
            }
            assert not [t for t in asyncio.all_tasks() if t.get_name() in owned and not t.done()]
        finally:
            if self.clock is not None:
                self.clock.cancel()
            self.harness.close()


def test_only_rendered_model_pcm_advances_warmup_not_queue_or_silence(monkeypatch):
    rig = RuntimeRig(monkeypatch)

    async def run():
        try:
            assert rig.agent.health_snapshot()["aec_convergence"] == {
                "state": "not_started",
                "emitted_seconds": None,
            }
            await rig.start()
            await rig.render(20)  # Padding is not far-end speech.
            await asyncio.sleep(0.025)
            assert rig.monitor.emitted_seconds == 0
            assert rig.queries == 0
            assert not rig.runtime.done()
            await rig.enqueue_model(4.9)
            await asyncio.sleep(0.025)
            assert rig.monitor.emitted_seconds == 0  # Enqueue is not emission.
            await rig.render(4.9)
            await rig.capture()
            rig.pa.now += 3600  # Silence and short replies do not spend a wall-time deadline.
            await rig.render(20)
            await asyncio.sleep(0.025)
            assert rig.monitor.emitted_seconds == pytest.approx(4.9)
            assert rig.queries == 0
            assert not rig.runtime.done()
            await rig.model(0.1)
            await eventually(lambda: rig.queries == 1)
            assert rig.monitor.emitted_seconds == pytest.approx(5.0)
            assert not rig.runtime.done()
            assert all(thread != threading.get_ident() for thread in rig.read_threads)
        finally:
            await rig.close()

    asyncio.run(run())


def test_convergence_is_immediately_health_observable_and_voice_continues(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    rig = RuntimeRig(monkeypatch, converged=True)

    async def run():
        try:
            await rig.start()
            await rig.model(5)
            await eventually(
                lambda: rig.agent.health_snapshot()["aec_convergence"]["state"] == "converged"
            )
            assert rig.agent.health_snapshot()["aec_convergence"] == {
                "state": "converged",
                "emitted_seconds": 5.0,
            }
            assert not rig.runtime.done()
            assert not rig.agent.is_shutdown
            reports = [
                json.loads(r.message.split("[Health] ", 1)[1])
                for r in caplog.records
                if "[Health] " in r.message
            ]
            assert any(r["aec_convergence"]["state"] == "converged" for r in reports)
            await rig.model(2)
            await rig.capture()
            await asyncio.sleep(0.025)
            assert rig.queries == 1
            assert len(rig.clients) == 1
            assert not rig.runtime.done()
            assert not [t for t in asyncio.all_tasks() if t.get_name() == "aec-convergence"]
        finally:
            await rig.close()

    asyncio.run(run())


def test_one_monitor_preserves_emission_across_loss_and_fresh_wake_without_reconnect(monkeypatch):
    rig = RuntimeRig(monkeypatch)

    async def run():
        try:
            await rig.start()
            await rig.model(4)
            await rig.capture(b"\x11\x11")
            monitor_task = next(t for t in asyncio.all_tasks() if t.get_name() == "aec-convergence")
            await rig.deliver(
                types.LiveServerMessage(go_away=types.LiveServerGoAway(time_left="0s"))
            )
            await eventually(lambda: rig.agent.host.activation is None)
            assert len(rig.clients) == 1  # loss never reopens a conversation
            assert not rig.pa.streams[0].closed  # process owns local capture
            await trigger_wake(rig.agent, rig.pa)
            await rig.ready()
            assert rig.clients[0].released == ["session", "async_client", "client"]
            assert rig.monitor.emitted_seconds == 4
            assert rig.queries == 0
            assert [t for t in asyncio.all_tasks() if t.get_name() == "aec-convergence"] == [
                monitor_task
            ]
            await rig.capture(b"\x22\x22")
            assert rig.sessions[0].capture[-1] == b"\x11\x11"
            assert rig.sessions[1].capture[-1] == b"\x22\x22"
            rig.harness.commands["AEC_AECCONVERGED"]["stdout"] = "AEC_AECCONVERGED 1\n"
            await rig.model(1)
            await eventually(
                lambda: rig.agent.health_snapshot()["aec_convergence"]["state"] == "converged"
            )
            assert rig.agent.health_snapshot()["aec_convergence"]["emitted_seconds"] == 5
            assert rig.agent.health_snapshot()["counters"].get("reconnects", 0) == 0
            assert rig.queries == 1
            assert not rig.runtime.done()
        finally:
            await rig.close()

    asyncio.run(run())


def test_false_convergence_through_fifteen_emitted_seconds_is_fatal(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    rig = RuntimeRig(monkeypatch)
    health_now = [0]
    rig.agent.health = RuntimeHealth(clock_ns=lambda: health_now[0])

    async def run():
        try:
            await rig.start()
            await rig.model(14)
            await eventually(lambda: rig.queries == 10)
            assert not rig.runtime.done()
            await rig.capture()
            await rig.model(1)
            with pytest.raises(XVFPreflightError, match="15 cumulative seconds"):
                await asyncio.wait_for(rig.runtime, 3)
            assert rig.queries == 11
            assert rig.agent.is_shutdown
            assert len(rig.clients) == 1
            assert rig.agent.health_snapshot()["counters"].get("reconnects", 0) == 0
            assert rig.agent.health_snapshot()["aec_convergence"] == {
                "state": "failed",
                "emitted_seconds": 15.0,
            }
            assert "aec_convergence_failure" in rig.agent.health_snapshot()["faults"]
            assert rig.agent.health_snapshot()["state"] == "degraded"
            assert "inspect the AEC reference path" in caplog.text
            assert str(rig.harness.path) in caplog.text
            assert "no configuration write was attempted" in caplog.text
            rig.assert_released()
            assert all(call[0][1:] == ("AEC_AECCONVERGED",) for call in rig.harness.runner.calls)
            health_now[0] += int((FAULT_RECOVERY_SECONDS + 1) * 1_000_000_000)
            assert rig.agent.health.snapshot()["faults"] == []
            assert rig.agent.health.snapshot()["state"] == "degraded"
            assert rig.agent.health.snapshot()["aec_convergence"]["state"] == "failed"
        finally:
            await rig.close()

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["timeout", "read", "malformed"])
@pytest.mark.parametrize("close_failure", [None, "session", "async_client", "client"])
def test_adapter_failure_is_fatal_and_cleanup_stages_are_independent(
    monkeypatch, caplog, failure, close_failure
):
    caplog.set_level(logging.INFO)
    rig = RuntimeRig(monkeypatch, close_failure=close_failure)
    if failure == "timeout":
        error = subprocess.TimeoutExpired([str(rig.harness.path), "AEC_AECCONVERGED"], 0.1)
        rig.harness.runner.raise_for["AEC_AECCONVERGED"] = error
        expected = "actual=timeout"
    elif failure == "read":
        rig.harness.runner.raise_for["AEC_AECCONVERGED"] = OSError("simulated USB read failure")
        expected = "OS error"
    else:
        rig.harness.commands["AEC_AECCONVERGED"]["stdout"] = "unreadable host output\n"
        expected = "AEC_AECCONVERGED"

    async def run():
        try:
            await rig.start()
            await rig.model(5)
            with pytest.raises(XVFPreflightError, match=expected) as caught:
                await asyncio.wait_for(rig.runtime, 3)
            if close_failure:
                assert isinstance(caught.value.__cause__, ExceptionGroup)
            assert rig.queries == 1
            assert len(rig.clients) == 1
            assert rig.agent.is_shutdown
            assert rig.agent.health_snapshot()["aec_convergence"]["state"] == "failed"
            assert rig.agent.health_snapshot()["state"] == "degraded"
            assert "AEC_AECCONVERGED" in caplog.text
            assert "remediation=" in caplog.text
            assert str(rig.harness.path) in caplog.text
            assert all(thread != threading.get_ident() for thread in rig.read_threads)
            assert (
                rig.harness.runner.calls[0][2] > 0
            )  # Adapter retains its bounded command timeout.
            rig.assert_released()
        finally:
            await rig.close()

    asyncio.run(run())


def test_blocking_adapter_read_does_not_stall_capture_or_event_loop(monkeypatch):
    rig = RuntimeRig(monkeypatch)
    reading = threading.Event()
    release = threading.Event()

    def blocked_read(_argv, timeout):
        reading.set()
        if not release.wait(2):
            raise AssertionError("test did not release simulated subprocess")
        raise subprocess.TimeoutExpired("AEC_AECCONVERGED", timeout)

    rig.read_hook = blocked_read

    async def run():
        try:
            await rig.start()
            await rig.model(5)
            await eventually(reading.is_set)
            await rig.capture()
            assert not rig.runtime.done()
            assert all(thread != threading.get_ident() for thread in rig.read_threads)
            release.set()
            with pytest.raises(XVFPreflightError, match="actual=timeout"):
                await asyncio.wait_for(rig.runtime, 3)
            assert len(rig.clients) == 1
        finally:
            release.set()
            await rig.close()

    asyncio.run(run())


def test_external_cancellation_closes_voice_and_monitor_without_owned_task_leaks(monkeypatch):
    rig = RuntimeRig(monkeypatch)

    async def run():
        try:
            await rig.start()
            await rig.model(1)
            await rig.capture()
            rig.runtime.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(rig.runtime, 3)
            assert rig.agent.is_shutdown
            assert rig.queries == 0
            rig.assert_released()
        finally:
            await rig.close()

    asyncio.run(run())


def test_success_racing_operator_stop_is_retained_without_task_leaks(monkeypatch):
    rig = RuntimeRig(monkeypatch, converged=True)
    read_completed = threading.Event()
    original_runner = rig.harness.runner

    class StopOnConvergence:
        def __call__(self, argv, *, cwd, timeout):
            result = original_runner(argv, cwd=cwd, timeout=timeout)
            # Both completion notifications are scheduled in the same loop turn.
            loop.call_soon_threadsafe(rig.agent.request_shutdown)
            read_completed.set()
            return result

    rig.harness.runner = StopOnConvergence()

    async def run():
        nonlocal loop
        loop = asyncio.get_running_loop()
        try:
            await rig.start()
            await rig.model(5)
            await asyncio.wait_for(rig.runtime, 3)
            assert read_completed.is_set()
            assert rig.agent.health_snapshot()["aec_convergence"] == {
                "state": "converged",
                "emitted_seconds": 5.0,
            }
            rig.assert_released()
        finally:
            await rig.close()

    loop = None
    asyncio.run(run())


def test_cli_runtime_convergence_failure_exits_nonzero_without_hardware(tmp_path):
    # Run the actual CLI ownership path; the only replacements are device/SDK
    # boundaries and hardware preflight (the monitor and adapter remain real).
    script = r"""
import asyncio, os, sys
from types import SimpleNamespace
sys.path.insert(0, "tests")
from test_agent import SimulatedPortAudio, render_cues, trigger_wake, TriggerDetector
from jaapje import __main__ as m, audio, agent
from jaapje.xvf import AECConvergenceMonitor, CommandResult, XVFHostAdapter
from google.genai import types
from pathlib import Path
os.environ["GEMINI_API_KEY"] = "test"
pa = SimulatedPortAudio()
audio.pyaudio.PyAudio = lambda: pa
original_hal = audio.AudioHAL
hal = None
def make_hal(config):
    global hal
    hal = original_hal(audio.AudioConfig(
        frames_per_buffer=1600, playback_prebuffer_ms=config.playback_prebuffer_ms))
    return hal
m.AudioHAL = make_hal
adapter = XVFHostAdapter(Path("/simulated/xvf_host"), runner=lambda *a, **kw: CommandResult(
    stdout="AEC_AECCONVERGED 0\n", stderr="", returncode=0), sleep=lambda _: None)
monitor = AECConvergenceMonitor(adapter, poll_interval_seconds=.001)
m.preflight_hardware = lambda _: SimpleNamespace(
    report=SimpleNamespace(firmware=(2,0,9), host_tool_revision="test"), convergence=monitor)
m.find_alsa_capture_device = lambda: "simulated"
m.probe_capture_health = lambda _: SimpleNamespace(healthy=True)
agent.JaapjeAgent.print_devices = lambda _: None
# Same-device selection makes the real HAL open its duplex callback.
agent.JaapjeAgent.set_input_device = lambda self, _: self.hal.set_input_device(1)
agent.JaapjeAgent.set_output_device = lambda self, _: self.hal.set_output_device(1)
original_run = agent.JaapjeAgent.run_session
async def run_local(self):
    clock = asyncio.create_task(render_cues(pa, hal))
    wake = asyncio.create_task(trigger_wake(self, pa))
    try: await original_run(self)
    finally:
        clock.cancel()
        await wake
agent.JaapjeAgent.run_session = run_local
m.CachedLiveKitWakeWordDetector = lambda **kw: TriggerDetector()
class Session:
    async def send_realtime_input(self, **kw): pass
    async def receive(self):
        yield types.LiveServerMessage(server_content=types.LiveServerContent(
            model_turn=types.Content(parts=[types.Part(inline_data=types.Blob(
                data=b"\x34\x12" * (15*16000+1), mime_type="audio/pcm;rate=16000"))])))
        for _ in range(150): pa.streams[-1].render()
        await asyncio.Event().wait()
class Client:
    def __init__(self, **kw):
        self.aio=SimpleNamespace(live=SimpleNamespace(connect=lambda **kw:self), aclose=self.aclose)
    async def __aenter__(self):
        return Session()
    async def __aexit__(self, *args): pass
    async def aclose(self): pass
    def close(self): pass
agent.genai.Client=Client
m.main()
"""
    root = Path(__file__).parents[1]
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            "--no-transcripts",
            "--no-barge-in-gate",
            "--input-device",
            "1",
            "--output-device",
            "1",
        ],
        cwd=root,
        text=True,
        capture_output=True,
        timeout=20,
        env={
            **os.environ,
            "PERSONALITY_PATH": str(root / "personality.txt"),
            "NRC_DATA_DIR": str(tmp_path / "nrc"),
        },
    )
    assert result.returncode != 0
    assert "15 cumulative seconds" in result.stderr
    reports = [
        json.loads(line.split("[Health] ", 1)[1])
        for line in result.stderr.splitlines()
        if "[Health] " in line
    ]
    assert reports[-1]["final"] is True
    assert reports[-1]["aec_convergence"] == {"state": "failed", "emitted_seconds": 15.0}
    assert reports[-1]["state"] == "degraded"
    assert reports[-1]["connection"] == "stopped"
