"""Book progress: ``updateBookProgress`` and the owned-field snapshot behind
the current-book summary.

Books are one record per book, ``books/<title>_<author>.md``: the two filename
fields are the discovery identity and the body holds the owned progress
fields. The encoder writes ``%`` as ``%25``, ``_`` as ``%5F`` and a leading
``.``/``#`` as ``%2E``/``%23``; decoding reverses only those escapes, so any
other ``%`` in a caregiver's filename stays literal. Resolution matches title
and author exactly (Unicode/case/whitespace-insensitive), never a similar
edition. Progress is independent of cached audio: cache paths are never
identities here.
"""

import math
import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from ._index import DomainIndex, Namespace, scan_domain
from ._markdown import Field, append_field, owned_fields, replace_value
from ._results import MemoryResult
from ._storage import RecordChangedError, StorageError, directory, publish, read_file, revision

BOOKS = "books"
_NAME_MAX = 255
"""Filesystem limit in bytes, checked for the pinned variant too."""

_IDENTITY_KEYS = ("title", "author")
_PROGRESS_KEYS = ("chapter", "position_seconds", "last_played_at")
_BOOK_KEYS = _IDENTITY_KEYS + _PROGRESS_KEYS
_ESCAPES = {"%25": "%", "%5f": "_"}
_LEADING_ESCAPES = {"%2e": ".", "%23": "#"}
_ESCAPE = re.compile(r"%(?:25|5[fF])")
_INTEGER = re.compile(r"[0-9]+")
_SECONDS = re.compile(r"[0-9]+(?:\.[0-9]+)?")


def _fold(text: str) -> str:
    """Identity comparison: NFC, case-folded, whitespace runs collapsed."""
    return " ".join(unicodedata.normalize("NFC", text).casefold().split())


def _single_line(text: str) -> bool:
    return not any(unicodedata.category(char) in {"Cc", "Cs", "Zl", "Zp"} for char in text)


def _encode_field(text: str) -> str:
    encoded = "".join(f"%{ord(char):02X}" if char in "%_" else char for char in text)
    if encoded.startswith((".", "#")):
        encoded = f"%{ord(encoded[0]):02X}{encoded[1:]}"
    return encoded


def _decode_field(field: str) -> str:
    """Reverse ``_encode_field``'s escapes only (case-insensitively)."""
    prefix = _LEADING_ESCAPES.get(field[:3].lower())
    if prefix is not None:
        field = field[3:]
    decoded = _ESCAPE.sub(lambda match: _ESCAPES[match[0].lower()], field)
    return decoded if prefix is None else prefix + decoded


def book_identity(name: str) -> tuple[str, str] | None:
    """(title, author) from ``[_]<title>_<author>.md``; None for other names."""
    fields = name.removesuffix(".md").removeprefix("_").split("_")
    if len(fields) != 2:
        return None
    title, author = (_decode_field(field) for field in fields)
    return (title, author) if title and author else None


def book_filename(title: str, author: str) -> str:
    return f"{_encode_field(title)}_{_encode_field(author)}.md"


def _label(name: str) -> str | None:
    identity = book_identity(name)
    return None if identity is None else f'"{identity[0]}" van {identity[1]}'


NAMESPACE = Namespace(BOOKS, "Boeken", "geen boeken bekend", label=_label)


# --- updateBookProgress -----------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class UpdateBookProgress:
    """``updateBookProgress``: the model's book, author, chapter and position
    in seconds within the chapter (JSON numbers, validated here)."""

    book: str
    author: str
    chapter: int | float
    position: int | float


@dataclass(frozen=True)
class ValidBookProgress:
    title: str
    author: str
    chapter: int
    position: str
    """Canonical stored seconds, e.g. ``125`` or ``125.5``."""
    seconds: int | float


def _invalid(message: str) -> MemoryResult:
    return MemoryResult(status="invalid_input", message=f"{message} Er is niets opgeslagen.")


def _book_text(value: str, what: str) -> str | MemoryResult:
    text = unicodedata.normalize("NFC", value).strip()
    if not text or text in {".", ".."} or "/" in text or not _single_line(text):
        return _invalid(f"Geef de {what} van het boek als gewone tekst op één regel.")
    return text


def _chapter(value: int | float) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return None
        value = int(value)
    return value if value >= 1 else None


def _seconds(value: int | float) -> tuple[str, int | float] | None:
    """Finite seconds >= 0, kept to milliseconds; integral values as ints."""
    if isinstance(value, bool) or not math.isfinite(value) or value < 0:
        return None
    rounded = round(float(value), 3)
    if rounded.is_integer():
        return str(int(rounded)), int(rounded)
    return format(Decimal(repr(rounded)).normalize(), "f"), rounded


