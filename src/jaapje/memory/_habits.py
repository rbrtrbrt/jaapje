"""Habit topic lines: human markers, readable evidence and replay metadata.

Habit bullets carry a readable evidence suffix and, when machine-written, an
inline replay-metadata comment (#31 §8–§9)::

    - Leest 's ochtends de krant. _(3x, laatst 2026-10-18)_ <!-- habit:id=h17; key=newspaper.morning; dates=2026-10-01,2026-10-11,2026-10-18; state=active -->

``parse_topic`` covers every line of a topic text, so the nightly merge and the
administrator editor can address lines without re-rendering the document:
offsets are ``str`` indices into the decoded topic text, and UTF-8 decoding
round-trips exactly, so splicing one span preserves every other byte. Within
one topic revision a line is identified by ``number``; across revisions a
machine line keeps ``metadata.habit_id`` through rewording. Human-written
lines degrade instead of failing: a missing suffix reads as count 1/date
unknown, malformed metadata leaves ordinary prose. Live context (``usable``)
shows only active, non-rejected lines; the raw file is never changed here.
Only the nightly job writes habits; no live tool does.
"""

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Literal

from ._index import PIN, DomainIndex, topic_namespace
from ._layout import HABIT_TOPICS, FixedTopic
from ._markdown import LinePrefix, Marker, iter_lines, line_prefix

type HabitState = Literal["active", "pending", "superseded"]
type LineKind = Literal["blank", "heading", "item", "text"]

HABIT_STATES: tuple[HabitState, ...] = ("active", "pending", "superseded")

_COMMENT = re.compile(r"[ \t]*<!--[ \t]*habit:(?P<fields>.*?)-->[ \t]*$")
_SUFFIX = re.compile(
    r"_\([ \t]*(?P<count>[0-9]+)x,[ \t]*laatst[ \t]+(?P<last>[0-9-]+)[ \t]*\)_[ \t]*$"
)
_TOKEN = re.compile(r"[a-z0-9][a-z0-9_.\-]*")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_NAME = re.compile(r"[a-z][a-z0-9_]*")
_REQUIRED = ("id", "key", "dates", "state")


@dataclass(frozen=True)
class Evidence:
    """How often and when last a habit was observed, as shown to readers."""

    count: int
    last: date | None


UNKNOWN_EVIDENCE = Evidence(count=1, last=None)
"""What a habit line without a (valid) readable suffix counts as."""


@dataclass(frozen=True)
class HabitMetadata:
    """Valid replay metadata: stable identity, pattern key, distinct sorted
    observation dates and lifecycle state. Further well-formed fields stay
    in ``extra`` (in file order) for the merge to interpret."""

    habit_id: str
    key: str
    dates: tuple[date, ...]
    state: HabitState
    extra: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class HabitLine:
    """One line of a habit topic with absolute offsets into the topic text.

    ``start``/``end`` span the line without its terminator; ``marker_at`` is
    where a marker belongs (after whitespace and structural tokens);
    ``text_start``/``text_end`` span the prose; ``comment_start`` is where the
    metadata comment (with its leading whitespace) begins, else ``end``.
    """

    number: int
    raw: str
    start: int
    end: int
    prefix: LinePrefix
    text_end: int
    comment_start: int
    suffix: Evidence | None
    metadata: HabitMetadata | None
    declared_state: str | None
    """The comment's ``state`` value even when other metadata is malformed."""

    @property
    def marker(self) -> Marker | None:
        return self.prefix.marker

    @property
    def marker_at(self) -> int:
        return self.start + self.prefix.body

    @property
    def text_start(self) -> int:
        return self.start + self.prefix.text

    @property
    def text(self) -> str:
        return self.raw[self.prefix.text : self.text_end - self.start]

    @property
    def kind(self) -> LineKind:
        if not self.raw.strip():
            return "blank"
        if any(token.startswith("#") for token in self.prefix.tokens):
            return "heading"
        if any(token != ">" for token in self.prefix.tokens):
            return "item"
        return "text"

    @property
    def has_comment(self) -> bool:
        return self.comment_start < self.end

    @property
    def metadata_malformed(self) -> bool:
        """A habit comment is present but not valid metadata: the prose stays
        usable, but the line has no machine identity or evidence history."""
        return self.has_comment and self.metadata is None

    @property
    def evidence(self) -> Evidence:
        return self.suffix or UNKNOWN_EVIDENCE

    @property
    def normalized(self) -> str:
        """Prose without structure, markers, suffix or metadata; NFC,
        case-folded, whitespace collapsed. Not synonyms (#31 §8)."""
        return " ".join(unicodedata.normalize("NFC", self.text).casefold().split())

    @property
    def live(self) -> bool:
        """Usable as context: not rejected, and either without a declared
        state or declared ``active``. A pending, superseded or unrecognisable
        state never becomes advice, even if other metadata is malformed."""
        if self.marker == "rejected":
            return False
        return self.declared_state is None or self.declared_state == "active"


