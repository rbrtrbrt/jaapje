"""Real ffmpeg tests at the decoder's file-to-CD-PCM seam; no audio devices."""

import math
import struct
import subprocess
import time
from pathlib import Path

import pytest
from mutagen.id3 import ID3, TXXX
from mutagen.mp4 import MP4, MP4FreeForm

from jaapje.music.decode import DecodeError, FfmpegDecoder
from jaapje.music.tags import Codec


def _signal(frames: int, offset: int = 0) -> bytes:
    return b"".join(
        struct.pack(
            "<hh",
            round(14000 * math.sin(2 * math.pi * 997 * i / 44100)),
            round(11000 * math.sin(2 * math.pi * 619 * i / 44100)),
        )
        for i in range(offset, offset + frames)
    )


def _encode(path: Path, pcm: bytes, encoder: str) -> None:
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-v", "error", "-f", "s16le", "-ar", "44100",
            "-ac", "2", "-i", "pipe:0", "-c:a", encoder, "-b:a", "320k", str(path),
        ],
        input=pcm, check=True, timeout=10,
    )


def _drain(decoder: FfmpegDecoder) -> bytes:
    parts: list[bytes] = []
    while part := decoder.read(997):
        assert len(part) % 4 == 0
        assert len(part) <= 997 * 4
        parts.append(part)
    return b"".join(parts)


def test_flac_stereo_is_exact_and_closing_never_closes_the_source(tmp_path: Path) -> None:
    pcm = _signal(14701)
    path = tmp_path / "track.flac"
    _encode(path, pcm, "flac")
    with path.open("rb") as handle:
        decoder = FfmpegDecoder(handle, codec=Codec.FLAC)
        try:
            assert _drain(decoder) == pcm
            assert decoder.continuity_unverified is False
            assert decoder.diagnostics == ()
        finally:
            decoder.close()
            decoder.close()
        assert not handle.closed


@pytest.mark.parametrize(
    ("codec", "extension", "encoder"),
    [(Codec.FLAC, "flac", "flac"), (Codec.MP3, "mp3", "libmp3lame"),
     (Codec.AAC, "m4a", "aac")],
)
def test_three_adjacent_files_preserve_frame_count_phase_and_stereo(
    tmp_path: Path, codec: Codec, extension: str, encoder: str
) -> None:
    # Non-codec-frame-aligned lengths expose priming and final padding. AAC's
    # millisecond movie edit duration is deliberately less precise than mdhd/stts.
    lengths = (14701, 17777, 19111)
    source = _signal(sum(lengths))
    parts: list[bytes] = []
    offset = 0
    for index, length in enumerate(lengths):
        path = tmp_path / f"{index}.{extension}"
        _encode(path, source[offset * 4:(offset + length) * 4], encoder)
        with path.open("rb") as handle:
            decoder = FfmpegDecoder(handle, codec=codec)
            try:
                parts.append(_drain(decoder))
                assert not decoder.continuity_unverified, decoder.diagnostics
            finally:
                decoder.close()
        assert len(parts[-1]) == length * 4
        offset += length
    actual = b"".join(parts)
    if codec is Codec.FLAC:
        assert actual == source
        return
    expected = [sample[0] for sample in struct.iter_unpack("<h", source)]
    decoded = [sample[0] for sample in struct.iter_unpack("<h", actual)]
    # Independent lossy encodes are not bit-exact: allow <=700/32768 RMS
    # error overall, <=1500 RMS at joins, and require zero-frame best alignment.
    assert math.sqrt(sum((a - b) ** 2 for a, b in zip(decoded, expected, strict=True))
                     / len(expected)) < 700
    for boundary in (lengths[0], lengths[0] + lengths[1]):
        left, right = (boundary - 100) * 2, (boundary + 100) * 2
        errors = {
            lag: sum((decoded[i] - expected[i + lag * 2]) ** 2
                     for i in range(left, right))
            for lag in range(-4, 5)
        }
        assert min(errors, key=lambda lag: errors[lag]) == 0
        assert math.sqrt(errors[0] / (right - left)) < 1500
        assert all(any(decoded[i:i + 32]) for i in range(left, right - 32, 32))


@pytest.mark.parametrize("extension", ["mp3", "m4a"])
def test_itunes_padding_is_validated_and_trims_exact_source_frames(
    tmp_path: Path, extension: str
) -> None:
    path = tmp_path / f"track.{extension}"
    length = 14701
    _encode(path, _signal(length), "libmp3lame" if extension == "mp3" else "aac")
    if extension == "mp3":
        # Remove the LAME extension, retaining the Xing frame count. iTunSMPB
        # independently declares 576 encoder-delay + 851 padding + 14701 source.
        data = path.read_bytes()
        tag = data.index(b"Lavc")
        path.write_bytes(data[:tag] + bytes(36) + data[tag + 36:])
        tags = ID3(path)
        tags.add(TXXX(encoding=3, desc="iTunSMPB",
                      text=[" 00000000 00000240 00000353 000000000000396D"]))
        tags.save(path)
    else:
        # Native AAC has 1024 priming and 659 final codec samples beyond
        # mdhd's exact source end. iTunes metadata can state that end as well.
        tags = MP4(path)
        tags["----:com.apple.iTunes:iTunSMPB"] = [
            MP4FreeForm(b" 00000000 00000400 00000293 000000000000396D")
        ]
        tags.save()
    with path.open("rb") as handle:
        decoder = FfmpegDecoder(handle)
        try:
            assert not decoder.continuity_unverified, decoder.diagnostics
            assert len(_drain(decoder)) == length * 4
        finally:
            decoder.close()


