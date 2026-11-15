"""Preferences domain: typed catalog, topic routing, snapshot and writer.

Unknown keys are invalid (unlike person attributes). Shipped PRD defaults are
fallbacks only and are never written as if the user had chosen them.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from ._index import topic_namespace
from ._layout import DEFAULTS_TOPIC, PREFERENCE_TOPICS, FixedTopic
from ._markdown import Field, append_field, normalize_name, owned_fields, replace_value
from ._results import JsonScalar, MemoryResult
from ._storage import directory, publish, read_file, revision

DOMAIN = "preferences"

FALLBACK_PERSONALITY = "gezellig"
FALLBACK_NEWSPAPER = "Trouw"
PERSONALITY_STYLES = {
    "kort": (
        "Kort: antwoord zo kort en zakelijk mogelijk, zonder begroeting of praatje. "
        'Bijvoorbeeld: "Boek gestart. Hoofdstuk 3."'
    ),
    "gezellig": (
        "Gezellig: warm en hartelijk; begroet de gebruiker en maak gerust een kort praatje. "
        'Bijvoorbeeld: "Goedemorgen! Zal ik verdergaan met het boek?"'
    ),
}

type Parsed = tuple[str, JsonScalar]
"""(canonical stored text, typed effective value)."""

_SPEED = re.compile(r"\s*(\d{1,4}(?:[.,]\d{1,4})?)\s*(%|procent)?\s*", re.IGNORECASE)


def _speed(raw: str) -> Parsed | None:
    """``80%``/``80 procent`` → 0.8; a bare number is already a factor."""
    match = _SPEED.fullmatch(raw)
    if match is None:
        return None
    factor = Decimal(match[1].replace(",", "."))
    if match[2]:
        factor /= 100
    if factor <= 0:
        return None
    return format(factor.normalize(), "f"), float(factor)


def _choice(*choices: str) -> Callable[[str], Parsed | None]:
    by_name = {choice.casefold(): choice for choice in choices}

    def parse(raw: str) -> Parsed | None:
        choice = by_name.get(raw.strip().casefold())
        return None if choice is None else (choice, choice)

    return parse


@dataclass(frozen=True)
class PreferenceSpec:
    key: str
    topic: FixedTopic
    parse: Callable[[str], Parsed | None]
    expected: str
    """Dutch description of valid values, used in invalid-input results."""
    choices: tuple[str, ...] = ()
    speed: bool = False


_TOPICS = {topic.name: topic for topic in PREFERENCE_TOPICS}
CATALOG = {
    spec.key: spec
    for spec in (
        PreferenceSpec(
            "personality",
            _TOPICS["defaults"],
            _choice("kort", "gezellig"),
            "kort of gezellig",
            ("kort", "gezellig"),
        ),
        PreferenceSpec(
            "default_newspaper",
            _TOPICS["defaults"],
            _choice("Trouw", "NRC"),
            "Trouw of NRC",
            ("Trouw", "NRC"),
        ),
        PreferenceSpec(
            "newspaper_speed",
            _TOPICS["kranten"],
            _speed,
            "een positieve snelheid als percentage (80%) of factor (0.8)",
            speed=True,
        ),
        PreferenceSpec(
            "book_speed",
            _TOPICS["boeken"],
            _speed,
            "een positieve snelheid als percentage (80%) of factor (0.8)",
            speed=True,
        ),
    )
}
PREFERENCE_KEYS = tuple(CATALOG)
PERSONALITY_MODES = CATALOG["personality"].choices


@dataclass(frozen=True, kw_only=True)
class SetPreference:
    """``setPreference``/``setPersonality``: the model's raw key and value."""

    key: str
    value: str


@dataclass(frozen=True)
class ValidPreference:
    spec: PreferenceSpec
    value: str
    typed: JsonScalar


def _canonical(spec: PreferenceSpec, raw: str) -> str | None:
    parsed = spec.parse(raw)
    return None if parsed is None else parsed[0]


@dataclass(frozen=True)
class TopicFile:
    topic: FixedTopic
    name: str
    data: bytes
    text: str | None
    """None when the bytes are not valid UTF-8 (a repairable conflict)."""

    @property
    def record(self) -> str:
        return f"{self.topic.domain}/{self.name}"

    @property
    def pinned(self) -> bool:
        return self.name.startswith("_")


