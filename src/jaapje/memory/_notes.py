"""Notes (#47): ``addNote``/``removeNote`` with stable numbers and absolute dates.

One pinned note per file, ``notes/_<id> <topic>.md``. Numbers are reserved in
operational Markdown outside discovery (``notes.md`` in the configured state
directory, see ``_state``) before the note is created, together with the
provider call ID: redelivery of one call never creates a second note, and a
removed or failed number is never reused (gaps are fine). Unreadable state
refuses creation rather than guessing a number and is a health conflict.

Fail closed (D15): ``MemoryStore.initialize`` creates the state on a fresh
install and records that in the memory root (``MARKER``, a dotfile outside
discovery). Afterwards missing state (the file or its whole directory), like
corrupt or unreadable state, blocks ``addNote`` until the administrator runs
``MemoryStore.repair_note_state`` with a next number above every existing
note; numbering never silently restarts above the notes that happen to
exist, since removed numbers would recur. Reads, removal and other domains
keep working.

Dates: ISO dates and Dutch ``vandaag``, ``morgen``, ``overmorgen``,
``over N dagen`` resolve in Europe/Amsterdam from the originating input's
trusted time (``CallContext.input_at``), never handler time, and are written
into the note as ISO dates. Bare weekdays and other date wording that this
grammar does not cover are returned for clarification, never guessed; every
such result states the input's local date so the model can ask and convert.
"""

import re
import unicodedata
from dataclasses import dataclass, replace
from datetime import UTC, date, timedelta
from pathlib import Path
from urllib.parse import quote, unquote

from ..provenance import CallContext
from ._calendar import local_date
from ._index import Namespace, scan_domain
from ._markdown import line_marker, owned_fields
from ._results import JsonScalar, MemoryResult, unavailable
from ._state import open_state
from ._storage import (
    PublishUncertainError,
    StorageError,
    directory,
    publish,
    read_file,
    revision,
    withdraw,
    write_atomic,
)

DOMAIN = "notes"
STATE_NAME = "notes.md"
STATE_CONFLICT = "corrupt_state:notes"
STATE_UNREADABLE = "unreadable_state:notes"
STATE_MISSING = "missing_state:notes"
MARKER = ".note-numbers"
"""Memory-root dotfile: note allocation state has been initialized."""
MARKER_TEXT = (
    b"Notitienummers zijn in gebruik genomen; hun administratie staat in de operationele "
    b"map (notes.md). Niet verwijderen.\n"
)
MAX_TEXT = 500
MAX_TOPIC = 60
MAX_FILENAME_BYTES = 200
MAX_DAYS = 365
DATE_CHOICES = ("JJJJ-MM-DD", "vandaag", "morgen", "overmorgen", "over N dagen")
WEEKDAYS = ("maandag", "dinsdag", "woensdag", "donderdag", "vrijdag", "zaterdag", "zondag")

_NOTE_NAME = re.compile(r"_?(?P<id>\d+)(?: (?P<topic>.+))?\.md")
_CALL = re.compile(r"(?P<call>\S+) = (?P<id>[1-9]\d*)")
_POSITIVE = re.compile(r"[1-9]\d*")

