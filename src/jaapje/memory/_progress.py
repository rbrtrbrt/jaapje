"""Provider-derived progress (#83): trusted snapshot types, their validation,
the managed-block codec and the per-connection summaries.

The provider's durable history (``pl_history``/player checkpoint) alone owns
progress. Memory never accepts progress from Gemini: the host hands each
snapshot the provider emits to ``MemoryWorker.submit_progress`` (or
``MemoryStore.apply_progress_snapshot``), which projects it into one managed
block inside a human-readable record (``books/`` for a book, one block per
edition in ``newspapers.md``). Every byte outside that block, i.e. the
user's annotations, is preserved.

Identity is the provider's exact ids, never title/author/date/cache paths
(those are discovery only): a book is ``(provider, book_id, edition_id)``
read at one known ``(artifact_id, source_version)``; an edition is ``(provider,
publication, format, edition_id)`` and its articles are ``(article_id,
source_version)`` inside it, so repeated fragment IDs of other editions stay
distinct. Unknown author/artifact/version/anchor is None, never inferred from
another record or an article hash. An unheard correction needs no artifact.

Ordering: ``revision`` is the provider's history revision, strictly
increasing across everything it emits. For one identity a lower revision is
``stale``, an equal one is ``unchanged`` (identical) or ``conflict``, and a
higher one replaces the managed block wholesale, so a genuine backward seek
(a newer revision with a lower position) is applied. An artifact is
immutable: a newer snapshot for the same ``artifact_id`` (books) or
``edition_id`` (editions) with a different known ``source_version`` is
``cross_version``. Unknown edition versions make no edition-wide version claim;
article artifact identities still cannot change source identity/version.

Each block ends with a checksum of its lines. A raw edit inside the block is
not playback history: it is a surfaced conflict (health
``progress_edited:<domain>``) and the next snapshot for that identity
rebuilds the block (``rebuilt``) regardless of the edited revision.
Deleting or corrupting a projection never touches provider history.
"""

import hashlib
import math
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Literal

from ._calendar import LOCAL_ZONE
from ._markdown import iter_lines

PROGRESS_SCHEMA = 1
"""The only snapshot schema this memory version projects."""
MAX_ID = 256
MAX_TEXT = 300

BEGIN = "<!-- jaapje:voortgang -->"
END = "<!-- /jaapje:voortgang -->"
CHECKSUM_KEY = "controle"

type ProgressOrigin = Literal["playback", "correction"]
"""``correction``: a validated provider/history correction by the user or
administrator; never proof that the audio was heard."""
type ProjectionStatus = Literal[
    "applied",
    "rebuilt",
    "unchanged",
    "stale",
    "cross_version",
    "out_of_window",
    "invalid",
    "conflict",
    "unavailable",
]


@dataclass(frozen=True, kw_only=True)
class ProgressAnchor:
    """Where the actual player is; every field only when the player knows it.

    ``position_seconds`` is artifact source time (never inferred acoustic
    timing); ``node_id``/``node_label`` a structural anchor such as a chapter.
    """

    position_seconds: float | None = None
    node_id: str | None = None
    node_label: str | None = None


@dataclass(frozen=True, kw_only=True)
class BookProgressSnapshot:
    """One book's provider history state; None denotes genuinely unknown data.

    ``unheard`` has no known anchor. A known anchor requires the exact artifact
    and source version; newer snapshots replace rather than inherit positions.
    """

    provider: str
    revision: int
    book_id: str
    edition_id: str
    artifact_id: str | None
    source_version: str | None
    title: str
    author: str | None
    """Title and author are discovery (filename/summary) only."""
    state: Literal["unheard", "in_progress", "completed"]
    anchor: ProgressAnchor | None
    listened_at: datetime
    """Provider checkpoint time (timezone-aware)."""
    origin: ProgressOrigin = "playback"
    correction_id: str | None = None
    """The provider's correction operation id; required iff ``origin`` is
    ``correction``."""
    schema: int = PROGRESS_SCHEMA
    scope: Literal["book", "chapter"] = "book"
    owner_book_id: str | None = None
    """A chapter keeps its exact node id in book_id, and its source owner here;
    the title is the chapter label, never an inferred parent-book title."""


@dataclass(frozen=True, kw_only=True)
class ArticleProgress:
    article_id: str
    source_version: str
    artifact_id: str | None
    """The local narration artifact, None when none was produced."""
    title: str
    state: Literal["in_progress", "finished"]
    position_seconds: float | None = None