def validate_book_progress(command: UpdateBookProgress) -> ValidBookProgress | MemoryResult:
    """Check the complete request before any storage access."""
    title = _book_text(command.book, "titel")
    if isinstance(title, MemoryResult):
        return title
    author = _book_text(command.author, "schrijver")
    if isinstance(author, MemoryResult):
        return author
    if len(f"_{book_filename(title, author)}".encode()) > _NAME_MAX:
        return _invalid("De titel en schrijver zijn samen te lang voor een bestandsnaam.")
    chapter = _chapter(command.chapter)
    if chapter is None:
        return _invalid("Het hoofdstuk moet een geheel getal van 1 of hoger zijn.")
    seconds = _seconds(command.position)
    if seconds is None:
        return _invalid("De positie moet een aantal seconden van 0 of meer zijn.")
    return ValidBookProgress(title, author, chapter, *seconds)


def played_at_text(moment: datetime) -> str:
    """``last_played_at`` as stored: UTC ISO 8601 to the second."""
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def _valid_value(key: str, value: str) -> bool:
    match key:
        case "chapter":
            return bool(_INTEGER.fullmatch(value)) and int(value) >= 1
        case "position_seconds":
            return bool(_SECONDS.fullmatch(value))
        case "last_played_at":
            return _played_at(value) is not None
        case _:
            return bool(value)


def _played_at(value: str) -> datetime | None:
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def _fields(text: str) -> dict[str, list[Field]]:
    fields: dict[str, list[Field]] = {key: [] for key in _BOOK_KEYS}
    for field in owned_fields(text, _BOOK_KEYS):
        fields[field.key].append(field)
    return fields


def _active(fields: list[Field]) -> list[Field]:
    return [field for field in fields if field.marker != "rejected"]


def write_book_progress(
    root_fd: int, request: ValidBookProgress, played_at: datetime
) -> MemoryResult:
    """Publish one validated book position; call with the writer lock held.
    ``played_at`` is the trusted source time of the originating input."""
    with directory(root_fd, BOOKS, create=True) as dir_fd:
        assert dir_fd is not None
        listing = scan_domain(root_fd, NAMESPACE)
        if not listing.readable:
            raise StorageError("storage_error")
        return _write_book(root_fd, dir_fd, listing, request, played_at_text(played_at))


def _same_book(name: str, request: ValidBookProgress) -> bool:
    identity = book_identity(name)
    return identity is not None and (_fold(identity[0]), _fold(identity[1])) == (
        _fold(request.title),
        _fold(request.author),
    )


def _book_conflict(record: str, problem: str) -> MemoryResult:
    return MemoryResult(
        status="conflict",
        message=f"{record} {problem}; de beheerder moet dit herstellen. Er is niets veranderd.",
        record=record,
    )


def _write_book(
    root_fd: int, dir_fd: int, listing: DomainIndex, request: ValidBookProgress, played: str
) -> MemoryResult:
    matches = [entry for entry in listing.entries if _same_book(entry.name, request)]
    if any(_same_book(name, request) for name in listing.refused):
        record = f"{BOOKS}/{book_filename(request.title, request.author)}"
        return _book_conflict(record, "is niet veilig leesbaar")
    if len(matches) > 1:
        records = tuple(entry.record for entry in matches)
        return MemoryResult(
            status="conflict",
            message="Dit boek staat meer dan eens in het geheugen ("
            + ", ".join(records)
            + "); de beheerder moet er één van maken. Er is niets veranderd.",
            choices=records,
        )
    if matches:
        name = matches[0].name
        identity = book_identity(name)
        assert identity is not None
        expected = read_file(dir_fd, name)
        if expected is None:
            raise RecordChangedError
        try:
            text = expected.decode("utf-8")
        except UnicodeDecodeError:
            return _book_conflict(f"{BOOKS}/{name}", "is onleesbaar (geen geldige tekst)")
    else:
        name, expected = book_filename(request.title, request.author), None
        identity = (request.title, request.author)
        text = f"# {request.title}\n- title: {request.title}\n- author: {request.author}\n"
    values = {
        "chapter": str(request.chapter),
        "position_seconds": request.position,
        "last_played_at": played,
    }
    planned = _plan_book(f"{BOOKS}/{name}", text, identity, values)
    if isinstance(planned, MemoryResult):
        return planned
    data = planned.encode("utf-8")
    if data != expected:
        bare = name.removeprefix("_")
        publish(root_fd, BOOKS, dir_fd, name, data, expected=expected, absent=(bare, f"_{bare}"))
    return _book_ok(f"{BOOKS}/{name}", data, identity, request, played)


