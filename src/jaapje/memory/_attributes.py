"""Person-attribute registry (``person-attributes.md``): canonical names and aliases.

Only unindented ``- name: beschrijving`` bullets are names; an indented
``- aliases: a, b`` bullet maps those aliases to the name above it. Rejected
(``xxx``) lines are not names; a rejected name and its aliases stay blocked.
Names are compared after ``normalize_name``; similar words are never merged.
"""

import re
from dataclasses import dataclass, field

from ._layout import ATTRIBUTE_REGISTRY, STARTER_ATTRIBUTES
from ._markdown import iter_lines, line_marker, normalize_name
from ._storage import StorageError, read_file

_BULLET = re.compile(r"(?P<indent>[ \t]*)[-*+][ \t]+(?P<body>.*)")
_ENTRY = re.compile(
    r"(?:(?:!!!|xxx(?![0-9a-z]))[ \t]*)*(?P<key>[^:]+?)[ \t]*:[ \t]*(?P<value>.*)", re.I
)
_VALID_NAME = re.compile(r"[^\W\d_][^\W_]*(?:_[^\W_]+)*")
MAX_NAME_LENGTH = 40


def attribute_names(root_fd: int | None) -> list[str] | None:
    """Registered canonical names in file order; None when the registry is
    unreadable (unsafe, oversized or not UTF-8), [] when it is absent."""
    if root_fd is None:
        return []
    try:
        data = read_file(root_fd, ATTRIBUTE_REGISTRY)
        return [] if data is None else list(parse_registry(data).names)
    except StorageError, UnicodeDecodeError:
        return None


@dataclass(frozen=True)
class Known:
    """A registered canonical name, matched exactly or through an alias."""

    name: str


@dataclass(frozen=True)
class Unknown:
    """A valid name the registry does not know: accepted and appended."""

    name: str


@dataclass(frozen=True)
class Blocked:
    """The administrator rejected this name (``xxx``): never re-registered."""

    name: str


@dataclass(frozen=True)
class AmbiguousAlias:
    """A registered alias of several canonical names: the registry needs repair."""

    name: str
    targets: tuple[str, ...]


@dataclass(frozen=True)
class Invalid:
    """Not usable as an attribute name (punctuation, digits first, too long)."""


type Resolution = Known | Unknown | Blocked | AmbiguousAlias | Invalid


@dataclass(frozen=True)
class Registry:
    """The registry as read under the writer lock. ``data`` is None when the
    file is absent; ``text`` is then the starter vocabulary, which a write
    recreates so that no person field ever uses an unregistered name."""

    data: bytes | None
    text: str
    names: tuple[str, ...]
    aliases: dict[str, tuple[str, ...]] = field(default_factory=dict[str, tuple[str, ...]])
    rejected: frozenset[str] = frozenset()

    def resolve(self, raw: str) -> Resolution:
        """Exact canonical match, then a registered alias, else a new name."""
        name = normalize_name(raw)
        if name in self.names:
            return Known(name)
        targets = self.aliases.get(name, ())
        if len(targets) == 1:
            return Known(targets[0])
        if targets:
            return AmbiguousAlias(name, targets)
        if name in self.rejected:
            return Blocked(name)
        # A name read as a ``!!!``/``xxx`` marker (``xxx_hobby``) would hide its own field.
        if (
            len(name) > MAX_NAME_LENGTH
            or not _VALID_NAME.fullmatch(name)
            or line_marker(f"- {name}: -") is not None
        ):
            return Invalid()
        return Unknown(name)


def parse_registry(data: bytes | None) -> Registry:
    """Parse registry bytes (None: absent); ``UnicodeDecodeError`` if not UTF-8."""
    text = STARTER_ATTRIBUTES if data is None else data.decode("utf-8")
    names: dict[str, None] = {}
    aliases: dict[str, dict[str, None]] = {}
    rejected: set[str] = set()
    owner: str | None = None
    owner_rejected = False
    for _, line in iter_lines(text):
        bullet = _BULLET.fullmatch(line)
        entry = _ENTRY.fullmatch(bullet["body"]) if bullet else None
        if bullet is None or entry is None:
            if line.strip() and not line[:1].isspace():
                owner = None
            continue
        key = normalize_name(entry["key"])
        if not bullet["indent"]:
            owner, owner_rejected = key, line_marker(line) == "rejected"
            if owner_rejected:
                rejected.add(key)
            else:
                names[key] = None
        elif key == "aliases" and owner is not None and line_marker(line) != "rejected":
            for alias in filter(None, (normalize_name(a) for a in entry["value"].split(","))):
                if owner_rejected:
                    rejected.add(alias)
                else:
                    aliases.setdefault(alias, {})[owner] = None
    return Registry(
        data,
        text,
        tuple(names),
        {alias: tuple(owners) for alias, owners in aliases.items()},
        frozenset(rejected - names.keys()),
    )
