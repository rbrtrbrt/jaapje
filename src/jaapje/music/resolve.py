"""Pure, deterministic resolution of Dutch music requests against one catalog.

The conversation layer turns phrasing into a ``PlayRequest`` (spoken words,
optional scope/role, track numbers); this module returns a ``Resolution``:
a fully resolved ``ListeningSelection`` or a reason to ask. Nothing here does
I/O, reads clocks or mutates state; recency is passed in as a mapping.

Rules (see ``docs/music-library.md`` for the full contract):

* Words are normalized (accents, case, punctuation, Dutch number words,
  symphony/concerto/sonata spellings, stop words) and matched as whole tokens
  (two adjacent tag tokens may form one spoken compound, ``pianoconcert``).
* A *title match* covers every spoken token with the candidate's own title,
  album/work context and credits, with at least one token in its own title.
  Candidates whose whole title was spoken (*exact*) outrank partial ones.
* A query that is entirely one person's name, without an exact title match,
  is a *broad person request* and authorizes one least-recently-played pick.
* Explicit scopes constrain eligible units before recency selects a broad
  person match; an album-artist credit never widens a track/work request.
* Choice lists are ordered by label then identity, spoken in windows of
  ``WINDOW``; ordinals bind to the window and catalog version actually returned.
* Ties among equally recent candidates: never-played first, then older last
  play, then normalized label, then identity string.
"""

import difflib
import hashlib
import re
import threading
import unicodedata
import weakref
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum

from jaapje.music.catalog import (
    Album,
    AlbumId,
    Catalog,
    Completeness,
    Position,
    Recording,
    RecordingId,
    Track,
    TrackId,
)

WINDOW = 3
NEAR_THRESHOLD = 0.75
_NEVER = datetime.min.replace(tzinfo=UTC)

type Recency = Mapping[TrackId, datetime]


class Scope(StrEnum):
    ANY = "any"
    ALBUM = "album"
    WORK = "work"
    TRACK = "track"


class PersonRole(StrEnum):
    COMPOSER = "composer"
    ALBUM_ARTIST = "album_artist"
    PERFORMER = "performer"
    """Anyone credited with performing: soloists/track artists, conductor, ensemble."""
    CONDUCTOR = "conductor"
    ENSEMBLE = "ensemble"


class SelectionKind(StrEnum):
    ALBUM = "album"
    ALBUM_REMAINDER = "album_remainder"
    WORK = "work"
    TRACK = "track"


class CandidateKind(StrEnum):
    ALBUM = "album"
    RECORDING = "recording"
    TRACK = "track"
    PERSON = "person"


class ChoicePurpose(StrEnum):
    MATCHES = "matches"
    """Several catalog items match a specific request; the user picks one."""
    NEAR_MATCHES = "near_matches"
    """No clear match; plausible catalog items that need consent before playing."""
    ROLES = "roles"
    """A name matches different roles leading to different music."""
    PERSONS = "persons"
    """A name matches several distinct people."""
    DISCS = "discs"
    """A bare track number exists on several discs."""
    BROWSE = "browse"
    """Read-only listing; choosing an item plays it."""


class ClarifyReason(StrEnum):
    NEED_QUERY = "need_query"
    NEED_ALBUM = "need_album"
    INVALID_ORDINAL = "invalid_ordinal"


_FIELD_ROLES = (
    PersonRole.COMPOSER,
    PersonRole.ALBUM_ARTIST,
    PersonRole.PERFORMER,
    PersonRole.CONDUCTOR,
    PersonRole.ENSEMBLE,
)
_PERFORMANCE = frozenset({PersonRole.PERFORMER, PersonRole.CONDUCTOR, PersonRole.ENSEMBLE})
_ROLE_NL: Mapping[PersonRole, str] = {
    PersonRole.COMPOSER: "componist",
    PersonRole.ALBUM_ARTIST: "albumartiest",
    PersonRole.PERFORMER: "uitvoerende",
    PersonRole.CONDUCTOR: "dirigent",
    PersonRole.ENSEMBLE: "ensemble",
}


@dataclass(frozen=True, slots=True)
class PlayRequest:
    """What the user asked to hear, as structured by the conversation layer.

    ``query``: the spoken identifying words (title and/or names), may be empty
    for a number within ``album_context``. ``track_number`` alone = "nummer N"
    (one track); with ``from_track`` = "vanaf nummer N" (album remainder).
    ``disc_number`` makes the position explicit. ``album_context`` is the
    current album (e.g. from the listening plan) for a number without a query.
    """

    query: str = ""
    scope: Scope = Scope.ANY
    role: PersonRole | None = None
    track_number: int | None = None
    disc_number: int | None = None
    from_track: bool = False
    album_context: AlbumId | None = None

    def __post_init__(self) -> None:
        if self.track_number is None and (self.from_track or self.disc_number is not None):
            raise ValueError("from_track/disc_number require track_number")
        for number in (self.track_number, self.disc_number):
            if number is not None and number < 1:
                raise ValueError("track and disc numbers start at 1")


@dataclass(frozen=True, slots=True)
class SelectionWarning:
    code: str
    """``incomplete_album`` or ``incomplete_work``."""
    message: str
    """Dutch text to speak before playback starts (no confirmation round)."""


@dataclass(frozen=True, slots=True)
class ListeningSelection:
    """A fully resolved selection, handed to the player as the new plan item."""

    kind: SelectionKind
    track_ids: tuple[TrackId, ...]
    """Ordered tracks to play; never empty."""
    album_id: AlbumId
    recording_id: RecordingId | None
    label: str
    completeness: Completeness | None
    """Album/work completeness; None for a single track."""
    warnings: tuple[SelectionWarning, ...]
    catalog_version: int


