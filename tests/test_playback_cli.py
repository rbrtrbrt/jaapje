"""Exercise CLI playback policy through real startup, HAL and callback rendering."""

import asyncio
import io
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_agent import SimulatedPortAudio

from jaapje import __main__ as entry
from jaapje import agent as agent_module
from jaapje import audio
from jaapje.console import ConsoleSink
from jaapje.xvf import AECConvergenceMonitor, XVFHostAdapter


@pytest.mark.parametrize("duration", [None, 0, 125])
def test_cli_policy_controls_real_callback_emission(monkeypatch, tmp_path, duration):
    pa = SimulatedPortAudio()
    output = io.StringIO()
    personality = tmp_path / "personality.txt"
    personality.write_text("Test assistant", encoding="utf-8")
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    monkeypatch.setenv("PERSONALITY_PATH", str(personality))
    monkeypatch.setattr(entry, "load_dotenv", lambda _: None)
    monkeypatch.setattr(entry, "ConsoleSink", lambda: ConsoleSink(output))
    monkeypatch.setattr(audio.pyaudio, "PyAudio", lambda: pa)
    monitor = AECConvergenceMonitor(XVFHostAdapter(Path("/simulated/xvf_host")))
    monkeypatch.setattr(
        entry,
        "preflight_hardware",
        lambda _: SimpleNamespace(
            report=SimpleNamespace(firmware=(2, 0, 9), host_tool_revision="test"),
            convergence=monitor,
        ),
    )
    monkeypatch.setattr(entry, "find_alsa_capture_device", lambda: "simulated")
    monkeypatch.setattr(entry, "probe_capture_health", lambda _: SimpleNamespace(healthy=True))
    monkeypatch.setattr(agent_module.JaapjeAgent, "print_devices", lambda _: None)
    chosen_ms = 800 if duration is None else duration
    sample = b"\x34\x12"

    async def session(self):
        # Equal-rate interpolation retains one lookahead sample. The first
        # enqueue therefore puts exactly one callback's 640 frames in the ring.
        self.hal.enqueue_audio(sample * 641, source_rate=16000)
        stream = pa.streams[-1]
        stream.render()
        if chosen_ms:
            assert bytes(stream.rendered) == bytes(1280)
            # Reach the CLI-selected threshold, not the default threshold.
            self.hal.enqueue_audio(sample * (chosen_ms * 16 - 640), source_rate=16000)
            stream.render()
            assert bytes(stream.rendered[-1280:]) == sample * 640
            self.hal.clear_playback()
            # A completed reply shorter than the configured threshold must not
            # stay silent forever, and interruption must reset the policy.
            self.hal.enqueue_audio(sample * 641, source_rate=16000)
            stream.render()
            assert bytes(stream.rendered[-1280:]) == bytes(1280)
            self.hal.finish_turn()
            stream.render()
            assert bytes(stream.rendered[-1280:]) == sample * 640
        else:
            assert bytes(stream.rendered) == sample * 640
        self.hal.clear_playback()

    monkeypatch.setattr(agent_module.JaapjeAgent, "run_session", session)
    argv = ["jaapje", "--no-transcripts"]
    if duration is not None:
        argv += ["--playback-prebuffer-ms", str(duration)]
    monkeypatch.setattr(sys, "argv", argv)
    asyncio.run(entry.main_async())
    assert all(stream.closed for stream in pa.streams)
    assert pa.terminate_calls == 1


@pytest.mark.parametrize(
    ("value", "message"),
    [("-1", "nonnegative"), ("1.5", "invalid int value"), ("1562501", "capacity")],
)
def test_cli_rejects_invalid_prebuffer_before_hardware_or_network(
    monkeypatch, capsys, value, message
):
    output = io.StringIO()
    root = logging.getLogger()
    handlers = root.handlers[:]
    level = root.level
    monkeypatch.setattr(entry, "load_dotenv", lambda _: None)
    monkeypatch.setattr(entry, "ConsoleSink", lambda: ConsoleSink(output))

    def forbidden(*_args, **_kwargs):
        pytest.fail("invalid playback configuration accessed hardware or network")

    monkeypatch.setattr(audio.pyaudio, "PyAudio", forbidden)
    monkeypatch.setattr(entry, "preflight_hardware", forbidden)
    monkeypatch.setattr(agent_module.genai, "Client", forbidden)
    monkeypatch.setattr(sys, "argv", ["jaapje", "--playback-prebuffer-ms", value])
    with pytest.raises(SystemExit) as exc:
        asyncio.run(entry.main_async())
    assert exc.value.code == 2
    error = capsys.readouterr().err
    assert "--playback-prebuffer-ms" in error
    assert message in error
    assert root.handlers == handlers
    assert root.level == level
