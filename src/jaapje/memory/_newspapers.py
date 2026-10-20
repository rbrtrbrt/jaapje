"""Newspaper progress: ``setNewspaperProgress`` and today's-edition snapshot.

``newspapers.md`` in the memory root holds the read article IDs per edition
(source + ISO edition date) under ``## <krant> <JJJJ-MM-DD>`` headings. Every
write prunes editions older than the seven-local-calendar-day horizon, the
explicit exception to "no automatic deletion". Cache paths are never
identities here.
"""

import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from ._markdown import iter_lines, line_marker, owned_fields
from ._preferences import CATALOG
from ._results import JsonScalar, MemoryResult
from ._storage import RecordChangedError, StorageError, read_file, revision, write_atomic

NEWSPAPERS = "newspapers.md"
LOCAL_ZONE = ZoneInfo("Europe/Amsterdam")
HORIZON_DAYS = 7
"""Editions kept: today and the six local calendar days before it."""
SUPPORTED_NEWSPAPERS = CATALOG["default_newspaper"].choices
MAX_ARTICLE_ID = 256

_SOURCES = {source.casefold(): source for source in SUPPORTED_NEWSPAPERS}
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_EDITION = re.compile(
    r"##[ \t]+(?:(?:!!!|xxx(?![0-9a-z]))[ \t]*)*"
    r"(?P<source>\S+)[ \t]+(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2})[ \t]*",
    re.IGNORECASE,
)
_SECTION = re.compile(r"#{1,2}(?:[ \t]|$)")
NEWSPAPERS_TEXT = (
    "# Kranten\n\nGelezen artikelen per editie (krant en datum). Edities ouder dan "
    f"{HORIZON_DAYS} dagen worden bij het opslaan automatisch verwijderd.\n"
)


def local_date(moment: datetime) -> date:
    """The Europe/Amsterdam calendar date of ``moment``."""
    return moment.astimezone(LOCAL_ZONE).date()


def _invalid(message: str) -> MemoryResult:
    return MemoryResult(status="invalid_input", message=f"{message} Er is niets opgeslagen.")


def _single_line(text: str) -> bool:
    return not any(unicodedata.category(char) in {"Cc", "Cs", "Zl", "Zp"} for char in text)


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
    source = _SOURCES.get(command.source.strip().casefold())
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
    rejected_heading: bool = False


@dataclass(frozen=True)
class Newspapers:
    """Parsed ``newspapers.md``. ``malformed`` lists edition headings that
    name an unsupported paper or an impossible date, or repeat an edition."""

    editions: tuple[Edition, ...] = ()
    malformed: tuple[str, ...] = ()

    def edition(self, source: str, day: date) -> Edition | None:
        return next((e for e in self.editions if (e.source, e.date) == (source, day)), None)

    def on(self, day: date) -> tuple[Edition, ...]:
        return tuple(
            edition for edition in self.editions
            if edition.date == day and not edition.rejected_heading
        )


def _edition_identity(match: re.Match[str]) -> tuple[str, date] | None:
    """(source, date) of an edition heading; None for an unsupported paper or
    an impossible date."""
    source = _SOURCES.get(match["source"].casefold())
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
        rejected_heading = line_marker(line) == "rejected"
        editions.append(
            Edition(*identity, start, end, () if rejected_heading else tuple(articles),
                    rejected, rejected_heading)
        )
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
    if edition is not None and (
        edition.rejected_heading or request.article_id in edition.rejected
    ):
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