_NUMBER_WORDS = {
    "een": 1,
    "één": 1,
    "twee": 2,
    "drie": 3,
    "vier": 4,
    "vijf": 5,
    "zes": 6,
    "zeven": 7,
    "acht": 8,
    "negen": 9,
    "tien": 10,
    "elf": 11,
    "twaalf": 12,
    "dertien": 13,
    "veertien": 14,
}
_OFFSETS = {"vandaag": 0, "morgen": 1, "overmorgen": 2}
_RELATIVE = re.compile(
    r"\b(?:(?P<word>vandaag|overmorgen|morgen)|over\s+(?P<count>\d+|"
    + "|".join(sorted(_NUMBER_WORDS, key=len, reverse=True))
    + r")\s+dag(?:en)?)\b",
    re.IGNORECASE,
)
_PREPOSITIONS = frozenset({"op", "tot", "vanaf", "voor", "na", "sinds", "uiterlijk", "per"})
"""A resolved date after one of these words needs no extra ``op``."""
_MORNING = frozenset({"de", "het", "elke", "iedere", "een", "welke"})
"""``de morgen``, ``elke morgen``: ``morgen`` as "morning", not a date."""
_EITHER_MORNING = frozenset({"deze", "die"})
"""``deze morgen``/``die morgen``: this morning or tomorrow; clarify."""
_RECURRING = frozenset({"elke", "iedere"})
"""``elke maandag`` names a recurring weekday, not one date."""
_WEEKDAY = re.compile(
    rf"\b(?P<day>{'|'.join(WEEKDAYS)})(?:ochtend|middag|avond|nacht)?\b", re.IGNORECASE
)
_DATED = re.compile(r"[ \t,]+(?P<iso>\d{4}-\d{2}-\d{2})(?![\d-])")
"""An ISO date directly after a weekday: ``dinsdag 2026-10-20`` is not bare."""
_QUANTITY = (
    r"(?:\d+|een\s+paar|een\s+aantal|een\s+halve?|anderhalve?|enkele|"
    + "|".join(sorted(_NUMBER_WORDS, key=len, reverse=True))
    + r"|\w+(?:tien|tig))"
)
_UNITS = r"(?:dag|dagen|week|weken|maand|maanden|jaar|jaren|uur|uren|minuut|minuten|kwartier)"
_MONTHS = "januari|februari|maart|april|mei|juni|juli|augustus|september|oktober|november|december"
_UNSUPPORTED = re.compile(
    "|".join(
        [
            r"\b(?:eer)?gisteren\b",
            r"\b(?:straks|binnenkort|zometeen|weekend)\b",
            r"\bvan(?:ochtend|morgen|middag|avond|nacht)\b",
            r"\b(?:over)?morgen(?:ochtend|middag|avond|nacht)\b",
            rf"\bover\s+{_QUANTITY}\s+{_UNITS}\b",
            r"\b(?:volgende|komende|aanstaande|vorige|afgelopen|deze|dit)\s+(?:week|maand|jaar)\b",
            r"\b(?:volgend|komend|vorig)\s+jaar\b",
            rf"\b\d{{1,2}}(?:e|de|ste)?\s+(?:{_MONTHS})\b",
            r"(?<![\d-])\d{1,2}[-/]\d{1,2}[-/]\d{2,4}(?![\d-])",
        ]
    ),
    re.IGNORECASE,
)
_ISO_LIKE = re.compile(r"(?<![\d-])\d{4}-\d{1,2}-\d{1,2}(?![\d-])")

STATE_HEADER = """# Notitiebeheer

Automatisch bijgehouden door Jaapje: het volgende notitienummer en welke aanvraag welk \
nummer kreeg. Niet bewerken; een notitienummer wordt nooit opnieuw gebruikt.
"""


@dataclass(frozen=True)
class AddNote:
    """``addNote``: ``text`` as the user asked; ``topic`` an optional short
    filename topic (default: the first words of the text)."""

    text: str
    topic: str | None = None


@dataclass(frozen=True)
class RemoveNote:
    """``removeNote``: the note's stable number."""

    id: int


@dataclass(frozen=True)
class ValidNote:
    text: str
    """One escaped line with every supported date resolved to ISO."""
    topic: str
    """Filename-safe topic."""
    created_at: str
    call_id: str | None
    """Percent-encoded provider call ID; None when Gemini sent none."""


@dataclass(frozen=True)
class _State:
    data: bytes | None
    next_id: int
    calls: dict[str, int]


def note_number(name: str) -> int | None:
    """The stable number in a note filename, e.g. 42 for ``_42 Tandarts.md``."""
    match = _NOTE_NAME.fullmatch(name)
    return int(match["id"]) if match else None


def _label(name: str) -> str | None:
    match = _NOTE_NAME.fullmatch(name)
    if match is None:
        return None
    topic = match["topic"]
    return f"notitie {int(match['id'])}" + (f": {unquote(topic)}" if topic else "")


NAMESPACE = Namespace(DOMAIN, "Notities", "geen notities", label=_label)


