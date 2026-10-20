"""Tool declarations and handlers for Gemini Live."""

import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

import httpx
from google.genai import types

from .memory import (
    PERSONALITY_MODES,
    PREFERENCE_KEYS,
    SUPPORTED_NEWSPAPERS,
    AddNote,
    MemoryResult,
    MemoryWorker,
    RemoveNote,
    SetNewspaperProgress,
    SetPersonFact,
    SetPreference,
    UpdateBookProgress,
)
from .provenance import CallContext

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


def create_registry(memory: MemoryWorker) -> ToolRegistry:
    registry = ToolRegistry()
    registry.register("get_news", get_news)
    registry.register("get_time", get_time)
    registry.register("get_weather", get_weather)
    registry.register("setPreference", _set_preference(memory))
    registry.register("setPersonality", _set_personality(memory))
    registry.register("readMemory", _read_memory(memory))
    registry.register("setPersonFact", _set_person_fact(memory))
    registry.register("addNote", _add_note(memory))
    registry.register("removeNote", _remove_note(memory))
    registry.register("updateBookProgress", _update_book_progress(memory))
    registry.register("setNewspaperProgress", _set_newspaper_progress(memory))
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
                types.FunctionDeclaration(
                    name="setPreference",
                    behavior=types.Behavior.BLOCKING,
                    description=(
                        "Slaat een uitdrukkelijke, blijvende voorkeur van de gebruiker op, "
                        "bijvoorbeeld 'Trouw wil ik altijd op 80% snelheid'. Alleen gebruiken "
                        "als de gebruiker dit zelf vraagt, nooit op basis van een vermoeden. "
                        "Het resultaat vertelt of het gelukt is; meld een mislukking eerlijk."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "key": types.Schema(
                                type=types.Type.STRING,
                                enum=list(PREFERENCE_KEYS),
                                description=(
                                    "newspaper_speed / book_speed: voorleessnelheid; "
                                    "default_newspaper: Trouw of NRC; "
                                    "personality: kort of gezellig."
                                ),
                            ),
                            "value": types.Schema(
                                type=types.Type.STRING,
                                description=(
                                    "De waarde zoals de gebruiker hem noemde, bv. '80%', "
                                    "'0.8', 'NRC' of 'kort'."
                                ),
                            ),
                        },
                        required=["key", "value"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="setPersonality",
                    behavior=types.Behavior.BLOCKING,
                    description=(
                        "Wisselt blijvend de persoonlijkheid van Jaapje als de gebruiker "
                        "daarom vraagt: 'wees wat korter' is kort, 'praat wat gezelliger' is "
                        "gezellig. Volg daarna de stijl uit het resultaat."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "mode": types.Schema(
                                type=types.Type.STRING, enum=list(PERSONALITY_MODES)
                            ),
                        },
                        required=["mode"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="readMemory",
                    behavior=types.Behavior.BLOCKING,
                    description=(
                        "Leest één opgeslagen geheugenbestand dat niet geladen is ('op "
                        "aanvraag'), met precies het pad uit het geheugenoverzicht, bv. "
                        "'people/Pieter de Vries_Piet_(buurman).md'. Gebruik dit voordat je "
                        "zegt dat je iets over de gebruiker, zijn mensen, boeken, notities of "
                        "voorkeuren niet weet, en voordat je een standaardinstelling of "
                        "gewoonte toepast. Geeft alleen dat ene bestand terug; bij een oud pad "
                        "krijg je het actuele overzicht."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "file": types.Schema(
                                type=types.Type.STRING,
                                description="Pad uit het geheugenoverzicht, relatief aan het "
                                "geheugen.",
                            ),
                        },
                        required=["file"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="setPersonFact",
                    behavior=types.Behavior.BLOCKING,
                    description=(
                        "Legt één gegeven vast over iemand die de gebruiker kent, als de "
                        "gebruiker het vertelt: telefoonnummer, verjaardag, relatie, adres of "
                        "iets anders ('note'). Een nieuw soort gegeven wordt gewoon geaccepteerd. "
                        "De persoon wordt gezocht op volledige naam, bijnaam of relatie uit het "
                        "geheugenoverzicht; een nieuwe persoon alleen met voor- en achternaam. "
                        "Bij 'ambiguous' vraag je wie bedoeld wordt; kies nooit zelf. Een nieuwe "
                        "volledige naam (full_name) of relatie vervangt de oude, een bijnaam "
                        "(aliases) komt erbij; het bestand krijgt dan een nieuwe naam (zie "
                        "'record'). Meld een mislukking eerlijk."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "name": types.Schema(
                                type=types.Type.STRING,
                                description=(
                                    "Volledige naam, bijnaam of relatie zoals in het "
                                    "overzicht (bv. 'Willem Janssen', 'Wim', 'zoon'), of "
                                    "precies een pad uit het overzicht als er meerdere "
                                    "personen passen."
                                ),
                            ),
                            "attribute": types.Schema(
                                type=types.Type.STRING,
                                description=(
                                    "Soort gegeven, bij voorkeur een bekende naam uit de "
                                    "persoonsattributen, bv. phone, birthday, relationship "
                                    "of note."
                                ),
                            ),
                            "value": types.Schema(
                                type=types.Type.STRING,
                                description=(
                                    "De waarde zoals de gebruiker hem noemde, bv. "
                                    "'06 12345678' of verjaardag '1956-02-29' (of '02-29' "
                                    "zonder jaar)."
                                ),
                            ),
                        },
                        required=["name", "attribute", "value"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="addNote",
                    behavior=types.Behavior.BLOCKING,
                    description=(
                        "Bewaart een notitie als de gebruiker uitdrukkelijk vraagt iets te "
                        "onthouden, bv. 'onthoud dat de tandarts morgen belt'. Nooit op eigen "
                        "initiatief. Het resultaat geeft het notitienummer en de tekst met "
                        "vaste datums; vraagt het om een datum, vraag die dan aan de gebruiker."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "text": types.Schema(
                                type=types.Type.STRING,
                                description=(
                                    "De notitie in één zin. Laat vandaag, morgen, overmorgen "
                                    "en over N dagen staan zoals de gebruiker ze zei; schrijf "
                                    "een andere, zekere datum als JJJJ-MM-DD."
                                ),
                            ),
                            "topic": types.Schema(
                                type=types.Type.STRING,
                                description=(
                                    "Kort onderwerp voor het overzicht, één tot drie woorden, "
                                    "bv. 'Tandarts'."
                                ),
                            ),
                        },
                        required=["text"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="removeNote",
                    behavior=types.Behavior.BLOCKING,
                    description=(
                        "Verwijdert precies één notitie als de gebruiker vraagt die te "
                        "vergeten, bv. 'vergeet dat'. Gebruik het nummer uit het "
                        "geheugenoverzicht of uit het addNote-resultaat; twijfel je welke "
                        "notitie bedoeld is, vraag het dan."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "id": types.Schema(
                                type=types.Type.INTEGER, description="Het notitienummer."
                            ),
                        },
                        required=["id"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="updateBookProgress",
                    behavior=types.Behavior.BLOCKING,
                    description=(
                        "Slaat op waar de gebruiker in een luisterboek is: titel, schrijver, "
                        "hoofdstuk en positie in seconden binnen dat hoofdstuk. Alleen gebruiken "
                        "met een echte, bekende positie (bijvoorbeeld als de gebruiker die zelf "
                        "noemt); verzin nooit een positie. Terugspoelen telt ook. Gebruik de "
                        "titel en schrijver precies zoals in het geheugenoverzicht als het boek "
                        "daar al staat."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "book": types.Schema(type=types.Type.STRING, description="Titel."),
                            "author": types.Schema(
                                type=types.Type.STRING, description="Schrijver."
                            ),
                            "chapter": types.Schema(
                                type=types.Type.INTEGER, description="Hoofdstuk, vanaf 1."
                            ),
                            "position": types.Schema(
                                type=types.Type.NUMBER,
                                description="Seconden vanaf het begin van het hoofdstuk.",
                            ),
                        },
                        required=["book", "author", "chapter", "position"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="setNewspaperProgress",
                    behavior=types.Behavior.BLOCKING,
                    description=(
                        "Noteert dat één artikel uit een krantenuitgave is voorgelezen, zodat "
                        "het niet nog eens wordt voorgelezen. Alleen gebruiken met het echte "
                        "artikel-ID van de krant; verzin er nooit een."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "source": types.Schema(
                                type=types.Type.STRING, enum=list(SUPPORTED_NEWSPAPERS)
                            ),
                            "date": types.Schema(
                                type=types.Type.STRING,
                                description="Datum van de krantenuitgave, JJJJ-MM-DD.",
                            ),
                            "articleId": types.Schema(
                                type=types.Type.STRING,
                                description="Het artikel-ID van de krant, ongewijzigd.",
                            ),
                        },
                        required=["source", "date", "articleId"],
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


def _set_preference(memory: MemoryWorker) -> ToolHandler:
    async def set_preference(args: dict[str, Any], context: CallContext) -> dict[str, object]:
        return await _apply_preference(memory, args.get("key"), args.get("value"), context)

    return set_preference


def _set_personality(memory: MemoryWorker) -> ToolHandler:
    async def set_personality(args: dict[str, Any], context: CallContext) -> dict[str, object]:
        return await _apply_preference(memory, "personality", args.get("mode"), context)

    return set_personality


async def _apply_preference(
    memory: MemoryWorker, key: object, value: object, context: CallContext
) -> dict[str, object]:
    """Shape-check Gemini's JSON; the memory module validates the meaning."""
    if (
        not isinstance(key, str)
        or isinstance(value, bool)
        or not isinstance(value, str | int | float)
    ):
        result = MemoryResult(
            status="invalid_input",
            message="Geef een voorkeur en een waarde als tekst. Er is niets opgeslagen.",
        )
    else:
        result = await memory.apply(SetPreference(key=key, value=str(value)), context)
    return result.to_json()


def _read_memory(memory: MemoryWorker) -> ToolHandler:
    async def read_memory(args: dict[str, Any], _context: CallContext) -> dict[str, object]:
        file = args.get("file")
        if not isinstance(file, str):
            return MemoryResult(
                status="invalid_input",
                message="Geef het pad uit het geheugenoverzicht als tekst. Er is niets gelezen.",
            ).to_json()
        return (await memory.read(file)).to_json()

    return read_memory


def _set_person_fact(memory: MemoryWorker) -> ToolHandler:
    async def set_person_fact(args: dict[str, Any], context: CallContext) -> dict[str, object]:
        name, attribute, value = args.get("name"), args.get("attribute"), args.get("value")
        if (
            not isinstance(name, str)
            or not isinstance(attribute, str)
            or isinstance(value, bool)
            or not isinstance(value, str | int | float)
        ):
            return MemoryResult(
                status="invalid_input",
                message="Geef een persoon, een soort gegeven en een waarde als tekst. Er is "
                "niets opgeslagen.",
            ).to_json()
        command = SetPersonFact(name=name, attribute=attribute, value=str(value))
        return (await memory.apply(command, context)).to_json()

    return set_person_fact


def _add_note(memory: MemoryWorker) -> ToolHandler:
    async def add_note(args: dict[str, Any], context: CallContext) -> dict[str, object]:
        text, topic = args.get("text"), args.get("topic")
        if not isinstance(text, str) or not isinstance(topic, str | None):
            return MemoryResult(
                status="invalid_input",
                message="Geef de notitie als tekst. Er is niets opgeslagen.",
            ).to_json()
        return (await memory.apply(AddNote(text=text, topic=topic), context)).to_json()

    return add_note


def _remove_note(memory: MemoryWorker) -> ToolHandler:
    async def remove_note(args: dict[str, Any], context: CallContext) -> dict[str, object]:
        number = _note_number(args.get("id"))
        if number is None:
            return MemoryResult(
                status="invalid_input",
                message="Geef het notitienummer als geheel getal. Er is niets verwijderd.",
            ).to_json()
        return (await memory.apply(RemoveNote(id=number), context)).to_json()

    return remove_note


def _note_number(value: object) -> int | None:
    """Gemini sends JSON numbers as floats; accept only whole numbers."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isdecimal():
        return int(value)
    return None


def _update_book_progress(memory: MemoryWorker) -> ToolHandler:
    async def update_book_progress(args: dict[str, Any], context: CallContext) -> dict[str, object]:
        book, author = args.get("book"), args.get("author")
        chapter, position = args.get("chapter"), args.get("position")
        if (
            not isinstance(book, str)
            or not isinstance(author, str)
            or not isinstance(chapter, int | float)
            or not isinstance(position, int | float)
            or isinstance(chapter, bool)
            or isinstance(position, bool)
        ):
            result = MemoryResult(
                status="invalid_input",
                message="Geef titel en schrijver als tekst en hoofdstuk en positie als getal. "
                "Er is niets opgeslagen.",
            )
        else:
            command = UpdateBookProgress(
                book=book, author=author, chapter=chapter, position=position
            )
            result = await memory.apply(command, context)
        return result.to_json()

    return update_book_progress


def _set_newspaper_progress(memory: MemoryWorker) -> ToolHandler:
    async def set_newspaper_progress(
        args: dict[str, Any], context: CallContext
    ) -> dict[str, object]:
        source, day, article = args.get("source"), args.get("date"), args.get("articleId")
        if not isinstance(source, str) or not isinstance(day, str) or not isinstance(article, str):
            result = MemoryResult(
                status="invalid_input",
                message="Geef krant, datum en artikel-ID als tekst. Er is niets opgeslagen.",
            )
        else:
            command = SetNewspaperProgress(source=source, date=day, article_id=article)
            result = await memory.apply(command, context)
        return result.to_json()

    return set_newspaper_progress
