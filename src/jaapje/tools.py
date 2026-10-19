"""Tool declarations and handlers for Gemini Live."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

import httpx
from google.genai import types


@dataclass(frozen=True, kw_only=True)
class CallContext:
    """Trusted provenance for one tool call, supplied by Python, never by Gemini.

    Handlers receive it as a separate parameter from the model's arguments, so
    arguments reusing these names cannot override it. ``input_at`` is the
    originating input's UTC time (see ``transcript.TurnOrigin``), frozen before
    the handler runs; ``call_id`` is Gemini's function-call ID.
    """

    input_at: datetime
    run_id: str
    session_id: str
    turn_id: str
    call_id: str | None
    actor: Literal["user", "agent"]


type ToolHandler = Callable[[dict[str, Any], CallContext], object]
"""Sync or async; ``_handle_tool_calls`` awaits coroutine functions directly
and runs plain functions in an executor."""


class ToolRegistry:
    def __init__(self) -> None:
        self._handlers: dict[str, ToolHandler] = {}

    def register(self, name: str, handler: ToolHandler) -> None:
        self._handlers[name] = handler

    def get(self, name: str) -> ToolHandler | None:
        return self._handlers.get(name)


def create_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register("get_news", get_news)
    registry.register("get_time", get_time)
    registry.register("get_weather", get_weather)
    return registry


def declarations() -> list[types.Tool]:
    return [
        types.Tool(
            function_declarations=[
                types.FunctionDeclaration(
                    name="get_news",
                    behavior=types.Behavior.BLOCKING,
                    description=(
                        "Haalt de laatste nieuwskoppen op van een nieuwsbron. "
                        "Gebruik deze functie wanneer de gebruiker vraagt naar het nieuws, "
                        "wat er in de krant staat, of wat de laatste headlines zijn."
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
            ],
        ),
    ]


async def get_news(args: dict[str, Any], _context: CallContext) -> str:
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


def get_time(_args: dict[str, Any], _context: CallContext) -> str:
    now = datetime.now()
    return f"Het is vandaag {now:%A %d %B}, {now:%H:%M} uur."


async def get_weather(args: dict[str, Any], _context: CallContext) -> str:
    location = str(args.get("location", "onbekend"))
    return (
        f"Sorry, de weersinformatie voor {location} is nog niet beschikbaar. "
        "Deze functie volgt in een latere versie."
    )
