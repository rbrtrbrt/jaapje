"""Bundled prerecorded outage announcements (host audio on the XVF3800 speech route).

These are not model audio, listening cues or transcript text: the outage
controller plays them through an injected host route, so they never count as
Gemini output, convergence warm-up or conversation. The WAVs are generated once
by `scripts/generate_announcements.py` and committed under `assets/announcements/`.
"""

from __future__ import annotations

import wave
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

SAMPLE_RATE = 16_000
CHANNELS = 1
SAMPLE_WIDTH = 2
MAX_SECONDS = 15.0
DEFAULT_DIRECTORY = Path(__file__).resolve().parents[2] / "assets" / "announcements"


class AnnouncementKind(StrEnum):
    GRACE = "grace"
    CONNECTION_LOST = "connection_lost"
    CONNECTION_RESTORED = "connection_restored"
    CLARIFY = "clarify"
    REPEAT = "repeat"
    MUSIC_INCOMPLETE = "music_incomplete"
    OFFER_BOOK = "offer_book"
    OFFER_NEWSPAPER = "offer_newspaper"
    OFFER_MUSIC = "offer_music"
    CHOOSE_SOURCE = "choose_source"
    PLAYBACK_FAILED = "playback_failed"


TEXT: Mapping[AnnouncementKind, str] = {
    AnnouncementKind.GRACE: "Ik probeer verbinding te maken.",
    AnnouncementKind.CONNECTION_LOST: (
        "Ik heb op dit moment geen verbinding met internet. Ik laat het weten zodra het weer werkt."
    ),
    AnnouncementKind.CONNECTION_RESTORED: (
        "De verbinding is weer hersteld. Zeg Jo Jaapje als je me nodig hebt."
    ),
    AnnouncementKind.CLARIFY: "Sorry, wat zei je?",
    AnnouncementKind.REPEAT: (
        "Sorry, dat ging niet goed. Zeg nog eens Jo Jaapje en herhaal je vraag."
    ),
    AnnouncementKind.MUSIC_INCOMPLETE: (
        "Deze selectie is niet compleet. Ik speel de beschikbare nummers."
    ),
    AnnouncementKind.OFFER_BOOK: "Zal ik verdergaan met het boek?",
    AnnouncementKind.OFFER_NEWSPAPER: "Zal ik verdergaan met de krant?",
    AnnouncementKind.OFFER_MUSIC: "Zal ik verdergaan met de muziek?",
    AnnouncementKind.CHOOSE_SOURCE: "Waarmee wil je verdergaan?",
    AnnouncementKind.PLAYBACK_FAILED: "Sorry, het afspelen is niet gelukt.",
}


def filename(kind: AnnouncementKind) -> str:
    return f"{kind.value}.wav"


class AnnouncementError(Exception):
    """A bundled announcement is missing or not 16 kHz mono PCM16."""


@dataclass(frozen=True, slots=True)
class Announcement:
    kind: AnnouncementKind
    pcm: bytes  # little-endian mono PCM16 at SAMPLE_RATE

    @property
    def duration_seconds(self) -> float:
        return len(self.pcm) / (SAMPLE_RATE * SAMPLE_WIDTH)


def load_announcement(path: Path, kind: AnnouncementKind) -> Announcement:
    try:
        with wave.open(str(path), "rb") as reader:
            if (
                reader.getnchannels() != CHANNELS
                or reader.getsampwidth() != SAMPLE_WIDTH
                or reader.getframerate() != SAMPLE_RATE
                or reader.getcomptype() != "NONE"
            ):
                raise AnnouncementError(f"{path.name}: not {SAMPLE_RATE} Hz mono PCM16")
            frames = reader.getnframes()
            pcm = reader.readframes(frames)
    except (OSError, EOFError, wave.Error) as error:
        raise AnnouncementError(f"{path.name}: unreadable WAV ({type(error).__name__})") from error
    if not frames or len(pcm) != frames * SAMPLE_WIDTH:
        raise AnnouncementError(f"{path.name}: empty or truncated audio")
    announcement = Announcement(kind, pcm)
    if announcement.duration_seconds > MAX_SECONDS:
        raise AnnouncementError(f"{path.name}: longer than {MAX_SECONDS:g} s")
    return announcement


def load_announcements(
    directory: Path = DEFAULT_DIRECTORY,
) -> dict[AnnouncementKind, Announcement]:
    """Load and validate every bundled announcement; fail closed on any defect."""
    return {kind: load_announcement(directory / filename(kind), kind) for kind in AnnouncementKind}


PlayAnnouncement = Callable[[bytes], Awaitable[None]]


class Announcer:
    """Plays validated announcements through the host route `play(pcm)`.

    `play` must enqueue 16 kHz mono PCM16 on the local speech output and return
    once it has been rendered; it is awaited, never fire-and-forget.
    """

    def __init__(
        self, announcements: Mapping[AnnouncementKind, Announcement], play: PlayAnnouncement
    ) -> None:
        missing = set(AnnouncementKind) - set(announcements)
        if missing:
            raise AnnouncementError(f"missing announcements: {sorted(missing)}")
        self._announcements = dict(announcements)
        self._play = play

    async def __call__(self, kind: AnnouncementKind) -> None:
        await self._play(self._announcements[kind].pcm)