def _field_text(text: str) -> str:
    """One line of field data: Unicode line breaks and whitespace runs become
    single spaces and control characters disappear, so text can never start
    a new field, marker or heading."""
    collapsed = " ".join(unicodedata.normalize("NFC", text).split())
    return "".join(char for char in collapsed if unicodedata.category(char) != "Cc")


def _previous_word(text: str, start: int) -> str:
    match = re.search(r"(\S+)\s+$", text[:start])
    return match[1].casefold() if match else ""


def _today(today: date) -> str:
    return f"Vandaag is {WEEKDAYS[today.weekday()]} {today.isoformat()}."


def _unsupported(phrase: str, today: date) -> MemoryResult:
    return MemoryResult(
        status="ambiguous",
        message=f"{_today(today)} '{phrase}' kan niet als vaste datum worden vastgelegd. "
        "Schrijf de bedoelde datum als JJJJ-MM-DD of gebruik vandaag, morgen, overmorgen of "
        "over N dagen; is niet zeker welke datum de gebruiker bedoelt, vraag het hem dan. "
        "Er is niets opgeslagen.",
        choices=DATE_CHOICES,
    )


def _bare_weekday(phrase: str, weekday: int, today: date) -> MemoryResult:
    """Ask which date: offer the weekday's next occurrence after today."""
    upcoming = today + timedelta(days=(weekday - today.weekday()) % 7 or 7)
    return MemoryResult(
        status="ambiguous",
        message=f"{_today(today)} '{phrase}' is geen datum. Vraag de gebruiker welke datum hij "
        f"bedoelt, bijvoorbeeld of hij {WEEKDAYS[weekday]} {upcoming.isoformat()} bedoelt, en sla "
        "de notitie daarna op met die datum als JJJJ-MM-DD. Er is niets opgeslagen.",
        choices=(upcoming.isoformat(), *DATE_CHOICES),
    )


def _weekday_mismatch(phrase: str, day: date, today: date) -> MemoryResult:
    return MemoryResult(
        status="ambiguous",
        message=f"{_today(today)} '{phrase}' klopt niet: {day.isoformat()} is een "
        f"{WEEKDAYS[day.weekday()]}. Vraag de gebruiker welke datum hij bedoelt. Er is niets "
        "opgeslagen.",
        choices=DATE_CHOICES,
    )


def _weekday_problem(text: str, today: date) -> MemoryResult | None:
    """A bare weekday, or one contradicting the ISO date right after it;
    ``elke maandag`` and ``dinsdag 2026-10-20`` are fine."""
    for match in _WEEKDAY.finditer(text):
        if _previous_word(text, match.start()) in _RECURRING:
            continue
        weekday = WEEKDAYS.index(match["day"].casefold())
        dated = _DATED.match(text, match.end())
        if dated is None:
            return _bare_weekday(match[0], weekday, today)
        try:
            day = date.fromisoformat(dated["iso"])
        except ValueError:
            continue  # reported as an invalid date
        if day.weekday() != weekday:
            return _weekday_mismatch(f"{match[0]} {dated['iso']}", day, today)
    return None


def resolve_dates(text: str, today: date) -> str | MemoryResult:
    """Replace the supported relative dates in one escaped line by ISO dates
    relative to ``today``; anything else that names a date needs clarification."""
    parts: list[str] = []
    last = 0
    for match in _RELATIVE.finditer(text):
        previous = _previous_word(text, match.start())
        word = (match["word"] or "").casefold()
        if word == "morgen" and previous in _MORNING:
            continue
        if word == "morgen" and previous in _EITHER_MORNING:
            return _unsupported(f"{previous} {match[0]}", today)
        if match["count"] is None:
            days = _OFFSETS[word]
        else:
            count = match["count"].casefold()
            days = _NUMBER_WORDS[count] if count in _NUMBER_WORDS else int(count)
            if not 1 <= days <= MAX_DAYS:
                return _unsupported(match[0], today)
        iso = (today + timedelta(days=days)).isoformat()
        prefix = "" if previous in _PREPOSITIONS else ("Op " if match[0][0].isupper() else "op ")
        parts += [text[last : match.start()], prefix + iso]
        last = match.end()
    resolved = "".join([*parts, text[last:]])
    if problem := _weekday_problem(resolved, today):
        return problem
    if unsupported := _UNSUPPORTED.search(resolved):
        return _unsupported(unsupported[0], today)
    for match in _ISO_LIKE.finditer(resolved):
        try:
            date.fromisoformat(match[0])
        except ValueError:
            return MemoryResult(
                status="invalid_input",
                message=f"{_today(today)} {match[0]} is geen geldige datum; gebruik JJJJ-MM-DD. "
                "Er is niets opgeslagen.",
            )
    return resolved


