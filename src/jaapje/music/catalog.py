"""Stored-CD catalog: immutable versions scanned from a private music root.

A scan walks the configured root through ``O_NOFOLLOW`` directory descriptors
(symlinks are refused, never followed), maps embedded tags (``tags.py``),
groups tracks into albums and explicitly tagged work recordings, and returns
one immutable ``Catalog``. ``MusicLibrary`` publishes each completed scan as a
whole; a failed scan leaves the previous version published.

Identities (documented in ``docs/music-library.md``):

* ``TrackId`` = hash of the root-relative path and the audio fingerprint, so a
  retag keeps it, while replacing the audio (or moving the file) yields a new
  identity and the old one disappears instead of rebinding.
* The audio fingerprint hashes the codec, the audio payload length and the
  first and last ``FINGERPRINT_SPAN`` bytes of the audio payload, located by
  parsing the container so tag blocks are excluded.
* ``AlbumId``/``RecordingId``/``WorkId`` are hashes of tag-derived grouping
  keys; they name groupings, while plans and recency use ``TrackId``.
"""

import hashlib
import os
import re
import stat
import threading
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import BinaryIO, NewType

from mutagen.flac import FLAC
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4

from jaapje.music.tags import Codec, TrackTags, map_tags

TrackId = NewType("TrackId", str)
AlbumId = NewType("AlbumId", str)
RecordingId = NewType("RecordingId", str)
WorkId = NewType("WorkId", str)

FINGERPRINT_SPAN = 64 * 1024
MAX_DEPTH = 16

SUPPORTED_EXTENSIONS: Mapping[str, Codec] = MappingProxyType(
    {".flac": Codec.FLAC, ".mp3": Codec.MP3, ".m4a": Codec.AAC}
)
UNSUPPORTED_AUDIO_EXTENSIONS = frozenset(
    {
        ".aac",
        ".aif",
        ".aiff",
        ".alac",
        ".ape",
        ".dsf",
        ".m4b",
        ".mp4",
        ".oga",
        ".ogg",
        ".opus",
        ".wav",
        ".wma",
        ".wv",
    }
)

_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
_DISC_DIRECTORY = re.compile(r"^(cd|disc|disk|schijf)[\s._-]*\d{1,3}$", re.IGNORECASE)

type StatKey = tuple[int, int, int, int]


class Completeness(StrEnum):
    COMPLETE = "complete"
    """Declared totals are present and every declared position is published."""
    INCOMPLETE = "incomplete"
    """A declared position is missing, or a known track could not be published."""
    UNKNOWN = "unknown"
    """No contradiction, but totals are absent: nothing proves completeness."""


class DiagnosticCode(StrEnum):
    UNREADABLE = "unreadable"
    UNSUPPORTED_FORMAT = "unsupported_format"
    UNSUPPORTED_CODEC = "unsupported_codec"
    SYMLINK_REFUSED = "symlink_refused"
    NOT_REGULAR_FILE = "not_regular_file"
    TOO_DEEP = "too_deep"
    DUPLICATE_POSITION = "duplicate_position"
    DUPLICATE_MOVEMENT = "duplicate_movement"
    UNNUMBERED_TRACK = "unnumbered_track"
    INCONSISTENT_TOTAL = "inconsistent_total"
    TAG_PROBLEM = "tag_problem"


@dataclass(frozen=True, slots=True)
class Diagnostic:
    """Administrator-facing scan finding. ``excluded``: the file is not published."""

    code: DiagnosticCode
    path: str | None
    message: str
    excluded: bool


@dataclass(frozen=True, slots=True, order=True)
class Position:
    disc: int
    number: int


