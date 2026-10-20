"""People domain: the person filename codec, identity resolution and ``setPersonFact``.

One person per ``people/`` file named ``[_]Full name[_Alias…][_(relationship)].md``:
the first field is the full name, following fields are aliases, an optional
final parenthesised field is the relationship or role. Exactly one leading
``_`` pins. Literal ``%``, ``_``, ``(`` and ``)`` inside a field (and a leading
``.``/``#``, which would hide the file) are percent-encoded reversibly; path
separators, NUL, control characters and ``.``/``..`` fields are refused and a
filename that does not fit is refused, never truncated. Matching uses
NFC-normalized, case-folded names, aliases and relationships; spelling is
stored as given. Changing a full name or relationship, or adding aliases,
renames the file (``_renames``) with the body field updated and the pin kept;
a body whose identity fields disagree with its filename blocks ``setPersonFact``
for that person (pinning, an administrator action, keeps the bytes).
"""

import re
import unicodedata
from dataclasses import dataclass, replace
from datetime import date
from zoneinfo import ZoneInfo

from ..provenance import CallContext
from ._admin_lines import mark_changed
from ._attributes import AmbiguousAlias, Blocked, Invalid, Known, Registry, Unknown, parse_registry
from ._index import DomainIndex, IndexEntry, Namespace, scan_domain
from ._layout import ATTRIBUTE_REGISTRY
from ._markdown import (
    append_field,
    line_marker,
    line_prefix,
    normalize_name,
    owned_fields,
    replace_value,
)
from ._renames import RenameJournal, rename
from ._results import JsonScalar, MemoryResult, record_changed, unavailable
from ._storage import (
    PublishUncertainError,
    RecordChangedError,
    StorageError,
    directory,
    name_fits,
    publish,
    read_file,
    revision,
    write_atomic,
)

DOMAIN = "people"
PIN = "_"
SUFFIX = ".md"
FULL_NAME = "full_name"
ALIASES = "aliases"
RELATIONSHIP = "relationship"
NOTE = "note"
IDENTITY = frozenset({FULL_NAME, ALIASES, RELATIONSHIP})
"""Body fields mirrored by the filename; changing them is a rename (#46)."""
_BUILTIN = {
    FULL_NAME: FULL_NAME,
    "naam": FULL_NAME,
    "volledige_naam": FULL_NAME,
    ALIASES: ALIASES,
    "alias": ALIASES,
    "bijnaam": ALIASES,
    "bijnamen": ALIASES,
    "roepnaam": ALIASES,
}
"""Structural identity fields: part of every record, not registry attributes."""

_RESERVED = frozenset("%_()")
_HIDING = frozenset(".#")
_ENCODED = re.compile(r"%(25|5F|28|29|2E|23)", re.IGNORECASE)
_NOT_A_FIRST_NAME = frozenset(
    {"mijn", "m'n", "mn", "zijn", "z'n", "haar", "onze", "ons", "jouw", "je", "uw"}
    | {"de", "het", "een", "die", "dat", "deze", "dit"}
)
MAX_VALUE_LENGTH = 500
_LOCAL = ZoneInfo("Europe/Amsterdam")


def identity_key(text: str) -> str:
    """Matching form of a name, alias or relationship: NFC, case-folded,
    whitespace collapsed. Never fuzzier than that."""
    folded = unicodedata.normalize("NFC", unicodedata.normalize("NFC", text).casefold())
    return " ".join(folded.split())


def clean_field(text: str) -> str | None:
    """A discovery field as stored (NFC, whitespace collapsed, spelling kept);
    None when empty, ``.``/``..`` or containing a path separator or control
    character (including NUL)."""
    field = " ".join(unicodedata.normalize("NFC", text).split())
    if field in {"", ".", ".."}:
        return None
    if any(char in "/\\" or unicodedata.category(char) == "Cc" for char in field):
        return None
    return field


