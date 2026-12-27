"""Bounded, pull-driven CD PCM decoding; the catalog retains ownership of the file.

Only a seekable inherited descriptor reaches ffmpeg, never a filename or input pipe.
The kernel output pipe provides backpressure; neither albums nor stderr accumulate.
"""

import os
import re
import select
import subprocess
import time
from typing import BinaryIO

from jaapje.music.tags import Codec

_MAX_FRAMES = 16384



def _uint(data: bytes) -> int:
    return int.from_bytes(data, "big")


def _smpb(data: bytes) -> tuple[int, int, int] | None:
    data = data.replace(b"\x00", b"")
    if b"iTunSMPB" not in data:
        return None
    match = re.search(
        rb"iTunSMPB[\x01-\x03\s]*[0-9A-Fa-f]{8}\s+([0-9A-Fa-f]{8})"
        rb"\s+([0-9A-Fa-f]{8})\s+([0-9A-Fa-f]{16})(?:\s|$)", data
    )
    if match is None:
        raise ValueError("invalid iTunSMPB")
    delay, padding, length = (int(part, 16) for part in match.groups())
    if delay <= 0 or length <= 0:
        raise ValueError("invalid iTunSMPB counts")
    return delay, padding, length


def _mp3_trim(fd: int) -> tuple[int, int, int] | None:
    header = os.pread(fd, 10, 0)
    start = 0
    if header[:3] == b"ID3":
        if any(value & 128 for value in header[6:10]):
            return None
        start = 10 + sum(value << shift for value, shift in zip(
            header[6:10], (21, 14, 7, 0), strict=True
        ))
        if header[5] & 16:
            start += 10
    try:
        if start > 1024 * 1024:
            return None
        smpb = _smpb(os.pread(fd, start, 0))
    except ValueError:
        return None
    data = os.pread(fd, 65536, start)
    for offset in range(len(data) - 192):
        h = _uint(data[offset:offset + 4])
        if h & 0xFFE00000 != 0xFFE00000 or (h >> 17) & 3 != 1:
            continue
        version = (h >> 19) & 3
        if version == 1 or (h >> 12) & 15 in (0, 15) or (h >> 10) & 3 == 3:
            continue
        mono = (h >> 6) & 3 == 3
        side = (17 if mono else 32) if version == 3 else (9 if mono else 17)
        xing = offset + 4 + (0 if h & 0x10000 else 2) + side
        if data[xing:xing + 4] not in (b"Xing", b"Info"):
            continue
        flags = _uint(data[xing + 4:xing + 8])
        if not flags & 1 or flags & ~15:
            return None
        frames = _uint(data[xing + 8:xing + 12])
        if flags & 2:
            byte_count = _uint(data[xing + 12:xing + 16])
            if byte_count > os.fstat(fd).st_size - start:
                raise DecodeError("Dit muziekbestand is onvolledig en kan niet worden afgespeeld.")
        tag = xing + 8 + sum(
            size for flag, size in ((1, 4), (2, 4), (4, 100), (8, 4)) if flags & flag
        )
        total = frames * (1152 if version == 3 else 576)
        lame: tuple[int, int, int] | None = None
        if data[tag:tag + 4] in (b"LAME", b"Lavc", b"Lavf"):
            packed = _uint(data[tag + 21:tag + 24])
            delay, padding = packed >> 12, packed & 4095
            lame = delay, padding, total - delay - padding
        if smpb is not None and lame is not None and smpb != lame:
            return None
        counts = smpb if smpb is not None else lame
        if counts is None:
            return None
        delay, padding, length = counts
        if frames == 0 or padding < 529 or delay < 0 or length <= 0:
            return None
        if delay + padding + length != total:
            return None
        rate = (44100, 48000, 32000)[(h >> 10) & 3]
        rate //= 1 if version == 3 else (2 if version == 2 else 4)
        return delay + 529, length, rate
    return None


def _atoms(fd: int, start: int, end: int) -> list[tuple[bytes, int, int]]:
    """Read only atom headers, skipping media data regardless of album size."""
    result: list[tuple[bytes, int, int]] = []
    while start < end:
        if len(result) >= 4096:
            raise ValueError("too many atoms")
        header = os.pread(fd, 16, start)
        if len(header) < 8:
            raise ValueError("short atom")
        size, kind = _uint(header[:4]), header[4:8]
        width = 8
        if size == 1:
            size, width = _uint(header[8:16]), 16
        elif size == 0:
            size = end - start
        if size < width or start + size > end:
            raise ValueError("invalid atom")
        result.append((kind, start + width, start + size))
        start += size
    return result