def records(files: list[TopicFile]) -> str:
    return ", ".join(file.record for file in files)


@dataclass(frozen=True)
class PreferenceSnapshot:
    """Every preference topic file, both pin variants, read at one moment."""

    files: tuple[TopicFile, ...]

    def of(self, topic: FixedTopic) -> list[TopicFile]:
        return [file for file in self.files if file.topic == topic]

    def fields(self, key: str) -> list[tuple[TopicFile, Field]]:
        return [
            (file, field)
            for file in self.files
            if file.text is not None
            for field in owned_fields(file.text, PREFERENCE_KEYS)
            if field.key == key
        ]

    def active(self, key: str) -> list[tuple[TopicFile, Field]]:
        return [(file, field) for file, field in self.fields(key) if field.marker != "rejected"]

    @property
    def unreadable(self) -> list[TopicFile]:
        return [file for file in self.files if file.text is None]

    @property
    def split_topics(self) -> list[FixedTopic]:
        """Topics present as both pinned and unpinned files: never merged."""
        return [topic for topic in PREFERENCE_TOPICS if len(self.of(topic)) > 1]

    def conflicted_keys(self) -> list[str]:
        """Keys stored more than once or with a value outside the catalog."""
        return [
            spec.key
            for spec in CATALOG.values()
            if len(active := self.active(spec.key)) > 1
            or any(_canonical(spec, field.value) is None for _, field in active)
        ]

    def effective(self, spec: PreferenceSpec) -> str | None:
        """The stored explicit value, or None when absent or conflicted."""
        active = self.active(spec.key)
        return _canonical(spec, active[0][1].value) if len(active) == 1 else None

    @property
    def defaults_loaded(self) -> bool:
        """Whether the global defaults are seeded: pinned (or absent, i.e.
        fallbacks) and readable."""
        defaults = self.of(DEFAULTS_TOPIC)
        if any(file.text is None for file in defaults):
            return False
        return not defaults or any(file.pinned for file in defaults)

    @property
    def defaults_unpinned(self) -> bool:
        """The global defaults exist only unpinned: the session context seeds
        their path and a read instruction, never their settings (#31 §6)."""
        defaults = self.of(DEFAULTS_TOPIC)
        return bool(defaults) and not any(file.pinned for file in defaults)

    def personality(self) -> tuple[str, str] | None:
        """(``mode (origin)``, style instructions) of the effective
        personality; None when it is stored inconsistently."""
        spec = CATALOG["personality"]
        if spec.key in self.conflicted_keys():
            return None
        chosen = self.effective(spec)
        mode = chosen or FALLBACK_PERSONALITY
        origin = "gekozen door de gebruiker" if chosen else "standaard, nog niet gekozen"
        return f"{mode} ({origin})", PERSONALITY_STYLES[mode]


def _read(dir_fd: int | None) -> PreferenceSnapshot:
    files: list[TopicFile] = []
    if dir_fd is not None:
        for topic in PREFERENCE_TOPICS:
            for name in topic.variants:
                data = read_file(dir_fd, name)
                if data is None:
                    continue
                try:
                    text: str | None = data.decode("utf-8")
                except UnicodeDecodeError:
                    text = None
                files.append(TopicFile(topic, name, data, text))
    return PreferenceSnapshot(tuple(files))


def preference_snapshot(root_fd: int | None) -> PreferenceSnapshot:
    """Read every preference topic; an absent root or directory is empty."""
    with directory(root_fd, DOMAIN, create=False) as dir_fd:
        return _read(dir_fd)


def _defaults_guidance(root_fd: int, name: str) -> str:
    """Reading the global defaults supplies the personality to use: unpinned
    defaults leave it out of the session context (#31 §6)."""
    if name not in DEFAULTS_TOPIC.variants:
        return ""
    personality = preference_snapshot(root_fd).personality()
    if personality is None:
        return (
            "De persoonlijkheid is tegenstrijdig opgeslagen; pas hem niet toe en vraag de "
            "gebruiker zo nodig wat hij wil."
        )
    title, style = personality
    return f"Persoonlijkheid: {title}. {style} Gebruik deze stijl vanaf nu."


NAMESPACE = topic_namespace(
    PREFERENCE_TOPICS, "Voorkeuren", "geen voorkeuren opgeslagen", guidance=_defaults_guidance
)