def _encode(field: str, *, leading: bool = False) -> str:
    return "".join(
        "".join(f"%{byte:02X}" for byte in char.encode())
        if char in _RESERVED or (leading and index == 0 and char in _HIDING)
        else char
        for index, char in enumerate(field)
    )


def _decode(field: str) -> str:
    return _ENCODED.sub(lambda match: chr(int(match[1], 16)), field)


@dataclass(frozen=True)
class PersonName:
    """A person's discovery fields, as parsed from or encoded into a filename."""

    full_name: str
    aliases: tuple[str, ...] = ()
    relationship: str | None = None

    def filename(self, *, pinned: bool = False) -> str:
        fields = [_encode(self.full_name, leading=True), *map(_encode, self.aliases)]
        if self.relationship is not None:
            fields.append(f"({_encode(self.relationship)})")
        return (PIN if pinned else "") + "_".join(fields) + SUFFIX

    @property
    def keys(self) -> frozenset[str]:
        names = (self.full_name, *self.aliases, *filter(None, (self.relationship,)))
        return frozenset(map(identity_key, names))

    def label(self) -> str:
        parts = [self.full_name]
        if self.aliases:
            parts.append("ook: " + ", ".join(self.aliases))
        if self.relationship is not None:
            parts.append("relatie: " + self.relationship)
        return "; ".join(parts)


def parse_filename(name: str) -> PersonName | None:
    """The discovery fields of a person filename; None when it does not follow
    the grammar (empty or unsafe field), so it is listed without a label."""
    if not name.endswith(SUFFIX):
        return None
    raw = name.removesuffix(SUFFIX).removeprefix(PIN).split("_")
    relationship: str | None = None
    if len(raw) > 1 and len(raw[-1]) >= 2 and raw[-1][0] == "(" and raw[-1][-1] == ")":
        relationship = clean_field(_decode(raw.pop()[1:-1]))
        if relationship is None:
            return None
    fields = [clean_field(_decode(field)) for field in raw]
    if any(field is None for field in fields):
        return None
    full_name, *aliases = (field for field in fields if field is not None)
    return PersonName(full_name, tuple(aliases), relationship)


def _label(name: str) -> str | None:
    parsed = parse_filename(name)
    return None if parsed is None else parsed.label()


NAMESPACE = Namespace(DOMAIN, "Personen", "geen personen bekend", label=_label)


def fits(dir_fd: int, filename: str) -> bool:
    """Whether ``filename`` and its pinned variant fit the filesystem's limit."""
    return name_fits(dir_fd, PIN + filename.removeprefix(PIN))


@dataclass(frozen=True)
class Person:
    entry: IndexEntry
    name: PersonName

    @property
    def record(self) -> str:
        return self.entry.record


@dataclass(frozen=True)
class Ambiguous:
    """Several people match: ask, never pick one."""

    people: tuple[Person, ...]


@dataclass(frozen=True)
class NoMatch:
    pass


def people(listing: DomainIndex) -> tuple[Person, ...]:
    """Every indexed record whose filename follows the person grammar."""
    return tuple(
        Person(entry, parsed)
        for entry in listing.entries
        if (parsed := parse_filename(entry.name)) is not None
    )


def resolve_person(listing: DomainIndex, query: str) -> Person | Ambiguous | NoMatch:
    """The person meant by ``query``: an indexed ``people/…`` path, or a full
    name, alias or relationship (exact after ``identity_key``)."""
    if query.startswith(f"{DOMAIN}/"):
        entry = listing.find(query.removeprefix(f"{DOMAIN}/"))
        parsed = None if entry is None else parse_filename(entry.name)
        return NoMatch() if entry is None or parsed is None else Person(entry, parsed)
    key = identity_key(query)
    matches = tuple(person for person in people(listing) if key in person.name.keys)
    if len(matches) == 1:
        return matches[0]
    return Ambiguous(matches) if matches else NoMatch()


