"""Typed preference catalog and topic routing for ``setPreference``.

Unknown keys are invalid (unlike person attributes). Shipped PRD defaults are
fallbacks only and are never written as if the user had chosen them.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from ._layout import PREFERENCE_TOPICS, FixedTopic
from ._results import JsonScalar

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
