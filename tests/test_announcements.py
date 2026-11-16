"""Bundled prerecorded outage announcements: format validation and host route playback."""

from __future__ import annotations

import asyncio
import wave
from pathlib import Path

import pytest

from jaapje.announcements import (
    SAMPLE_RATE,
    Announcement,
    AnnouncementError,
    AnnouncementKind,
    Announcer,
    filename,
    load_announcements,
)


def write_wav(
    path: Path,
    *,
    rate: int = SAMPLE_RATE,
    channels: int = 1,
    width: int = 2,
    frames: int = 1600,
) -> None:
    with wave.open(str(path), "wb") as writer:
        writer.setnchannels(channels)
        writer.setsampwidth(width)
        writer.setframerate(rate)
        writer.writeframes(b"\x01\x00" * (frames * channels * width // 2))


def valid_directory(tmp_path: Path) -> Path:
    for kind in AnnouncementKind:
        write_wav(tmp_path / filename(kind))
    return tmp_path


def test_bundled_announcements_are_all_present_as_non_silent_16khz_mono_pcm16():
    announcements = load_announcements()

    assert set(announcements) == set(AnnouncementKind)
    for announcement in announcements.values():
        assert 1.0 <= announcement.duration_seconds <= 15.0
        assert (
            max(
                abs(int.from_bytes(announcement.pcm[i : i + 2], "little", signed=True))
                for i in range(0, len(announcement.pcm), 2)
            )
            > 1000
        )


def test_loader_reads_exact_pcm_frames_from_valid_files(tmp_path: Path):
    announcements = load_announcements(valid_directory(tmp_path))

    grace = announcements[AnnouncementKind.GRACE]
    assert grace.pcm == b"\x01\x00" * 1600
    assert grace.duration_seconds == pytest.approx(0.1)


@pytest.mark.parametrize(
    ("rate", "channels", "width"),
    [(24_000, 1, 2), (SAMPLE_RATE, 2, 2), (SAMPLE_RATE, 1, 1)],
    ids=["24khz", "stereo", "8bit"],
)
def test_loader_rejects_anything_but_16khz_mono_pcm16(
    tmp_path: Path, rate: int, channels: int, width: int
):
    directory = valid_directory(tmp_path)
    write_wav(
        directory / filename(AnnouncementKind.CONNECTION_LOST),
        rate=rate,
        channels=channels,
        width=width,
    )

    with pytest.raises(AnnouncementError, match="connection_lost.wav"):
        load_announcements(directory)


def test_loader_rejects_missing_empty_and_overlong_files(tmp_path: Path):
    directory = valid_directory(tmp_path)
    (directory / filename(AnnouncementKind.CONNECTION_RESTORED)).unlink()
    with pytest.raises(AnnouncementError, match="unreadable"):
        load_announcements(directory)

    write_wav(directory / filename(AnnouncementKind.CONNECTION_RESTORED), frames=0)
    with pytest.raises(AnnouncementError, match="empty"):
        load_announcements(directory)

    write_wav(directory / filename(AnnouncementKind.CONNECTION_RESTORED), frames=16 * SAMPLE_RATE)
    with pytest.raises(AnnouncementError, match="longer"):
        load_announcements(directory)


def test_loader_rejects_a_file_that_is_not_a_wav(tmp_path: Path):
    directory = valid_directory(tmp_path)
    (directory / filename(AnnouncementKind.GRACE)).write_bytes(b"not a wav file at all")

    with pytest.raises(AnnouncementError, match="grace.wav"):
        load_announcements(directory)


def test_announcer_plays_the_validated_pcm_through_the_host_route():
    announcements = load_announcements()
    played: list[bytes] = []

    async def play(pcm: bytes) -> None:
        played.append(pcm)

    announcer = Announcer(announcements, play)
    asyncio.run(announcer(AnnouncementKind.CONNECTION_RESTORED))

    assert played == [announcements[AnnouncementKind.CONNECTION_RESTORED].pcm]


def test_announcer_refuses_an_incomplete_announcement_set():
    async def play(pcm: bytes) -> None:
        raise AssertionError("must not play")

    partial = {AnnouncementKind.GRACE: Announcement(AnnouncementKind.GRACE, b"\x00\x00")}

    with pytest.raises(AnnouncementError, match="missing"):
        Announcer(partial, play)