def parse_topic(text: str) -> tuple[HabitLine, ...]:
    """Every line of ``text`` (blank lines and headings included), in order."""
    return tuple(
        _parse_line(number, offset, line) for number, (offset, line) in enumerate(iter_lines(text))
    )


def _parse_line(number: int, offset: int, line: str) -> HabitLine:
    prefix = line_prefix(line)
    content_end = len(line)
    metadata: HabitMetadata | None = None
    declared_state: str | None = None
    comment = _COMMENT.search(line, prefix.text)
    if comment is not None:
        content_end = comment.start()
        fields = _fields(comment["fields"])
        declared_state = _declared_state(comment["fields"])
        metadata = _metadata(fields) if fields is not None else None
    body = line[prefix.text : content_end].rstrip()
    suffix: Evidence | None = None
    if match := _SUFFIX.search(body):
        suffix = _evidence(match)
        if suffix is not None:
            body = body[: match.start()].rstrip()
    return HabitLine(
        number=number,
        raw=line,
        start=offset,
        end=offset + len(line),
        prefix=prefix,
        text_end=offset + prefix.text + len(body),
        comment_start=offset + content_end,
        suffix=suffix,
        metadata=metadata,
        declared_state=declared_state,
    )


def _evidence(match: re.Match[str]) -> Evidence | None:
    count, last = int(match["count"]), _iso_date(match["last"])
    return Evidence(count, last) if count >= 1 and last is not None else None


def _iso_date(text: str) -> date | None:
    """A calendar-valid ``YYYY-MM-DD`` (not ISO's other spellings)."""
    if not _DATE.fullmatch(text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _fields(source: str) -> list[tuple[str, str]] | None:
    """``name=value`` pairs separated by ``;``; None when any part is not a
    pair or a name repeats."""
    fields: list[tuple[str, str]] = []
    seen: set[str] = set()
    for part in source.split(";"):
        if not part.strip():
            continue
        name, separator, value = part.partition("=")
        name = name.strip()
        if not separator or not _NAME.fullmatch(name) or name in seen:
            return None
        seen.add(name)
        fields.append((name, value.strip()))
    return fields


def _declared_state(source: str) -> str | None:
    """The single ``state`` value, ``""`` when repeated (never ``active``),
    None when absent."""
    states = [
        value.strip()
        for name, _, value in (part.partition("=") for part in source.split(";"))
        if name.strip() == "state"
    ]
    return states[0] if len(states) == 1 else ("" if states else None)


def _metadata(fields: list[tuple[str, str]]) -> HabitMetadata | None:
    values = dict(fields)
    if any(name not in values for name in _REQUIRED):
        return None
    habit_id, key, state = values["id"], values["key"], values["state"]
    if not _TOKEN.fullmatch(habit_id) or not _TOKEN.fullmatch(key):
        return None
    if state not in HABIT_STATES:
        return None
    dates = [_iso_date(item.strip()) for item in values["dates"].split(",")]
    valid = [item for item in dates if item is not None]
    if len(valid) != len(dates) or len(set(valid)) != len(valid):
        return None
    extra = tuple((name, value) for name, value in fields if name not in _REQUIRED)
    return HabitMetadata(habit_id, key, tuple(sorted(valid)), state, extra)


def usable(text: str) -> str:
    """Live lines only, without their replay-metadata comment (#31 §4, §9)."""
    return "\n".join(
        line.raw[: line.comment_start - line.start].rstrip() if line.has_comment else line.raw
        for line in parse_topic(text)
        if line.live
    )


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