def _child(fd: int, parent: tuple[bytes, int, int], kind: bytes) -> tuple[bytes, int, int]:
    return next(atom for atom in _atoms(fd, parent[1], parent[2]) if atom[0] == kind)


def _mp4_smpb(fd: int, moov: tuple[bytes, int, int]) -> tuple[int, int, int] | None:
    try:
        meta = _child(fd, _child(fd, moov, b"udta"), b"meta")
        meta = (meta[0], meta[1] + 4, meta[2])
        ilst = _child(fd, meta, b"ilst")
    except StopIteration:
        return None
    for atom in _atoms(fd, ilst[1], ilst[2]):
        if atom[0] != b"----":
            continue
        name = _child(fd, atom, b"name")
        if os.pread(fd, min(64, name[2] - name[1]), name[1])[4:] != b"iTunSMPB":
            continue
        value = _child(fd, atom, b"data")
        if value[2] - value[1] > 4096:
            raise ValueError("oversized iTunSMPB")
        return _smpb(b"iTunSMPB " + os.pread(fd, value[2] - value[1] - 8, value[1] + 8))
    return None


def _clock(fd: int, atom: tuple[bytes, int, int]) -> tuple[int, int]:
    data = os.pread(fd, min(40, atom[2] - atom[1]), atom[1])
    offset = 20 if data[0] == 1 else 12
    width = 8 if data[0] == 1 else 4
    return _uint(data[offset:offset + 4]), _uint(data[offset + 4:offset + 4 + width])


def _aac_trim(fd: int) -> tuple[int, int, int] | None:
    try:
        root = (b"root", 0, os.fstat(fd).st_size)
        moov = _child(fd, root, b"moov")
        movie_scale, _ = _clock(fd, _child(fd, moov, b"mvhd"))
        tracks = [atom for atom in _atoms(fd, moov[1], moov[2]) if atom[0] == b"trak"]
        audio: list[tuple[bytes, int, int]] = []
        for track in tracks:
            mdia = _child(fd, track, b"mdia")
            hdlr = _child(fd, mdia, b"hdlr")
            if os.pread(fd, 12, hdlr[1])[8:12] == b"soun":
                audio.append(track)
        if len(audio) != 1:
            return None
        track = audio[0]
        mdia = _child(fd, track, b"mdia")
        scale, duration = _clock(fd, _child(fd, mdia, b"mdhd"))
        stbl = _child(fd, _child(fd, mdia, b"minf"), b"stbl")
        stsd = _child(fd, stbl, b"stsd")
        description = os.pread(fd, 44, stsd[1])
        if description[12:16] != b"mp4a" or _uint(description[40:44]) >> 16 != scale:
            return None
        stts = _child(fd, stbl, b"stts")
        count = _uint(os.pread(fd, 8, stts[1])[4:8])
        if count > 1000000 or stts[2] - stts[1] != 8 + count * 8:
            return None
        total = 0
        for index in range(0, count, 1024):
            data = os.pread(fd, min(1024, count - index) * 8, stts[1] + 8 + index * 8)
            total += sum(_uint(data[i:i + 4]) * _uint(data[i + 4:i + 8])
                         for i in range(0, len(data), 8))
        if total != duration or not scale or not movie_scale:
            return None
        elst = _child(fd, _child(fd, track, b"edts"), b"elst")
        edit = os.pread(fd, min(32, elst[2] - elst[1]), elst[1])
        width = 8 if edit[0] == 1 else 4
        if _uint(edit[4:8]) != 1 or edit[8 + width * 2:12 + width * 2] != b"\x00\x01\x00\x00":
            return None
        segment = _uint(edit[8:8 + width])
        priming = int.from_bytes(edit[8 + width:8 + width * 2], "big", signed=True)
        intended = total - priming
        smpb = _mp4_smpb(fd, moov)
        if smpb is not None:
            delay, padding, length = smpb
            if delay != priming or delay + length not in (total, total - padding):
                return None
            if (delay + length + padding) % 1024 or padding >= 1024:
                return None
            intended = length
        if priming < 0 or intended <= 0:
            return None
        # Movie clocks are commonly 1 kHz. Do not discard real source samples
        # merely because the edit duration rounded down by less than one tick.
        if abs(intended * movie_scale - segment * scale) >= scale:
            return None
        return priming, intended, scale
    except (ValueError, StopIteration, IndexError):
        return None