@dataclass(frozen=True, slots=True)
class Track:
    id: TrackId
    relpath: str
    """Root-relative path; internal to the music package, never given to the model."""
    codec: Codec
    duration_seconds: float
    sample_rate: int
    channels: int
    fingerprint: str
    tags: TrackTags
    album_id: AlbumId
    position: Position | None
    """Disc/track position in the album; None for an unnumbered track."""
    recording_id: RecordingId | None
    """The work recording this track is a movement of, if explicitly grouped."""
    stat_key: StatKey = field(repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class Album:
    id: AlbumId
    title: str | None
    artists: tuple[str, ...]
    release_date: str | None
    track_ids: tuple[TrackId, ...]
    """Published numbered tracks in disc/track order."""
    unordered_track_ids: tuple[TrackId, ...]
    """Published tracks without a usable track number (playable alone only)."""
    disc_total: int | None
    completeness: Completeness
    missing_discs: tuple[int, ...]
    missing_positions: tuple[Position, ...]
    excluded_positions: tuple[Position, ...]
    """Positions whose files were excluded as ambiguous (duplicate numbering)."""


@dataclass(frozen=True, slots=True)
class Recording:
    """One performance of a work on one album, grouped by explicit work tags."""

    id: RecordingId
    work_id: WorkId
    album_id: AlbumId
    title: str | None
    composers: tuple[str, ...]
    conductors: tuple[str, ...]
    ensembles: tuple[str, ...]
    performers: tuple[str, ...]
    track_ids: tuple[TrackId, ...]
    """Movements in movement order (possibly across discs)."""
    movement_total: int | None
    completeness: Completeness
    missing_movements: tuple[int, ...]
    excluded_movements: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class Work:
    """A composition explicitly tagged as a work; its recordings may span albums."""

    id: WorkId
    title: str | None
    composers: tuple[str, ...]
    recording_ids: tuple[RecordingId, ...]


class SourceUnavailableError(Exception):
    """A cataloged track's file is gone, unsafe or no longer the same audio."""


class MusicRootError(Exception):
    """The configured music root cannot be scanned; nothing was published."""


@dataclass(frozen=True, slots=True, eq=False, weakref_slot=True)
class Catalog:
    version: int
    root: Path
    tracks: Mapping[TrackId, Track]
    albums: Mapping[AlbumId, Album]
    recordings: Mapping[RecordingId, Recording]
    works: Mapping[WorkId, Work]
    diagnostics: tuple[Diagnostic, ...]

    def open_track(self, track_id: TrackId) -> BinaryIO:
        """Open the track's file for decoding, refusing symlinks and changed audio.

        Raises ``SourceUnavailableError`` when the identity is unknown to this
        version, the file disappeared or is unsafe, or its audio fingerprint no
        longer matches (the player must pause/explain, never remap).
        """
        track = self.tracks.get(track_id)
        if track is None:
            raise SourceUnavailableError("track is not in this catalog version")
        try:
            handle = _open_relative(self.root, track.relpath)
        except OSError as exc:
            raise SourceUnavailableError(f"file unavailable: {exc.strerror}") from exc
        try:
            if audio_fingerprint(handle, track.codec) != track.fingerprint:
                raise SourceUnavailableError("file audio changed since the scan")
            handle.seek(0)
        except (OSError, ValueError) as exc:
            handle.close()
            raise SourceUnavailableError(f"file unreadable: {exc}") from exc
        except BaseException:
            handle.close()
            raise
        return handle


# --- fingerprint ----------------------------------------------------------------------


def audio_fingerprint(handle: BinaryIO, codec: Codec) -> str:
    """Tag-independent fingerprint of the audio payload (see module docs)."""
    size = os.fstat(handle.fileno()).st_size
    ranges = _payload_ranges(handle, codec, size)
    length = sum(end - start for start, end in ranges)
    if length <= 0:
        raise ValueError("no audio payload")
    digest = hashlib.sha256(f"jaapje-music-v1\0{codec}\0{length}\0".encode())
    digest.update(_read_span(handle, ranges, 0, min(FINGERPRINT_SPAN, length)))
    digest.update(
        _read_span(handle, ranges, max(FINGERPRINT_SPAN, length - FINGERPRINT_SPAN), length)
    )
    return digest.hexdigest()[:32]


def _read_span(handle: BinaryIO, ranges: list[tuple[int, int]], start: int, end: int) -> bytes:
    """Bytes ``start:end`` of the concatenated payload ranges."""
    out = bytearray()
    offset = 0
    for range_start, range_end in ranges:
        length = range_end - range_start
        lo, hi = max(start, offset), min(end, offset + length)
        if lo < hi:
            handle.seek(range_start + lo - offset)
            chunk = handle.read(hi - lo)
            if len(chunk) != hi - lo:
                raise ValueError("truncated audio payload")
            out += chunk
        offset += length
    return bytes(out)


def _id3v2_end(handle: BinaryIO) -> int:
    handle.seek(0)
    header = handle.read(10)
    if len(header) == 10 and header[:3] == b"ID3":
        size = (header[6] << 21) | (header[7] << 14) | (header[8] << 7) | header[9]
        return 10 + size + (10 if header[5] & 0x10 else 0)
    return 0


def _payload_ranges(handle: BinaryIO, codec: Codec, size: int) -> list[tuple[int, int]]:
    match codec:
        case Codec.FLAC:
            return [(_flac_audio_start(handle), _trailing_tags_start(handle, size))]
        case Codec.MP3:
            return [(_id3v2_end(handle), _trailing_tags_start(handle, size))]
        case Codec.AAC:
            return _mdat_ranges(handle, size)


def _flac_audio_start(handle: BinaryIO) -> int:
    offset = _id3v2_end(handle)
    handle.seek(offset)
    if handle.read(4) != b"fLaC":
        raise ValueError("missing FLAC stream marker")
    offset += 4
    while True:
        handle.seek(offset)
        header = handle.read(4)
        if len(header) != 4:
            raise ValueError("truncated FLAC metadata")
        offset += 4 + int.from_bytes(header[1:4])
        if header[0] & 0x80:
            return offset


def _trailing_tags_start(handle: BinaryIO, size: int) -> int:
    """End of audio before a trailing ID3v1 and/or APEv2 tag."""
    end = size
    if end >= 128:
        handle.seek(end - 128)
        if handle.read(3) == b"TAG":
            end -= 128
    if end >= 32:
        handle.seek(end - 32)
        footer = handle.read(32)
        if footer[:8] == b"APETAGEX":
            tag_size = int.from_bytes(footer[12:16], "little")
            has_header = bool(int.from_bytes(footer[20:24], "little") & 0x80000000)
            end -= tag_size + (32 if has_header else 0)
    return end


def _mdat_ranges(handle: BinaryIO, size: int) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    offset = 0
    while offset + 8 <= size:
        handle.seek(offset)
        header = handle.read(8)
        box_size = int.from_bytes(header[:4])
        header_size = 8
        if box_size == 1:
            box_size = int.from_bytes(handle.read(8))
            header_size = 16
        elif box_size == 0:
            box_size = size - offset
        if box_size < header_size or offset + box_size > size:
            raise ValueError("malformed MP4 box")
        if header[4:8] == b"mdat":
            ranges.append((offset + header_size, offset + box_size))
        offset += box_size
    return ranges


# --- traversal ------------------------------------------------------------------------


def _open_relative(root: Path, relpath: str) -> BinaryIO:
    parts = relpath.split("/")
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in parts[:-1]:
            child = os.open(part, _DIRECTORY_FLAGS, dir_fd=directory)
            os.close(directory)
            directory = child
        descriptor = os.open(parts[-1], _FILE_FLAGS, dir_fd=directory)
    finally:
        os.close(directory)
    handle = os.fdopen(descriptor, "rb")
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        handle.close()
        raise SourceUnavailableError("not a regular file")
    return handle


@dataclass(frozen=True, slots=True)
class _Scanned:
    relpath: str
    codec: Codec
    duration: float
    sample_rate: int
    channels: int
    fingerprint: str
    tags: TrackTags
    stat_key: StatKey

    @property
    def id(self) -> TrackId:
        return TrackId("trk_" + _digest(self.relpath, self.fingerprint))


@dataclass(slots=True)
class _Scan:
    cache: Mapping[tuple[str, StatKey], str]
    scanned: list[_Scanned] = field(default_factory=lambda: [])
    diagnostics: list[Diagnostic] = field(default_factory=lambda: [])

    def refuse(self, code: DiagnosticCode, path: str, message: str) -> None:
        self.diagnostics.append(Diagnostic(code, path, message, True))


def _walk(directory: int, prefix: str, depth: int, scan: _Scan) -> None:
    with os.scandir(directory) as entries:
        listing = sorted(entries, key=lambda entry: entry.name)
    for entry in listing:
        name = entry.name
        relpath = f"{prefix}{name}"
        if name.startswith("."):
            continue
        if entry.is_symlink():
            scan.refuse(
                DiagnosticCode.SYMLINK_REFUSED,
                relpath,
                "Symbolic links are never followed; replace the link with the real file or folder.",
            )
        elif entry.is_dir(follow_symlinks=False):
            if depth >= MAX_DEPTH:
                scan.refuse(
                    DiagnosticCode.TOO_DEEP,
                    relpath,
                    f"Folders deeper than {MAX_DEPTH} levels are not scanned; flatten the library.",
                )
                continue
            try:
                child = os.open(name, _DIRECTORY_FLAGS, dir_fd=directory)
            except OSError as exc:
                scan.refuse(
                    DiagnosticCode.UNREADABLE,
                    relpath,
                    f"Folder cannot be opened ({exc.strerror}); check its permissions.",
                )
                continue
            try:
                _walk(child, relpath + "/", depth + 1, scan)
            finally:
                os.close(child)
        else:
            extension = os.path.splitext(name)[1].casefold()
            if extension in SUPPORTED_EXTENSIONS:
                _read_file(directory, name, relpath, SUPPORTED_EXTENSIONS[extension], scan)
            elif extension in UNSUPPORTED_AUDIO_EXTENSIONS:
                scan.refuse(
                    DiagnosticCode.UNSUPPORTED_FORMAT,
                    relpath,
                    "Only tagged FLAC, MP3 and M4A (AAC) files are imported; convert this file.",
                )


def _read_file(directory: int, name: str, relpath: str, codec: Codec, scan: _Scan) -> None:
    try:
        descriptor = os.open(name, _FILE_FLAGS, dir_fd=directory)
    except OSError as exc:
        scan.refuse(
            DiagnosticCode.UNREADABLE,
            relpath,
            f"File cannot be opened ({exc.strerror}); check its permissions.",
        )
        return
    with os.fdopen(descriptor, "rb") as handle:
        status = os.fstat(descriptor)
        if not stat.S_ISREG(status.st_mode):
            scan.refuse(DiagnosticCode.NOT_REGULAR_FILE, relpath, "Not a regular file; remove it.")
            return
        stat_key = (status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns)
        try:
            parsed = _parse(handle, codec)
        except Exception as exc:  # untrusted file: any parser failure means unreadable
            scan.refuse(
                DiagnosticCode.UNREADABLE,
                relpath,
                f"Not a readable {codec.value.upper()} file ({type(exc).__name__}); "
                "re-rip or replace it.",
            )
            return
        if isinstance(parsed, tuple):
            code, message = parsed
            scan.refuse(code, relpath, message)
            return
        fingerprint = scan.cache.get((relpath, stat_key))
        if fingerprint is None:
            try:
                fingerprint = audio_fingerprint(handle, codec)
            except (OSError, ValueError) as exc:
                scan.refuse(
                    DiagnosticCode.UNREADABLE,
                    relpath,
                    f"Audio data cannot be located ({exc}); re-rip or replace the file.",
                )
                return
    scan.scanned.append(
        _Scanned(
            relpath,
            codec,
            parsed.duration,
            parsed.sample_rate,
            parsed.channels,
            fingerprint,
            parsed.tags,
            stat_key,
        )
    )


@dataclass(frozen=True, slots=True)
class _Parsed:
    tags: TrackTags
    duration: float
    sample_rate: int
    channels: int


def _parse(handle: BinaryIO, codec: Codec) -> _Parsed | tuple[DiagnosticCode, str]:
    handle.seek(0)
    loaders: dict[Codec, Callable[[BinaryIO], object]] = {
        Codec.FLAC: FLAC,
        Codec.MP3: MP3,
        Codec.AAC: MP4,
    }
    audio = loaders[codec](handle)
    info = getattr(audio, "info", None)
    duration: object = getattr(info, "length", 0)
    sample_rate: object = getattr(info, "sample_rate", 0)
    channels: object = getattr(info, "channels", 0)
    if codec is Codec.AAC:
        codec_name: object = getattr(info, "codec", "")
        if not (isinstance(codec_name, str) and codec_name.startswith("mp4a.40")):
            return (
                DiagnosticCode.UNSUPPORTED_CODEC,
                f"M4A contains {codec_name!r}, not AAC; only AAC M4A files are imported.",
            )
    if not (isinstance(duration, (int, float)) and duration > 0):
        return DiagnosticCode.UNREADABLE, "File contains no audio; re-rip or replace it."
    return _Parsed(
        map_tags(codec, getattr(audio, "tags", None)),
        float(duration),
        sample_rate if isinstance(sample_rate, int) else 0,
        channels if isinstance(channels, int) else 0,
    )


# --- grouping -------------------------------------------------------------------------


def fold(text: str | None) -> str:
    """Accent/case-insensitive comparison key for grouping identities."""
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(char for char in decomposed if not unicodedata.combining(char))
    return " ".join(stripped.casefold().split())


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:20]