def _topic(raw: str) -> str:
    """A readable, filename-safe topic: at most ``MAX_TOPIC`` characters at a
    word boundary; ``%`` and ``/`` percent-encoded reversibly."""
    topic = raw.strip(" .,;:!?'\"")
    if len(topic) > MAX_TOPIC:
        cut = topic[:MAX_TOPIC]
        topic = (cut.rsplit(" ", 1)[0] if " " in cut else cut).rstrip(" .,;:!?'\"")
    encoded = re.sub(r"[%/]", lambda match: quote(match[0], safe=""), topic or "notitie")
    while len(encoded.encode("utf-8")) > MAX_FILENAME_BYTES:
        encoded = encoded[:-1].rstrip()
    return encoded


def validate_note(command: AddNote, context: CallContext) -> ValidNote | MemoryResult:
    """Check and resolve the complete request before any storage access."""
    text = _field_text(command.text)
    if not text:
        return MemoryResult(
            status="invalid_input", message="De notitie is leeg. Er is niets opgeslagen."
        )
    if len(text) > MAX_TEXT:
        return MemoryResult(
            status="invalid_input",
            message=f"De notitie is te lang (meer dan {MAX_TEXT} tekens); vat hem korter samen. "
            "Er is niets opgeslagen.",
        )
    today = local_date(context.input_at)
    resolved = resolve_dates(text, today)
    if isinstance(resolved, MemoryResult):
        return resolved
    topic = _field_text(command.topic or "")
    if topic:
        checked = resolve_dates(topic, today)
        if isinstance(checked, MemoryResult):
            return replace(
                checked,
                message=f"Het probleem zit in het onderwerp '{topic}', niet in de tekst van de "
                f"notitie. {checked.message} Een onderwerp zonder datum is ook goed.",
            )
        topic = checked
    else:
        # Derived from the already resolved text: no relative dates remain.
        topic = " ".join(resolved.split()[:4])
    created_at = context.input_at.astimezone(UTC).replace(microsecond=0).isoformat()
    call_id = quote(context.call_id, safe="") if context.call_id else None
    return ValidNote(resolved, _topic(topic), created_at, call_id)


def validate_removal(command: RemoveNote) -> RemoveNote | MemoryResult:
    if command.id < 1:
        return MemoryResult(
            status="invalid_input",
            message="Een notitienummer is een geheel getal vanaf 1. Er is niets verwijderd.",
        )
    return command


def _parse_state(data: bytes | None) -> _State | None:
    """The allocation state; None when it exists but is corrupt."""
    if data is None:
        return _State(None, 1, {})
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    fields = owned_fields(text, {"next_id", "call"})
    next_ids = [field.value for field in fields if field.key == "next_id"]
    if len(next_ids) != 1 or not _POSITIVE.fullmatch(next_ids[0]):
        return None
    calls: dict[str, int] = {}
    for field in fields:
        if field.key != "call":
            continue
        match = _CALL.fullmatch(field.value)
        if match is None or match["call"] in calls:
            return None
        calls[match["call"]] = int(match["id"])
    return _State(data, int(next_ids[0]), calls)


def _render_state(next_id: int, calls: dict[str, int]) -> bytes:
    lines = [f"- next_id: {next_id}", *(f"- call: {call} = {n}" for call, n in calls.items())]
    return (STATE_HEADER + "\n" + "\n".join(lines) + "\n").encode("utf-8")


def _initialized(root_fd: int) -> bool:
    """Evidence that allocation state existed: the marker or any note."""
    if read_file(root_fd, MARKER) is not None:
        return True
    notes, refused = _numbered(root_fd)
    return bool(notes or refused)


def _mark_initialized(root_fd: int) -> None:
    if read_file(root_fd, MARKER) is None:
        write_atomic(root_fd, MARKER, MARKER_TEXT)