@dataclass(frozen=True, slots=True)
class Candidate:
    kind: CandidateKind
    ref: str
    """Album/recording/track id; for PERSON the folded name ('' = every matching name)."""
    label: str
    """Dutch spoken description, unique within its list."""
    roles: tuple[PersonRole, ...] = ()


@dataclass(frozen=True, slots=True)
class ChoiceList:
    """A stable candidate list and the window that was (to be) spoken."""

    purpose: ChoicePurpose
    candidates: tuple[Candidate, ...]
    offset: int
    catalog_version: int
    request: PlayRequest | None = None

    @property
    def window(self) -> tuple[Candidate, ...]:
        return self.candidates[self.offset : self.offset + WINDOW]

    @property
    def has_more(self) -> bool:
        return self.offset + WINDOW < len(self.candidates)

    @property
    def token(self) -> str:
        """Identifies this exact spoken window (list contents + offset)."""
        digest = hashlib.sha256(
            "\x1f".join(
                [self.purpose, str(self.offset), *(c.ref for c in self.candidates)]
            ).encode()
        )
        return digest.hexdigest()[:16]

    @property
    def message(self) -> str:
        return _CHOICE_MESSAGES[self.purpose]


_CHOICE_MESSAGES: Mapping[ChoicePurpose, str] = {
    ChoicePurpose.MATCHES: "Ik heb meerdere mogelijkheden gevonden. Welke wilt u?",
    ChoicePurpose.NEAR_MATCHES: "Dat vond ik niet precies. Bedoelt u een van deze?",
    ChoicePurpose.ROLES: "Die naam komt in verschillende rollen voor. Welke bedoelt u?",
    ChoicePurpose.PERSONS: "Die naam past bij meerdere personen. Welke bedoelt u?",
    ChoicePurpose.DISCS: "Dat nummer staat op meerdere schijven. Welke schijf bedoelt u?",
    ChoicePurpose.BROWSE: "Dit staat in de muziekbibliotheek.",
}


@dataclass(frozen=True, slots=True)
class Resolved:
    selection: ListeningSelection


@dataclass(frozen=True, slots=True)
class Choices:
    choices: ChoiceList


@dataclass(frozen=True, slots=True)
class Clarify:
    reason: ClarifyReason
    message: str


@dataclass(frozen=True, slots=True)
class NotFound:
    message: str


@dataclass(frozen=True, slots=True)
class Unavailable:
    message: str


@dataclass(frozen=True, slots=True)
class Exhausted:
    """'Nog meer' after the last window: the spoken list stays ``choices``."""

    choices: ChoiceList
    message: str = "Er zijn geen andere mogelijkheden meer."


type Resolution = Resolved | Choices | Clarify | NotFound | Unavailable


# --- normalization --------------------------------------------------------------------

_NUMBER_WORDS: Mapping[str, str] = {
    word: str(number)
    for number, words in enumerate(
        [
            (),
            ("eerste",),
            ("twee", "tweede"),
            ("drie", "derde"),
            ("vier", "vierde"),
            ("vijf", "vijfde"),
            ("zes", "zesde"),
            ("zeven", "zevende"),
            ("acht", "achtste"),
            ("negen", "negende"),
            ("tien", "tiende"),
            ("elf", "elfde"),
            ("twaalf", "twaalfde"),
            ("dertien", "dertiende"),
            ("veertien", "veertiende"),
            ("vijftien", "vijftiende"),
            ("zestien", "zestiende"),
            ("zeventien", "zeventiende"),
            ("achttien", "achttiende"),
            ("negentien", "negentiende"),
            ("twintig", "twintigste"),
        ]
    )
    for word in words
}
_SYNONYMS: Mapping[str, str] = {
    **dict.fromkeys(
        (
            "symphony",
            "symphonies",
            "symphonie",
            "symphonien",
            "sinfonie",
            "sinfonien",
            "sinfonia",
            "symfonie",
            "symfonieen",
            "symfonies",
        ),
        "symfonie",
    ),
    **dict.fromkeys(
        ("concerto", "concerti", "concertos", "konzert", "konzerte", "concert", "concerten"),
        "concert",
    ),
    **dict.fromkeys(("sonata", "sonatas", "sonate", "sonaten", "sonates"), "sonate"),
    **dict.fromkeys(
        (
            "quartet",
            "quartets",
            "quartett",
            "quartette",
            "quatuor",
            "quartetto",
            "kwartet",
            "kwartetten",
        ),
        "kwartet",
    ),
    **dict.fromkeys(("overture", "ouverture", "ouvertures", "overtures"), "ouverture"),
    **dict.fromkeys(("mass", "messe", "missa", "mis"), "mis"),
    "opus": "op",
}
_STOPWORDS = frozenset(
    {
        "de",
        "het",
        "een",
        "van",
        "von",
        "der",
        "den",
        "des",
        "the",
        "of",
        "and",
        "en",
        "und",
        "et",
        "in",
        "nr",
        "no",
        "nummer",
        "num",
        "n",
        "door",
    }
)
_ORDINAL_SUFFIX = re.compile(r"(\d+)(?:ste|de|e|th|st|nd|rd)\b")
_WORD = re.compile(r"[^\W\d_]+|\d+")


def normalize(text: str) -> str:
    """Accent- and case-folded text with apostrophes removed."""
    decomposed = unicodedata.normalize("NFKD", text.replace("'", "").replace("\u2019", ""))
    stripped = "".join(char for char in decomposed if not unicodedata.combining(char))
    return stripped.casefold()


def tokens(text: str | None) -> tuple[str, ...]:
    """Search tokens of ``text`` (Dutch-friendly, see module docs)."""
    if not text:
        return ()
    folded = _ORDINAL_SUFFIX.sub(r"\1", normalize(text))
    out: list[str] = []
    for word in _WORD.findall(folded):
        if word.isdigit():
            word = str(int(word))
        word = _NUMBER_WORDS.get(word, _SYNONYMS.get(word, word))
        if word not in _STOPWORDS:
            out.append(word)
    return tuple(out)


