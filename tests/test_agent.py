import asyncio
import struct
import time
from types import SimpleNamespace
from typing import Any

import pytest
from google.genai import errors

from jaapje import agent as agent_module
from jaapje import audio as audio_module
from jaapje.agent import JaapjeAgent
from jaapje.audio import AudioConfig, AudioHAL
from jaapje.tools import create_registry


async def async_noop() -> None:
    pass


class SimulatedStream:
    def __init__(self, *, fail_on: str | None = None, **kwargs: Any) -> None:
        self.callback = kwargs["stream_callback"]
        self.frames = kwargs["frames_per_buffer"]
        self.active = kwargs.get("start", True)
        self.closed = False
        self.fail_on = fail_on
        self.stop_calls = 0
        self.close_calls = 0
        self.rendered = bytearray()
        self.rendered_at_close: bytes | None = None

    def start_stream(self) -> None:
        assert not self.closed
        self.active = True

    def is_active(self) -> bool:
        return self.active

    def render(self) -> None:
        if self.active and not self.closed:
            pcm, _ = self.callback(None, self.frames, {}, 0)
            self.rendered.extend(pcm)

    def stop_stream(self) -> None:
        self.stop_calls += 1
        if self.fail_on == "stop":
            raise RuntimeError("simulated stop failure")
        self.active = False

    def close(self) -> None:
        self.close_calls += 1
        if self.fail_on == "close":
            raise RuntimeError("simulated close failure")
        self.active = False
        self.closed = True
        self.rendered_at_close = bytes(self.rendered)


class SimulatedPortAudio:
    def __init__(self, fail_on: str | None = None) -> None:
        self.streams: list[SimulatedStream] = []
        self.fail_on = fail_on
        self.terminate_calls = 0
        self.now = 0.0

    def open(self, **kwargs: Any) -> SimulatedStream:
        stream = SimulatedStream(fail_on=self.fail_on, **kwargs)
        self.streams.append(stream)
        return stream

    def terminate(self) -> None:
        assert all(stream.closed for stream in self.streams)
        self.terminate_calls += 1

    def sleep(self, seconds: float) -> None:
        # Deterministically advance PortAudio callbacks while real flush_audio
        # waits; a closed stream cannot consume the application's queued PCM.
        self.now += seconds
        for stream in self.streams:
            stream.render()


def make_agent(monkeypatch: pytest.MonkeyPatch, pa: SimulatedPortAudio) -> JaapjeAgent:
    monkeypatch.setattr(audio_module.pyaudio, "PyAudio", lambda: pa)
    monkeypatch.setattr(
        audio_module,
        "time",
        SimpleNamespace(time=lambda: pa.now, sleep=pa.sleep, monotonic_ns=time.monotonic_ns),
    )
    hal = AudioHAL(AudioConfig(frames_per_buffer=4))
    hal.set_input_device(1)
    hal.set_output_device(1)
    return JaapjeAgent(hal=hal, registry=create_registry(), api_key="test")


async def render_cues(pa: SimulatedPortAudio, hal: AudioHAL) -> None:
    """Simulated device clock: run output callbacks only while a cue is pending.

    Session-path tests that are not about cues still need the opening cue's
    handoff before the sender starts and the closing cue before capture stops.
    """
    while True:
        for _ in range(64):
            if not hal._cues.pending:
                break
            pa.streams[-1].render()
        await asyncio.sleep(0.001)


class TestAgentShutdown:
    def test_queued_pcm_is_rendered_before_duplex_closes_and_shutdown_is_idempotent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pa = SimulatedPortAudio()
        agent = make_agent(monkeypatch, pa)

        async def run() -> None:
            agent._start_mic()
            # At equal rates the streaming resampler retains the last sample
            # for interpolation. Eight queued samples require two callbacks.
            samples = [100, -200, 300, -400, 500, -600, 700, -800, 900]
            agent.hal.enqueue_audio(
                struct.pack("<9h", *samples),
                source_rate=agent.hal.config.playback_hardware_rate,
            )
            stream = pa.streams[0]
            assert stream.rendered == b""
            assert agent.hal.is_playing()

            await agent.shutdown()
            await agent.shutdown()

            expected = struct.pack("<16h", *(sample for s in samples[:-1] for sample in (s, s)))
            assert stream.rendered_at_close == expected
            assert bytes(stream.rendered) == expected
            assert not agent.hal.is_playing()
            assert agent.is_shutdown
            assert stream.closed
            assert not stream.active
            assert stream.stop_calls == 1
            assert stream.close_calls == 1
            assert pa.terminate_calls == 1
            assert agent.hal._capture_bridge is None
            assert agent.hal._input_stream is None
            assert agent.hal._output_stream is None

        asyncio.run(run())

    @pytest.mark.parametrize("fail_on", ["stop", "close"])
    def test_failed_teardown_is_not_repeated_by_second_shutdown(
        self, monkeypatch: pytest.MonkeyPatch, fail_on: str
    ) -> None:
        pa = SimulatedPortAudio(fail_on=fail_on)
        agent = make_agent(monkeypatch, pa)

        async def run() -> None:
            agent._start_mic()
            bridge = agent.hal._capture_bridge
            with pytest.raises(ExceptionGroup):
                await agent.shutdown()

            with pytest.raises(ExceptionGroup):
                await agent.shutdown()

            stream = pa.streams[0]
            assert agent.is_shutdown
            assert stream.closed == (fail_on == "stop")
            assert stream.stop_calls == 1
            assert stream.close_calls == 1
            assert pa.terminate_calls == 0
            assert agent.hal._capture_bridge is bridge
            assert agent.hal._input_stream is stream
            assert agent.hal._output_stream is stream

        asyncio.run(run())