def _union(groups: Iterable[Iterable[str]]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(value for group in groups for value in group))


def _release_directory(relpath: str) -> str:
    parent = relpath.rpartition("/")[0]
    head, _, last = parent.rpartition("/")
    return head if _DISC_DIRECTORY.match(last) else parent


def _album_key(item: _Scanned) -> tuple[str, ...]:
    tags = item.tags
    if tags.album_mbid:
        return ("mbid", fold(tags.album_mbid))
    artists = "\x1e".join(sorted(fold(artist) for artist in tags.album_artists))
    return ("tags", artists, fold(tags.album_title), _release_directory(item.relpath))


def _work_key(tags: TrackTags) -> tuple[str, ...]:
    if tags.work_mbid:
        return ("mbid", fold(tags.work_mbid))
    composers = "\x1e".join(sorted(fold(name) for name in tags.composers))
    return ("tags", composers, fold(tags.work_title))


def _credit_key(tags: TrackTags) -> tuple[str, ...]:
    conductors = sorted(fold(name) for name in tags.conductors)
    ensembles = sorted(fold(name) for name in tags.ensembles)
    performers: list[str] = []
    if not conductors and not ensembles:
        performers = sorted(fold(name) for name in tags.performer_names)
    return ("c", *conductors, "e", *ensembles, "p", *performers)


