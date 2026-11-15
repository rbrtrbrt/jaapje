"""Habit topic lines: sigils, readable evidence and replay metadata.

Habit bullets carry a readable evidence suffix and, when machine-written, an
inline replay-metadata comment (#31 §8–§9)::

    - Leest 's ochtends de krant. _(3x, laatst 2026-10-18)_ <!-- habit:id=h17; key=newspaper.morning; dates=2026-10-01,2026-10-11,2026-10-18; state=active -->

``parse_topic`` returns one ``HabitLine`` per line of a topic text (its
position is the line's index within that revision), so the nightly merge and
the administrator editor can address lines without re-rendering the document:
offsets are ``str`` indices into the decoded topic text, and UTF-8 decoding
round-trips exactly, so splicing one span preserves every other byte. Across
revisions a machine line keeps ``metadata.habit_id`` through rewording.
Human-written lines degrade instead of failing: no (valid) suffix means count
1/date unknown, malformed metadata leaves the prose without machine identity.
Live context (``usable``) shows only live lines; the raw file is never
changed here. Only the nightly job writes habits; no live tool does.

Sigils: ``xxx`` (administrator rejection) hides a line whatever else it
carries; otherwise ``???`` (a proposal awaiting the administrator) and ``~~~``
(tentative, not yet corroborated) hide it even next to ``!!!``.
"""

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Literal

from ._index import PIN, DomainIndex, topic_namespace
from ._layout import HABIT_TOPICS, FixedTopic
from ._markdown import LinePrefix, Marker, iter_lines, line_prefix

type HabitState = Literal["active", "pending", "superseded"]

_COMMENT_OPEN = re.compile(r"[ \t]*<!--[ \t]*habit:", re.IGNORECASE)
_COMMENT_CLOSE = "-->"
_SUFFIX = re.compile(
    r"_\([ \t]*(?P<count>[0-9]+)x,[ \t]*laatst[ \t]+(?P<last>[0-9-]+)[ \t]*\)_[ \t]*$"
)
TOKEN = re.compile(r"[a-z0-9][a-z0-9_.\-]*")
"""Habit ids, pattern keys and source event ids."""
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_NAME = re.compile(r"[a-z][a-z0-9_]*")
_RESERVED = ("id", "key", "dates", "state")


@dataclass(frozen=True)
class Evidence:
    """A valid readable suffix: how often and when last a habit was seen."""

    count: int
    last: date


@dataclass(frozen=True)
class HabitMetadata:
    """Valid replay metadata: stable identity, pattern key and distinct sorted
    observation dates. Further well-formed fields stay in ``extra`` (in file
    order, names case-folded) for the merge to interpret."""

    habit_id: str
    key: str
    dates: tuple[date, ...]
    extra: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class HabitLine:
    """One line of a habit topic with absolute offsets into the topic text.

    ``start``/``end`` span the line without its terminator. ``prefix`` gives
    the marker insertion point (``start + prefix.body``) and the prose start
    (``start + prefix.text``); the prose ends at ``text_end``, before the
    suffix. ``comment_start``/``comment_end`` span the habit comment with its
    leading whitespace (both ``end`` when there is none).
    """

    raw: str
    start: int
    end: int
    prefix: LinePrefix
    text_end: int
    comment_start: int
    comment_end: int
    suffix: Evidence | None
    """None: count 1, date unknown."""
    metadata: HabitMetadata | None
    """None without a comment, or when the comment is malformed or not at
    the end of the line."""
    state: HabitState | None
    """The comment's single recognised ``state``, read even from a malformed
    comment; None when absent, repeated or unrecognised."""

    @property
    def marker(self) -> Marker | None:
        return self.prefix.marker

    @property
    def has_comment(self) -> bool:
        return self.comment_start < self.comment_end

    @property
    def live(self) -> bool:
        """Usable as context. ``xxx`` never is, nor are ``???`` proposals and
        ``~~~`` tentative lines (even with ``!!!``); otherwise ``!!!`` always
        is (the administrator's word outranks lifecycle state), and a line
        with a habit comment needs ``state=active``, so a pending, superseded,
        missing or unreadable state never becomes advice."""
        if self.marker == "rejected" or self.prefix.proposal or self.prefix.tentative:
            return False
        if self.marker == "authoritative":
            return True
        return not self.has_comment or self.state == "active"

    @property
    def prose(self) -> str:
        """The line's own words: no structure, markers, suffix or comment."""
        return self.raw[self.prefix.text : self.text_end - self.start]

    @property
    def normalized(self) -> str:
        """``prose`` for exact-duplicate detection (see ``normalize_text``)."""
        return normalize_text(self.prose)


def normalize_text(text: str) -> str:
    """Unicode-compatibility-folded, case-folded text with whitespace runs
    collapsed: equal spellings match, synonyms and paraphrases do not."""
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def parse_topic(text: str) -> tuple[HabitLine, ...]:
    """Every line of ``text`` (blank lines and headings included), in order."""
    return tuple(_parse_line(offset, line) for offset, line in iter_lines(text))


