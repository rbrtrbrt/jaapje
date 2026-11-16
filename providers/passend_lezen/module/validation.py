"""Canonical validation of the eight tools plus their Gemini declaration projection.

The published JSON Schema (Draft 2020-12 with date format assertion) is the
authorization boundary, followed by the cross-field rules that the schema only
documents in ``$comment``. The Live declaration is a flattened, *less*
expressive projection for the model; it never replaces this validator.
"""

from __future__ import annotations

import json
import math
from functools import cache
from pathlib import Path
from typing import cast

from google.genai import types
from jsonschema import Draft202012Validator, FormatChecker

from .contracts import TOOLS, Json, PLError, invalid

SCHEMA_PATH = Path(__file__).parents[1] / "spec/tool-calling-schema.json"
SCHEMA: Json = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
VALIDATOR = Draft202012Validator(SCHEMA, format_checker=FormatChecker())

DESCRIPTIONS: dict[str, str] = {
    "pl_browse": (
        "Zoek of open Passend Lezen-boeken, kranten, edities en inhoudsopgaven; bekijk plank, "
        "abonnementen, wensen en leenhistorie. Geeft stabiele keuzes. Start geen audio en "
        "verandert geen lening. Vormen: {action:show|open, target?, view?, limit?, include?, "
        "access?, freshness?} of {action:show|open, cursor, limit?} of {action:show|open, "
        "list_id} of {action:back}."
    ),
    "pl_inspect": (
        "Haal samenhangende brongegevens of volledige/gerichte krantenpassages op voor vragen en "
        "vergelijkingen. Geeft bewijs, geen eigen samenvatting. Verandert geen afspelen of "
        "lening. Vormen: {target, include, locate?, question? (alleen met include evidence), "
        "max_chars?, access?, freshness?} of {cursor, max_chars?}."
    ),
    "pl_listen": (
        "Lees een gekozen boek, krant, rubriek of artikel; speel nu, hierna of achteraan. Lost "
        "het doel op, leent/abonneert alleen met toestemming en bereidt volledige lokale audio "
        "voor. Netwerkwerk gebeurt in een taak. Krantenquery's noemen publications, format en "
        "edition. Sample: één boek, geen acquire, alleen recorded en start. Of alleen "
        "{confirmation_id} na expliciete bevestiging door de gebruiker."
    ),
    "pl_control": (
        "Bedien onmiddellijk de lokale lezer: pauze, hervatten, stoppen, navigatie, "
        "snelheid/volume, timer, wachtrij of annulering. Wacht niet op Passend Lezen of TTS. "
        "Alleen de velden van het gekozen command: resume(position saved|interruption), "
        "stop(clear_queue), seek(precies één van position, relative_seconds, step), "
        "replay(seconds), settings(minstens één instelling; niet absoluut en relatief samen; "
        "step_seconds alleen met navigation_unit seconds), timer(timer), "
        "queue_remove(queue_item_ids), cancel_job(job_id of scope all_preparations)."
    ),
    "pl_lending": (
        "Wijzig uitsluitend Passend Lezens digitale leningen, leesabonnementen, wensen of "
        "reserveringen. Inleveren is niet een download wissen; stoppen met luisteren is niet "
        "een abonnement opzeggen. Vormen: {action, target, expected_collection_revision?}; "
        "subscribe/unsubscribe met een publicatievorm of query unit publication met "
        "publications en format, zonder edition; of {action:reconcile, operation_id}; of "
        "alleen {confirmation_id}."
    ),
    "pl_library": (
        "Bereid complete lokale boek-/krantkopieën voor of beheer ze zonder afspelen te "
        "starten. Leen/abonneer alleen met expliciete toestemming. Download wissen is niet "
        "inleveren. acquire alleen bij prepare; estimate alleen audio met tts-narration; "
        "delete accepteert alleen target en format; of alleen {confirmation_id}."
    ),
    "pl_history": (
        "Bekijk of wijzig Jaapjes lokale luistervoortgang en bladwijzers. Geen wijziging van "
        "Passend Lezens leenhistorie, leningen of audiobestanden. Acties: show (target?, view?, "
        "limit? of cursor), mark (target, state), bookmark (target, name?), rename_bookmark en "
        "delete_bookmark (bladwijzerdoel), forget (target); of alleen {confirmation_id}."
    ),
    "pl_status": (
        "Geef in één lokale momentopname wat speelt, waar ik ben, wat klaarstaat, welke taken "
        "lopen en welke mogelijkheden bekend zijn. Geen nieuwe login, zoekactie of download. "
        "Vervolg alleen met {cursor, limit?}."
    ),
}


