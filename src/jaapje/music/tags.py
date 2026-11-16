"""Cross-format mapping of embedded tags onto one canonical, untrusted record.

Embedded tags are the only metadata source (no sidecar manifest). Every value
is untrusted data: it is cleaned (NFC, control characters removed, whitespace
collapsed, length- and count-bounded) and only ever compared or spoken, never
interpreted. The mapping table lives in ``docs/music-library.md``.
"""

import re
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import cast

MAX_VALUE_CHARS = 200
MAX_VALUES = 32
MAX_NUMBER = 999

ENSEMBLE_ROLES = frozenset({"orchestra", "orkest", "ensemble", "choir", "koor", "chorus"})
"""Performer-credit roles that name an ensemble rather than a soloist."""


class Codec(StrEnum):
    FLAC = "flac"
    MP3 = "mp3"
    AAC = "aac"


@dataclass(frozen=True, slots=True)
class Credit:
    """One performer credit; ``role`` is the tagged instrument/voice, if any."""

    name: str
    role: str | None = None


@dataclass(frozen=True, slots=True)
class TrackTags:
    """Canonical embedded metadata of one file; absent fields are None/empty."""

    album_title: str | None = None
    album_artists: tuple[str, ...] = ()
    album_mbid: str | None = None
    release_date: str | None = None
    disc_number: int | None = None
    disc_total: int | None = None
    track_number: int | None = None
    track_total: int | None = None
    title: str | None = None
    artists: tuple[str, ...] = ()
    composers: tuple[str, ...] = ()
    performers: tuple[Credit, ...] = ()
    conductors: tuple[str, ...] = ()
    ensembles: tuple[str, ...] = ()
    work_mbid: str | None = None
    work_title: str | None = None
    movement_number: int | None = None
    movement_total: int | None = None
    movement_name: str | None = None
    problems: tuple[str, ...] = ()
    """Field-level problems (invalid/conflicting numbers) for diagnostics."""

    @property
    def performer_names(self) -> tuple[str, ...]:
        """Track performers: track artists plus soloist performer credits."""
        return _unique([*self.artists, *(credit.name for credit in self.performers)])


_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]")
_SPACE = re.compile(r"\s+")
_NUMBER = re.compile(r"^\s*(\d{1,4})\s*(?:/\s*(\d{1,4})?\s*)?$")
_CREDIT = re.compile(r"^(?P<name>.*\S)\s*\((?P<role>[^()]*)\)\s*$")


def clean(value: object) -> str | None:
    """An untrusted tag value as bounded display text, or None when empty."""
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    if not isinstance(value, str):
        value = str(value)
    text = unicodedata.normalize("NFC", value)
    text = _CONTROL.sub(" ", text)
    text = _SPACE.sub(" ", text).strip()
    if not text:
        return None
    return text[:MAX_VALUE_CHARS].rstrip()


def _unique(values: Iterable[str]) -> tuple[str, ...]:
    seen: dict[str, None] = {}
    for value in values:
        if value not in seen and len(seen) < MAX_VALUES:
            seen[value] = None
    return tuple(seen)


def _texts(raw: Iterable[object]) -> tuple[str, ...]:
    """Cleaned values; ``;`` separates several names packed into one value."""
    out: list[str] = []
    for item in raw:
        text = clean(item)
        if text is None:
            continue
        out.extend(part for piece in text.split(";") if (part := clean(piece)) is not None)
    return _unique(out)


def _single(raw: Iterable[object], field: str, problems: list[str]) -> str | None:
    values = _unique(text for item in raw if (text := clean(item)) is not None)
    if len(values) > 1:
        problems.append(f"{field} has conflicting values; using the first")
    return values[0] if values else None


@dataclass(frozen=True, slots=True)
class _Number:
    value: int | None
    total: int | None


def _parse_number(raw: Sequence[object], field: str, problems: list[str]) -> _Number:
    parsed: set[tuple[int | None, int | None]] = set()
    for item in raw:
        if isinstance(item, int) and not isinstance(item, bool):
            parsed.add((item, None))
            continue
        text = clean(item)
        if text is None:
            continue
        match = _NUMBER.match(text)
        if match is None:
            problems.append(f"{field} {text!r} is not a number")
            return _Number(None, None)
        total = match.group(2)
        parsed.add((int(match.group(1)), int(total) if total else None))
    if not parsed:
        return _Number(None, None)
    if len(parsed) > 1:
        problems.append(f"{field} has conflicting values")
        return _Number(None, None)
    value, total = next(iter(parsed))
    return _Number(_positive(value, field, problems), _positive(total, f"{field} total", problems))


def _positive(value: int | None, field: str, problems: list[str]) -> int | None:
    if value is None or value == 0:
        return None
    if not 0 < value <= MAX_NUMBER:
        problems.append(f"{field} {value} is out of range")
        return None
    return value


