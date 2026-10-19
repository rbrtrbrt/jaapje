"""Book and newspaper progress: ``updateBookProgress``/``setNewspaperProgress``
writers and the owned-field snapshots behind the current-progress summaries.

Books are one record per book, ``books/<title>_<author>.md``: the two filename
fields are the discovery identity (reserved characters percent-encoded
reversibly) and the body holds the owned progress fields. Resolution matches
title and author exactly (Unicode/case/whitespace-insensitive), never a
similar edition. ``newspapers.md`` in the memory root holds the read article
IDs per edition (source + ISO edition date); every write prunes editions older
than the seven-local-calendar-day horizon, the explicit exception to "no
automatic deletion". Progress is independent of cached audio: cache paths are
never identities here.
"""

import math
import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from ._index import DomainIndex, Namespace, scan_domain
from ._markdown import Field, append_field, iter_lines, owned_fields, replace_value
from ._preferences import CATALOG
from ._results import JsonScalar, MemoryResult
from ._storage import (
    RecordChangedError,
    StorageError,
    directory,
    publish,
    read_file,
    revision,
    write_atomic,
)

BOOKS = "books"
NEWSPAPERS = "newspapers.md"
LOCAL_ZONE = ZoneInfo("Europe/Amsterdam")
HORIZON_DAYS = 7
"""Editions kept: today and the six local calendar days before it."""
SUPPORTED_NEWSPAPERS = CATALOG["default_newspaper"].choices
MAX_ARTICLE_ID = 256
_NAME_MAX = 255
"""Filesystem limit in bytes, checked for the pinned variant too."""

_IDENTITY_KEYS = ("title", "author")
_PROGRESS_KEYS = ("chapter", "position_seconds", "last_played_at")
_BOOK_KEYS = _IDENTITY_KEYS + _PROGRESS_KEYS
_ESCAPE = re.compile(r"%([0-9A-F]{2})")
_INTEGER = re.compile(r"[0-9]+")
_SECONDS = re.compile(r"[0-9]+(?:\.[0-9]+)?")
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_EDITION = re.compile(r"##[ \t]+(?P<source>\S+)[ \t]+(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2})[ \t]*")
_SECTION = re.compile(r"#{1,2}(?:[ \t]|$)")
NEWSPAPERS_TEXT = (
    "# Kranten\n\nGelezen artikelen per editie (krant en datum). Edities ouder dan "
    f"{HORIZON_DAYS} dagen worden bij het opslaan automatisch verwijderd.\n"
)


def local_date(moment: datetime) -> date:
    """The Europe/Amsterdam calendar date of ``moment``."""
    return moment.astimezone(LOCAL_ZONE).date()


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