def _expanded(words: Sequence[str]) -> frozenset[str]:
    """Tokens plus adjacent-pair compounds (``piano concert`` → ``pianoconcert``)."""
    return frozenset([*words, *(a + b for a, b in zip(words, words[1:], strict=False))])


def _covered(own: Sequence[str], query: frozenset[str]) -> bool:
    """Every own-title token was spoken, alone or within a spoken compound."""
    pairs = {a + b for a, b in zip(own, own[1:], strict=False)}
    spoken_pairs = query & pairs
    for index, word in enumerate(own):
        if word in query:
            continue
        before = own[index - 1] + word if index else None
        after = word + own[index + 1] if index + 1 < len(own) else None
        if before not in spoken_pairs and after not in spoken_pairs:
            return False
    return True


# --- index ----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Item:
    kind: CandidateKind
    ref: str
    own: tuple[str, ...]
    own_set: frozenset[str]
    context: frozenset[str]
    credits: Mapping[PersonRole, frozenset[str]]
    track_ids: frozenset[TrackId]
    label: str

    def covers(self, query: frozenset[str], roles: frozenset[PersonRole]) -> bool:
        pool = self.own_set | self.context
        for role in roles:
            pool = pool | self.credits.get(role, frozenset())
        return query <= pool

    def credit_covers(self, query: frozenset[str], roles: frozenset[PersonRole]) -> bool:
        pool: frozenset[str] = frozenset()
        for role in roles:
            pool = pool | self.credits.get(role, frozenset())
        return bool(pool) and query <= pool

    def all_words(self) -> frozenset[str]:
        words = self.own_set | self.context
        for values in self.credits.values():
            words = words | values
        return words


@dataclass(frozen=True, slots=True)
class _Person:
    folded: str
    name: str
    words: frozenset[str]
    exact: tuple[str, ...]
    tracks: Mapping[PersonRole, frozenset[TrackId]]


@dataclass(slots=True)
class _Index:
    albums: list[_Item] = field(default_factory=lambda: [])
    recordings: list[_Item] = field(default_factory=lambda: [])
    tracks: list[_Item] = field(default_factory=lambda: [])
    persons: dict[str, _Person] = field(default_factory=lambda: {})
    vocabulary: frozenset[str] = frozenset()

    def items(self, scope: Scope) -> list[_Item]:
        match scope:
            case Scope.ANY:
                return [*self.albums, *self.recordings, *self.tracks]
            case Scope.ALBUM:
                return self.albums
            case Scope.WORK:
                return self.recordings
            case Scope.TRACK:
                return self.tracks


_INDEXES: weakref.WeakKeyDictionary[Catalog, _Index] = weakref.WeakKeyDictionary()
_INDEX_LOCK = threading.Lock()


def _index(catalog: Catalog) -> _Index:
    with _INDEX_LOCK:
        index = _INDEXES.get(catalog)
        if index is None:
            index = _build_index(catalog)
            _INDEXES[catalog] = index
        return index


def _words(values: Iterable[str | None]) -> frozenset[str]:
    out: set[str] = set()
    for value in values:
        out |= _expanded(tokens(value))
    return frozenset(out)


def _build_index(catalog: Catalog) -> _Index:
    index = _Index()
    person_tracks: dict[str, dict[PersonRole, set[TrackId]]] = {}
    person_names: dict[str, str] = {}

    def credit(role: PersonRole, names: Iterable[str], track_ids: Iterable[TrackId]) -> None:
        ids = list(track_ids)
        for name in names:
            folded = " ".join(tokens(name))
            if not folded:
                continue
            person_names.setdefault(folded, name)
            person_tracks.setdefault(folded, {}).setdefault(role, set()).update(ids)

    for album in catalog.albums.values():
        ids = frozenset([*album.track_ids, *album.unordered_track_ids])
        own = tokens(album.title)
        index.albums.append(
            _Item(
                CandidateKind.ALBUM,
                album.id,
                own,
                _expanded(own),
                frozenset(),
                {PersonRole.ALBUM_ARTIST: _words(album.artists)},
                ids,
                _album_label(album),
            )
        )
        credit(PersonRole.ALBUM_ARTIST, album.artists, ids)
    for recording in catalog.recordings.values():
        album = catalog.albums[recording.album_id]
        own = tokens(recording.title)
        index.recordings.append(
            _Item(
                CandidateKind.RECORDING,
                recording.id,
                own,
                _expanded(own),
                _words([album.title]),
                {
                    PersonRole.COMPOSER: _words(recording.composers),
                    PersonRole.PERFORMER: _words(recording.performers),
                    PersonRole.CONDUCTOR: _words(recording.conductors),
                    PersonRole.ENSEMBLE: _words(recording.ensembles),
                    PersonRole.ALBUM_ARTIST: _words(album.artists),
                },
                frozenset(recording.track_ids),
                _recording_label(catalog, recording),
            )
        )
    for track in catalog.tracks.values():
        tags = track.tags
        album = catalog.albums[track.album_id]
        own = tokens(tags.title) or tokens(tags.movement_name)
        index.tracks.append(
            _Item(
                CandidateKind.TRACK,
                track.id,
                own,
                _expanded(own) | _words([tags.movement_name]),
                _words([tags.work_title, album.title]),
                {
                    PersonRole.COMPOSER: _words(tags.composers),
                    PersonRole.PERFORMER: _words(tags.performer_names),
                    PersonRole.CONDUCTOR: _words(tags.conductors),
                    PersonRole.ENSEMBLE: _words(tags.ensembles),
                    PersonRole.ALBUM_ARTIST: _words(album.artists),
                },
                frozenset([track.id]),
                _track_label(catalog, track),
            )
        )
        credit(PersonRole.COMPOSER, tags.composers, [track.id])
        credit(PersonRole.PERFORMER, tags.performer_names, [track.id])
        credit(PersonRole.CONDUCTOR, tags.conductors, [track.id])
        credit(PersonRole.ENSEMBLE, tags.ensembles, [track.id])
    vocabulary: set[str] = set()
    for item in [*index.albums, *index.recordings, *index.tracks]:
        vocabulary |= item.all_words()
    for folded, roles in person_tracks.items():
        words = folded.split()
        index.persons[folded] = _Person(
            folded,
            person_names[folded],
            _expanded(words),
            tuple(words),
            {role: frozenset(ids) for role, ids in roles.items()},
        )
        vocabulary |= _expanded(words)
    index.vocabulary = frozenset(vocabulary)
    return index