@dataclass(frozen=True, kw_only=True)
class EditionProgressSnapshot:
    """Every article with progress (empty clears them); ``source_version`` is
    None unless the provider actually knows an edition-wide source version."""

    provider: str
    revision: int
    publication: str
    format: Literal["ekt", "spoken"]
    edition_id: str
    edition_date: date
    source_version: str | None
    articles: tuple[ArticleProgress, ...]
    listened_at: datetime
    origin: ProgressOrigin = "playback"
    correction_id: str | None = None
    schema: int = PROGRESS_SCHEMA


type ProgressSnapshot = BookProgressSnapshot | EditionProgressSnapshot


@dataclass(frozen=True, kw_only=True)
class ProjectionResult:
    """Outcome of one projection; ``reason`` is a fixed health-safe category
    and ``record`` the projected memory path (no titles in ``reason``)."""

    status: ProjectionStatus
    reason: str = ""
    record: str | None = None

    @property
    def failed(self) -> bool:
        """Whether health should show it: everything except a successful or
        idempotently ignored (stale/unchanged) snapshot."""
        return self.status not in {"applied", "rebuilt", "unchanged", "stale"}


@dataclass(frozen=True, kw_only=True)
class CurrentProgress:
    """Trusted current state for one connection's summaries, supplied by the
    host/provider from its focus and last-emitted state, never derived from
    memory filenames or timestamps.

    ``books``: the current book; empty when none, several when the provider
    cannot tell (an explicit tie). ``newspapers``: editions with progress;
    only those dated the local today are summarized. ``focus`` is the host's
    resumable content kind, if any. ``known`` False: the provider state is
    unknown (summaries say so instead of claiming nothing is in progress).
    """

    books: tuple[BookProgressSnapshot, ...] = ()
    newspapers: tuple[EditionProgressSnapshot, ...] = ()
    focus: Literal["book", "newspaper", "music"] | None = None
    known: bool = True


# --- validation --------------------------------------------------------------


def _single_line(text: str) -> bool:
    return not any(unicodedata.category(char) in {"Cc", "Cs", "Zl", "Zp"} for char in text)


def _identifier(value: object) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= MAX_ID
        and value == value.strip()
        and "|" not in value
        and _single_line(value)
    )


def _text(value: object) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value.strip()) <= MAX_TEXT
        and _single_line(value)
    )


