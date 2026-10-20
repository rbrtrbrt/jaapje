"""Tool declarations and handlers for Gemini Live."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
from google.genai import types

if TYPE_CHECKING:
    from providers.nrc.module.service import NRCProvider

NRC_TOOL_DESCRIPTIONS = {
    "nrc_browse": (
        "Zoek of open gedateerde NRC-kranten, katernen, pagina's en artikellijsten. "
        "Combineer filters binnen de gekozen editie. show verandert de bladerplek niet; "
        "open wel. Niet voor actueel RSS-nieuws."
    ),
    "nrc_inspect": (
        "Haal brongegevens en toegankelijke artikeltekst met citeerbare blokken op. "
        "Vraag body voor een hele-artikelsamenvatting; evidence voor gerichte passages. "
        "Geeft geen eigen samenvatting en verandert afspelen of bladeren niet."
    ),
    "nrc_listen": (
        "Lees een NRC-artikel of selectie voor, voeg achteraan toe of speel als volgende. "
        "Bereidt lokale audio voor. NRC-audio is standaard; Gemini of terugval alleen "
        "na expliciete keuze. Een geaccepteerde opdracht is nog niet afgespeeld."
    ),
    "nrc_control": (
        "Bedien onmiddellijk de lokale NRC-lezer: pauze, hervatten, stoppen, zoeken, "
        "snelheid/volume, wachtrij, timer of opdracht annuleren. Geen netwerkwerk. "
        "Geef alleen velden die bij het gekozen command horen."
    ),
    "nrc_library": (
        "Beheer lokale NRC-kopieën zonder afspelen te starten: voorbereiden, actualiseren, "
        "Gemini-kosten schatten, verwijderen, gelabelde stemvergelijking of trouwcontrole."
    ),
    "nrc_history": (
        "Toon of markeer lokale luistergeschiedenis, bewaar een bladwijzer of vergeet "
        "expliciet gekozen lokale geschiedenis. Verandert geen NRC-accountgegevens."
    ),
    "nrc_status": (
        "Lees een begrensd lokaal overzicht van bladeren, speler, wachtrij, opdrachten, "
        "kopieën, geschiedenis, mogelijkheden en toegang zonder werk te starten."
    ),
}
NRC_TOOL_NAMES = frozenset(NRC_TOOL_DESCRIPTIONS)


class ToolRegistry:
    def __init__(self, nrc: NRCProvider | None = None) -> None:
        self.nrc = nrc
        self._handlers: dict[str, Callable[..., object]] = {}

    def register(self, name: str, handler: Callable[..., object]) -> None:
        self._handlers[name] = handler

    def get(self, name: str) -> Callable[..., object] | None:
        return self._handlers.get(name)


def create_registry(nrc: NRCProvider | None = None) -> ToolRegistry:
    registry = ToolRegistry(nrc)
    registry.register("get_news", get_news)
    registry.register("get_time", get_time)
    registry.register("get_weather", get_weather)
    for name in NRC_TOOL_DESCRIPTIONS:

        async def invoke(args: dict[str, Any], tool: str = name) -> dict[str, Any]:
            if nrc is None:
                return {
                    "status": "unavailable",
                    "reason": "provider_unconfigured",
                    "message": "De NRC-lezer is niet aangesloten.",
                }
            return await nrc.call(tool, args)

        registry.register(name, invoke)
    return registry


def _live_schema(schema: dict[str, Any], definitions: dict[str, Any]) -> types.Schema:
    """Expand canonical refs and retain Live's structural schema vocabulary.

    Conditional/action rules stay in the provider's full canonical validator.
    The serving declaration is guidance, never the authorization boundary.
    """
    if "$ref" in schema:
        return _live_schema(definitions[schema["$ref"].rsplit("/", 1)[1]], definitions)
    supported = {
        "type",
        "description",
        "enum",
        "format",
        "minimum",
        "maximum",
        "minItems",
        "maxItems",
        "minLength",
        "maxLength",
        "pattern",
        "required",
    }
    projected = {key: value for key, value in schema.items() if key in supported}
    if "type" in projected:
        projected["type"] = projected["type"].upper()
    if "properties" in schema:
        projected["properties"] = {
            name: _live_schema(value, definitions) for name, value in schema["properties"].items()
        }
    if "items" in schema:
        projected["items"] = _live_schema(schema["items"], definitions)
    if "anyOf" in schema:
        projected["anyOf"] = [_live_schema(value, definitions) for value in schema["anyOf"]]
    return types.Schema.model_validate(projected)


@cache
def _nrc_declarations() -> tuple[types.FunctionDeclaration, ...]:
    path = Path(__file__).resolve().parents[2] / "providers/nrc/spec/tool-calling-schema.json"
    definitions = json.loads(path.read_text(encoding="utf-8"))["$defs"]
    return tuple(
        types.FunctionDeclaration(
            name=name,
            behavior=types.Behavior.BLOCKING,
            description=description,
            parameters=_live_schema(definitions[name], definitions),
        )
        for name, description in NRC_TOOL_DESCRIPTIONS.items()
    )


def declarations() -> list[types.Tool]:
    return [
        types.Tool(
            function_declarations=[
                types.FunctionDeclaration(
                    name="get_news",
                    behavior=types.Behavior.BLOCKING,
                    description=(
                        "Haalt actuele openbare RSS-nieuwskoppen op van NOS, NRC of Trouw. "
                        "Alleen voor laatste headlines, niet voor wat er in een gedateerde "
                        "kranteneditie of katern staat. Gebruik daarvoor nrc_browse."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "source": types.Schema(
                                type=types.Type.STRING,
                                description="De nieuwsbron (NOS, NRC, Trouw). Standaard NOS.",
                            ),
                        },
                    ),
                ),
                types.FunctionDeclaration(
                    name="get_time",
                    behavior=types.Behavior.BLOCKING,
                    description=(
                        "Geeft de huidige datum en tijd. Gebruik deze functie wanneer "
                        "de gebruiker vraagt hoe laat het is, welke dag het is, "
                        "of naar de datum vraagt."
                    ),
                ),
                types.FunctionDeclaration(
                    name="get_weather",
                    behavior=types.Behavior.BLOCKING,
                    description=(
                        "Geeft het huidige weer voor een locatie. Gebruik deze functie "
                        "wanneer de gebruiker vraagt naar het weer, de temperatuur, "
                        "of of het gaat regenen."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "location": types.Schema(
                                type=types.Type.STRING,
                                description=(
                                    "De locatie (bv. Amsterdam, Utrecht). "
                                    "Standaard: de huidige locatie van de gebruiker."
                                ),
                            ),
                        },
                    ),
                ),
                *_nrc_declarations(),
            ],
        ),
    ]


async def get_news(args: dict[str, Any]) -> str:
    source = str(args.get("source", "NOS")).lower()
    feed_urls: dict[str, str] = {
        "nos": "https://feeds.nos.nl/nosnieuwsalgemeen",
        "nrc": "https://www.nrc.nl/rss/",
        "trouw": "https://www.trouw.nl/rss/",
    }
    url = feed_urls.get(source, feed_urls["nos"])

    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(url, timeout=10.0)
            text = response.text

        items = re.findall(r"<item>[\s\S]*?</item>", text)
        headlines: list[str] = []
        for item in items[:5]:
            match = re.search(r"<title><!\[CDATA\[(.*?)\]\]></title>", item)
            if not match:
                match = re.search(r"<title>(.*?)</title>", item)
            if match:
                headlines.append(match.group(1))

        if not headlines:
            return f"Ik kon geen nieuws ophalen van {source.upper()}."
        return f"Het laatste nieuws van {source.upper()}: {'. '.join(headlines)}"
    except Exception as e:
        return f"Er is een fout opgetreden bij het ophalen van het nieuws: {e}"


def get_time(_args: dict[str, Any]) -> str:
    now = datetime.now()
    return f"Het is vandaag {now:%A %d %B}, {now:%H:%M} uur."


async def get_weather(args: dict[str, Any]) -> str:
    location = str(args.get("location", "onbekend"))
    return (
        f"Sorry, de weersinformatie voor {location} is nog niet beschikbaar. "
        "Deze functie volgt in een latere versie."
    )