def _decode_field(field: str) -> str | None:
    if not field or "%" in _ESCAPE.sub("", field):
        return None
    return _ESCAPE.sub(lambda match: chr(int(match[1], 16)), field)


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
    """One book's owned progress fields; chapter/position None when absent or
    unreadable."""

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
    ``invalid`` lists records whose ``last_played_at`` cannot be trusted."""

    played: tuple[BookProgress, ...] = ()
    invalid: tuple[str, ...] = ()
    readable: bool = True

    def current(self) -> tuple[BookProgress, ...]:
        """Books with the greatest ``last_played_at``: one, or a tie to surface."""
        if not self.played:
            return ()
        latest = max(book.played_at for book in self.played)
        return tuple(book for book in self.played if book.played_at == latest)


def _single(fields: list[Field], key: str) -> str | None:
    active = _active(fields)
    if len(active) != 1 or not _valid_value(key, active[0].value):
        return None
    return active[0].value


def _progress(record: str, name: str, text: str) -> BookProgress | None:
    """None when the book has never been played; ``ValueError`` when its
    ``last_played_at`` is duplicated or malformed."""
    fields = _fields(text)
    if not _active(fields["last_played_at"]):
        return None
    played = _single(fields["last_played_at"], "last_played_at")
    if played is None:
        raise ValueError(record)
    played_at = _played_at(played)
    assert played_at is not None
    identity = book_identity(name)
    title = _single(fields["title"], "title") or (identity[0] if identity else record)
    author = _single(fields["author"], "author") or (identity[1] if identity else "onbekend")
    chapter = _single(fields["chapter"], "chapter")
    return BookProgress(
        record,
        title,
        author,
        None if chapter is None else int(chapter),
        _single(fields["position_seconds"], "position_seconds"),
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


# --- setNewspaperProgress ---------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class SetNewspaperProgress:
    """``setNewspaperProgress``: one article of one edition has been read."""

    source: str
    date: str
    article_id: str


@dataclass(frozen=True)
class ValidNewspaperProgress:
    source: str
    edition: date
    article_id: str


def validate_newspaper_progress(
    command: SetNewspaperProgress, today: date
) -> ValidNewspaperProgress | MemoryResult:
    """Check the complete request against the local ``today``, before any I/O."""
    sources = {source.casefold(): source for source in SUPPORTED_NEWSPAPERS}
    source = sources.get(command.source.strip().casefold())
    if source is None:
        return MemoryResult(
            status="invalid_input",
            message=f"Onbekende krant: {command.source}. Er is niets opgeslagen.",
            choices=SUPPORTED_NEWSPAPERS,
        )
    raw = command.date.strip()
    try:
        edition = date.fromisoformat(raw) if _ISO_DATE.fullmatch(raw) else None
    except ValueError:
        edition = None
    if edition is None:
        return _invalid("De editiedatum moet een echte datum zijn als JJJJ-MM-DD.")
    if edition > today:
        return _invalid(f"De editie van {edition} ligt in de toekomst.")
    if edition < horizon_start(today):
        return _invalid(
            f"De editie van {edition} is ouder dan {HORIZON_DAYS} dagen; die wordt niet bewaard."
        )
    article = command.article_id.strip()
    if not article or len(article) > MAX_ARTICLE_ID or not _single_line(article):
        return _invalid("Geef het artikel-ID van de krant ongewijzigd, als tekst op één regel.")
    return ValidNewspaperProgress(source, edition, article)


def horizon_start(today: date) -> date:
    """Oldest edition date still kept on ``today`` (local calendar days)."""
    return today - timedelta(days=HORIZON_DAYS - 1)


@dataclass(frozen=True)
class Edition:
    source: str
    date: date
    start: int
    end: int
    """Offsets of the section from its heading to the next heading."""
    articles: tuple[str, ...]
    """Read article IDs in file order, without duplicates or rejected lines."""
    rejected: frozenset[str]


@dataclass(frozen=True)
class Newspapers:
    """Parsed ``newspapers.md``. ``malformed`` lists edition headings that
    name an unsupported paper or an impossible date, or repeat an edition."""

    editions: tuple[Edition, ...] = ()
    malformed: tuple[str, ...] = ()

    def edition(self, source: str, day: date) -> Edition | None:
        return next((e for e in self.editions if (e.source, e.date) == (source, day)), None)

    def on(self, day: date) -> tuple[Edition, ...]:
        return tuple(edition for edition in self.editions if edition.date == day)


def _edition_identity(match: re.Match[str]) -> tuple[str, date] | None:
    """(source, date) of an edition heading; None for an unsupported paper or
    an impossible date."""
    sources = {source.casefold(): source for source in SUPPORTED_NEWSPAPERS}
    source = sources.get(match["source"].casefold())
    try:
        day = date.fromisoformat(match["date"])
    except ValueError:
        return None
    return None if source is None else (source, day)


def parse_newspapers(text: str) -> Newspapers:
    """Edition sections run from a ``## <krant> <JJJJ-MM-DD>`` heading to the
    next ``#``/``##`` heading; other sections and prose are left alone."""
    headings = [(offset, line) for offset, line in iter_lines(text) if _SECTION.match(line)]
    editions: list[Edition] = []
    malformed: list[str] = []
    for number, (start, line) in enumerate(headings):
        match = _EDITION.fullmatch(line)
        if match is None:
            continue
        identity = _edition_identity(match)
        if identity is None or any((e.source, e.date) == identity for e in editions):
            malformed.append(line.strip())
            continue
        end = headings[number + 1][0] if number + 1 < len(headings) else len(text)
        fields = owned_fields(text[start:end], ("article",))
        articles = dict.fromkeys(f.value for f in fields if f.marker != "rejected" and f.value)
        rejected = frozenset(f.value for f in fields if f.marker == "rejected")
        editions.append(Edition(*identity, start, end, tuple(articles), rejected))
    return Newspapers(tuple(editions), tuple(malformed))


