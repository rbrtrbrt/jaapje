"""Private file publication helpers; validation always examines the complete file."""

from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import wave
from pathlib import Path
from typing import cast

from .contracts import Json, NRCError


def storage_error(error: OSError) -> NRCError:
    reason = {13: "permission_denied", 28: "disk_full"}.get(error.errno or 0, "io_failure")
    return NRCError(
        "nrc.storage", "The private media store could not be read or written.", reason=reason
    )


def fingerprint(path: Path) -> Json:
    stat = path.stat()
    return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "inode": stat.st_ino}


def file_digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        while data := stream.read(1024 * 1024):
            hasher.update(data)
    return hasher.hexdigest()


def durable_file(path: Path) -> None:
    with path.open("rb") as stream:
        os.fsync(stream.fileno())
    path.chmod(0o400)


def durable_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def command(arguments: list[str], *, timeout: float = 300) -> bytes:
    try:
        result = subprocess.run(
            arguments,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=timeout,
        )
    except FileNotFoundError as error:
        raise NRCError(
            "nrc.storage",
            "A required local media decoder is not installed.",
            reason="decoder_unavailable",
        ) from error
    except subprocess.TimeoutExpired as error:
        raise NRCError(
            "nrc.storage",
            "The complete local media validation did not finish.",
            reason="invalid_artifact",
        ) from error
    if result.returncode != 0:
        # Decoder diagnostics can contain private filenames or remote URLs.
        raise NRCError(
            "nrc.storage", "The local media file failed validation.", reason="invalid_artifact"
        )
    return result.stdout


def validate_audio(path: Path, *, kind: str, expected_seconds: float | None = None) -> Json:
    if not path.is_file() or path.stat().st_size == 0:
        raise NRCError("nrc.storage", "The audio file is empty.", reason="invalid_artifact")
    try:
        probe = cast(
            Json,
            json.loads(
                command(
                    [
                        "ffprobe",
                        "-v",
                        "error",
                        "-protocol_whitelist",
                        "file,pipe",
                        "-format_whitelist",
                        "mp3,wav",
                        "-show_format",
                        "-show_streams",
                        "-of",
                        "json",
                        str(path),
                    ]
                )
            ),
        )
        streams: list[Json] = probe.get("streams", [])
        audio = [stream for stream in streams if stream.get("codec_type") == "audio"]
        extras = [
            stream
            for stream in streams
            if stream.get("codec_type") != "audio"
            and not stream.get("disposition", {}).get("attached_pic")
        ]
        if len(audio) != 1 or extras:
            raise ValueError("Expected one audio stream and optional embedded cover art")
        stream = audio[0]
        duration = float(probe["format"].get("duration", stream.get("duration", 0)))
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("Missing duration")
        if kind == "mp3":
            if stream.get("codec_name") != "mp3" or "mp3" not in probe["format"][
                "format_name"
            ].split(","):
                raise ValueError("Expected native MP3")
        elif kind == "wav":
            if stream.get("codec_name") != "pcm_s16le" or probe["format"]["format_name"] != "wav":
                raise ValueError("Expected signed 16-bit WAV")
            with wave.open(str(path), "rb") as wav:
                if (
                    wav.getnchannels() != 1
                    or wav.getsampwidth() != 2
                    or wav.getframerate() != 24000
                ):
                    raise ValueError("Unexpected Gemini PCM configuration")
                expected = wav.getnframes() * wav.getnchannels() * wav.getsampwidth()
                decoded = 0
                while frames := wav.readframes(65536):
                    decoded += len(frames)
                if decoded != expected:
                    raise ValueError("Truncated WAV")
        else:
            raise ValueError("Unsupported format")
        if expected_seconds is not None and abs(duration - expected_seconds) > max(
            2, expected_seconds * 0.05
        ):
            raise ValueError("Duration differs from source metadata")
        command(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-err_detect",
                "explode",
                "-protocol_whitelist",
                "file,pipe",
                "-format_whitelist",
                "mp3,wav",
                "-i",
                str(path),
                "-map",
                "0:a:0",
                "-f",
                "null",
                "-",
            ]
        )
        return {
            "duration_seconds": duration,
            "bytes": path.stat().st_size,
            "sample_rate": int(stream["sample_rate"]),
            "channels": int(stream["channels"]),
            "codec": stream["codec_name"],
            "sha256": file_digest(path),
        }
    except (KeyError, TypeError, ValueError, wave.Error, EOFError) as error:
        raise NRCError(
            "nrc.storage",
            "The local audio is incomplete or unsupported.",
            reason="invalid_artifact",
        ) from error


def combine_wav(paths: list[Path], destination: Path) -> None:
    descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as output, wave.open(output, "wb") as combined:
        combined.setnchannels(1)
        combined.setsampwidth(2)
        combined.setframerate(24000)
        for path in paths:
            with wave.open(str(path), "rb") as chunk:
                while frames := chunk.readframes(65536):
                    combined.writeframesraw(frames)


def validate_pdf(path: Path) -> Json:
    with path.open("rb") as stream:
        if stream.read(5) != b"%PDF-":
            raise NRCError(
                "nrc.storage", "The downloaded file is not a PDF.", reason="invalid_artifact"
            )
        stream.seek(max(0, path.stat().st_size - 2048))
        if b"%%EOF" not in stream.read():
            raise NRCError(
                "nrc.storage", "The PDF download is incomplete.", reason="invalid_artifact"
            )
    metadata = command(["pdfinfo", str(path)]).decode("utf-8", errors="replace")
    pages = next(
        (
            row.partition(":")[2].strip()
            for row in metadata.splitlines()
            if row.startswith("Pages:")
        ),
        "0",
    )
    if not pages.isdigit() or int(pages) < 1:
        raise NRCError("nrc.storage", "The PDF has no readable pages.", reason="invalid_artifact")
    return {"bytes": path.stat().st_size, "pages": int(pages), "sha256": file_digest(path)}