def _finite(value: object) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(_finite(item) for item in cast(dict[str, object], value).values())
    if isinstance(value, list):
        return all(_finite(item) for item in cast(list[object], value))
    return True


def _queries(target: object) -> list[Json]:
    if not isinstance(target, dict):
        return []
    row = cast(Json, target)
    if "query" in row:
        return [cast(Json, row["query"])]
    found: list[Json] = []
    for member in cast(list[object], row.get("sequence", [])):
        found.extend(_queries(member))
    return found


def _check_query(query: Json) -> None:
    edition = cast(Json, query.get("edition", {}))
    if edition.get("mode") == "exact" and edition["dates"] != sorted(edition["dates"]):
        raise invalid("Exacte editiedatums moeten oplopend in bronvolgorde staan.")
    if edition.get("mode") == "range" and edition["from"] > edition["through"]:
        raise invalid("De begindatum moet op of voor de einddatum liggen.")
    filters = cast(Json, query.get("filters", {}))
    year = cast(Json, filters.get("publication_year", {}))
    if "min" in year and "max" in year and year["min"] > year["max"]:
        raise invalid("Het minimale verschijningsjaar mag niet na het maximale liggen.")
    duration = cast(Json, filters.get("duration", {}))
    if (
        "min_source_seconds" in duration
        and "max_source_seconds" in duration
        and duration["min_source_seconds"] > duration["max_source_seconds"]
    ):
        raise invalid("De minimale duur mag niet groter zijn dan de maximale duur.")


def validate(tool: str, args: object) -> Json:
    """Return the arguments when canonically valid; raise ``invalid_arguments`` otherwise."""
    if tool not in TOOLS:
        raise invalid("Onbekende Passend Lezen-opdracht.")
    if type(args) is not dict:
        raise invalid("Argumenten moeten een object zijn.")
    arguments = cast(Json, args)
    if not _finite(arguments):
        raise invalid("Getallen moeten eindig zijn.")
    if not VALIDATOR.is_valid({"tool": tool, "arguments": arguments}):
        raise invalid(
            "Ongeldige Passend Lezen-opdracht; gebruik alleen de gedeclareerde velden en "
            "toegestane combinaties."
        )
    for query in _queries(arguments.get("target")):
        _check_query(query)
    return arguments


def is_valid(tool: str, args: object) -> bool:
    try:
        validate(tool, args)
    except PLError:
        return False
    return True


# --------------------------------------------------------------------------- declarations

_COMBINATORS = {"oneOf", "anyOf", "allOf", "if", "then", "else", "not", "$comment", "$ref"}
_SHAPE = {"type", "properties", "items", "enum", "const", "$ref", "oneOf", "anyOf", "allOf"}
_LOWER_BOUNDS = ("minimum", "minItems", "minLength", "minProperties")
_UPPER_BOUNDS = ("maximum", "maxItems", "maxLength")


def _resolve(schema: Json) -> Json:
    definitions = cast(Json, SCHEMA["$defs"])
    row = dict(schema)
    while "$ref" in row:
        reference = cast(str, row.pop("$ref"))
        row = {**cast(Json, definitions[reference.rsplit("/", 1)[1]]), **row}
    return row