def validate_preference(command: SetPreference) -> ValidPreference | MemoryResult:
    """Check the complete request before any storage access."""
    spec = CATALOG.get(normalize_name(command.key))
    if spec is None:
        return MemoryResult(
            status="invalid_input",
            message=f"Onbekende voorkeur: {command.key}. Er is niets opgeslagen.",
            choices=PREFERENCE_KEYS,
        )
    parsed = spec.parse(command.value)
    if parsed is None:
        return MemoryResult(
            status="invalid_input",
            message=f"Ongeldige waarde voor {spec.key}; verwacht {spec.expected}. "
            "Er is niets opgeslagen.",
            choices=spec.choices,
        )
    return ValidPreference(spec, *parsed)


def write_preference(root_fd: int, request: ValidPreference) -> MemoryResult:
    """Publish one validated preference; call with the writer lock held."""
    with directory(root_fd, DOMAIN, create=True) as dir_fd:
        assert dir_fd is not None
        return _write(root_fd, dir_fd, request)


def _write(root_fd: int, dir_fd: int, request: ValidPreference) -> MemoryResult:
    spec, value = request.spec, request.value
    preferences = _read(dir_fd)
    if preferences.unreadable:
        return MemoryResult(
            status="conflict",
            message=f"Onleesbaar voorkeurenbestand ({records(preferences.unreadable)}); "
            "de beheerder moet dit herstellen. Er is niets veranderd.",
        )
    active = preferences.active(spec.key)
    if spec.key in preferences.conflicted_keys():
        return MemoryResult(
            status="conflict",
            message=f"De voorkeur {spec.key} staat dubbel of onleesbaar in het geheugen "
            f"({records([file for file, _ in active])}); de beheerder moet dit "
            "herstellen. Er is niets veranderd.",
        )
    target = active[0][0].topic if active else spec.topic
    if len(preferences.of(target)) > 1:
        return MemoryResult(
            status="conflict",
            message=f"Het voorkeurenbestand {target.name} bestaat zowel vastgezet als "
            "los; de beheerder moet er één kiezen. Er is niets veranderd.",
        )
    if active:
        file, field = active[0]
        if _canonical(spec, field.value) == value:
            return _ok(request, file.record, file.data, changed=False)
        if field.marker == "authoritative":
            return MemoryResult(
                status="protected",
                message=f"De beheerder heeft {spec.key} vastgelegd ({field.value}); dat "
                "kan alleen de beheerder wijzigen. Er is niets veranderd.",
                record=file.record,
            )
    rejected = [
        file
        for file, field in preferences.fields(spec.key)
        if field.marker == "rejected" and _canonical(spec, field.value) == value
    ]
    if rejected:
        return MemoryResult(
            status="protected",
            message=f"De beheerder heeft {spec.key} = {value} afgewezen; die waarde wordt "
            "niet opgeslagen.",
            record=rejected[0].record,
        )
    if active:
        file, field = active[0]
        assert file.text is not None
        name, expected = file.name, file.data
        text = replace_value(file.text, field, value)
    else:
        existing = preferences.of(target)
        name = existing[0].name if existing else target.initial_filename
        expected = existing[0].data if existing else None
        base = existing[0].text if existing else target.empty_text
        assert base is not None
        text = append_field(base, spec.key, value)
    data = text.encode("utf-8")
    publish(root_fd, DOMAIN, dir_fd, name, data, expected=expected, absent=target.variants)
    return _ok(request, f"{DOMAIN}/{name}", data, changed=True)


def _ok(request: ValidPreference, record: str, data: bytes, *, changed: bool) -> MemoryResult:
    spec, value = request.spec, request.value
    if changed:
        message = f"Opgeslagen: {spec.key} is nu {value}."
    else:
        message = f"{spec.key} stond al op {value}; er is niets veranderd."
    if spec.key == "personality":
        message += (
            f" Gebruik vanaf je volgende antwoord deze stijl. {PERSONALITY_STYLES[value]} "
            "Onderbreek je huidige antwoord er niet voor."
        )
    if spec.speed:
        message += " Afspelen op een andere snelheid kan Jaapje nog niet; beloof dat dus niet."
    return MemoryResult(
        status="ok",
        message=message,
        record=record,
        revision=revision(data),
        data={"key": spec.key, "value": request.typed},
    )