@pytest.mark.parametrize("extension", ["mp3", "m4a"])
def test_contradictory_itunes_metadata_never_claims_verified_continuity(
    tmp_path: Path, extension: str
) -> None:
    path = tmp_path / f"track.{extension}"
    _encode(path, _signal(14701), "libmp3lame" if extension == "mp3" else "aac")
    invalid = " 00000000 00000000 00000000 0000000000000001"
    if extension == "mp3":
        tags = ID3(path)
        tags.add(TXXX(encoding=3, desc="iTunSMPB", text=[invalid]))
        tags.save(path)
    else:
        tags_mp4 = MP4(path)
        tags_mp4["----:com.apple.iTunes:iTunSMPB"] = [MP4FreeForm(invalid.encode())]
        tags_mp4.save()
    with path.open("rb") as handle:
        decoder = FfmpegDecoder(handle)
        try:
            assert decoder.continuity_unverified
            assert decoder.diagnostics
            assert _drain(decoder)
        finally:
            decoder.close()


@pytest.mark.parametrize(
    ("extension", "encoder"), [("flac", "flac"), ("mp3", "libmp3lame"), ("m4a", "aac")]
)
def test_resuming_uses_exact_output_frame_and_the_open_source_not_its_path(
    tmp_path: Path, extension: str, encoder: str
) -> None:
    path = tmp_path / f"track.{extension}"
    _encode(path, _signal(17777), encoder)
    with path.open("rb") as handle:
        full = FfmpegDecoder(handle)
        try:
            reference = _drain(full)
        finally:
            full.close()
        handle.seek(31)
        path.unlink()
        resumed = FfmpegDecoder(handle, start_frame=1234)
        try:
            assert resumed.read(0) == b""
            assert _drain(resumed) == reference[1234 * 4:]
            assert handle.tell() == 31
        finally:
            resumed.close()


def test_unread_stream_remains_bounded_and_close_is_prompt(tmp_path: Path) -> None:
    path = tmp_path / "long.flac"
    _encode(path, _signal(44100 * 4), "flac")
    with path.open("rb") as handle:
        decoder = FfmpegDecoder(handle)
        try:
            block = decoder.read(10**9)
            assert 0 < len(block) <= 16384 * 4
            assert block == _signal(16384)
            # Wake must pause a backpressured decoder before the 320 ms
            # capture bridge overflows, with time left for the checkpoint.
            started = time.monotonic()
            decoder.close()
            assert time.monotonic() - started < 0.25
            with pytest.raises(DecodeError, match="gesloten"):
                decoder.read(1)
        finally:
            decoder.close()


def test_bad_source_surfaces_a_dutch_decode_error(tmp_path: Path) -> None:
    path = tmp_path / "bad.flac"
    path.write_bytes(b"fLaC" + bytes(100))
    with path.open("rb") as handle:
        decoder = FfmpegDecoder(handle)
        try:
            with pytest.raises(DecodeError, match="muziekbestand"):
                _drain(decoder)
        finally:
            decoder.close()


def test_missing_encoder_padding_is_reported_without_inventing_silence(tmp_path: Path) -> None:
    path = tmp_path / "untagged.mp3"
    _encode(path, _signal(14701), "libmp3lame")
    data = path.read_bytes()
    tag = data.index(b"Lavc")
    path.write_bytes(data[:tag] + bytes(36) + data[tag + 36:])
    with path.open("rb") as handle:
        decoder = FfmpegDecoder(handle)
        try:
            assert decoder.continuity_unverified
            assert decoder.diagnostics
            assert _drain(decoder)
        finally:
            decoder.close()


def test_truncated_mp3_cannot_succeed_with_fewer_frames_than_verified_metadata(
    tmp_path: Path,
) -> None:
    path = tmp_path / "truncated.mp3"
    _encode(path, _signal(14701), "libmp3lame")
    data = path.read_bytes()
    path.write_bytes(data[:-1000])
    with path.open("rb") as handle, pytest.raises(DecodeError, match="muziekbestand"):
        decoder = FfmpegDecoder(handle)
        try:
            _drain(decoder)
        finally:
            decoder.close()


def test_stalled_decoder_process_fails_within_the_configured_read_deadline(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "track.flac"
    _encode(path, _signal(1000), "flac")
    executable = tmp_path / "ffmpeg"
    executable.write_text("#!/bin/sh\nexec /bin/sleep 10\n")
    executable.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    with path.open("rb") as handle:
        started = time.monotonic()
        decoder = FfmpegDecoder(handle, read_timeout=0.05)
        try:
            with pytest.raises(DecodeError, match="muziekbestand"):
                decoder.read(100)
            assert time.monotonic() - started < 1
        finally:
            decoder.close()