def _plan_book(
    record: str, text: str, identity: tuple[str, str], values: dict[str, str]
) -> str | MemoryResult:
    """``text`` with the progress fields set, or why it must not change."""
    fields = _fields(text)
    for key in _BOOK_KEYS:
        active = _active(fields[key])
        if len(active) > 1:
            return _book_conflict(record, f"bevat {key} meer dan eens")
        if key in _IDENTITY_KEYS:
            wanted = identity[_IDENTITY_KEYS.index(key)]
            if active and _fold(active[0].value) != _fold(wanted):
                return _book_conflict(record, f"heeft een {key} die niet bij de bestandsnaam past")
            continue
        if active and not _valid_value(key, active[0].value):
            return _book_conflict(record, f"heeft een onleesbare {key}")
        if active and active[0].marker == "authoritative" and active[0].value != values[key]:
            return MemoryResult(
                status="protected",
                message=f"De beheerder heeft {key} in {record} vastgelegd; dat kan alleen de "
                "beheerder wijzigen. Er is niets veranderd.",
                record=record,
            )
        if any(field.value == values[key] for field in fields[key] if field.marker == "rejected"):
            return MemoryResult(
                status="protected",
                message=f"De beheerder heeft {key} = {values[key]} in {record} afgewezen; die "
                "waarde wordt niet opgeslagen.",
                record=record,
            )
    replaced = sorted(
        ((_active(fields[key])[0], value) for key, value in values.items() if _active(fields[key])),
        key=lambda item: item[0].start,
        reverse=True,
    )
    for field, value in replaced:
        text = replace_value(text, field, value)
    for key, value in values.items():
        if not _active(fields[key]):
            text = append_field(text, key, value)
    return text


def _book_ok(
    record: str,
    data: bytes,
    identity: tuple[str, str],
    request: ValidBookProgress,
    played: str,
) -> MemoryResult:
    title, author = identity
    return MemoryResult(
        status="ok",
        message=f'Opgeslagen: "{title}" van {author}, hoofdstuk {request.chapter}, '
        f"{request.position} seconden in het hoofdstuk.",
        record=record,
        revision=revision(data),
        data={
            "book": title,
            "author": author,
            "chapter": request.chapter,
            "position_seconds": request.seconds,
            "last_played_at": played,
        },
    )


@dataclass(frozen=True)
class BookProgress:
    """One book's owned progress fields; chapter/position None when absent."""

    record: str
    title: str
    author: str
    chapter: int | None
    position: str | None
    played_at: datetime


@dataclass(frozen=True)
class BookSnapshot:
    """Progress of every readable book record (pinned or not), read only from
    owned fields. ``readable`` is False when the domain itself is unreadable;
    ``invalid`` lists records with a duplicated or malformed owned field."""

    played: tuple[BookProgress, ...] = ()
    invalid: tuple[str, ...] = ()
    readable: bool = True

    def current(self) -> tuple[BookProgress, ...]:
        """Books with the greatest ``last_played_at``: one, or a tie to surface."""
        if not self.played:
            return ()
        latest = max(book.played_at for book in self.played)
        return tuple(book for book in self.played if book.played_at == latest)


def _owned(fields: list[Field], key: str, record: str) -> str | None:
    """The single active value of ``key``; None when absent, ``ValueError``
    when duplicated or malformed (a repairable conflict, never "unknown")."""
    active = _active(fields)
    if not active:
        return None
    if len(active) > 1 or not _valid_value(key, active[0].value):
        raise ValueError(record)
    return active[0].value


def _progress(record: str, name: str, text: str) -> BookProgress | None:
    """None when the book has never been played; ``ValueError`` when any
    owned field is duplicated or malformed."""
    fields = _fields(text)
    owned = {key: _owned(fields[key], key, record) for key in _BOOK_KEYS}
    played_at = None if owned["last_played_at"] is None else _played_at(owned["last_played_at"])
    if played_at is None:
        return None
    identity = book_identity(name)
    chapter = owned["chapter"]
    return BookProgress(
        record,
        owned["title"] or (identity[0] if identity else record),
        owned["author"] or (identity[1] if identity else "onbekend"),
        None if chapter is None else int(chapter),
        owned["position_seconds"],
        played_at,
    )


def book_snapshot(root_fd: int | None, listing: DomainIndex) -> BookSnapshot:
    """Owned progress fields of every indexed book, never their prose."""
    if not listing.readable:
        return BookSnapshot(readable=False)
    played: list[BookProgress] = []
    invalid: list[str] = []
    try:
        with directory(root_fd, BOOKS, create=False) as dir_fd:
            for entry in listing.entries:
                try:
                    data = None if dir_fd is None else read_file(dir_fd, entry.name)
                    if data is None:
                        continue
                    progress = _progress(entry.record, entry.name, data.decode("utf-8"))
                except StorageError, UnicodeDecodeError, ValueError:
                    invalid.append(entry.record)
                    continue
                if progress is not None:
                    played.append(progress)
    except StorageError:
        return BookSnapshot(readable=False)
    return BookSnapshot(tuple(played), tuple(invalid))
