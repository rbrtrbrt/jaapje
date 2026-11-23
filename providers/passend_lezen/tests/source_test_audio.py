"""Deterministic, tiny encoded audio for source-package tests; never plays audio."""

from __future__ import annotations

import subprocess
import tempfile
from functools import cache
from pathlib import Path


@cache
def tiny_mp3() -> bytes:
    """Return half a second of synthetic mono audio, including a seekable Xing header."""
    with tempfile.TemporaryDirectory() as directory:
        output = Path(directory) / "tone.mp3"
        subprocess.run(
            [
                "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                "sine=frequency=440:sample_rate=16000:duration=0.5", "-ac", "1",
                "-c:a", "libmp3lame", "-b:a", "64k", "-fflags", "+bitexact",
                "-flags:a", "+bitexact", "-map_metadata", "-1", str(output),
            ],
            check=True,
            timeout=15,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        return output.read_bytes()
