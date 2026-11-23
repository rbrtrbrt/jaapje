"""Operational state of the nightly habit analysis (#31 §9–§10).

``habits.md`` in the operational-state directory (``_state``), outside every
discovery namespace, so it is never indexed, read by the model or used as a
merge input::

    # Gewoonte-analyse
    - habit h17: newspaper.morning
    - floor newspaper.morning: 2026-10-18
    - id_high_water: 17

``habit`` lines record every machine identity (id → pattern key) present
after the last publication: one that has since vanished from the topics was
deleted or damaged by a person, and its key gets an observation ``floor``.
Evidence dated on or before a key's floor never counts again, so pre-reset
logs cannot resurrect a deleted conclusion. State that does not parse is
refused rather than guessed: it must not make old evidence new.
The independent ``id_high_water`` survives removal of every current habit, so
allocation never reuses an earlier ``h<N>`` identity.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from types import MappingProxyType

from ._habits import TOKEN, iso_date
from ._markdown import iter_lines

STATE_NAME = "habits.md"

_HEADER = (
    "# Gewoonte-analyse\n\n"
    "Werkgeheugen van de nachtelijke gewoonte-analyse; geen herinneringen. Niet met de hand "
    "wijzigen: een vergeten `floor` laat een verwijderde gewoonte terugkomen.\n\n"
)
_ENTRY = re.compile(r"- (?P<kind>habit|floor|scope_floor|reset) (?P<name>\S+): (?P<value>\S+)")
_HIGH_WATER = re.compile(r"- id_high_water: ([0-9]+)")
_ALLOCATED = re.compile(r"h([0-9]+)")


def _empty_ids() -> Mapping[str, str]:
    return MappingProxyType({})


def _empty_floors() -> Mapping[str, date]:
    return MappingProxyType({})


@dataclass(frozen=True)
class AnalysisState:
    habits: Mapping[str, str] = field(default_factory=_empty_ids)
    """Machine habit id → pattern key, as published."""
    floors: Mapping[str, date] = field(default_factory=_empty_floors)
    """Pattern key → last date whose evidence no longer counts."""
    scope_floors: Mapping[str, date] = field(default_factory=_empty_floors)
    """Topic name (or ``habits`` for the whole domain) → reset evidence floor."""
    generation: int = 0
    """Incremented on every explicit reset, invalidating already prepared plans."""
    id_high_water: int = 0
    """Largest allocated h<N> identity, independent of currently present habits."""


def id_high_water(habit_ids: Iterable[str], floor: int = 0) -> int:
    highest = max(
        (int(match[1]) for habit in habit_ids if (match := _ALLOCATED.fullmatch(habit))),
        default=0,
    )
    return max(floor, highest)


def parse_state(text: str) -> AnalysisState | None:
    """The state in ``text``; None when any entry is malformed or repeated."""
    habits: dict[str, str] = {}
    floors: dict[str, date] = {}
    scope_floors: dict[str, date] = {}
    generation = 0
    seen_generation = False
    high_water: int | None = None
    for _, line in iter_lines(text):
        if not line.startswith("- "):
            continue
        if match := _HIGH_WATER.fullmatch(line.rstrip()):
            if high_water is not None:
                return None
            high_water = int(match[1])
            continue
        match = _ENTRY.fullmatch(line.rstrip())
        if match is None or not TOKEN.fullmatch(match["name"]):
            return None
        name, value = match["name"], match["value"]
        if match["kind"] == "habit":
            if name in habits or not TOKEN.fullmatch(value):
                return None
            habits[name] = value
        elif match["kind"] == "reset":
            if name != "generation" or seen_generation or not value.isascii() or not value.isdecimal():
                return None
            generation = int(value)
            seen_generation = True
        else:
            target = floors if match["kind"] == "floor" else scope_floors
            day = iso_date(value)
            if name in target or day is None:
                return None
            target[name] = day
    return AnalysisState(
        habits=MappingProxyType(habits),
        floors=MappingProxyType(floors),
        scope_floors=MappingProxyType(scope_floors),
        generation=generation,
        id_high_water=id_high_water(habits, high_water or 0),
    )


def render_state(state: AnalysisState) -> str:
    habits = [f"- habit {habit}: {key}\n" for habit, key in sorted(state.habits.items())]
    floors = [f"- floor {key}: {day.isoformat()}\n" for key, day in sorted(state.floors.items())]
    scopes = [f"- scope_floor {key}: {day.isoformat()}\n" for key, day in sorted(state.scope_floors.items())]
    generation = [f"- reset generation: {state.generation}\n"] if state.generation else []
    high_water = f"- id_high_water: {id_high_water(state.habits, state.id_high_water)}\n"
    return _HEADER + "".join(habits + floors + scopes + generation) + high_water