class _Grouper:
    def __init__(self, diagnostics: list[Diagnostic]) -> None:
        self.diagnostics = diagnostics

    def warn(self, code: DiagnosticCode, path: str | None, message: str) -> None:
        self.diagnostics.append(Diagnostic(code, path, message, False))

    def consistent(self, values: Iterable[int | None], what: str, path: str) -> int | None:
        declared = {value for value in values if value is not None}
        if len(declared) > 1:
            self.warn(
                DiagnosticCode.INCONSISTENT_TOTAL,
                path,
                f"{what} disagrees between files ({', '.join(map(str, sorted(declared)))}); "
                "completeness cannot be judged until the tags agree.",
            )
            return None
        return next(iter(declared), None)

    def album(self, album_id: AlbumId, members: list[_Scanned]) -> tuple[Album, list[_Scanned]]:
        """The album and its published members (ambiguous positions excluded)."""
        by_position: dict[Position, list[_Scanned]] = {}
        unordered: list[_Scanned] = []
        for item in members:
            for problem in item.tags.problems:
                self.warn(DiagnosticCode.TAG_PROBLEM, item.relpath, f"{problem}; fix the tag.")
            if item.tags.track_number is None:
                unordered.append(item)
                self.warn(
                    DiagnosticCode.UNNUMBERED_TRACK,
                    item.relpath,
                    "No usable track number: playable on its own but not in album order; "
                    "add a track number.",
                )
            else:
                position = Position(item.tags.disc_number or 1, item.tags.track_number)
                by_position.setdefault(position, []).append(item)
        ordered: list[tuple[Position, _Scanned]] = []
        excluded: list[Position] = []
        for position, items in sorted(by_position.items()):
            if len(items) == 1:
                ordered.append((position, items[0]))
                continue
            excluded.append(position)
            paths = ", ".join(item.relpath for item in items)
            for item in items:
                self.diagnostics.append(
                    Diagnostic(
                        DiagnosticCode.DUPLICATE_POSITION,
                        item.relpath,
                        f"Disc {position.disc} track {position.number} is claimed by several files "
                        f"({paths}); none is published until the numbering is unique (or the "
                        "releases get distinct MusicBrainz album ids or album tags).",
                        True,
                    )
                )
        anchor = members[0].relpath
        lead = ordered[0][1] if ordered else (unordered[0] if unordered else members[0])
        disc_total = self.consistent((m.tags.disc_total for m in members), "Disc total", anchor)
        discs = {p.disc for p, _ in ordered} | {p.disc for p in excluded}
        discs |= {m.tags.disc_number or 1 for m in unordered}
        if disc_total is not None and max(discs, default=0) > disc_total:
            self.warn(
                DiagnosticCode.INCONSISTENT_TOTAL,
                anchor,
                f"A disc number exceeds the declared disc total {disc_total}; fix the disc total.",
            )
            disc_total = None
        occupied = {p for p, _ in ordered} | set(excluded)
        missing: list[Position] = []
        totals_known = disc_total is not None
        for disc in sorted(discs | set(range(1, (disc_total or 0) + 1))):
            disc_members = [m for m in members if (m.tags.disc_number or 1) == disc]
            total = self.consistent(
                (m.tags.track_total for m in disc_members), f"Track total of disc {disc}", anchor
            )
            numbers = {p.number for p in occupied if p.disc == disc}
            if total is not None and max(numbers, default=0) > total:
                self.warn(
                    DiagnosticCode.INCONSISTENT_TOTAL,
                    anchor,
                    f"A track number on disc {disc} exceeds its declared total {total}; "
                    "fix the track total.",
                )
                total = None
            if total is None:
                totals_known = False
                continue
            missing += [Position(disc, n) for n in range(1, total + 1) if n not in numbers]
        missing_discs = tuple(d for d in range(1, (disc_total or 0) + 1) if d not in discs)
        if missing_discs or missing or excluded or unordered:
            completeness = Completeness.INCOMPLETE
        elif totals_known:
            completeness = Completeness.COMPLETE
        else:
            completeness = Completeness.UNKNOWN
        album = Album(
            album_id,
            lead.tags.album_title,
            _union([lead.tags.album_artists, *(m.tags.album_artists for m in members)]),
            lead.tags.release_date,
            tuple(item.id for _, item in ordered),
            tuple(item.id for item in unordered),
            disc_total,
            completeness,
            missing_discs,
            tuple(missing),
            tuple(excluded),
        )
        return album, [item for _, item in ordered] + unordered

    def recording(
        self,
        recording_id: RecordingId,
        work_id: WorkId,
        album_id: AlbumId,
        members: list[_Scanned],
    ) -> Recording:
        by_movement: dict[int, list[_Scanned]] = {}
        for item in members:
            by_movement.setdefault(item.tags.movement_number or 0, []).append(item)
        ordered: list[_Scanned] = []
        excluded: list[int] = []
        for movement, items in sorted(by_movement.items()):
            if len(items) == 1:
                ordered.append(items[0])
                continue
            excluded.append(movement)
            paths = ", ".join(item.relpath for item in items)
            for item in items:
                self.warn(
                    DiagnosticCode.DUPLICATE_MOVEMENT,
                    item.relpath,
                    f"Movement {movement} of work {item.tags.work_title!r} is claimed by several "
                    f"files ({paths}); they stay playable as album tracks but not as part of "
                    "the work until movement numbers or performer credits are distinct.",
                )
        anchor = members[0].relpath
        total = self.consistent((m.tags.movement_total for m in members), "Movement total", anchor)
        if total is not None and max(by_movement) > total:
            self.warn(
                DiagnosticCode.INCONSISTENT_TOTAL,
                anchor,
                f"A movement number exceeds the declared movement total {total}; fix it.",
            )
            total = None
        missing = tuple(n for n in range(1, (total or 0) + 1) if n not in by_movement)
        if missing or excluded:
            completeness = Completeness.INCOMPLETE
        elif total is not None:
            completeness = Completeness.COMPLETE
        else:
            completeness = Completeness.UNKNOWN
        lead = ordered[0] if ordered else members[0]
        tags = [m.tags for m in members]
        return Recording(
            recording_id,
            work_id,
            album_id,
            lead.tags.work_title,
            _union(t.composers for t in tags),
            _union(t.conductors for t in tags),
            _union(t.ensembles for t in tags),
            _union(t.performer_names for t in tags),
            tuple(item.id for item in ordered),
            total,
            completeness,
            missing,
            tuple(excluded),
        )