# --- labels ---------------------------------------------------------------------------


def _names(values: Sequence[str], limit: int = 2) -> str:
    shown = list(values[:limit])
    if len(values) > limit:
        shown.append("anderen")
    if len(shown) <= 1:
        return "".join(shown)
    return ", ".join(shown[:-1]) + " en " + shown[-1]


def _album_label(album: Album) -> str:
    label = album.title or "album zonder titel"
    if album.artists:
        label += f" van {_names(album.artists)}"
    if album.release_date and album.release_date[:4].isdigit():
        label += f" ({album.release_date[:4]})"
    return label


def _recording_label(catalog: Catalog, recording: Recording) -> str:
    label = recording.title or "werk zonder titel"
    if recording.composers:
        label += f" van {_names(recording.composers)}"
    performance: list[str] = []
    if recording.conductors:
        performance.append(f"onder leiding van {_names(recording.conductors)}")
    if recording.ensembles:
        performance.append(_names(recording.ensembles))
    if not performance and recording.performers:
        performance.append(f"door {_names(recording.performers)}")
    if performance:
        label += ", " + ", ".join(performance)
    album = catalog.albums[recording.album_id]
    return label + f" (album {_album_label(album)})"


def _track_label(catalog: Catalog, track: Track) -> str:
    tags = track.tags
    position = track.position
    label = tags.title or (f"nummer {position.number}" if position else "nummer zonder titel")
    if tags.composers:
        label += f" van {_names(tags.composers)}"
    if tags.performer_names:
        label += f", door {_names(tags.performer_names)}"
    album = catalog.albums[track.album_id]
    where = f"album {album.title or 'zonder titel'}"
    if position is not None:
        multi_disc = len({p.disc for p in _positions(catalog, album)}) > 1
        where += f", schijf {position.disc}" if multi_disc else ""
        where += f", nummer {position.number}"
    return f"{label} ({where})"


def _positions(catalog: Catalog, album: Album) -> list[Position]:
    return [
        position
        for track_id in album.track_ids
        if (position := catalog.tracks[track_id].position) is not None
    ] + list(album.excluded_positions)


def _distinguished(candidates: Sequence[Candidate]) -> tuple[Candidate, ...]:
    counts: dict[str, int] = {}
    for candidate in candidates:
        counts[candidate.label] = counts.get(candidate.label, 0) + 1
    seen: dict[str, int] = {}
    out: list[Candidate] = []
    for candidate in candidates:
        if counts[candidate.label] > 1:
            seen[candidate.label] = seen.get(candidate.label, 0) + 1
            candidate = replace(
                candidate, label=f"{candidate.label} (versie {seen[candidate.label]})"
            )
        out.append(candidate)
    return tuple(out)


def _sorted(candidates: Iterable[Candidate]) -> tuple[Candidate, ...]:
    return _distinguished(sorted(candidates, key=lambda c: (normalize(c.label), c.kind, c.ref)))


def _candidate(item: _Item) -> Candidate:
    return Candidate(item.kind, item.ref, item.label)


# --- selections -----------------------------------------------------------------------


def _positions_text(missing: Sequence[Position], multi_disc: bool) -> str:
    parts = [
        f"schijf {p.disc} nummer {p.number}" if multi_disc else f"nummer {p.number}"
        for p in missing[:5]
    ]
    if len(missing) > 5:
        parts.append(f"en nog {len(missing) - 5}")
    return ", ".join(parts)


def _album_warning(
    catalog: Catalog, album: Album, start: Position | None
) -> SelectionWarning | None:
    if album.completeness is not Completeness.INCOMPLETE:
        return None
    first = start or Position(1, 1)
    missing_discs = [d for d in album.missing_discs if d >= first.disc]
    missing = [p for p in album.missing_positions if p >= first]
    excluded = [p for p in album.excluded_positions if p >= first]
    unordered = len(album.unordered_track_ids)
    if not (missing_discs or missing or excluded or unordered):
        return None
    multi_disc = (album.disc_total or 1) > 1 or len(
        {p.disc for p in _positions(catalog, album)}
    ) > 1
    details: list[str] = []
    if missing_discs:
        details.append("schijf " + ", ".join(map(str, missing_discs)) + " ontbreekt")
    if missing:
        details.append(_positions_text(missing, multi_disc) + " ontbreekt")
    if excluded:
        details.append(_positions_text(excluded, multi_disc) + " is niet afspeelbaar")
    if unordered:
        details.append(f"{unordered} nummer(s) zonder nummering zitten er niet bij")
    title = album.title or "dit album"
    return SelectionWarning(
        "incomplete_album",
        f"Let op: {title} is niet compleet; "
        + "; ".join(details)
        + ". Ik speel de nummers die er zijn.",
    )


