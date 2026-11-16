"""Generate the bundled outage announcements once with Gemini TTS.

Usage: uv run python scripts/generate_announcements.py [--env-file PATH] [--voice NAME]

Calls the exact `gemini-3.8-flash-tts` model (no fallback) through the same
Interactions endpoint the NRC narration uses, then resamples the 24 kHz WAV to
16 kHz mono PCM16 with ffmpeg and writes `assets/announcements/<kind>.wav`.
The API key is read from the env file and never printed.
"""

from __future__ import annotations

import argparse
import base64
import io
import os
import subprocess
import sys
import tempfile
import wave
from pathlib import Path
from typing import Any, cast

import httpx
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from jaapje import config  # noqa: E402
from jaapje.announcements import (  # noqa: E402
    DEFAULT_DIRECTORY,
    MAX_SECONDS,
    SAMPLE_RATE,
    TEXT,
    AnnouncementError,
    AnnouncementKind,
    filename,
    load_announcement,
)

MODEL = "gemini-3.8-flash-tts"
ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/interactions"
STYLE = "warm, calm and friendly, speaking clearly to an older listener in Dutch"
SOURCE_RATE = 24_000


def synthesize(client: httpx.Client, api_key: str, text: str, voice: str) -> bytes:
    payload = {
        "model": MODEL,
        "input": [
            {
                "type": "user_input",
                "content": [
                    {
                        "type": "text",
                        "text": text,
                        "annotations": [{"type": "speech_metadata", "style": STYLE}],
                    }
                ],
            }
        ],
        "response_format": {
            "type": "audio", "mime_type": "audio/wav", "sample_rate": SOURCE_RATE
        },
        "generation_config": {
            "speech_config": [{"voice": voice}],
            "max_output_tokens": 512,
        },
    }
    response = client.post(ENDPOINT, headers={"x-goog-api-key": api_key}, json=payload)
    if response.status_code != 200:
        raise SystemExit(f"TTS request failed with HTTP {response.status_code}")
    result = cast(dict[str, Any], response.json())
    if (
        result.get("status") != "completed"
        or result.get("error")
        or result.get("model") != MODEL
    ):
        raise SystemExit(f"TTS did not complete with {MODEL}: status={result.get('status')}")
    for step in result.get("steps", []):
        if step.get("type") == "model_output" and step.get("finish_reason") not in {
            None, "STOP", "stop", "completed"
        }:
            raise SystemExit("TTS response contained incomplete audio")
    audio = [
        item
        for step in result.get("steps", [])
        if step.get("type") == "model_output"
        for item in step.get("content", [])
        if item.get("type") == "audio"
    ]
    if not audio or audio[-1].get("mime_type") not in {"audio/wav", "audio/x-wav"}:
        raise SystemExit("TTS response contained no WAV audio")
    return base64.b64decode(audio[-1]["data"], validate=True)


def resample(source: bytes, target: Path) -> None:
    # ffmpeg may salvage a truncated WAV with exit code zero; do not publish it.
    try:
        with wave.open(io.BytesIO(source), "rb") as reader:
            if (
                reader.getnchannels() != 1
                or reader.getsampwidth() != 2
                or reader.getframerate() != SOURCE_RATE
                or reader.getcomptype() != "NONE"
            ):
                raise AnnouncementError("TTS output is not 24 kHz mono PCM16")
            frames = reader.getnframes()
            if frames > MAX_SECONDS * SOURCE_RATE:
                raise AnnouncementError(f"TTS output is longer than {MAX_SECONDS:g} s")
            if not frames or len(reader.readframes(frames)) != frames * 2:
                raise AnnouncementError("TTS output is empty or truncated")
    except (EOFError, wave.Error) as error:
        raise AnnouncementError("TTS output is not a readable WAV") from error
    with tempfile.NamedTemporaryFile(suffix=".wav") as raw:
        raw.write(source)
        raw.flush()
        subprocess.run(
            [
                "ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", raw.name,
                "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le",
                "-map_metadata", "-1", "-fflags", "+bitexact", "-flags:a", "+bitexact",
                str(target),
            ],
            check=True,
        )  # fmt: skip


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env")
    parser.add_argument("--voice", default=config.JAAPJE_VOICE)
    parser.add_argument("--output", type=Path, default=DEFAULT_DIRECTORY)
    args = parser.parse_args()
    api_key = os.environ.get("GEMINI_API_KEY") or dotenv_values(args.env_file).get("GEMINI_API_KEY")
    if not api_key:
        raise SystemExit("GEMINI_API_KEY is not configured")
    args.output.mkdir(parents=True, exist_ok=True)
    with (
        httpx.Client(timeout=httpx.Timeout(120, connect=30)) as client,
        tempfile.TemporaryDirectory(prefix=".generate-", dir=args.output) as staging,
    ):
        for kind in AnnouncementKind:
            target = args.output / filename(kind)
            pending = Path(staging) / filename(kind)
            resample(synthesize(client, api_key, TEXT[kind], args.voice), pending)
            announcement = load_announcement(pending, kind)
            pending.replace(target)
            print(f"{os.path.relpath(target, ROOT)}: {announcement.duration_seconds:.2f} s")


if __name__ == "__main__":
    main()