def _total(
    embedded: int | None, separate: Sequence[object], field: str, problems: list[str]
) -> int | None:
    """A total from ``n/N`` and/or a separate total field; disagreement drops it."""
    other = _parse_number(separate, field, problems).value
    if embedded is not None and other is not None and embedded != other:
        problems.append(f"{field} disagrees with the n/N total")
        return None
    return embedded if embedded is not None else other


def _split_credits(values: Iterable[str]) -> tuple[list[Credit], list[str]]:
    performers: list[Credit] = []
    ensembles: list[str] = []
    for value in values:
        match = _CREDIT.match(value)
        name, role = (match.group("name"), clean(match.group("role"))) if match else (value, None)
        if role is not None and role.casefold() in ENSEMBLE_ROLES:
            ensembles.append(name)
        else:
            performers.append(Credit(name, role))
    return performers, ensembles


@dataclass(frozen=True, slots=True)
class _Fields:
    """Format-neutral raw values gathered by one format adapter."""

    album: Sequence[object] = ()
    album_artist: Sequence[object] = ()
    album_mbid: Sequence[object] = ()
    date: Sequence[object] = ()
    disc: Sequence[object] = ()
    disc_total: Sequence[object] = ()
    track: Sequence[object] = ()
    track_total: Sequence[object] = ()
    title: Sequence[object] = ()
    artist: Sequence[object] = ()
    composer: Sequence[object] = ()
    performer: Sequence[object] = ()
    """``Name (role)`` strings."""
    conductor: Sequence[object] = ()
    ensemble: Sequence[object] = ()
    work_mbid: Sequence[object] = ()
    work: Sequence[object] = ()
    movement: Sequence[object] = ()
    movement_total: Sequence[object] = ()
    movement_name: Sequence[object] = ()


def _canonical(fields: _Fields) -> TrackTags:
    problems: list[str] = []
    disc = _parse_number(fields.disc, "disc number", problems)
    track = _parse_number(fields.track, "track number", problems)
    movement = _parse_number(fields.movement, "movement number", problems)
    performers, credited_ensembles = _split_credits(_texts(fields.performer))
    return TrackTags(
        album_title=_single(fields.album, "album", problems),
        album_artists=_texts(fields.album_artist),
        album_mbid=_single(fields.album_mbid, "MusicBrainz album id", problems),
        release_date=_single(fields.date, "date", problems),
        disc_number=disc.value,
        disc_total=_total(disc.total, fields.disc_total, "disc total", problems),
        track_number=track.value,
        track_total=_total(track.total, fields.track_total, "track total", problems),
        title=_single(fields.title, "title", problems),
        artists=_texts(fields.artist),
        composers=_texts(fields.composer),
        performers=tuple(dict.fromkeys(performers)),
        conductors=_texts(fields.conductor),
        ensembles=_unique([*_texts(fields.ensemble), *credited_ensembles]),
        work_mbid=_single(fields.work_mbid, "MusicBrainz work id", problems),
        work_title=_single(fields.work, "work", problems),
        movement_number=movement.value,
        movement_total=_total(movement.total, fields.movement_total, "movement total", problems),
        movement_name=_single(fields.movement_name, "movement name", problems),
        problems=tuple(problems),
    )


# --- FLAC: Vorbis comments ---------------------------------------------------------


def _objects(value: object) -> list[object]:
    """Items of an untyped mutagen container (a non-iterable becomes empty)."""
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        return []
    return list(cast(Iterable[object], value))


def _pair(value: object) -> tuple[object, object] | None:
    if not isinstance(value, (tuple, list)):
        return None
    items = _objects(cast(object, value))
    return (items[0], items[1]) if len(items) == 2 else None


def _call(container: object, method: str) -> list[object]:
    bound: object = getattr(container, method, None)
    if not callable(bound):
        return []
    return _objects(cast(Callable[[], object], bound)())


def _vorbis(tags: object) -> _Fields:
    values: dict[str, list[object]] = {}
    for item in _objects(tags):
        pair = _pair(item)
        if pair is not None and isinstance(pair[0], str):
            values.setdefault(pair[0].upper(), []).append(pair[1])

    def get(*names: str) -> list[object]:
        return [value for name in names for value in values.get(name, [])]

    return _Fields(
        album=get("ALBUM"),
        album_artist=get("ALBUMARTIST", "ALBUM ARTIST"),
        album_mbid=get("MUSICBRAINZ_ALBUMID"),
        date=get("DATE", "ORIGINALDATE")[:1],
        disc=get("DISCNUMBER"),
        disc_total=get("DISCTOTAL", "TOTALDISCS"),
        track=get("TRACKNUMBER"),
        track_total=get("TRACKTOTAL", "TOTALTRACKS"),
        title=get("TITLE"),
        artist=get("ARTIST"),
        composer=get("COMPOSER"),
        performer=get("PERFORMER"),
        conductor=get("CONDUCTOR"),
        ensemble=get("ENSEMBLE", "ORCHESTRA"),
        work_mbid=get("MUSICBRAINZ_WORKID"),
        work=get("WORK"),
        movement=get("MOVEMENT", "MOVEMENTNUMBER"),
        movement_total=get("MOVEMENTTOTAL"),
        movement_name=get("MOVEMENTNAME"),
    )