def initialize_state(root_fd: int, state_dir: Path) -> None:
    """Startup: create the state on a fresh install, mark existing state as
    initialized, and never recreate state that went missing. Propagate safe
    storage categories to initialization health; reads and unrelated domains
    remain usable even when allocation state cannot be published."""
    with open_state(state_dir, create=True) as files:
        assert files is not None
        if files.read(STATE_NAME) is None:
            if _initialized(root_fd):
                return
            files.publish(STATE_NAME, _render_state(1, {}), expected=None)
        _mark_initialized(root_fd)


def state_conflicts(root_fd: int | None, state_dir: Path) -> frozenset[str]:
    """Health categories (no contents) for allocation state that blocks
    ``addNote``: missing after initialization, corrupt or unreadable."""
    try:
        with open_state(state_dir, create=False) as state:
            data = None if state is None else state.read(STATE_NAME)
        if data is None:
            missing = root_fd is not None and _initialized(root_fd)
            return frozenset({STATE_MISSING}) if missing else frozenset()
    except StorageError:
        return frozenset({STATE_UNREADABLE})
    return frozenset() if _parse_state(data) is not None else frozenset({STATE_CONFLICT})


def repair_state(root_fd: int, state_dir: Path, next_id: int) -> MemoryResult:
    """Explicit administrator repair of missing or corrupt allocation state;
    call with the writer lock held. Call deduplication history is not
    recoverable and restarts empty."""
    if isinstance(next_id, bool) or next_id < 1:
        return MemoryResult(
            status="invalid_input", message="Het volgende notitienummer moet 1 of hoger zijn."
        )
    with open_state(state_dir, create=True) as files:
        assert files is not None
        data = files.read(STATE_NAME)
        if data is not None and _parse_state(data) is not None:
            return MemoryResult(
                status="conflict",
                message="De administratie van de notitienummers is in orde; er is niets "
                "hersteld.",
            )
        notes, refused = _numbered(root_fd)
        highest = max([n for n, _ in notes] + refused, default=0)
        if next_id <= highest:
            return MemoryResult(
                status="invalid_input",
                message=f"Notitie {highest} bestaat al; kies een volgend nummer hoger dan "
                f"{highest}. Er is niets hersteld.",
            )
        files.publish(STATE_NAME, _render_state(next_id, {}), expected=data)
        _mark_initialized(root_fd)
    return MemoryResult(
        status="ok",
        message=f"De administratie van de notitienummers is hersteld; de volgende notitie "
        f"krijgt nummer {next_id}.",
        data={"next_id": next_id},
    )


def _numbered(root_fd: int) -> tuple[list[tuple[int, str]], list[int]]:
    """(number and filename of every note record, numbers of refused
    note-shaped entries such as symlinks)."""
    listing = scan_domain(root_fd, NAMESPACE)
    if not listing.readable:
        raise StorageError("storage_error")
    notes = [(n, e.name) for e in listing.entries if (n := note_number(e.name)) is not None]
    refused = [n for name in listing.refused if (n := note_number(name)) is not None]
    return notes, refused


def _note_text(number: int, request: ValidNote) -> str:
    return (
        f"# Notitie {number}\n"
        f"- id: {number}\n"
        f"- created_at: {request.created_at}\n"
        f"- text: {request.text}\n"
    )


def _note_data(number: int, data: bytes) -> dict[str, JsonScalar]:
    fields = {
        field.key: field.value
        for field in owned_fields(data.decode("utf-8", "replace"), {"text", "created_at"})
    }
    return {"id": number, **fields}


