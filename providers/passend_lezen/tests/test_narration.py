"""Synthetic-only tests at the NarrationPort seam; no subscriber text or audio I/O."""

import asyncio
import base64
import io
import json
import wave
from pathlib import Path

import httpx
import pytest

from providers.passend_lezen.module.contracts import PLError
from providers.passend_lezen.module.narration import GeminiNarrator
from providers.passend_lezen.module.ports import NarrationRequest, SourceKey, TextBlock


def wav_bytes(frames: int = 2400) -> bytes:
    stream = io.BytesIO()
    with wave.open(stream, "wb") as audio:
        audio.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        audio.writeframes(b"\x00\x00" * frames)
    return stream.getvalue()


def request() -> NarrationRequest:
    return NarrationRequest(SourceKey("article", ("synthetic", "edition", "one")), "v1", (
        TextBlock("lead", "lead", "Een synthetische inleiding."),
        TextBlock("repeat", "body", "Een synthetische inleiding."),
        TextBlock("body", "body", "De tweede zin."),
    ), "Kore", "neutral")


def test_exact_model_selected_text_complete_private_wav_and_no_invented_alignment(tmp_path: Path) -> None:
    calls = []
    def respond(req: httpx.Request) -> httpx.Response:
        calls.append(json.loads(req.content))
        return httpx.Response(200, json={"status": "completed", "model": "gemini-3.8-flash-tts", "steps": [{
            "type": "model_output", "finish_reason": "STOP", "content": [{"type": "audio", "mime_type": "audio/wav", "data": base64.b64encode(wav_bytes()).decode()}]}]})
    async def run() -> None:
        narrator = GeminiNarrator("synthetic-key", external_processing_authorized=True, transport=httpx.MockTransport(respond))
        result = await narrator.synthesize(request(), tmp_path)
        assert result.duration_seconds == 0.1
        assert result.alignment == ()
        assert (tmp_path / "audio.wav").stat().st_mode & 0o777 == 0o600
        assert result.files == ("audio.wav", "narration.json")
        evidence = json.loads((tmp_path / "narration.json").read_text())
        assert evidence["source_version"] == "v1"
        assert "usage" not in evidence["interactions"][0]
        await narrator.close()
    asyncio.run(run())
    assert len(calls) == 1
    assert calls[0]["model"] == "gemini-3.8-flash-tts"
    assert calls[0]["input"][0]["content"][0]["text"] == "Een synthetische inleiding.\n\nDe tweede zin."
    assert calls[0]["generation_config"] == {"speech_config": [{"voice": "Kore"}]}


@pytest.mark.parametrize("failure", ["policy", "timeout", "invalid", "partial", "model"])
def test_generation_failure_never_retries_or_publishes_partial(tmp_path: Path, failure: str) -> None:
    calls = []
    def respond(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        if failure == "timeout":
            raise httpx.ReadTimeout("synthetic", request=req)
        return httpx.Response(200, json={"status": "running" if failure == "partial" else "completed", "model": "other" if failure == "model" else "gemini-3.8-flash-tts", "steps": [{"type": "model_output", "content": [{"type": "audio", "mime_type": "audio/wav", "data": base64.b64encode(b"invalid").decode()}]}]})
    async def run() -> None:
        narrator = GeminiNarrator("key", external_processing_authorized=failure != "policy", transport=httpx.MockTransport(respond))
        with pytest.raises(PLError):
            await narrator.synthesize(request(), tmp_path)
        assert not list(tmp_path.iterdir())
        await narrator.close()
    asyncio.run(run())
    assert len(calls) == (0 if failure == "policy" else 1)


def test_client_failure_still_closes_transport_independently() -> None:
    class Transport(httpx.AsyncBaseTransport):
        closed = 0
        async def aclose(self) -> None:
            self.closed += 1
    class Client(httpx.AsyncClient):
        async def aclose(self) -> None:
            raise RuntimeError("synthetic close failure")
    async def run() -> None:
        transport = Transport()
        narrator = GeminiNarrator("key", client=Client(), transport=transport)
        with pytest.raises(RuntimeError, match="synthetic close failure"):
            await narrator.close()
        assert transport.closed == 1
        await narrator.close()
    asyncio.run(run())