def new_full_name(query: str) -> str | None:
    """``query`` as the full name of a new person, or None: a new person needs a
    capitalised first and a last name, never a role ("mijn zoon") or a lone
    nickname, and no parenthesised relationship."""
    name = clean_field(query)
    if name is None or "(" in name or ")" in name or line_marker(name) is not None:
        return None
    words = name.split()
    if len(words) < 2 or not words[0][0].isupper() or words[0].casefold() in _NOT_A_FIRST_NAME:
        return None
    return name


def field_value(text: str) -> str | None:
    """A value rendered as field data: control characters and line breaks
    become spaces, so it cannot start new lines, fields or markers."""
    spaced = "".join(
        " " if unicodedata.category(char) == "Cc" else char
        for char in unicodedata.normalize("NFC", text)
    )
    value = " ".join(spaced.split())
    return value if value and len(value) <= MAX_VALUE_LENGTH else None


_PHONE_TEXT = re.compile(r"\+?[0-9 ().\-/]+", re.ASCII)
_DUTCH_SIGNIFICANT = re.compile(r"(?:6[1-58]|[1-57][0-9])[0-9]{7}", re.ASCII)
"""Geographic (1-5, 7) or mobile (61-65, 68) Dutch numbers after the 0 or +31;
other ranges (08x, 09x) are not unambiguous personal numbers."""


def parse_phone(raw: str) -> str | None:
    """``+`` with 8–15 digits, or a Dutch 10-digit number as ``+31…``; letters,
    extensions and impossible prefix/length combinations are refused."""
    text = raw.strip()
    if not _PHONE_TEXT.fullmatch(text) or text.count("(") != text.count(")"):
        return None
    if text.startswith("+"):
        digits = re.sub(r"[^0-9]", "", text.replace("(0)", "", 1))
        if not 8 <= len(digits) <= 15 or digits[0] == "0":
            return None
        if digits.startswith("31") and not _DUTCH_SIGNIFICANT.fullmatch(digits[2:]):
            return None
        return "+" + digits
    digits = re.sub(r"[^0-9]", "", text)
    if digits[:1] == "0" and _DUTCH_SIGNIFICANT.fullmatch(digits[1:]):
        return "+31" + digits[1:]
    return None


_FULL_DATE = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})", re.ASCII)
_MONTH_DAY = re.compile(r"([0-9]{2})-([0-9]{2})", re.ASCII)


def parse_birthday(raw: str) -> str | None:
    """Calendar-valid ``YYYY-MM-DD`` or year-unknown ``MM-DD`` (29 February
    included, without inventing a year)."""
    text = raw.strip()
    full, month_day = _FULL_DATE.fullmatch(text), _MONTH_DAY.fullmatch(text)
    try:
        if full:
            date(int(full[1]), int(full[2]), int(full[3]))
        elif month_day:
            date(2000, int(month_day[1]), int(month_day[2]))
        else:
            return None
    except ValueError:
        return None
    return text


_FORMATS = {
    "phone": (
        parse_phone,
        "een nummer met + en landcode (8 tot 15 cijfers) of een Nederlands nummer van 10 "
        "cijfers, zonder letters of toestelnummer",
    ),
    "birthday": (parse_birthday, "JJJJ-MM-DD, of MM-DD als het jaar onbekend is"),
}


@dataclass(frozen=True, kw_only=True)
class SetPersonFact:
    """``setPersonFact``: the model's raw person, attribute and value."""

    name: str
    attribute: str
    value: str


@dataclass(frozen=True)
class PersonFact:
    """A shape-valid request; attribute and value meaning need the registry."""

    name: str
    attribute: str
    value: str


def validate_person_fact(command: SetPersonFact) -> PersonFact | MemoryResult:
    """Check the request's shape before any storage access."""
    name, attribute = " ".join(command.name.split()), command.attribute.strip()
    value = field_value(command.value)
    if not name or not attribute:
        return _invalid("Geef een persoon en een soort gegeven.")
    if value is None:
        return _invalid(f"Geef een waarde van hoogstens {MAX_VALUE_LENGTH} tekens.")
    return PersonFact(name, attribute, value)