def add_note(root_fd: int, state_dir: Path, request: ValidNote) -> MemoryResult:
    """Reserve a number (with the call ID), then create the pinned note; call
    with the writer lock held."""
    with (
        open_state(state_dir, create=True) as state_files,
        directory(root_fd, DOMAIN, create=True) as notes_fd,
    ):
        assert state_files is not None and notes_fd is not None
        raw = state_files.read(STATE_NAME)
        if raw is None and _initialized(root_fd):
            return MemoryResult(
                status="conflict",
                message="De administratie van de notitienummers ontbreekt; de beheerder moet "
                "die herstellen. Er is niets opgeslagen.",
            )
        state = _parse_state(raw)
        if state is None:
            return MemoryResult(
                status="conflict",
                message="De administratie van de notitienummers is beschadigd; de beheerder "
                "moet die herstellen. Er is niets opgeslagen.",
            )
        notes, refused = _numbered(root_fd)
        if request.call_id is not None and request.call_id in state.calls:
            return _redelivered(notes_fd, state.calls[request.call_id], notes)
        used = [n for n, _ in notes] + refused + list(state.calls.values())
        number = max([state.next_id, *(n + 1 for n in used)])
        calls = dict(state.calls)
        if request.call_id is not None:
            calls[request.call_id] = number
        try:
            state_files.publish(STATE_NAME, _render_state(number + 1, calls), expected=state.data)
        except PublishUncertainError:
            return unavailable("storage_error")
        _mark_initialized(root_fd)
        name = f"_{number} {request.topic}.md"
        data = _note_text(number, request).encode("utf-8")
        publish(root_fd, DOMAIN, notes_fd, name, data, expected=None)
        return MemoryResult(
            status="ok",
            message=f"Opgeslagen als notitie {number}: {request.text}",
            record=f"{DOMAIN}/{name}",
            revision=revision(data),
            data={"id": number, "text": request.text, "created_at": request.created_at},
        )


def _redelivered(notes_fd: int, number: int, notes: list[tuple[int, str]]) -> MemoryResult:
    """The same provider call again: report the earlier outcome, never create."""
    names = [name for n, name in notes if n == number]
    data = read_file(notes_fd, names[0]) if len(names) == 1 else None
    if data is None:
        return MemoryResult(
            status="not_found",
            message=f"Dit verzoek is al eerder verwerkt als notitie {number}, maar die notitie "
            "bestaat nu niet; er is niets opnieuw opgeslagen.",
        )
    record = f"{DOMAIN}/{names[0]}"
    return MemoryResult(
        status="ok",
        message=f"Dit verzoek was al opgeslagen als notitie {number}; er is niets dubbel "
        "opgeslagen.",
        record=record,
        revision=revision(data),
        data=_note_data(number, data),
    )


def remove_note(root_fd: int, request: RemoveNote) -> MemoryResult:
    """Delete exactly the note with this number; call with the writer lock held."""
    number = request.id
    with directory(root_fd, DOMAIN, create=False) as notes_fd:
        notes, refused = ([], []) if notes_fd is None else _numbered(root_fd)
        names = [name for n, name in notes if n == number]
        if number in refused or len(names) > 1:
            return MemoryResult(
                status="conflict",
                message=f"Notitie {number} staat dubbel of onveilig in het geheugen; de "
                "beheerder moet dit herstellen. Er is niets verwijderd.",
            )
        data = read_file(notes_fd, names[0]) if notes_fd is not None and names else None
        if notes_fd is None or data is None:
            current = [f"{DOMAIN}/{name}" for _, name in notes if name not in names]
            return MemoryResult(
                status="not_found",
                message=f"Notitie {number} bestaat niet (meer); er is niets verwijderd."
                + (f" Huidige notities: {', '.join(current)}." if current else ""),
                choices=tuple(current),
            )
        record = f"{DOMAIN}/{names[0]}"
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        ids = [] if text is None else owned_fields(text, {"id"})
        if text is None or len(ids) > 1 or (ids and ids[0].value != str(number)):
            return MemoryResult(
                status="conflict",
                message=f"{record} is onleesbaar of heeft een ander nummer in de tekst; de "
                "beheerder moet dit herstellen. Er is niets verwijderd.",
                record=record,
            )
        if any(line_marker(line) == "authoritative" for line in text.splitlines()):
            return MemoryResult(
                status="protected",
                message=f"De beheerder heeft notitie {number} vastgelegd; alleen de beheerder "
                "kan die verwijderen. Er is niets verwijderd.",
                record=record,
            )
        withdraw(root_fd, DOMAIN, notes_fd, names[0], expected=data)
        return MemoryResult(
            status="ok",
            message=f"Notitie {number} is verwijderd.",
            record=record,
            data={"id": number},
        )
