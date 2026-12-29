"""Whole Dutch user utterances for host-owned conversation decisions."""

import re
from collections.abc import Mapping
from typing import Literal

from .announcements import AnnouncementKind
from .content_host import ContentKind, ResumeOffer

OFFERS = {
    ContentKind.BOOK: AnnouncementKind.OFFER_BOOK,
    ContentKind.NEWSPAPER: AnnouncementKind.OFFER_NEWSPAPER,
    ContentKind.MUSIC: AnnouncementKind.OFFER_MUSIC,
    None: AnnouncementKind.CHOOSE_SOURCE,
}

_SOURCES = {
    "boek": ContentKind.BOOK,
    "luisterboek": ContentKind.BOOK,
    "krant": ContentKind.NEWSPAPER,
    "muziek": ContentKind.MUSIC,
    "cd": ContentKind.MUSIC,
}
_WAKE = re.compile(r"(?:(?:jo|yo|ja) )?jaapje\b *")
_YES = re.compile(r"(?:ja(?: graag| hoor| natuurlijk| doe maar)?|graag|doe maar|zeker|oké|oke)")
_GOODBYE = re.compile(
    r"(?:(?:dank je(?: wel)?|dankjewel|dank u(?: wel)?|bedankt|hartelijk bedankt) (?:jaapje )?)?"
    r"(?:(?:dat was (?:het|alles)|laat maar ik heb geen vraag meer) )?"
    r"(?:tot (?:ziens|straks|later|morgen|de volgende keer)|doei(?: doei)?|doeg|houdoe|welterusten"
    r"|(?:beëindig|beeindig|stop) (?:het|dit|ons) gesprek"
    r"|sluit (?:het|dit|ons) gesprek (?:maar )?af|dat was (?:het|alles))"
    r"(?: jaapje)?"
)
_CONTINUE = re.compile(
    r"(?:ja )?(?:(?:ga|speel|lees) (?:maar )?(?:verder|door)(?: met (?:afspelen|voorlezen))?"
    r"|hervat(?: maar)?|verder(?:gaan)?|doorgaan)"
)
_NAMED = re.compile(
    r"(?:ja )?(?:(?:ga|lees|speel) (?:maar )?verder met |hervat (?:maar )?|(?:lees|speel) )?"
    r"(?:(?:het|de|mijn) )?(?P<source>boek|luisterboek|krant|muziek|cd)(?: (?:maar )?verder)?"
)
_READER_POSITION = re.compile(
    r"(?:(?:ga|lees) (?:maar )?verder|hervat(?: maar)?) (?:vanaf |bij )?"
    r"(?:(?:de |mijn )?opgeslagen (?:plek|positie|plaats)|waar ik (?:was|gebleven ben)"
    r"|(?P<interruption>(?:de )?(?:laatste )?onderbreking|waar ik (?:je )?onderbrak))"
)


def words(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.casefold()))


def bare_wake(text: str) -> bool:
    return _WAKE.fullmatch(words(text)) is not None


def _command(text: str) -> str:
    phrase = words(text)
    if wake := _WAKE.match(phrase):
        phrase = phrase[wake.end():]
    return phrase.removesuffix(" alsjeblieft").removesuffix(" alstublieft")


def goodbye(text: str, *, first_input: bool) -> bool:
    """A greeting, isolated thanks or a playback 'stop' is not a goodbye."""
    phrase = _command(text)
    if phrase == "dag jaapje":
        return not first_input
    return _GOODBYE.fullmatch(phrase) is not None


def reader_position_requested(text: str, position: object) -> bool:
    """Only explicit positional requests go to the reader instead of the host."""
    match = _READER_POSITION.fullmatch(_command(text))
    if not match:
        return False
    return position == {"kind": "interruption" if match["interruption"] else "saved"}


def requested_source(
    text: str, offer: ResumeOffer | None,
) -> ContentKind | Literal["focus"] | None:
    """Only whole utterances qualify. A bare yes must answer a specific offer."""
    phrase = _command(text)
    if _CONTINUE.fullmatch(phrase):
        return "focus"
    if offer is not None and offer.kind is not None and _YES.fullmatch(phrase):
        return "focus"
    named = _NAMED.fullmatch(phrase)
    if named and (offer is not None or "verder" in phrase or "hervat " in phrase):
        return _SOURCES[named["source"]]
    return None


def resume_call(name: str, args: Mapping[str, object]) -> bool:
    return (
        name == "resume_content"
        or (name == "music_control" and args.get("action") == "resume")
        or (name == "pl_control" and args.get("command") == "resume")
    )