def _parse_line(offset: int, line: str) -> HabitLine:
    prefix = line_prefix(line)
    comment_start = comment_end = len(line)
    metadata: HabitMetadata | None = None
    state: HabitState | None = None
    if opening := _COMMENT_OPEN.search(line, prefix.text):
        comment_start = opening.start()
        close = line.find(_COMMENT_CLOSE, opening.end())
        fields_end = len(line) if close < 0 else close
        comment_end = len(line) if close < 0 else close + len(_COMMENT_CLOSE)
        pairs, well_formed = _fields(line[opening.end() : fields_end])
        state = _state(pairs)
        at_end = close >= 0 and not line[comment_end:].strip()
        if well_formed and at_end and state is not None:
            metadata = _metadata(pairs)
    body = line[prefix.text : comment_start].rstrip()
    suffix: Evidence | None = None
    if match := _SUFFIX.search(body):
        suffix = _evidence(match)
        if suffix is not None:
            body = body[: match.start()].rstrip()
    return HabitLine(
        raw=line,
        start=offset,
        end=offset + len(line),
        prefix=prefix,
        text_end=offset + prefix.text + len(body),
        comment_start=offset + comment_start,
        comment_end=offset + comment_end,
        suffix=suffix,
        metadata=metadata,
        state=state,
    )


def _evidence(match: re.Match[str]) -> Evidence | None:
    count, last = int(match["count"]), iso_date(match["last"])
    return Evidence(count, last) if count >= 1 and last is not None else None


def iso_date(text: str) -> date | None:
    """A calendar-valid ``YYYY-MM-DD`` (not ISO's other spellings)."""
    if not _DATE.fullmatch(text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _fields(source: str) -> tuple[list[tuple[str, str]], bool]:
    """Lenient ``name=value`` pairs (case-folded names) separated by ``;``,
    and whether every part was a pair with a valid, unrepeated name."""
    pairs: list[tuple[str, str]] = []
    well_formed = True
    for part in source.split(";"):
        if not part.strip():
            continue
        name, separator, value = part.partition("=")
        name = name.strip().casefold()
        if not separator or not _NAME.fullmatch(name) or name in dict(pairs):
            well_formed = False
        if separator:
            pairs.append((name, value.strip()))
    return pairs, well_formed


def _state(pairs: list[tuple[str, str]]) -> HabitState | None:
    states = [value for name, value in pairs if name == "state"]
    if len(states) != 1:
        return None
    match states[0]:
        case "active" | "pending" | "superseded" as state:
            return state
        case _:
            return None


def _metadata(pairs: list[tuple[str, str]]) -> HabitMetadata | None:
    values = dict(pairs)
    if any(name not in values for name in _RESERVED):
        return None
    habit_id, key = values["id"], values["key"]
    if not TOKEN.fullmatch(habit_id) or not TOKEN.fullmatch(key):
        return None
    dates = [iso_date(item.strip()) for item in values["dates"].split(",")]
    valid = [item for item in dates if item is not None]
    if len(valid) != len(dates) or len(set(valid)) != len(valid):
        return None
    extra = tuple((name, value) for name, value in pairs if name not in _RESERVED)
    return HabitMetadata(habit_id, key, tuple(sorted(valid)), extra)


def usable(text: str) -> str:
    """Live lines only, without their habit comment (#31 §4, §9)."""
    return "\n".join(_shown(line) for line in parse_topic(text) if line.live)


def _shown(line: HabitLine) -> str:
    if not line.has_comment:
        return line.raw
    before = line.raw[: line.comment_start - line.start]
    return (before + line.raw[line.comment_end - line.start :]).rstrip()


@dataclass(frozen=True)
class HabitReview:
    """What waits for the administrator (Dashboard): per habit record its
    ``???`` proposal lines, and the number of ``~~~`` tentative lines. Rejected
    (``xxx``) lines count as neither."""

    proposals: tuple[tuple[str, int], ...]
    """(record path, proposal lines) for records with at least one."""
    tentative: int


def review(records: Iterable[tuple[str, str]]) -> HabitReview:
    """Summarise (record path, text) pairs of habit topics."""
    proposals: list[tuple[str, int]] = []
    tentative = 0
    for path, text in records:
        lines = [line for line in parse_topic(text) if line.marker != "rejected"]
        tentative += sum(line.prefix.tentative for line in lines)
        if count := sum(line.prefix.proposal for line in lines):
            proposals.append((path, count))
    return HabitReview(tuple(proposals), tentative)


def split_topics(index: Sequence[DomainIndex]) -> list[FixedTopic]:
    """Habit topics present as both pinned and unpinned files: a conflict for
    the administrator, never merged."""
    names = [
        entry.name.removeprefix(PIN)
        for listing in index
        if listing.namespace.domain == HABIT_TOPICS[0].domain
        for entry in listing.entries
    ]
    return [topic for topic in HABIT_TOPICS if names.count(topic.variants[1]) > 1]


NAMESPACE = topic_namespace(HABIT_TOPICS, "Gewoontes", "geen gewoontes bekend", usable=usable)
