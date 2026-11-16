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
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, cast

import httpx
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from jaapje.announcements import (  # noqa: E402
    DEFAULT_DIRECTORY,
    SAMPLE_RATE,
    TEXT,
    AnnouncementKind,
    filename,
    load_announcement,
)

MODEL = "gemini-3.8-flash-tts"
ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/interactions"
STYLE = "warm, calm and friendly, speaking clearly to an older listener in Dutch"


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
        "response_format": {"type": "audio", "mime_type": "audio/wav", "sample_rate": 24000},
        "generation_config": {"speech_config": [{"voice": voice}]},
    }
    response = client.post(ENDPOINT, headers={"x-goog-api-key": api_key}, json=payload)
    if response.status_code != 200:
        raise SystemExit(f"TTS request failed with HTTP {response.status_code}")
    result = cast(dict[str, Any], response.json())
    if result.get("status") != "completed" or result.get("model") not in {None, MODEL}:
        raise SystemExit(f"TTS did not complete with {MODEL}: status={result.get('status')}")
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
    parser.add_argument("--voice", default="Sulafat")
    parser.add_argument("--output", type=Path, default=DEFAULT_DIRECTORY)
    args = parser.parse_args()
    api_key = os.environ.get("GEMINI_API_KEY") or dotenv_values(args.env_file).get("GEMINI_API_KEY")
    if not api_key:
        raise SystemExit("GEMINI_API_KEY is not configured")
    args.output.mkdir(parents=True, exist_ok=True)
    with httpx.Client(timeout=httpx.Timeout(120, connect=30)) as client:
        for kind in AnnouncementKind:
            target = args.output / filename(kind)
            resample(synthesize(client, api_key, TEXT[kind], args.voice), target)
            announcement = load_announcement(target, kind)
            print(f"{target.relative_to(ROOT)}: {announcement.duration_seconds:.2f} s")


if __name__ == "__main__":
    main()