class TestSessionTeardown:
    def test_session_context_exits_when_capture_stop_raises(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pa = SimulatedPortAudio(fail_on="stop")
        agent = make_agent(monkeypatch, pa)
        exited = False

        class SessionContext:
            async def __aenter__(self) -> object:
                return object()

            async def __aexit__(self, *_args: object) -> None:
                nonlocal exited
                exited = True

        client = SimpleNamespace(
            aio=SimpleNamespace(
                live=SimpleNamespace(connect=lambda **_kwargs: SessionContext()),
                aclose=async_noop,
            ),
            close=lambda: None,
        )
        monkeypatch.setattr(agent_module.genai, "Client", lambda **_kwargs: client)

        async def receive(_session: object, current: JaapjeAgent) -> None:
            # End this test's session without changing production retry policy.
            current._shutdown = True

        monkeypatch.setattr(agent_module, "_receive_messages", receive)

        async def run() -> None:
            clock = asyncio.create_task(render_cues(pa, agent.hal))
            try:
                await agent.run_session()
            finally:
                clock.cancel()

        with pytest.raises(ExceptionGroup):
            asyncio.run(run())

        assert exited
        assert pa.streams[0].stop_calls == 1
        assert pa.streams[0].closed
        assert agent.hal._capture_bridge is not None


@pytest.mark.parametrize("code", [400, 401, 403, 404, 1007, 1008, 429, 1006, 1011])
def test_rejected_setup_stops_only_for_permanent_errors_and_releases_clients(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, code: int
) -> None:
    pa = SimulatedPortAudio()
    agent = make_agent(monkeypatch, pa)
    agent.api_key = "private-api-key"
    agent.model = "operator-selected-model"
    rejection = errors.APIError(code, {"message": "model/config rejected private-api-key"})
    permanent = code in {400, 401, 403, 404, 1007, 1008}
    clients = []

    class Client:
        def __init__(self, **_kwargs: Any) -> None:
            self.closed = False
            self.async_closed = False
            self.aio = SimpleNamespace(
                live=SimpleNamespace(connect=lambda **_kwargs: self),
                aclose=self.aclose,
            )
            clients.append(self)

        async def __aenter__(self) -> object:
            if len(clients) == 1:
                raise rejection
            return object()

        async def __aexit__(self, *_args: object) -> None:
            pass

        async def aclose(self) -> None:
            self.async_closed = True

        def close(self) -> None:
            self.closed = True

    async def receive(_session: object, current: JaapjeAgent) -> None:
        current.request_shutdown()
        await asyncio.Event().wait()

    monkeypatch.setattr(agent_module.genai, "Client", Client)
    monkeypatch.setattr(agent_module, "_receive_messages", receive)

    async def run() -> None:
        clock = asyncio.create_task(render_cues(pa, agent.hal))
        try:
            if permanent:
                with pytest.raises(errors.APIError) as caught:
                    await asyncio.wait_for(agent.run_session(), timeout=5)
                assert caught.value is rejection
            else:
                await asyncio.wait_for(agent.run_session(), timeout=5)
        finally:
            clock.cancel()
            await agent.shutdown()

    asyncio.run(run())
    assert len(clients) == (1 if permanent else 2)
    assert all(client.closed and client.async_closed for client in clients)
    assert len(pa.streams) == (0 if permanent else 1)
    assert all(stream.closed for stream in pa.streams)
    assert agent.model == "operator-selected-model"
    assert "operator-selected-model" in caplog.text
    assert "model/config rejected" in caplog.text
    assert "private-api-key" not in caplog.text