class DecodeError(Exception):
    """A local source cannot be decoded; the message is suitable for Dutch speech."""


class FfmpegDecoder:
    """Read at most 16384 stereo s16le/44100 frames per call; close is idempotent."""

    def __init__(
        self, handle: BinaryIO, *, start_frame: int = 0, codec: Codec | None = None,
        read_timeout: float = 2.0,
    ) -> None:
        if start_frame < 0:
            raise ValueError("De muziekpositie mag niet negatief zijn.")
        if not 0 < read_timeout <= 30:
            raise ValueError("De decoderleestijd moet tussen nul en dertig seconden liggen.")
        self._read_timeout = read_timeout
        self.continuity_unverified = True
        self.diagnostics: tuple[str, ...] = ()
        self._closed = False
        self._eof = False
        self._remaining_bytes: int | None = None
        try:
            fd = handle.fileno()
            if not handle.seekable():
                raise OSError("not seekable")
            os.lseek(fd, 0, os.SEEK_CUR)
            signature = os.pread(fd, 12, 0)
            if codec is None:
                if signature[:4] == b"fLaC":
                    codec = Codec.FLAC
                elif signature[4:8] == b"ftyp":
                    codec = Codec.AAC
                else:
                    codec = Codec.MP3
            trim = _mp3_trim(fd) if codec is Codec.MP3 else (
                _aac_trim(fd) if codec is Codec.AAC else None
            )
            self.continuity_unverified = codec is not Codec.FLAC and trim is None
            if self.continuity_unverified:
                self.diagnostics = (
                    "Encodervertraging of eindopvulling ontbreekt of is ongeldig; "
                    "naadloze aaneensluiting is niet vastgesteld.",
                )
            filters: list[str] = []
            input_options: list[str] = []
            if trim is not None:
                first, length, rate = trim
                if rate == 44100:
                    self._remaining_bytes = max(0, length - start_frame) * 4
                input_options = ["-flags2", "+skip_manual"]
                if codec is Codec.AAC:
                    input_options += ["-ignore_editlist", "1"]
                filters.append(f"atrim=start_sample={first}:end_sample={first + length}")
            filters.extend(("aresample=44100", f"atrim=start_sample={start_frame}"))
            self._process = subprocess.Popen(
                [
                    "ffmpeg", "-nostdin", "-v", "error", "-xerror", *input_options,
                    "-i", f"/proc/self/fd/{fd}", "-map", "0:a:0", "-vn", "-af", ",".join(filters),
                    "-ac", "2", "-ar", "44100", "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1",
                ],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                pass_fds=(fd,), bufsize=0,
            )
        except (OSError, ValueError) as exc:
            raise DecodeError("Ik kan dit muziekbestand niet openen of decoderen.") from exc

    def read(self, frames: int) -> bytes:
        """Pull bounded PCM, returning an empty block only at EOF (or for zero frames)."""
        if frames < 0:
            raise ValueError("Het aantal muziekframes mag niet negatief zijn.")
        if self._closed:
            raise DecodeError("Dit muziekbestand is al gesloten.")
        if self._eof or frames == 0:
            return b""
        stream = self._process.stdout
        assert stream is not None
        target = min(frames, _MAX_FRAMES) * 4
        data = bytearray()
        deadline = time.monotonic() + self._read_timeout
        try:
            while len(data) < target:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([stream.fileno()], [], [], remaining)[0]:
                    raise TimeoutError("decoder stalled")
                chunk = os.read(stream.fileno(), target - len(data))
                if not chunk:
                    self._eof = True
                    if (
                        self._process.wait(timeout=2) != 0 or len(data) % 4
                        or self._remaining_bytes not in (None, 0)
                    ):
                        raise DecodeError("Ik kan dit muziekbestand niet verder decoderen.")
                    break
                data.extend(chunk)
                if self._remaining_bytes is not None:
                    self._remaining_bytes -= len(chunk)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            self.close()
            raise DecodeError("Het lezen van dit muziekbestand is mislukt.") from exc
        return bytes(data)

    def close(self) -> None:
        """Terminate/reap only our child; leave the caller's file open."""
        if self._closed:
            return
        self._closed = True
        if self._process.poll() is None:
            # Wake pauses playback on the capture loop. FFmpeg can block flushing
            # unread PCM on SIGTERM, and this read-only child has nothing to save.
            self._process.kill()
            self._process.wait()
        if self._process.stdout is not None:
            self._process.stdout.close()