# --- MP3: ID3v2 ----------------------------------------------------------------------


def _id3(tags: object) -> _Fields:
    frames: dict[str, list[object]] = {}
    user: dict[str, list[object]] = {}
    musicians: list[object] = []
    for item in _call(tags, "values"):
        frame_id = type(item).__name__
        if frame_id == "TMCL":
            for entry in _objects(getattr(item, "people", ())):
                pair = _pair(entry)
                if pair is not None:
                    role, name = pair
                    musicians.append(f"{clean(name)} ({clean(role)})" if clean(role) else name)
            continue
        items = _objects(getattr(item, "text", None))
        if frame_id == "TXXX":
            desc: object = getattr(item, "desc", "")
            if isinstance(desc, str):
                user.setdefault(desc.casefold(), []).extend(items)
        else:
            frames.setdefault(frame_id, []).extend(items)

    def frame(name: str) -> list[object]:
        return frames.get(name, [])

    def txxx(*names: str) -> list[object]:
        return [value for name in names for value in user.get(name.casefold(), [])]

    return _Fields(
        album=frame("TALB"),
        album_artist=frame("TPE2"),
        album_mbid=txxx("MusicBrainz Album Id"),
        date=[*frame("TDRC"), *frame("TYER")][:1],
        disc=frame("TPOS"),
        disc_total=txxx("DISCTOTAL", "TOTALDISCS"),
        track=frame("TRCK"),
        track_total=txxx("TRACKTOTAL", "TOTALTRACKS"),
        title=frame("TIT2"),
        artist=frame("TPE1"),
        composer=frame("TCOM"),
        performer=[*musicians, *txxx("PERFORMER")],
        conductor=frame("TPE3"),
        ensemble=txxx("ENSEMBLE", "ORCHESTRA"),
        work_mbid=txxx("MusicBrainz Work Id"),
        work=txxx("WORK") or frame("TIT1"),
        movement=frame("MVIN"),
        movement_total=txxx("MOVEMENTTOTAL"),
        movement_name=frame("MVNM"),
    )


# --- M4A: MP4 atoms -------------------------------------------------------------------

_FREEFORM = "----:com.apple.iTunes:"


def _mp4(tags: object) -> _Fields:
    atoms: dict[str, list[object]] = {}
    freeform: dict[str, list[object]] = {}
    for item in _call(tags, "items"):
        pair = _pair(item)
        if pair is None:
            continue
        key, value = pair
        if not isinstance(key, str):
            continue
        listed = _objects(cast(object, value)) if isinstance(value, list) else [value]
        if key.startswith(_FREEFORM):
            freeform.setdefault(key.removeprefix(_FREEFORM).casefold(), []).extend(listed)
        else:
            atoms[key] = listed

    def atom(name: str) -> list[object]:
        return atoms.get(name, [])

    def free(*names: str) -> list[object]:
        return [value for name in names for value in freeform.get(name.casefold(), [])]

    track_number, track_total = _number_pairs(atom("trkn"))
    disc_number, disc_total = _number_pairs(atom("disk"))
    return _Fields(
        album=atom("\xa9alb"),
        album_artist=atom("aART"),
        album_mbid=free("MusicBrainz Album Id"),
        date=atom("\xa9day")[:1],
        disc=disc_number,
        disc_total=disc_total,
        track=track_number,
        track_total=track_total,
        title=atom("\xa9nam"),
        artist=atom("\xa9ART"),
        composer=atom("\xa9wrt"),
        performer=free("PERFORMER"),
        conductor=free("CONDUCTOR"),
        ensemble=free("ENSEMBLE", "ORCHESTRA"),
        work_mbid=free("MusicBrainz Work Id"),
        work=atom("\xa9wrk"),
        movement=atom("\xa9mvi"),
        movement_total=atom("\xa9mvc"),
        movement_name=atom("\xa9mvn"),
    )


def _number_pairs(values: list[object]) -> tuple[list[object], list[object]]:
    """``trkn``/``disk`` hold ``(number, total)``; 0 means absent."""
    numbers: list[object] = []
    totals: list[object] = []
    for value in values:
        pair = _pair(value)
        if pair is None:
            continue
        number, total = pair
        if isinstance(number, int) and number:
            numbers.append(number)
        if isinstance(total, int) and total:
            totals.append(total)
    return numbers, totals


def map_tags(codec: Codec, tags: object) -> TrackTags:
    """Map a mutagen tag container of ``codec``'s container format to ``TrackTags``."""
    if tags is None:
        return TrackTags()
    match codec:
        case Codec.FLAC:
            return _canonical(_vorbis(tags))
        case Codec.MP3:
            return _canonical(_id3(tags))
        case Codec.AAC:
            return _canonical(_mp4(tags))