def _revision(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _seconds(value: object) -> bool:
    return (
        value is None
        or (
            isinstance(value, int | float)
            and not isinstance(value, bool)
            and math.isfinite(value)
            and value >= 0
        )
    )


def _common(snapshot: ProgressSnapshot) -> str | None:
    if snapshot.schema != PROGRESS_SCHEMA:
        return "unsupported_schema"
    if not _identifier(snapshot.provider) or not _revision(snapshot.revision):
        return "invalid_identity"
    if snapshot.listened_at.tzinfo is None or snapshot.listened_at.utcoffset() is None:
        return "invalid_time"
    if snapshot.origin not in {"playback", "correction"}:
        return "invalid_origin"
    if (snapshot.origin == "correction") != (snapshot.correction_id is not None):
        return "invalid_origin"
    if snapshot.correction_id is not None and not _identifier(snapshot.correction_id):
        return "invalid_origin"
    return None


def validate_book(snapshot: BookProgressSnapshot) -> str | None:
    """None when projectable, else a fixed reason category."""
    if problem := _common(snapshot):
        return problem
    ids = (snapshot.book_id, snapshot.edition_id)
    optional_ids = (snapshot.artifact_id, snapshot.source_version)
    if not all(_identifier(value) for value in ids) or any(
        value is not None and not _identifier(value) for value in optional_ids
    ):
        return "invalid_identity"
    if snapshot.scope not in {"book", "chapter"}:
        return "invalid_scope"
    if snapshot.scope == "chapter":
        if not _identifier(snapshot.owner_book_id):
            return "invalid_identity"
    elif snapshot.owner_book_id is not None:
        return "invalid_identity"
    if not _text(snapshot.title) or (snapshot.author is not None and not _text(snapshot.author)):
        return "invalid_text"
    if snapshot.state not in {"unheard", "in_progress", "completed"}:
        return "invalid_state"
    anchor = snapshot.anchor
    if anchor is None:
        return None
    if (
        snapshot.state == "unheard"
        or snapshot.artifact_id is None
        or snapshot.source_version is None
    ) and any(
        value is not None for value in (anchor.position_seconds, anchor.node_id, anchor.node_label)
    ):
        return "invalid_position"
    if not _seconds(anchor.position_seconds):
        return "invalid_position"
    if anchor.node_id is not None and not _identifier(anchor.node_id):
        return "invalid_position"
    if anchor.node_label is not None and not _text(anchor.node_label):
        return "invalid_position"
    return None


def validate_edition(snapshot: EditionProgressSnapshot) -> str | None:
    if problem := _common(snapshot):
        return problem
    ids = (snapshot.publication, snapshot.edition_id)
    if not all(_identifier(value) for value in ids) or snapshot.format not in {"ekt", "spoken"}:
        return "invalid_identity"
    if snapshot.source_version is not None and not _identifier(snapshot.source_version):
        return "invalid_identity"
    if isinstance(snapshot.edition_date, datetime):
        return "invalid_identity"
    seen: set[tuple[str, str]] = set()
    for article in snapshot.articles:
        key = (article.article_id, article.source_version)
        if not _identifier(article.article_id) or not _identifier(article.source_version):
            return "invalid_identity"
        if article.artifact_id is not None and not _identifier(article.artifact_id):
            return "invalid_identity"
        if key in seen:
            return "duplicate_article"
        seen.add(key)
        if not _text(article.title) or article.state not in {"in_progress", "finished"}:
            return "invalid_text"
        if not _seconds(article.position_seconds):
            return "invalid_position"
    return None


# --- managed block codec -----------------------------------------------------

_FIELD_LINE = re.compile(r"- (?P<key>[a-z_]+): (?P<value>.*)")


def seconds_text(value: float) -> str:
    """Source time as stored: milliseconds at most, integral as int."""
    rounded = round(float(value), 3)
    return str(int(rounded)) if rounded.is_integer() else f"{rounded:.3f}".rstrip("0")


def _checksum(lines: Sequence[str]) -> str:
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()[:16]


def render_block(lines: Sequence[str], newline: str) -> str:
    """BEGIN, the body lines, their checksum and END, each newline-terminated."""
    body = [*lines, f"- {CHECKSUM_KEY}: {_checksum(lines)}"]
    return newline.join([BEGIN, *body, END]) + newline


@dataclass(frozen=True)
class Block:
    """One managed block; ``start``/``end`` span BEGIN through END's newline."""

    start: int
    end: int
    fields: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    intact: bool = True
    """False after a raw edit: the checksum no longer matches its lines."""
    text: str = ""

    def one(self, key: str) -> str | None:
        values = self.fields.get(key, [])
        return values[0] if len(values) == 1 else None


@dataclass(frozen=True)
class Blocks:
    blocks: tuple[Block, ...] = ()
    malformed: bool = False
    """An unterminated block or a body line that is not a field/heading:
    never rewritten (it may hold annotations), only surfaced."""


def parse_blocks(text: str) -> Blocks:
    blocks: list[Block] = []
    open_at: int | None = None
    body: list[str] = []
    for offset, line in iter_lines(text):
        stripped = line.rstrip()
        if open_at is None:
            if stripped == BEGIN:
                open_at, body = offset, []
            elif stripped == END:
                return Blocks(tuple(blocks), malformed=True)
            continue
        if stripped == BEGIN:
            return Blocks(tuple(blocks), malformed=True)
        if stripped != END:
            body.append(line)
            continue
        end = offset + len(line)
        if text.startswith("\r\n", end):
            end += 2
        elif text.startswith("\n", end):
            end += 1
        block = _block(open_at, end, body, text[open_at:end])
        if block is None:
            return Blocks(tuple(blocks), malformed=True)
        blocks.append(block)
        open_at = None
    return Blocks(tuple(blocks), malformed=open_at is not None)


def _block(start: int, end: int, body: list[str], text: str) -> Block | None:
    fields: dict[str, list[str]] = {}
    lines = [line for line in body if not line.startswith("## ")]
    if len(body) - len(lines) > 1 or (len(lines) != len(body) and not body[0].startswith("## ")):
        return None
    for line in lines:
        match = _FIELD_LINE.fullmatch(line)
        if match is None:
            return None
        fields.setdefault(match["key"], []).append(match["value"])
    if not body or not body[-1].startswith(f"- {CHECKSUM_KEY}: "):
        return Block(start, end, fields, intact=False, text=text)
    intact = fields.get(CHECKSUM_KEY) == [_checksum(body[:-1])]
    return Block(start, end, fields, intact=intact, text=text)


def newline_of(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def splice(text: str, start: int, end: int, replacement: str) -> str:
    return text[:start] + replacement + text[end:]


def append_block(text: str, block: str, newline: str) -> str:
    """``block`` after the existing text, separated by one blank line."""
    if not text:
        return block
    ends = 2 if text.endswith(newline * 2) else 1 if text.endswith("\n") else 0
    return text + newline * (2 - ends) + block


@dataclass(frozen=True)
class Ordering:
    status: ProjectionStatus
    reason: str = ""


def order(existing: Block, rendered: str) -> Ordering:
    """Rebuild/replace a projection only after trusted ledger authorization.

    Revisions and source bindings belong to ``_progress_state``; editable
    managed fields never authorize stale or cross-version snapshots.
    """
    if not existing.intact:
        return Ordering("rebuilt", "edited_projection")
    if existing.text.replace("\r\n", "\n") == rendered.replace("\r\n", "\n"):
        return Ordering("unchanged")
    return Ordering("applied")


# --- per-connection summaries --------------------------------------------------


def _clock(seconds: float) -> str:
    whole = int(seconds)
    hours, rest = divmod(whole, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def _book(book: BookProgressSnapshot) -> str:
    anchor = book.anchor or ProgressAnchor()
    where: list[str] = []
    if anchor.node_label is not None:
        where.append(anchor.node_label)
    if anchor.position_seconds is not None:
        where.append(f"brontijd {_clock(anchor.position_seconds)}")
    position = ", ".join(where) if where else "positie onbekend"
    state = "uit" if book.state == "completed" else position
    if book.scope == "chapter" and book.state == "completed":
        state = "fragment afgerond; voortgang van het hele boek onbekend"
    if book.state == "unheard":
        state = "niet beluisterd; positie onbekend"
    if book.origin == "correction":
        state += " (gecorrigeerd, niet per se beluisterd)"
    listened = book.listened_at.astimezone(LOCAL_ZONE).strftime("%Y-%m-%d %H:%M")
    by = f"van {book.author}" if book.author is not None else "(auteur onbekend)"
    title = f'"{book.title}"'
    if book.scope == "chapter":
        title = f"hoofdstuk/fragment {title} (boek-id {book.owner_book_id})"
    return f'{title} {by}: {state}; laatst bijgewerkt {listened}'


def _book_line(current: CurrentProgress | None) -> str:
    if current is None or not current.known:
        return (
            "- Huidig boek: onbekend; de voortgang kon niet worden opgehaald. Zeg dat eerlijk "
            "en zeg niet dat er geen boek is."
        )
    if not current.books:
        return "- Huidig boek: geen boek in gebruik."
    if len(current.books) == 1:
        return f"- Huidig boek: {_book(current.books[0])}."
    return (
        "- Huidig boek onduidelijk: "
        + "; ".join(_book(book) for book in current.books)
        + ". Vraag welk boek de gebruiker bedoelt; kies niet zelf."
    )


def _newspaper_line(current: CurrentProgress | None, today: date) -> str:
    if current is None or not current.known:
        return (
            f"- Krant van vandaag ({today.isoformat()}): onbekend; de voortgang kon niet "
            "worden opgehaald. Zeg niet dat er nog niets beluisterd is."
        )
    editions = [e for e in current.newspapers if e.edition_date == today and e.articles]
    if not editions:
        return f"- Krant van vandaag ({today.isoformat()}): nog niets beluisterd."
    parts: list[str] = []
    for edition in editions:
        finished = sum(1 for article in edition.articles if article.state == "finished")
        started = len(edition.articles) - finished
        part = f"{edition.publication} ({edition.format}): {finished} artikel(en) uitgeluisterd"
        if started:
            part += f", {started} begonnen"
        if edition.origin == "correction":
            part += " (gecorrigeerd, niet per se beluisterd)"
        parts.append(part)
    return f"- Krant van vandaag ({today.isoformat()}): " + "; ".join(parts) + "."


_FOCUS = {"book": "het boek", "newspaper": "de krant", "music": "de muziek"}


def summary(current: CurrentProgress | None, today: date) -> str:
    """The progress section: one line per kind, plus the resume rule."""
    lines = [_book_line(current), _newspaper_line(current, today)]
    if current is not None and current.known and current.focus is not None:
        lines.append(
            f"- Zegt de gebruiker alleen je naam, bied dan aan verder te gaan met "
            f"{_FOCUS[current.focus]}; begin pas nadat hij ja zegt."
        )
    return (
        "## Huidige voortgang\n\nVan de speler, niet uit de geheugenbestanden. Begin nooit "
        "zelf met afspelen.\n\n" + "\n".join(lines)
    )