def _invalid(reason: str) -> MemoryResult:
    return MemoryResult(status="invalid_input", message=f"{reason} Er is niets opgeslagen.")


@dataclass(frozen=True)
class _Attribute:
    name: str
    registry: str | None
    """The new registry text to publish first, or None when unchanged."""


@dataclass(frozen=True)
class _Write:
    filename: str
    data: bytes
    expected: bytes | None
    full_name: str
    created: bool
    previous: str | None = None
    """The current filename when this write renames the record to ``filename``."""
    stored: str | None = None
    """The stored value when it differs from the requested one (all aliases)."""


def write_person_fact(
    root_fd: int, journal: RenameJournal, fact: PersonFact, context: CallContext
) -> MemoryResult:
    """Resolve attribute and person, then publish registry first and person
    second (an identity change renames the person through ``journal``); call
    with the writer lock held."""
    try:
        registry = parse_registry(read_file(root_fd, ATTRIBUTE_REGISTRY))
    except UnicodeDecodeError:
        return _conflict(f"{ATTRIBUTE_REGISTRY} is onleesbaar")
    attribute = _attribute(registry, fact, context)
    if isinstance(attribute, MemoryResult):
        return attribute
    value = fact.value
    if attribute.name in _FORMATS:
        parse, expected = _FORMATS[attribute.name]
        parsed = parse(value)
        if parsed is None:
            return _invalid(f"Ongeldige {attribute.name}; verwacht {expected}.")
        value = parsed
    with directory(root_fd, DOMAIN, create=True) as dir_fd:
        assert dir_fd is not None
        listing = scan_domain(root_fd, NAMESPACE)
        if not listing.readable:
            return unavailable("storage_error")
        match resolve_person(listing, fact.name):
            case Ambiguous(matches):
                return _ambiguous(fact.name, matches)
            case NoMatch():
                full_name = None if fact.name.startswith(f"{DOMAIN}/") else new_full_name(fact.name)
                if full_name is None:
                    return _not_found(fact.name, listing)
                plan = _create(dir_fd, listing, full_name, attribute.name, value)
            case Person() as person:
                plan = _update(dir_fd, person, attribute.name, value)
        if isinstance(plan, MemoryResult):
            return plan
        if plan.data == plan.expected:
            return _ok(plan, _Attribute(attribute.name, None), value)
        variants = (plan.filename.removeprefix(PIN), PIN + plan.filename.removeprefix(PIN))
        if plan.previous is not None and any(map(listing.find, variants)):
            return MemoryResult(
                status="conflict",
                message=f"Er bestaat al een bestand {DOMAIN}/{plan.filename} (of de (niet) "
                "vastgezette variant); het wordt niet overschreven en er is niets veranderd. Is "
                "het dezelfde persoon, dan moet de beheerder de bestanden samenvoegen.",
                record=f"{DOMAIN}/{plan.previous}",
                choices=(f"{DOMAIN}/{plan.previous}", f"{DOMAIN}/{plan.filename}"),
            )
        if attribute.registry is not None:
            try:
                _publish_registry(root_fd, registry.data, attribute.registry.encode())
            except PublishUncertainError:
                return _partial(attribute.name, plan.full_name)
        try:
            if plan.previous is not None and plan.expected is not None:
                rename(
                    root_fd,
                    journal,
                    DOMAIN,
                    dir_fd,
                    (plan.previous, plan.expected),
                    (plan.filename, plan.data),
                    absent=variants,
                )
            else:
                publish(
                    root_fd,
                    DOMAIN,
                    dir_fd,
                    plan.filename,
                    plan.data,
                    expected=plan.expected,
                    absent=variants if plan.created else (),
                )
        except StorageError, RecordChangedError:
            if attribute.registry is None:
                raise
            return _partial(attribute.name, plan.full_name)
    return _ok(plan, attribute, value)