type _RecordingKey = tuple[AlbumId, tuple[str, ...], tuple[str, ...]]


def _group(
    scanned: list[_Scanned], version: int, root: Path, diagnostics: list[Diagnostic]
) -> Catalog:
    grouper = _Grouper(diagnostics)
    by_album: dict[tuple[str, ...], list[_Scanned]] = {}
    for item in scanned:
        by_album.setdefault(_album_key(item), []).append(item)

    albums: dict[AlbumId, Album] = {}
    placed: dict[TrackId, tuple[_Scanned, AlbumId, Position | None]] = {}
    work_members: dict[_RecordingKey, list[_Scanned]] = {}
    for key, members in sorted(by_album.items()):
        album_id = AlbumId("alb_" + _digest(*key))
        album, published = grouper.album(album_id, members)
        albums[album_id] = album
        for item in published:
            tags = item.tags
            position = None
            if tags.track_number is not None:
                position = Position(tags.disc_number or 1, tags.track_number)
            placed[item.id] = (item, album_id, position)
            if (tags.work_title or tags.work_mbid) and tags.movement_number is not None:
                work_members.setdefault((album_id, _work_key(tags), _credit_key(tags)), []).append(
                    item
                )

    recordings: dict[RecordingId, Recording] = {}
    membership: dict[TrackId, RecordingId] = {}
    by_work: dict[tuple[str, ...], list[Recording]] = {}
    for (album_id, work_key, credit_key), members in sorted(work_members.items()):
        recording_id = RecordingId("rec_" + _digest(album_id, *work_key, "\x1d", *credit_key))
        work_id = WorkId("wrk_" + _digest(*work_key))
        recording = grouper.recording(recording_id, work_id, album_id, members)
        recordings[recording_id] = recording
        by_work.setdefault(work_key, []).append(recording)
        membership.update({track_id: recording_id for track_id in recording.track_ids})

    works: dict[WorkId, Work] = {}
    for members in by_work.values():
        work_id = members[0].work_id
        works[work_id] = Work(
            work_id,
            next((m.title for m in members if m.title), None),
            _union(m.composers for m in members),
            tuple(m.id for m in members),
        )

    tracks: dict[TrackId, Track] = {}
    for track_id, (item, album_id, position) in placed.items():
        tracks[track_id] = Track(
            track_id,
            item.relpath,
            item.codec,
            item.duration,
            item.sample_rate,
            item.channels,
            item.fingerprint,
            item.tags,
            album_id,
            position,
            membership.get(track_id),
            item.stat_key,
        )
    return Catalog(
        version,
        root,
        MappingProxyType(tracks),
        MappingProxyType(albums),
        MappingProxyType(recordings),
        MappingProxyType(works),
        tuple(diagnostics),
    )