def _combine(left: Json, right: Json, *, required: str) -> Json:
    """Widen two shapes into one; ``required`` is ``intersection`` (oneOf) or ``union`` (allOf)."""
    result = {**right, **left}
    if "properties" in left or "properties" in right:
        properties = dict(cast(Json, left.get("properties", {})))
        for name, schema in cast(Json, right.get("properties", {})).items():
            properties[name] = (
                _combine(cast(Json, properties[name]), cast(Json, schema), required="intersection")
                if name in properties
                else schema
            )
        result["properties"] = properties
    left_required = set(cast(list[str], left.get("required", [])))
    right_required = set(cast(list[str], right.get("required", [])))
    names = (
        left_required | right_required
        if required == "union"
        else left_required & right_required
    )
    result.pop("required", None)
    if names:
        result["required"] = sorted(names)
    if "enum" in left and "enum" in right:
        result["enum"] = [*left["enum"], *(v for v in right["enum"] if v not in left["enum"])]
    for key in _LOWER_BOUNDS:
        if key in left and key in right:
            result[key] = min(left[key], right[key])
        elif required == "intersection":
            result.pop(key, None)
    for key in _UPPER_BOUNDS:
        if key in left and key in right:
            result[key] = max(left[key], right[key])
        elif required == "intersection":
            result.pop(key, None)
    return result


def _flatten(schema: Json) -> Json:
    """One widened structural shape: alternatives merged, conditionals and negations dropped."""
    schema = _resolve(schema)
    flat = {key: value for key, value in schema.items() if key not in _COMBINATORS}
    if "const" in flat:
        flat["enum"] = [flat.pop("const")]
    for key in ("oneOf", "anyOf"):
        branches = [
            _flatten(branch)
            for branch in cast(list[Json], schema.get(key, []))
            if set(branch) & _SHAPE
        ]
        if branches:
            widened = branches[0]
            for branch in branches[1:]:
                widened = _combine(widened, branch, required="intersection")
            flat = _combine(flat, widened, required="union") if flat else widened
    for branch in cast(list[Json], schema.get("allOf", [])):
        if set(branch) & _SHAPE:
            flat = _combine(flat, _flatten(branch), required="union")
    if "properties" in flat:
        flat["properties"] = {
            name: _flatten(cast(Json, value)) for name, value in cast(Json, flat["properties"]).items()
        }
    if "items" in flat:
        flat["items"] = _flatten(cast(Json, flat["items"]))
    return flat


def _live(flat: Json) -> types.Schema:
    kind = flat.get("type")
    if kind is None:
        if "properties" in flat:
            kind = "object"
        elif "enum" in flat and all(isinstance(v, bool) for v in flat["enum"]):
            kind = "boolean"
        else:
            kind = "string"
    projected: Json = {"type": str(kind).upper()}
    if "description" in flat:
        projected["description"] = flat["description"]
    if kind in {"number", "integer"}:
        for key in ("minimum", "maximum"):
            if key in flat:
                projected[key] = flat[key]
    elif kind == "string":
        for key in ("minLength", "maxLength", "pattern", "format"):
            if key in flat:
                projected[key] = flat[key]
        if "enum" in flat:
            projected["enum"] = [str(v) for v in flat["enum"]]
    elif kind == "array":
        for key in ("minItems", "maxItems"):
            if key in flat:
                projected[key] = flat[key]
        if "items" in flat:
            projected["items"] = _live(cast(Json, flat["items"]))
    elif kind == "object":
        properties = cast(Json, flat.get("properties", {}))
        projected["properties"] = {name: _live(cast(Json, value)) for name, value in properties.items()}
        required = [name for name in cast(list[str], flat.get("required", [])) if name in properties]
        if required:
            projected["required"] = required
    return types.Schema.model_validate(projected)


def projected_parameters(tool: str) -> Json:
    """The flattened JSON shape behind a tool's Live declaration (for review and tests)."""
    return _flatten(cast(Json, cast(Json, SCHEMA["$defs"])[tool]))


@cache
def declarations() -> tuple[types.FunctionDeclaration, ...]:
    """Gemini declarations for exactly the eight tools, in canonical order."""
    return tuple(
        types.FunctionDeclaration(
            name=name,
            behavior=types.Behavior.BLOCKING,
            description=DESCRIPTIONS[name],
            parameters=_live(projected_parameters(name)),
        )
        for name in TOOLS
    )