def _attribute(
    registry: Registry, fact: PersonFact, context: CallContext
) -> _Attribute | MemoryResult:
    """The canonical attribute, appending an unknown valid one to the registry
    text (recreating the starter vocabulary if the registry is absent)."""
    builtin = _BUILTIN.get(normalize_name(fact.attribute))
    if builtin is not None:
        return _Attribute(builtin, None)
    rewrite = registry.data is None
    match registry.resolve(fact.attribute):
        case Known(name):
            return _Attribute(name, registry.text if rewrite else None)
        case Unknown(name):
            first_use = context.input_at.astimezone(_LOCAL).date().isoformat()
            example = fact.value if len(fact.value) <= 80 else fact.value[:79] + "…"
            description = f"(voorlopig) voor het eerst gebruikt op {first_use}: {example}"
            return _Attribute(name, append_field(registry.text, name, description))
        case Blocked(name):
            return MemoryResult(
                status="protected",
                message=f"De beheerder heeft het soort gegeven {name} afgewezen in "
                f"{ATTRIBUTE_REGISTRY}; kies een ander soort gegeven, zoals note. Er is niets "
                "opgeslagen.",
                record=ATTRIBUTE_REGISTRY,
            )
        case AmbiguousAlias(name, targets):
            return MemoryResult(
                status="conflict",
                message=f"{name} is in {ATTRIBUTE_REGISTRY} een bijnaam van meerdere soorten "
                "gegevens; de beheerder moet dit herstellen. Gebruik zolang een van deze. Er is "
                "niets opgeslagen.",
                choices=targets,
            )
        case Invalid():
            return _invalid(
                f"{fact.attribute!r} is geen bruikbare naam voor een soort gegeven; gebruik "
                "woorden zonder leestekens, zoals beroep of note."
            )


def _create(
    dir_fd: int, listing: DomainIndex, full_name: str, attribute: str, value: str
) -> _Write | MemoryResult:
    """A new unpinned person; identity attributes become filename fields."""
    aliases: tuple[str, ...] = ()
    relationship: str | None = None
    fields = [(FULL_NAME, full_name)]
    if attribute == FULL_NAME:
        if identity_key(value) != identity_key(full_name):
            return _invalid("Een nieuwe persoon heeft precies de opgegeven volledige naam.")
    elif attribute == ALIASES:
        parsed = [clean_field(alias) for alias in value.split(",") if alias.strip()]
        if any(alias is None for alias in parsed):
            return _invalid("Een bijnaam mag geen schuine streep of stuurteken bevatten.")
        unique = {identity_key(a): a for a in parsed if a is not None}
        unique.pop(identity_key(full_name), None)
        aliases = tuple(unique.values())
        if aliases:
            fields.append((ALIASES, ", ".join(aliases)))
    elif attribute == RELATIONSHIP:
        relationship = clean_field(value)
        if relationship is None:
            return _invalid("Een relatie mag geen schuine streep of stuurteken bevatten.")
        fields.append((RELATIONSHIP, relationship))
    else:
        fields.append((attribute, value))
    filename = PersonName(full_name, aliases, relationship).filename()
    if not fits(dir_fd, filename):
        return _invalid("Deze naam is te lang voor een bestandsnaam; gebruik een kortere vorm.")
    if listing.find(filename) or listing.find(PIN + filename):
        return _conflict(f"{DOMAIN}/{filename} bestaat al maar is niet als persoon te lezen")
    text = f"# {full_name}\n" + "".join(f"- {key}: {field}\n" for key, field in fields)
    return _Write(filename, text.encode(), None, full_name, created=True)