def newspaper_snapshot(root_fd: int | None) -> Newspapers | None:
    """Parsed ``newspapers.md`` (empty when absent); None when unreadable."""
    if root_fd is None:
        return Newspapers()
    try:
        data = read_file(root_fd, NEWSPAPERS)
        return Newspapers() if data is None else parse_newspapers(data.decode("utf-8"))
    except StorageError, UnicodeDecodeError:
        return None


def write_newspaper_progress(
    root_fd: int, request: ValidNewspaperProgress, today: date
) -> MemoryResult:
    """Mark one article read and prune old editions; call with the writer
    lock held. Marking an already-read article changes nothing but pruning."""
    expected = read_file(root_fd, NEWSPAPERS)
    try:
        text = NEWSPAPERS_TEXT if expected is None else expected.decode("utf-8")
    except UnicodeDecodeError:
        return _newspapers_conflict("is onleesbaar (geen geldige tekst)")
    papers = parse_newspapers(text)
    if papers.malformed:
        return _newspapers_conflict(
            "bevat ongeldige of dubbele edities (" + "; ".join(papers.malformed) + ")"
        )
    edition = papers.edition(request.source, request.edition)
    if edition is not None and request.article_id in edition.rejected:
        return MemoryResult(
            status="protected",
            message="De beheerder heeft dit artikel als niet gelezen gemarkeerd; dat wordt "
            "niet opnieuw opgeslagen.",
            record=NEWSPAPERS,
        )
    newline = "\r\n" if "\r\n" in text else "\n"
    oldest = horizon_start(today)
    edits = [(e.start, e.end, "") for e in papers.editions if e.date < oldest]
    already = edition is not None and request.article_id in edition.articles
    if edition is None:
        ends = 2 if text.endswith(newline * 2) else 1 if text.endswith("\n") else 0
        gap = newline * (2 - ends)
        section = f"## {request.source} {request.edition.isoformat()}{newline}"
        line = f"- article: {request.article_id}{newline}"
        edits.append((len(text), len(text), gap + section + line))
    elif not already:
        at = edition.start + len(text[edition.start : edition.end].rstrip())
        edits.append((at, at, f"{newline}- article: {request.article_id}"))
    for start, end, replacement in sorted(edits, reverse=True):
        text = text[:start] + replacement + text[end:]
    data = text.encode("utf-8")
    if data != expected:
        if read_file(root_fd, NEWSPAPERS) != expected:
            raise RecordChangedError
        write_atomic(root_fd, NEWSPAPERS, data)
    pruned = sum(1 for e in papers.editions if e.date < oldest)
    return _newspaper_ok(request, data, already=already, pruned=pruned)


def _newspapers_conflict(problem: str) -> MemoryResult:
    return MemoryResult(
        status="conflict",
        message=f"{NEWSPAPERS} {problem}; de beheerder moet dit herstellen. Er is niets veranderd.",
        record=NEWSPAPERS,
    )


def _newspaper_ok(
    request: ValidNewspaperProgress, data: bytes, *, already: bool, pruned: int
) -> MemoryResult:
    edition = f"{request.source} van {request.edition.isoformat()}"
    if already:
        message = f"Dat artikel van {edition} stond al als gelezen genoteerd."
    else:
        message = f"Genoteerd: dat artikel van {edition} is gelezen."
    payload: dict[str, JsonScalar] = {
        "source": request.source,
        "date": request.edition.isoformat(),
        "article_id": request.article_id,
        "pruned_editions": pruned,
    }
    return MemoryResult(
        status="ok", message=message, record=NEWSPAPERS, revision=revision(data), data=payload
    )
