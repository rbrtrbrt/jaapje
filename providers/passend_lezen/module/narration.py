"""Authorized exact-model Interactions narration into complete private article WAVs.

Deployment precondition: external-processing/spending consent must explicitly permit
sending licensed article text to Gemini. The default refuses generation. The provider
artifact store owns caching; narration.json binds model/voice/profile/selected text
and exact source version. No response is retried, including uncertain timeouts.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import wave
from pathlib import Path
from typing import Any, cast

import httpx

from .contracts import TTS_MODEL, PLError
from .ports import NarrationOutput, NarrationRequest

_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/interactions"
_STYLES = {"neutral": "", "calm": "calm and measured", "clear": "clear and articulate"}
_VOICES = ("Kore", "Zephyr", "Puck", "Charon", "Fenrir", "Leda", "Orus", "Aoede",
           "Callirrhoe", "Autonoe", "Enceladus", "Iapetus", "Umbriel", "Algieba",
           "Despina", "Erinome", "Algenib", "Rasalgethi", "Laomedeia", "Achernar",
           "Alnilam", "Schedar", "Gacrux", "Pulcherrima", "Achird", "Zubenelgenubi",
           "Vindemiatrix", "Sadachbia", "Sadaltager", "Sulafat")


def _failure(reason: str) -> PLError:
    return PLError("synthesis_error", "De vertelstem kon het artikel niet volledig maken.",
                   retry="after_user_action", reason=reason)


def _private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _pcm(data: bytes) -> bytes:
    try:
        with wave.open(io.BytesIO(data), "rb") as audio:
            if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate(), audio.getcomptype()) != (1, 2, 24000, "NONE"):
                raise _failure("invalid_audio")
            frames = audio.getnframes()
            pcm = audio.readframes(frames)
            if not frames or len(pcm) != frames * 2 or frames / 24000 * 25 >= 16384:
                raise _failure("incomplete_output")
            return pcm
    except (wave.Error, EOFError, OSError) as exc:
        raise _failure("invalid_audio") from exc


def _chunks(text: str) -> list[str]:
    # Bound output-token risk without dropping any selected text or inventing alignment.
    chunks: list[str] = []
    while text:
        end = min(1000, len(text))
        if end < len(text):
            space = text.rfind(" ", 0, end)
            if space > 0:
                end = space + 1
        chunks.append(text[:end])
        text = text[end:]
    return chunks


class GeminiNarrator:
    """NarrationPort; injected HTTP client/transport are owned and closed independently."""

    model = TTS_MODEL
    voices = _VOICES
    profiles = tuple(_STYLES)

    def __init__(self, api_key: str, *, external_processing_authorized: bool = False,
                 client: httpx.AsyncClient | None = None,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._key = api_key
        self._authorized = external_processing_authorized
        self._transport = transport
        self._client = client or httpx.AsyncClient(transport=transport,
            timeout=httpx.Timeout(180, connect=30), follow_redirects=False)
        self._closed = False

    async def synthesize(self, request: NarrationRequest, staging: Path) -> NarrationOutput:
        if not self._authorized:
            raise _failure("external_processing_policy_required")
        if self._closed or not self._key:
            raise _failure("client_unavailable")
        if request.voice_id not in self.voices or request.profile_id not in self.profiles:
            raise _failure("configuration_unavailable")
        leads = {block.text for block in request.blocks if block.kind == "lead"}
        selected = [block for block in request.blocks if not (block.kind == "body" and block.text in leads)]
        text = "\n\n".join(block.text for block in selected if block.text.strip())
        if not text:
            raise _failure("empty_selection")
        identity: dict[str, Any] = {"schema": 1, "model": self.model,
            "voice_id": request.voice_id, "profile_id": request.profile_id,
            "article": {"type": request.article.type, "parts": request.article.parts},
            "source_version": request.version_id,
            "selection_sha256": hashlib.sha256(text.encode()).hexdigest()}
        published: list[Path] = []
        partial = staging / ".audio.partial"
        partial_owned = False
        try:
            if staging.is_symlink() or not staging.is_dir():
                raise _failure("unsafe_staging")
            staging.chmod(0o700)
            interactions: list[dict[str, Any]] = []
            fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            partial_owned = True
            with os.fdopen(fd, "wb") as stream:
                with wave.open(stream, "wb") as combined:
                    combined.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
                    frames = 0
                    for chunk in _chunks(text):
                        content: dict[str, Any] = {"type": "text", "text": chunk}
                        style = _STYLES[request.profile_id]
                        if style:
                            content["annotations"] = [{"type": "speech_metadata", "style": style}]
                        response = await self._client.post(_ENDPOINT, headers={"x-goog-api-key": self._key}, json={
                            "model": self.model, "input": [{"type": "user_input", "content": [content]}],
                            "response_format": {"type": "audio", "mime_type": "audio/wav", "sample_rate": 24000},
                            "generation_config": {"speech_config": [{"voice": request.voice_id}]}})
                        if response.status_code != 200:
                            raise _failure("generation_rejected")
                        raw: object = response.json()
                        if not isinstance(raw, dict):
                            raise _failure("incomplete_output")
                        result = cast(dict[str, Any], raw)
                        if result.get("status") != "completed" or result.get("error") or result.get("model") not in (None, self.model):
                            raise _failure("incomplete_output")
                        audio: list[dict[str, Any]] = []
                        for step in result.get("steps", []):
                            if step.get("type") == "model_output":
                                if step.get("finish_reason") not in (None, "STOP", "stop", "completed"):
                                    raise _failure("incomplete_output")
                                audio.extend(item for item in step.get("content", []) if item.get("type") == "audio")
                        if not audio or audio[-1].get("mime_type") not in ("audio/wav", "audio/x-wav"):
                            raise _failure("incomplete_output")
                        pcm = _pcm(base64.b64decode(audio[-1]["data"], validate=True))
                        combined.writeframes(pcm)
                        frames += len(pcm) // 2
                        evidence = {key: result[key] for key in ("id", "usage", "cost") if key in result}
                        interactions.append(evidence)
                stream.flush()
                os.fsync(stream.fileno())
            identity["interactions"] = interactions
            identity["duration_seconds"] = frames / 24000
            metadata = staging / "narration.json"
            _private(metadata, json.dumps(identity, sort_keys=True).encode())
            published.append(metadata)
            target = staging / "audio.wav"
            if target.exists():
                raise _failure("staging_conflict")
            partial.rename(target)
            published.append(target)
            return NarrationOutput(("audio.wav", "narration.json"), frames / 24000)
        except asyncio.CancelledError:
            for path in published:
                path.unlink(missing_ok=True)
            raise
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, OSError) as exc:
            for path in published:
                path.unlink(missing_ok=True)
            raise _failure("incomplete_output") from exc
        except PLError:
            for path in published:
                path.unlink(missing_ok=True)
            raise
        finally:
            if partial_owned:
                partial.unlink(missing_ok=True)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self._client.aclose()
        finally:
            if self._transport is not None:
                await self._transport.aclose()