def _update(dir_fd: int, person: Person, attribute: str, value: str) -> _Write | MemoryResult:
    """Set (``note``: add) one field of an existing person, keeping the pin; an
    identity field also renames the file to match."""
    data = read_file(dir_fd, person.entry.name)
    if data is None:
        return record_changed()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return _conflict(f"{person.record} is onleesbaar")
    mismatch = _identity_mismatch(person, text)
    if mismatch is not None:
        return mismatch
    if attribute in IDENTITY:
        return _identity_change(dir_fd, person, data, text, attribute, value)
    fields = owned_fields(text, {attribute})
    if any(
        f.marker != "rejected" and unicodedata.normalize("NFC", f.value) == value for f in fields
    ):
        return _Write(person.entry.name, data, data, person.name.full_name, created=False)
    new = _set_field(person, text, attribute, value, frozenset({identity_key(value)}))
    if isinstance(new, MemoryResult):
        return new
    return _Write(person.entry.name, new.encode(), data, person.name.full_name, created=False)


def _identity_keys(attribute: str, value: str) -> frozenset[str]:
    items = value.split(",") if attribute == ALIASES else [value]
    return frozenset(map(identity_key, items)) - {""}


def _identity_mismatch(person: Person, text: str) -> MemoryResult | None:
    """A conflict when the body's identity fields disagree with the filename
    (e.g. after an external rename): repaired by the administrator, never
    silently renamed back. A body without identity fields agrees."""
    body: dict[str, str] = {}
    for field in owned_fields(text, IDENTITY):
        if field.marker == "rejected":
            continue
        if field.key in body:
            return _conflict(f"{field.key} staat meer dan eens in {person.record}")
        body[field.key] = field.value
    name = person.name
    filename = {
        FULL_NAME: name.full_name,
        ALIASES: ",".join(name.aliases),
        RELATIONSHIP: name.relationship or "",
    }
    differs = sorted(
        key
        for key, value in body.items()
        if _identity_keys(key, value) != _identity_keys(key, filename[key])
    )
    if not differs:
        return None
    return MemoryResult(
        status="conflict",
        message=f"De bestandsnaam {person.record} en de inhoud ({', '.join(differs)}) noemen een "
        "andere naam, bijnaam of relatie; de beheerder moet ze gelijk maken. Er is niets "
        "veranderd.",
        record=person.record,
    )


def _identity_change(
    dir_fd: int, person: Person, data: bytes, text: str, attribute: str, value: str,
    *, administrator: bool = False,
) -> _Write | MemoryResult:
    """A full name or relationship replaced, or aliases added: the filename
    fields and the body field change together and the pin is kept."""
    name = person.name
    unchanged = _Write(person.entry.name, data, data, name.full_name, created=False)
    if attribute == ALIASES:
        parsed = [clean_field(alias) for alias in value.split(",") if alias.strip()]
        if not parsed or any(alias is None for alias in parsed):
            return _invalid("Een bijnaam mag geen schuine streep of stuurteken bevatten.")
        known = {identity_key(name.full_name), *map(identity_key, name.aliases)}
        added = {
            identity_key(a): a for a in parsed if a is not None and identity_key(a) not in known
        }
        if not added:
            return unchanged
        renamed = replace(name, aliases=(*name.aliases, *added.values()))
        stored, offered = ", ".join(renamed.aliases), frozenset(added)
    else:
        field = clean_field(value)
        if field is None or (attribute == FULL_NAME and line_marker(field) is not None):
            return _invalid(
                "Een naam of relatie mag geen schuine streep, stuurteken of !!!/xxx bevatten."
            )
        current = name.full_name if attribute == FULL_NAME else name.relationship
        if current is not None and identity_key(field) == identity_key(current):
            return unchanged
        if attribute == FULL_NAME:
            renamed = replace(name, full_name=field)
        else:
            renamed = replace(name, relationship=field)
        stored, offered = field, frozenset({identity_key(field)})
    new = _set_field(person, text, attribute, stored, offered, administrator=administrator)
    if isinstance(new, MemoryResult):
        return new
    if attribute == FULL_NAME:
        new = _retitle(new, name.full_name, renamed.full_name, administrator=administrator)
    if administrator:
        new = mark_changed(text, new)
    filename = renamed.filename(pinned=person.entry.pinned)
    if not fits(dir_fd, filename):
        return _invalid("Deze naam is te lang voor een bestandsnaam; gebruik een kortere vorm.")
    return _Write(
        filename,
        new.encode(),
        data,
        renamed.full_name,
        created=False,
        previous=None if filename == person.entry.name else person.entry.name,
        stored=stored,
    )