def _album_selection(catalog: Catalog, album: Album, start: Position | None = None) -> Resolution:
    track_ids = album.track_ids
    kind = SelectionKind.ALBUM
    if start is not None:
        kind = SelectionKind.ALBUM_REMAINDER
        track_ids = tuple(
            t for t in track_ids if (p := catalog.tracks[t].position) is not None and p >= start
        )
    if not track_ids:
        return Unavailable(f"Van {album.title or 'dit album'} is geen enkel nummer afspeelbaar.")
    warning = _album_warning(catalog, album, start)
    return Resolved(
        ListeningSelection(
            kind,
            track_ids,
            album.id,
            None,
            _album_label(album),
            album.completeness,
            (warning,) if warning else (),
            catalog.version,
        )
    )


def _recording_selection(catalog: Catalog, recording: Recording) -> Resolution:
    title = recording.title or "dit werk"
    if not recording.track_ids:
        return Unavailable(f"Van {title} is geen enkel deel afspeelbaar.")
    warnings: tuple[SelectionWarning, ...] = ()
    if recording.completeness is Completeness.INCOMPLETE:
        gaps = sorted({*recording.missing_movements, *recording.excluded_movements})
        warnings = (
            SelectionWarning(
                "incomplete_work",
                f"Let op: deze opname van {title} is niet compleet; deel "
                + ", ".join(map(str, gaps))
                + " ontbreekt. Ik speel de delen die er zijn.",
            ),
        )
    return Resolved(
        ListeningSelection(
            SelectionKind.WORK,
            recording.track_ids,
            recording.album_id,
            recording.id,
            _recording_label(catalog, recording),
            recording.completeness,
            warnings,
            catalog.version,
        )
    )


def _track_selection(catalog: Catalog, track: Track) -> Resolution:
    return Resolved(
        ListeningSelection(
            SelectionKind.TRACK,
            (track.id,),
            track.album_id,
            None,
            _track_label(catalog, track),
            None,
            (),
            catalog.version,
        )
    )


def _select(catalog: Catalog, kind: CandidateKind, ref: str) -> Resolution:
    gone = Unavailable("Die keuze staat niet meer in de muziekbibliotheek.")
    match kind:
        case CandidateKind.ALBUM:
            album = catalog.albums.get(AlbumId(ref))
            return gone if album is None else _album_selection(catalog, album)
        case CandidateKind.RECORDING:
            recording = catalog.recordings.get(RecordingId(ref))
            return gone if recording is None else _recording_selection(catalog, recording)
        case CandidateKind.TRACK:
            track = catalog.tracks.get(TrackId(ref))
            return gone if track is None else _track_selection(catalog, track)
        case CandidateKind.PERSON:
            raise ValueError("person candidates are resolved by role")


# --- matching -------------------------------------------------------------------------


def _roles(role: PersonRole | None) -> frozenset[PersonRole]:
    if role is None:
        return frozenset(_FIELD_ROLES)
    if role is PersonRole.PERFORMER:
        return _PERFORMANCE
    return frozenset({role})


@dataclass(frozen=True, slots=True)
class _Match:
    item: _Item
    exact: bool


def _title_matches(index: _Index, query: frozenset[str], request: PlayRequest) -> list[_Match]:
    roles = _roles(request.role)
    matches: list[_Match] = []
    for item in index.items(request.scope):
        if query & item.own_set and item.covers(query, roles):
            matches.append(_Match(item, _covered(item.own, query)))
    return matches


def _subsumed(matches: list[_Match]) -> list[_Item]:
    """Drop tracks inside a matched album/recording, and recordings that are a whole album."""
    items = [m.item for m in matches]
    groups = [i for i in items if i.kind is not CandidateKind.TRACK]
    albums = [i for i in items if i.kind is CandidateKind.ALBUM]
    kept: list[_Item] = []
    for item in items:
        if item.kind is CandidateKind.TRACK and any(item.track_ids <= g.track_ids for g in groups):
            continue
        if item.kind is CandidateKind.RECORDING and any(
            item.track_ids == a.track_ids for a in albums
        ):
            continue
        kept.append(item)
    return kept


def _person_matches(
    index: _Index, query: frozenset[str], roles: frozenset[PersonRole]
) -> list[_Person]:
    return [
        person
        for person in index.persons.values()
        if query <= person.words and any(role in person.tracks for role in roles)
    ]


def _similarity(query_word: str, vocabulary: frozenset[str]) -> dict[str, float]:
    if query_word.isdigit():
        return {query_word: 1.0} if query_word in vocabulary else {}
    scores: dict[str, float] = {}
    matcher = difflib.SequenceMatcher(autojunk=False)
    matcher.set_seq2(query_word)
    for word in vocabulary:
        if 2 * min(len(word), len(query_word)) / (len(word) + len(query_word)) < 0.6:
            continue
        matcher.set_seq1(word)
        if matcher.real_quick_ratio() < 0.6 or matcher.quick_ratio() < 0.6:
            continue
        ratio = matcher.ratio()
        if ratio >= 0.6:
            scores[word] = ratio
    return scores


def _near(index: _Index, words: Sequence[str], request: PlayRequest) -> list[Candidate]:
    similar = [_similarity(word, index.vocabulary) for word in dict.fromkeys(words)]
    if not similar:
        return []

    def score(pool: frozenset[str]) -> float:
        return sum(max((s.get(w, 0.0) for w in pool), default=0.0) for s in similar) / len(similar)

    scored: list[tuple[float, Candidate, _Item | None]] = []
    for item in index.items(request.scope):
        value = score(item.all_words())
        if value >= NEAR_THRESHOLD:
            scored.append((value, _candidate(item), item))
    if request.scope is Scope.ANY and request.track_number is None:
        roles = _roles(request.role)
        for person in index.persons.values():
            matched = tuple(r for r in _FIELD_ROLES if r in person.tracks and r in roles)
            if matched and (value := score(person.words)) >= NEAR_THRESHOLD:
                scored.append((value, _person_candidate(person, matched), None))
    groups = [
        (value, item) for value, _, item in scored if item and item.kind is not CandidateKind.TRACK
    ]
    kept = [
        (value, candidate)
        for value, candidate, item in scored
        if not (
            item
            and item.kind is CandidateKind.TRACK
            and any(item.track_ids <= g.track_ids and gv >= value for gv, g in groups)
        )
    ]
    kept.sort(key=lambda pair: (-pair[0], normalize(pair[1].label), pair[1].ref))
    return list(_distinguished([candidate for _, candidate in kept[:WINDOW]]))


