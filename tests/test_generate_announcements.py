"""Exercise announcement generation at its HTTP and validated-WAV boundaries."""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import sys
import wave
from pathlib import Path

import httpx
import pytest

from jaapje.announcements import AnnouncementError, AnnouncementKind, load_announcements

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def generator():
    spec = importlib.util.spec_from_file_location(
        "generate_announcements", ROOT / "scripts" / "generate_announcements.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def wav_bytes(seconds: float = 0.2) -> bytes:
    stream = io.BytesIO()
    with wave.open(stream, "wb") as writer:
        writer.setparams((1, 2, 24_000, 0, "NONE", "not compressed"))
        writer.writeframes(b"\x00\x10\x00\xf0" * int(seconds * 12_000))
    return stream.getvalue()


def completed_audio(audio: bytes) -> dict:
    return {
        "status": "completed",
        "model": "gemini-3.8-flash-tts",
        "steps": [
            {
                "type": "model_output",
                "finish_reason": "STOP",
                "content": [
                    {
                        "type": "audio",
                        "mime_type": "audio/wav",
                        "data": base64.b64encode(audio).decode(),
                    }
                ],
            }
        ],
    }


def run_generator(generator, monkeypatch, output: Path, handler) -> None:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(generator.httpx, "Client", lambda **kwargs: client)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-a-real-secret")
    monkeypatch.setattr(sys, "argv", ["generate_announcements.py", "--output", str(output)])
    generator.main()


def test_default_generation_requests_bounded_assistant_audio_and_publishes_playable_announcements(
    generator, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        payload = json.loads(request.content)
        assert str(request.url) == "https://generativelanguage.googleapis.com/v1beta/interactions"
        assert payload["model"] == "gemini-3.8-flash-tts"
        assert payload["generation_config"]["speech_config"] == [{"voice": "en-us-tova"}]
        assert 0 < payload["generation_config"]["max_output_tokens"] <= 512
        assert payload["response_format"] == {
            "type": "audio", "mime_type": "audio/wav", "sample_rate": 24_000
        }
        return httpx.Response(200, json=completed_audio(wav_bytes()))

    run_generator(generator, monkeypatch, tmp_path, respond)

    announcements = load_announcements(tmp_path)
    assert len(requests) == len(announcements) == len(AnnouncementKind)
    assert [json.loads(request.content)["input"][0]["content"][0]["text"] for request in requests] == [
        "Ik probeer verbinding te maken.",
        "Ik heb op dit moment geen verbinding met internet. Ik laat het weten zodra het weer werkt.",
        "De verbinding is weer hersteld. Zeg Jo Jaapje als je me nodig hebt.",
        "Sorry, wat zei je?",
        "Sorry, dat ging niet goed. Zeg nog eens Jo Jaapje en herhaal je vraag.",
        "Deze selectie is niet compleet. Ik speel de beschikbare nummers.",
        "Zal ik verdergaan met het boek?",
        "Zal ik verdergaan met de krant?",
        "Zal ik verdergaan met de muziek?",
        "Waarmee wil je verdergaan?",
        "Sorry, het afspelen is niet gelukt.",
    ]
    assert all(announcement.duration_seconds == pytest.approx(0.2) for announcement in announcements.values())
    assert all(any(announcement.pcm) for announcement in announcements.values())
    assert set(tmp_path.iterdir()) == {tmp_path / f"{kind.value}.wav" for kind in AnnouncementKind}


def test_overlong_generation_leaves_the_previous_playable_asset_untouched(
    generator, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    target = tmp_path / "grace.wav"
    previous = (ROOT / "assets" / "announcements" / "grace.wav").read_bytes()
    target.write_bytes(previous)
    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=completed_audio(wav_bytes(15.1)))

    with pytest.raises(AnnouncementError, match="longer"):
        run_generator(generator, monkeypatch, tmp_path, respond)

    assert len(calls) == 1
    assert target.read_bytes() == previous
    assert set(tmp_path.iterdir()) == {target}


@pytest.mark.parametrize(
    "failure", ["missing_model", "wrong_model", "incomplete", "token_limit", "error"]
)
def test_unproved_or_incomplete_generation_never_replaces_a_good_asset_or_retries(
    generator, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str
):
    target = tmp_path / "grace.wav"
    previous = (ROOT / "assets" / "announcements" / "grace.wav").read_bytes()
    target.write_bytes(previous)
    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        result = completed_audio(wav_bytes())
        if failure == "missing_model":
            result.pop("model")
        elif failure == "wrong_model":
            result["model"] = "gemini-3.8-flash-lite-tts"
        elif failure == "incomplete":
            result["status"] = "incomplete"
        elif failure == "token_limit":
            result["steps"][0]["finish_reason"] = "MAX_TOKENS"
        else:
            result["error"] = {"code": "incomplete_output"}
        return httpx.Response(200, json=result)

    with pytest.raises(SystemExit):
        run_generator(generator, monkeypatch, tmp_path, respond)

    assert len(calls) == 1
    assert calls[0]["model"] == "gemini-3.8-flash-tts"
    assert target.read_bytes() == previous
    assert set(tmp_path.iterdir()) == {target}


def test_truncated_provider_wav_is_not_repaired_into_an_incomplete_bundled_announcement(
    generator, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    target = tmp_path / "grace.wav"
    previous = (ROOT / "assets" / "announcements" / "grace.wav").read_bytes()
    target.write_bytes(previous)
    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=completed_audio(wav_bytes()[:-200]))

    with pytest.raises(AnnouncementError, match="truncated"):
        run_generator(generator, monkeypatch, tmp_path, respond)

    assert len(calls) == 1
    assert target.read_bytes() == previous
    assert set(tmp_path.iterdir()) == {target}


@pytest.mark.parametrize("failure", ["quota", "unavailable", "timeout"])
def test_provider_failure_stops_after_one_request_and_keeps_the_existing_asset(
    generator, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str
):
    target = tmp_path / "grace.wav"
    previous = (ROOT / "assets" / "announcements" / "grace.wav").read_bytes()
    target.write_bytes(previous)
    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content))
        if failure == "timeout":
            raise httpx.ReadTimeout("test provider deadline", request=request)
        return httpx.Response(429 if failure == "quota" else 503)

    with pytest.raises((SystemExit, httpx.ReadTimeout)):
        run_generator(generator, monkeypatch, tmp_path, respond)

    assert len(calls) == 1
    assert calls[0]["model"] == "gemini-3.8-flash-tts"
    assert target.read_bytes() == previous
    assert set(tmp_path.iterdir()) == {target}
