"""Byte-preserving parsing of owned ``- key: value`` fields and human markers.

Documents are never round-tripped through a renderer: edits splice only an
owned field's value span, leaving prose, comments and whitespace intact.
"""

import re
import unicodedata
from collections.abc import Collection, Iterator
from dataclasses import dataclass
from typing import Literal

type Marker = Literal["authoritative", "rejected"]

_STRUCTURE = re.compile(r"(?:[-*+>]|\d+\.|#{1,6})(?=\s|$)")
_MARKER_SOURCE = r"(?:!!!|xxx(?![0-9a-z]))"
_MARKER = re.compile(_MARKER_SOURCE, re.IGNORECASE)
_FIELD = re.compile(
    rf"[ \t]*[-*+][ \t]+(?:{_MARKER_SOURCE}[ \t]*)*(?P<key>[^:]+?)[ \t]*:[ \t]*(?P<value>.*?)[ \t]*",
    re.IGNORECASE,
)


def normalize_name(text: str) -> str:
    """NFC, case-folded, whitespace/hyphen runs collapsed to one underscore."""
    folded = unicodedata.normalize("NFC", text).casefold().strip()
    return re.sub(r"[\s\-_]+", "_", folded)


def iter_lines(text: str) -> Iterator[tuple[int, str]]:
    """Yield (offset, line) without its ``\\n`` or ``\\r\\n`` terminator."""
    offset = 0
    for raw in text.split("\n"):
        yield offset, raw.removesuffix("\r")
        offset += len(raw) + 1


@dataclass(frozen=True)
class LinePrefix:
    """A line's leading structure; offsets index into that line.

    ``body`` follows whitespace and every structural token (where a marker is
    inserted); ``text`` follows the markers and their whitespace.
    """

    tokens: tuple[str, ...]
    markers: frozenset[str]
    body: int
    text: int

    @property
    def marker(self) -> Marker | None:
        """``xxx`` wins when a line carries both markers."""
        if "xxx" in self.markers:
            return "rejected"
        return "authoritative" if self.markers else None


def line_prefix(line: str) -> LinePrefix:
    """Strip whitespace, then structural tokens (repeatedly, so ``> - !!!``
    nests), then ``!!!``/``xxx`` markers."""
    position = len(line) - len(line.lstrip())
    tokens: list[str] = []
    while match := _STRUCTURE.match(line, position):
        tokens.append(match.group())
        position = len(line) - len(line[match.end() :].lstrip())
    body = position
    markers: set[str] = set()
    while match := _MARKER.match(line, position):
        markers.add(match.group().lower())
        position = len(line) - len(line[match.end() :].lstrip())
    return LinePrefix(tuple(tokens), frozenset(markers), body, position)


def line_marker(line: str) -> Marker | None:
    """``!!!``/``xxx`` after any whitespace and nested structural tokens."""
    return line_prefix(line).marker


def without_rejected_lines(text: str) -> str:
    return "\n".join(line for _, line in iter_lines(text) if line_marker(line) != "rejected")


@dataclass(frozen=True)
class Field:
    """One owned field; ``start``/``end`` delimit its value within the text."""

    key: str
    value: str
    marker: Marker | None
    start: int
    end: int


def owned_fields(text: str, keys: Collection[str]) -> list[Field]:
    fields: list[Field] = []
    for offset, line in iter_lines(text):
        match = _FIELD.fullmatch(line)
        if match is None:
            continue
        key = normalize_name(match["key"])
        if key in keys:
            fields.append(
                Field(
                    key=key,
                    value=match["value"],
                    marker=line_marker(line),
                    start=offset + match.start("value"),
                    end=offset + match.end("value"),
                )
            )
    return fields


def top_level_keys(text: str) -> list[str]:
    """Normalized keys of unindented, non-rejected ``- key: value`` bullets,
    in order and without duplicates (e.g. the attribute registry's names)."""
    keys: dict[str, None] = {}
    for _, line in iter_lines(text):
        match = _FIELD.fullmatch(line)
        if match and not line[:1].isspace() and line_marker(line) != "rejected":
            keys[normalize_name(match["key"])] = None
    return list(keys)


def replace_value(text: str, field: Field, value: str) -> str:
    return text[: field.start] + value + text[field.end :]


def append_field(text: str, key: str, value: str) -> str:
    newline = "\r\n" if "\r\n" in text else "\n"
    if text and not text.endswith("\n"):
        text += newline
    return f"{text}- {key}: {value}{newline}"