def _person_candidate(person: _Person, roles: Sequence[PersonRole]) -> Candidate:
    described = " en ".join(dict.fromkeys(_ROLE_NL[r] for r in roles))
    return Candidate(
        CandidateKind.PERSON, person.folded, f"{person.name} ({described})", tuple(roles)
    )


# --- broad person requests -------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Unit:
    kind: CandidateKind
    ref: str
    track_ids: tuple[TrackId, ...]
    label: str
    incomplete: bool


def _least_recent(units: list[_Unit], recency: Recency) -> _Unit | None:
    playable = [u for u in units if u.track_ids]
    preferred = [u for u in playable if not u.incomplete] or playable

    def key(unit: _Unit) -> tuple[datetime, str, str]:
        played = max((recency[t] for t in unit.track_ids if t in recency), default=_NEVER)
        return (played, normalize(unit.label), unit.ref)

    return min(preferred, key=key, default=None)


def _album_units(catalog: Catalog, album_ids: Iterable[AlbumId]) -> list[_Unit]:
    units: list[_Unit] = []
    for album_id in sorted(set(album_ids)):
        album = catalog.albums[album_id]
        units.append(
            _Unit(
                CandidateKind.ALBUM,
                album.id,
                album.track_ids,
                _album_label(album),
                album.completeness is Completeness.INCOMPLETE,
            )
        )
    return units


def _work_units(catalog: Catalog, track_ids: frozenset[TrackId], scope: Scope) -> list[_Unit]:
    """Recordings containing a matching track, plus matching ungrouped tracks."""
    units: list[_Unit] = []
    if scope is Scope.TRACK:
        for track_id in sorted(track_ids):
            track = catalog.tracks[track_id]
            units.append(
                _Unit(
                    CandidateKind.TRACK, track_id, (track_id,), _track_label(catalog, track), False
                )
            )
        return units
    recordings = sorted(
        {
            recording_id
            for t in track_ids
            if (recording_id := catalog.tracks[t].recording_id) is not None
        }
    )
    for recording_id in recordings:
        recording = catalog.recordings[recording_id]
        units.append(
            _Unit(
                CandidateKind.RECORDING,
                recording_id,
                recording.track_ids,
                _recording_label(catalog, recording),
                recording.completeness is Completeness.INCOMPLETE,
            )
        )
    if scope is not Scope.WORK:
        for track_id in sorted(track_ids):
            track = catalog.tracks[track_id]
            if track.recording_id is None:
                units.append(
                    _Unit(
                        CandidateKind.TRACK,
                        track_id,
                        (track_id,),
                        _track_label(catalog, track),
                        False,
                    )
                )
    return units


def _pick(catalog: Catalog, units: list[_Unit], recency: Recency, who: str) -> Resolution:
    if not units:
        return NotFound(f"Ik heb geen muziek van {who} gevonden.")
    unit = _least_recent(units, recency)
    if unit is None:
        return Unavailable(f"De muziek van {who} is niet afspeelbaar.")
    return _select(catalog, unit.kind, unit.ref)


def _tracks_for(persons: Iterable[_Person], roles: Iterable[PersonRole]) -> frozenset[TrackId]:
    out: set[TrackId] = set()
    for person in persons:
        for role in roles:
            out |= person.tracks.get(role, frozenset())
    return frozenset(out)


def _pick_person(
    catalog: Catalog,
    recency: Recency,
    persons: list[_Person],
    roles: frozenset[PersonRole],
    scope: Scope,
) -> Resolution:
    who = _names([p.name for p in persons])
    if roles == frozenset({PersonRole.ALBUM_ARTIST}) and scope in (Scope.ANY, Scope.ALBUM):
        album_ids = {catalog.tracks[t].album_id for t in _tracks_for(persons, roles)}
        return _pick(catalog, _album_units(catalog, album_ids), recency, who)
    return _pick(catalog, _work_units(catalog, _tracks_for(persons, roles), scope), recency, who)


def _allowed_roles(request: PlayRequest) -> frozenset[PersonRole]:
    """Roles a person name may match: an album scope means album artists only."""
    if request.scope is Scope.ALBUM:
        return frozenset({PersonRole.ALBUM_ARTIST})
    return _roles(request.role)


def _broad(
    catalog: Catalog,
    recency: Recency,
    request: PlayRequest,
    persons: list[_Person],
    query: tuple[str, ...],
) -> Resolution:
    allowed = _allowed_roles(request)
    persons = [p for p in persons if any(r in p.tracks for r in allowed)]
    composer = _tracks_for(persons, allowed & {PersonRole.COMPOSER})
    album_artist = _tracks_for(persons, allowed & {PersonRole.ALBUM_ARTIST})
    performance = _tracks_for(persons, allowed & _PERFORMANCE)
    if composer:
        if not (album_artist | performance) <= composer:
            return _role_choices(catalog, request, persons, allowed, composer)
        roles = frozenset({PersonRole.COMPOSER})
    elif album_artist:
        roles = frozenset({PersonRole.ALBUM_ARTIST})
    else:
        roles = allowed & _PERFORMANCE
    persons = [p for p in persons if any(r in p.tracks for r in roles)]
    exact = [p for p in persons if p.exact == query]
    if len(exact) == 1:
        persons = exact
    if len(persons) > 1:
        candidates = [
            _person_candidate(p, [r for r in _FIELD_ROLES if r in roles and r in p.tracks])
            for p in persons
        ]
        return Choices(
            ChoiceList(ChoicePurpose.PERSONS, _sorted(candidates), 0, catalog.version, request)
        )
    return _pick_person(catalog, recency, persons, roles, request.scope)