def _set_field(
    person: Person, text: str, attribute: str, value: str, offered: frozenset[str],
    *, administrator: bool = False,
) -> str | MemoryResult:
    """``text`` with ``attribute`` set to ``value`` (``note``: added), unless
    the administrator rejected an ``offered`` value or fixed the field."""
    fields = owned_fields(text, {attribute})
    active = [field for field in fields if field.marker != "rejected"]
    full_name = person.name.full_name
    if any(
        field.marker == "rejected" and _identity_keys(attribute, field.value) & offered
        for field in fields
    ):
        return MemoryResult(
            status="protected",
            message=f"De beheerder heeft {attribute} = {value} voor {full_name} afgewezen; dat "
            "wordt niet opgeslagen.",
            record=person.record,
        )
    if attribute == NOTE:
        return append_field(text, attribute, value)
    if len(active) > 1:
        return _conflict(f"{attribute} staat meer dan eens in {person.record}")
    if active and active[0].marker == "authoritative" and not administrator:
        return MemoryResult(
            status="protected",
            message=f"De beheerder heeft {attribute} van {full_name} vastgelegd "
            f"({active[0].value}); dat kan alleen de beheerder wijzigen. Er is niets veranderd.",
            record=person.record,
        )
    if active:
        return replace_value(text, active[0], value)
    return append_field(text, attribute, value)


def _retitle(text: str, old: str, new: str, *, administrator: bool = False) -> str:
    """Rename the person's leading heading; unrelated prose and markers stay."""
    first = text.partition("\n")[0].removesuffix("\r")
    prefix = line_prefix(first)
    if (
        prefix.tokens == ("#",)
        and first[prefix.text :] == old
        and (administrator or prefix.marker is None)
    ):
        return text[: prefix.text] + new + text[len(first) :]
    return text


def _publish_registry(root_fd: int, expected: bytes | None, data: bytes) -> None:
    """Revalidate the planned registry under the lock, then replace it."""
    if read_file(root_fd, ATTRIBUTE_REGISTRY) != expected:
        raise RecordChangedError
    write_atomic(root_fd, ATTRIBUTE_REGISTRY, data)


def admin_identity_matches(record: str, text: str) -> bool:
    """Whether active body identity fields still agree with the filename."""
    name = record.removeprefix(f"{DOMAIN}/")
    parsed = parse_filename(name)
    if parsed is None:
        return not owned_fields(text, IDENTITY)
    person = Person(IndexEntry(DOMAIN, name, None), parsed)
    return _identity_mismatch(person, text) is None


def admin_rename_person(
    root_fd: int, journal: RenameJournal, record: str, expected_revision: str,
    attribute: str, value: str,
) -> MemoryResult:
    """Revision-checked administrator identity update through the people codec."""
    if attribute not in IDENTITY:
        return _invalid("Alleen full_name, aliases en relationship kunnen worden hernoemd.")
    cleaned = field_value(value)
    if cleaned is None:
        return _invalid(f"Geef een waarde van hoogstens {MAX_VALUE_LENGTH} tekens.")
    value = cleaned
    listing = scan_domain(root_fd, NAMESPACE)
    person = resolve_person(listing, record)
    if not isinstance(person, Person):
        return _not_found(record, listing)
    with directory(root_fd, DOMAIN, create=False) as dir_fd:
        if dir_fd is None:
            return record_changed()
        data = read_file(dir_fd, person.entry.name)
        if data is None or revision(data) != expected_revision:
            return MemoryResult(
                status="conflict", message="Dit bestand is gewijzigd. Herlaad het voor hernoemen.",
                record=record, revision=None if data is None else revision(data),
            )
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return _conflict(f"{record} is onleesbaar")
        mismatch = _identity_mismatch(person, text)
        if mismatch is not None:
            return replace(mismatch, record=record, revision=revision(data))
        plan = _identity_change(
            dir_fd, person, data, text, attribute, value, administrator=True,
        )
        if isinstance(plan, MemoryResult):
            return replace(plan, record=record, revision=revision(data))
        variants = (plan.filename.removeprefix(PIN), PIN + plan.filename.removeprefix(PIN))
        if plan.previous is not None:
            if any(map(listing.find, variants)):
                return MemoryResult(
                    status="conflict", message="De nieuwe naam bestaat al; niets overschreven.",
                    record=record, revision=revision(data),
                )
            rename(
                root_fd, journal, DOMAIN, dir_fd, (person.entry.name, data),
                (plan.filename, plan.data), absent=variants,
            )
        elif plan.data != data:
            publish(root_fd, DOMAIN, dir_fd, plan.filename, plan.data, expected=data)
    return _ok(plan, _Attribute(attribute, None), value)