# --- scan & publication ---------------------------------------------------------------


def scan_library(root: Path, *, version: int = 1, previous: Catalog | None = None) -> Catalog:
    """Scan ``root`` into a new immutable catalog version.

    ``previous`` lets unchanged files (same path, device, inode, size and mtime)
    reuse their audio fingerprint instead of rereading it. Raises
    ``MusicRootError`` when the root itself cannot be opened or listed.
    """
    try:
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError as exc:
        raise MusicRootError(f"music root {root} cannot be opened: {exc.strerror}") from exc
    cache: dict[tuple[str, StatKey], str] = {}
    if previous is not None and previous.root == root:
        cache = {(t.relpath, t.stat_key): t.fingerprint for t in previous.tracks.values()}
    scan = _Scan(cache)
    try:
        _walk(root_fd, "", 0, scan)
    except OSError as exc:
        raise MusicRootError(f"music root {root} cannot be scanned: {exc.strerror}") from exc
    finally:
        os.close(root_fd)
    return _group(scan.scanned, version, root, scan.diagnostics)


class MusicLibrary:
    """Owner of the published catalog version for one configured music root.

    ``rescan()`` (startup and explicit administrator rescan) scans fully, then
    swaps the published reference in one step, so readers see either the old
    or the new coherent version. Scans are serialized; a failed scan raises
    ``MusicRootError`` and keeps the previous version published.
    """

    def __init__(self, root: Path) -> None:
        self._root = root
        self._scan_lock = threading.Lock()
        self._catalog: Catalog | None = None

    @property
    def root(self) -> Path:
        return self._root

    @property
    def catalog(self) -> Catalog | None:
        """The published version, or None before the first successful scan."""
        return self._catalog

    def rescan(self) -> Catalog:
        with self._scan_lock:
            previous = self._catalog
            version = 1 if previous is None else previous.version + 1
            catalog = scan_library(self._root, version=version, previous=previous)
            self._catalog = catalog
            return catalog