def _role_choices(
    catalog: Catalog,
    request: PlayRequest,
    persons: list[_Person],
    allowed: frozenset[PersonRole],
    composer: frozenset[TrackId],
) -> Resolution:
    name = persons[0].name if len(persons) == 1 else request.query
    candidates = [
        Candidate(CandidateKind.PERSON, "", f"{name} als componist", (PersonRole.COMPOSER,))
    ]
    album_artist = _tracks_for(persons, allowed & {PersonRole.ALBUM_ARTIST})
    if album_artist - composer:
        candidates.append(
            Candidate(
                CandidateKind.PERSON, "", f"{name} als albumartiest", (PersonRole.ALBUM_ARTIST,)
            )
        )
    if _tracks_for(persons, allowed & _PERFORMANCE) - composer:
        candidates.append(
            Candidate(CandidateKind.PERSON, "", f"{name} als uitvoerende", (PersonRole.PERFORMER,))
        )
    return Choices(
        ChoiceList(ChoicePurpose.ROLES, _distinguished(candidates), 0, catalog.version, request)
    )


def _credit_pick(
    catalog: Catalog,
    index: _Index,
    recency: Recency,
    request: PlayRequest,
    query: frozenset[str],
) -> Resolution | None:
    """Several names together ("Beethoven Karajan"): pick among items credited with all."""
    roles = _roles(request.role)
    if request.scope is Scope.ALBUM:
        roles = frozenset({PersonRole.ALBUM_ARTIST})
    units: list[_Unit] = []
    if request.scope in (Scope.ANY, Scope.WORK, Scope.TRACK):
        matched: set[TrackId] = set()
        for item in index.tracks:
            if item.credit_covers(query, roles - {PersonRole.ALBUM_ARTIST}):
                matched |= item.track_ids
        units = _work_units(catalog, frozenset(matched), request.scope)
    if not units and request.scope in (Scope.ANY, Scope.ALBUM):
        album_ids = [
            AlbumId(item.ref)
            for item in index.albums
            if item.credit_covers(query, roles & {PersonRole.ALBUM_ARTIST})
        ]
        units = _album_units(catalog, album_ids)
    if not units:
        return None
    return _pick(catalog, units, recency, request.query)


# --- track numbers ----------------------------------------------------------------------


def _numbered(catalog: Catalog, album: Album, request: PlayRequest) -> Resolution:
    assert request.track_number is not None
    number = request.track_number
    title = album.title or "dit album"
    placed = [catalog.tracks[t] for t in album.track_ids]
    if request.disc_number is not None:
        wanted = Position(request.disc_number, number)
        hits = [t for t in placed if t.position == wanted]
        where = f"schijf {wanted.disc} nummer {number}"
        excluded = wanted in album.excluded_positions
    else:
        hits = [t for t in placed if t.position is not None and t.position.number == number]
        excluded_discs = [p.disc for p in album.excluded_positions if p.number == number]
        where = f"nummer {number}"
        excluded = bool(excluded_discs)
        if len(hits) + len(excluded_discs) > 1 and hits:
            candidates = [
                Candidate(
                    CandidateKind.TRACK,
                    t.id,
                    f"schijf {t.position.disc}: {_track_label(catalog, t)}",
                )
                for t in hits
                if t.position is not None
            ]
            return Choices(
                ChoiceList(
                    ChoicePurpose.DISCS, _distinguished(candidates), 0, catalog.version, request
                )
            )
    if not hits:
        if excluded:
            return Unavailable(f"{where.capitalize()} van {title} is niet afspeelbaar.")
        return NotFound(f"{title} heeft geen {where}.")
    return _track_or_remainder(catalog, hits[0], request)


def _track_or_remainder(catalog: Catalog, track: Track, request: PlayRequest) -> Resolution:
    if request.from_track and track.position is not None:
        return _album_selection(catalog, catalog.albums[track.album_id], track.position)
    return _track_selection(catalog, track)


def _resolve_numbered(
    catalog: Catalog, index: _Index, request: PlayRequest, query: tuple[str, ...]
) -> Resolution:
    if not query:
        if request.album_context is None:
            return Clarify(ClarifyReason.NEED_ALBUM, "Van welk album bedoelt u dat nummer?")
        album = catalog.albums.get(request.album_context)
        if album is None:
            return Unavailable("Dat album staat niet meer in de muziekbibliotheek.")
        return _numbered(catalog, album, request)
    album_request = replace(request, scope=Scope.ALBUM)
    spoken = frozenset(query)
    matches = _title_matches(index, spoken, album_request)
    matches = [m for m in matches if m.exact] or matches
    if not matches:
        persons = _person_matches(index, spoken, frozenset({PersonRole.ALBUM_ARTIST}))
        albums = {
            AlbumId(item.ref)
            for item in index.albums
            for p in persons
            if item.track_ids & p.tracks.get(PersonRole.ALBUM_ARTIST, frozenset())
        }
        matches = [_Match(item, False) for item in index.albums if AlbumId(item.ref) in albums]
    if len(matches) == 1:
        return _numbered(catalog, catalog.albums[AlbumId(matches[0].item.ref)], request)
    if matches:
        return Choices(
            ChoiceList(
                ChoicePurpose.MATCHES,
                _sorted(_candidate(m.item) for m in matches),
                0,
                catalog.version,
                request,
            )
        )
    near = _near(index, query, album_request)
    if near:
        return Choices(
            ChoiceList(ChoicePurpose.NEAR_MATCHES, tuple(near), 0, catalog.version, request)
        )
    return NotFound(f"Ik heb geen album gevonden dat lijkt op {request.query}.")