def _ok(plan: _Write, attribute: _Attribute, value: str) -> MemoryResult:
    record = f"{DOMAIN}/{plan.filename}"
    value = plan.stored or value
    data: dict[str, JsonScalar] = {
        "person": plan.full_name,
        "attribute": attribute.name,
        "value": value,
    }
    if plan.created:
        message = (
            f"Nieuwe persoon {plan.full_name} opgeslagen ({record}): {attribute.name} is {value}."
        )
    elif plan.data == plan.expected:
        message = (
            f"{attribute.name} van {plan.full_name} stond al op {value}; er is niets veranderd."
        )
    else:
        message = f"Opgeslagen bij {plan.full_name}: {attribute.name} is nu {value}."
    if plan.previous is not None:
        previous = f"{DOMAIN}/{plan.previous}"
        message += f" Het bestand {previous} heet nu {record}; gebruik voortaan dat pad."
        data["previous_record"] = previous
    if attribute.registry is not None:
        message += f" Het soort gegeven {attribute.name} staat nu in {ATTRIBUTE_REGISTRY}."
    return MemoryResult(
        status="ok",
        message=message,
        record=record,
        revision=revision(plan.data),
        data=data,
    )


def _partial(attribute: str, full_name: str) -> MemoryResult:
    return MemoryResult(
        status="partial_failure",
        message=f"Het soort gegeven {attribute} is (mogelijk) in {ATTRIBUTE_REGISTRY} gezet, maar "
        f"het gegeven zelf is niet bij {full_name} opgeslagen. Zeg eerlijk dat het niet bewaard "
        "is.",
        record=ATTRIBUTE_REGISTRY,
    )


def _conflict(problem: str) -> MemoryResult:
    return MemoryResult(
        status="conflict",
        message=f"{problem}; de beheerder moet dit herstellen. Er is niets veranderd.",
    )


def _ambiguous(query: str, matches: tuple[Person, ...]) -> MemoryResult:
    listed = "\n".join(f"- {person.record}: {person.name.label()}" for person in matches)
    return MemoryResult(
        status="ambiguous",
        message=f"Meerdere personen passen bij {query!r}:\n{listed}\nVraag de gebruiker wie hij "
        "bedoelt en geef dan precies dat pad als naam. Er is niets veranderd.",
        choices=tuple(person.record for person in matches),
    )


def _not_found(query: str, listing: DomainIndex) -> MemoryResult:
    overview = "\n".join(listing.lines())
    return MemoryResult(
        status="not_found",
        message=f"Niemand in het geheugen heeft de naam, bijnaam of relatie {query!r}. Een nieuwe "
        "persoon wordt alleen aangemaakt met een volledige naam (voor- en achternaam), niet met "
        "een relatie of bijnaam alleen; vraag de gebruiker zo nodig de volledige naam. Er is "
        f"niets opgeslagen. Actueel overzicht:\n{overview}",
        choices=tuple(entry.record for entry in listing.entries),
    )