# --- public API ---------------------------------------------------------------------------


def resolve(catalog: Catalog, recency: Recency, request: PlayRequest) -> Resolution:
    """Resolve a play/queue request to one selection or a reason to ask.

    Never widens a person constraint and never substitutes a near match
    without consent. ``recency`` (track → last actual emission) only affects
    broad person picks.
    """
    index = _index(catalog)
    query = tokens(request.query)
    if request.track_number is not None:
        return _resolve_numbered(catalog, index, request, query)
    if not query:
        return Clarify(ClarifyReason.NEED_QUERY, "Welke muziek wilt u horen?")
    spoken = frozenset(query)
    matches = _title_matches(index, spoken, request)
    exact = [m for m in matches if m.exact]
    persons = _person_matches(index, spoken, _allowed_roles(request))
    if persons and not exact:
        return _broad(catalog, recency, request, persons, query)
    if not matches:
        credited = _credit_pick(catalog, index, recency, request, spoken)
        if credited is not None:
            return credited
    items = _subsumed(exact or matches)
    if len(items) == 1:
        item = items[0]
        return _select(catalog, item.kind, item.ref)
    if items:
        return Choices(
            ChoiceList(
                ChoicePurpose.MATCHES,
                _sorted(_candidate(i) for i in items),
                0,
                catalog.version,
                request,
            )
        )
    near = _near(index, query, request)
    if near:
        return Choices(
            ChoiceList(ChoicePurpose.NEAR_MATCHES, tuple(near), 0, catalog.version, request)
        )
    return NotFound(f"Ik heb niets gevonden voor {request.query}.")


def browse(catalog: Catalog, query: str = "", scope: Scope = Scope.ANY) -> Resolution:
    """Read-only listing ("Welke cd's heb ik?", "Wat heb ik van ...?").

    Without a query lists albums (or recordings/tracks for that scope); with a
    query lists every title or credit match. Never touches recency or plans.
    """
    index = _index(catalog)
    words = tokens(query)
    if not words:
        items = index.items(Scope.ALBUM if scope is Scope.ANY else scope)
        if not items:
            return NotFound("De muziekbibliotheek is leeg.")
        return Choices(
            ChoiceList(
                ChoicePurpose.BROWSE, _sorted(_candidate(i) for i in items), 0, catalog.version
            )
        )
    spoken = frozenset(words)
    request = PlayRequest(query=query, scope=scope)
    found: list[_Match] = list(_title_matches(index, spoken, request))
    for item in index.items(scope):
        track = catalog.tracks.get(TrackId(item.ref))
        if track is not None and track.recording_id is not None:
            continue
        roles = frozenset(_FIELD_ROLES)
        if item.kind is not CandidateKind.ALBUM:
            roles = roles - {PersonRole.ALBUM_ARTIST}
        if item.credit_covers(spoken, roles) and all(m.item is not item for m in found):
            found.append(_Match(item, False))
    items = _subsumed(found)
    if items:
        return Choices(
            ChoiceList(
                ChoicePurpose.BROWSE,
                _sorted(_candidate(i) for i in items),
                0,
                catalog.version,
                request,
            )
        )
    near = _near(index, words, request)
    if near:
        return Choices(
            ChoiceList(ChoicePurpose.NEAR_MATCHES, tuple(near), 0, catalog.version, request)
        )
    return NotFound(f"Ik heb niets gevonden voor {query}.")


def more(choices: ChoiceList) -> Choices | Exhausted:
    """'Nog meer': the next window of the same list, or exhaustion (list unchanged)."""
    if not choices.has_more:
        return Exhausted(choices)
    return Choices(replace(choices, offset=choices.offset + WINDOW))


def choose(catalog: Catalog, recency: Recency, choices: ChoiceList, ordinal: int) -> Resolution:
    """Pick from the spoken window, refusing choices from another catalog version."""
    window = choices.window
    if not 1 <= ordinal <= len(window):
        return Clarify(
            ClarifyReason.INVALID_ORDINAL,
            f"Ik noemde {len(window)} mogelijkheden; kies een nummer van 1 tot en met {len(window)}.",
        )
    if choices.catalog_version != catalog.version:
        return Unavailable("De muziekbibliotheek is veranderd. Vraag de mogelijkheden opnieuw op.")
    candidate = window[ordinal - 1]
    request = choices.request or PlayRequest()
    if candidate.kind is CandidateKind.PERSON:
        if not candidate.ref:
            return resolve(catalog, recency, replace(request, role=candidate.roles[0]))
        person = _index(catalog).persons.get(candidate.ref)
        if person is None:
            return Unavailable("Die keuze staat niet meer in de muziekbibliotheek.")
        return _broad(catalog, recency, request, [person], person.exact)
    if candidate.kind is CandidateKind.ALBUM and request.track_number is not None:
        album = catalog.albums.get(AlbumId(candidate.ref))
        if album is None:
            return Unavailable("Die keuze staat niet meer in de muziekbibliotheek.")
        return _numbered(catalog, album, request)
    if candidate.kind is CandidateKind.TRACK and choices.purpose is ChoicePurpose.DISCS:
        track = catalog.tracks.get(TrackId(candidate.ref))
        if track is None:
            return Unavailable("Die keuze staat niet meer in de muziekbibliotheek.")
        return _track_or_remainder(catalog, track, request)
    return _select(catalog, candidate.kind, candidate.ref)
