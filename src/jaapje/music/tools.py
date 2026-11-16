"""Catalog-backed music voice surface and trusted host activation authorization."""
from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from google.genai import types

from jaapje.announcements import AnnouncementKind
from jaapje.content_host import (
    Activation,
    ActivationEvent,
    ContentHost,
    ContentKind,
    ContentUnavailable,
)
from jaapje.music.catalog import AlbumId, Catalog, TrackId
from jaapje.music.player import MusicPlayer
from jaapje.music.recency import RecencyStore
from jaapje.music.resolve import (
    ChoiceList,
    ChoicePurpose,
    Choices,
    Exhausted,
    PersonRole,
    PlayRequest,
    Resolution,
    Resolved,
    Scope,
    browse,
    choose,
    more,
    resolve,
)
from jaapje.provenance import CallContext

type Handler = Callable[[dict[str, Any], CallContext], dict[str, object]]
type Resolver = Callable[[Catalog, Mapping[TrackId, datetime], PlayRequest], Resolution]

_SELECTION_FIELDS = {"query", "scope", "role", "track_number", "disc_number", "from_track", "list_id", "ordinal", "confirm_near_match"}
_ALLOWED: dict[str, set[str]] = {
    "music_find": {"query", "scope", "list_id", "more"},
    "music_play": _SELECTION_FIELDS,
    "music_queue": _SELECTION_FIELDS | {"action", "item_id"},
    "music_control": {"action"},
    "music_volume": {"level", "direction"},
    "music_status": set(),
}


class MusicTools:
    def __init__(self, player: MusicPlayer, catalog: Callable[[], Catalog | None],
                 recency: RecencyStore, host: ContentHost, *,
                 activation_for: Callable[[CallContext], Activation | None] = lambda _: None,
                 volume_only: Callable[[CallContext], bool] = lambda _: False,
                 resolver: Resolver = resolve) -> None:
        self.player, self.catalog, self.recency, self.host = player, catalog, recency, host
        self.activation_for, self.volume_only = activation_for, volume_only
        self.resolver = resolver
        self._lists: OrderedDict[str, ChoiceList] = OrderedDict()
        self._lock = threading.RLock()
        host.register(player)

    def handlers(self) -> dict[str, Handler]:
        return {name: self._handler(name) for name in _ALLOWED}

    def _handler(self, name: str) -> Handler:
        def handle(args: dict[str, Any], context: CallContext) -> dict[str, object]:
            activation = self.activation_for(context)
            try:
                with self._lock:
                    if set(args) - _ALLOWED[name]:
                        raise ValueError("Onbekend argument voor dit muziekgereedschap.")
                    return self._call(name, args, context, activation)
            except (ValueError, TypeError, ContentUnavailable) as exc:
                if activation is not None:
                    self.host.record_activation_event(activation, ActivationEvent.ERROR)
                return {"status": "unavailable" if isinstance(exc, ContentUnavailable) else "invalid_input", "message": str(exc)}
        return handle

    def _activation(self, activation: Activation | None) -> Activation:
        if activation is None or self.host.activation != activation:
            raise ContentUnavailable("Deze muziekopdracht hoort niet meer bij het huidige gesprek.")
        return activation

    def _call(self, name: str, args: dict[str, Any], context: CallContext,
              activation: Activation | None) -> dict[str, object]:
        if name == "music_status":
            return {"status": "ok", **self.player.snapshot()}
        if name == "music_find":
            catalog = self._catalog()
            if args.get("more"):
                result = more(self._list(args))
                if isinstance(result, Exhausted):
                    return {"status": "exhausted", "message": "Er zijn geen volgende mogelijkheden."}
                return self._present(result)
            return self._present(browse(catalog, self._text(args, "query", ""), Scope(self._text(args, "scope", "any"))))
        if name == "music_volume":
            level = self._integer(args, "level")
            direction = self._text(args, "direction") if "direction" in args else None
            value = self.player.set_volume(level=level, direction=direction)
            if activation is not None and self.volume_only(context):
                self.host.resume_after_volume_only(activation)
            return {"status": "ok", "level": value}
        if name == "music_control":
            action = self._text(args, "action")
            activation = self._activation(activation)
            if action in ("pause", "stop"):
                self.host.pause(ContentKind.MUSIC)
                self.player.pause()
                return {"status": "ok", "state": "paused"}
            if action == "resume":
                if not self.player.has_resumable():
                    raise ContentUnavailable("Er is geen muziek om verder mee te gaan.")
                start = self.player.resume
            elif action in ("next", "previous"):
                delta = 1 if action == "next" else -1
                self.player.navigation_available(delta)
                def start() -> None:
                    self.player.navigate(delta)
            else:
                raise ValueError("Kies pause, stop, resume, next of previous.")
            ticket = self.host.request_start(ContentKind.MUSIC, activation)
            if self.player.snapshot().get("warning_required"):
                ticket.require_announcement(AnnouncementKind.MUSIC_INCOMPLETE)
            outcome = ticket.commit(start)
            return self._deferred(str(outcome))
        if name == "music_queue":
            action = self._text(args, "action")
            if action == "list":
                return {"status": "ok", "queue": self.player.queue()}
            activation = self._activation(activation)
            if action == "remove":
                self.player.remove(self._text(args, "item_id"))
            elif action == "clear":
                self.player.clear_queue()
            elif action in ("append", "play_next", "after_this_track"):
                result = self._selection(args)
                if not isinstance(result, Resolved):
                    return self._present(result)
                identity = self.player.enqueue(result.selection, placement=action)
                self.host.record_activation_event(activation, ActivationEvent.QUEUE_EDIT)
                return {"status": "ok", "item_id": identity, "warnings": [w.message for w in result.selection.warnings]}
            else:
                raise ValueError("Onbekende wachtrijhandeling.")
            self.host.record_activation_event(activation, ActivationEvent.QUEUE_EDIT)
            return {"status": "ok", "queue": self.player.queue()}
        if name == "music_play":
            activation = self._activation(activation)
            result = self._selection(args)
            if not isinstance(result, Resolved):
                return self._present(result)
            selection = result.selection
            # Resolve completely before replacing anything; actual installation also fenced.
            def start() -> None:
                self.player.replace(selection)
                self.player.resume()
            ticket = self.host.request_start(ContentKind.MUSIC, activation)
            if selection.warnings:
                ticket.require_announcement(AnnouncementKind.MUSIC_INCOMPLETE)
            outcome = ticket.commit(start)
            return {**self._deferred(str(outcome)), "warnings": [w.message for w in selection.warnings],
                    "host_warning_required": bool(selection.warnings)}
        raise ValueError("Onbekend muziekgereedschap.")

    @staticmethod
    def _deferred(status: str) -> dict[str, object]:
        return {"status": status, "suppress_acknowledgment": True, "close_conversation": True}

    def _catalog(self) -> Catalog:
        catalog = self.catalog()
        if catalog is None:
            raise ContentUnavailable("De muziekbibliotheek is niet beschikbaar.")
        return catalog

    def _selection(self, args: dict[str, Any]) -> Resolution:
        catalog = self._catalog()
        if "list_id" in args:
            choices = self._list(args)
            if choices.purpose is ChoicePurpose.NEAR_MATCHES and args.get("confirm_near_match") is not True:
                raise ValueError("Vraag eerst of deze bijna-overeenkomst inderdaad bedoeld wordt.")
            ordinal = self._integer(args, "ordinal")
            if ordinal is None:
                raise ValueError("Noem het nummer binnen de gesproken keuzelijst.")
            return choose(catalog, self.recency.snapshot(), choices, ordinal)
        snapshot = self.player.snapshot()
        album = snapshot.get("album_id")
        from_track = args.get("from_track", False)
        if type(from_track) is not bool:
            raise ValueError("from_track moet een boolean zijn.")
        role = self._text(args, "role") if "role" in args else None
        return self.resolver(catalog, self.recency.snapshot(), PlayRequest(
            query=self._text(args, "query", ""), scope=Scope(self._text(args, "scope", "any")),
            role=PersonRole(role) if role else None, track_number=self._integer(args, "track_number"),
            disc_number=self._integer(args, "disc_number"), from_track=from_track,
            album_context=AlbumId(album) if isinstance(album, str) else None))

    def _list(self, args: dict[str, Any]) -> ChoiceList:
        token = self._text(args, "list_id")
        if token not in self._lists:
            raise ValueError("Die keuzelijst is verlopen; vraag opnieuw naar de mogelijkheden.")
        choices = self._lists[token]
        if choices.catalog_version != self._catalog().version:
            raise ValueError("De bibliotheek is gewijzigd; vraag een nieuwe keuzelijst.")
        return choices

    def _present(self, result: Resolution) -> dict[str, object]:
        if isinstance(result, Choices):
            choices = result.choices
            self._lists[choices.token] = choices
            while len(self._lists) > 32:
                self._lists.popitem(last=False)
            return {"status": "choices", "list_id": choices.token, "purpose": choices.purpose,
                    "message": choices.message, "choices": [{"ordinal": i, "label": c.label} for i, c in enumerate(choices.window, 1)], "has_more": choices.has_more}
        if isinstance(result, Resolved):
            return {"status": "resolved", "label": result.selection.label}
        return {"status": type(result).__name__.lower(), "message": result.message}

    @staticmethod
    def _text(args: dict[str, Any], key: str, default: str | None = None) -> str:
        value = args.get(key, default)
        if not isinstance(value, str):
            raise ValueError(f"{key} moet tekst zijn.")
        return value

    @staticmethod
    def _integer(args: dict[str, Any], key: str) -> int | None:
        value = args.get(key)
        if value is not None and type(value) is not int:
            raise ValueError(f"{key} moet een geheel getal zijn.")
        return value

    @staticmethod
    def declarations() -> list[types.FunctionDeclaration]:
        selection: dict[str, object] = {
            "query": {"type": "STRING"}, "scope": {"type": "STRING", "enum": ["any", "album", "work", "track"]},
            "role": {"type": "STRING", "enum": [role.value for role in PersonRole]},
            "track_number": {"type": "INTEGER", "minimum": 1}, "disc_number": {"type": "INTEGER", "minimum": 1},
            "from_track": {"type": "BOOLEAN"}, "list_id": {"type": "STRING"},
            "ordinal": {"type": "INTEGER", "minimum": 1, "maximum": 3}, "confirm_near_match": {"type": "BOOLEAN"},
        }
        specs: dict[str, tuple[str, dict[str, object], list[str]]] = {
            "music_find": ("Zoek of blader muziek; keuzelijsten hebben stabiele list_id en drie opties. Nog meer met more+list_id. Speelt niets.", {k: selection[k] for k in ("query", "scope", "list_id")} | {"more": {"type": "BOOLEAN"}}, []),
            "music_play": ("Speel een exact opgeloste album/werk/track of kies ordinal uit list_id. Bijna-overeenkomst vereist toestemming. Geen routinebevestiging; de host spreekt een verplichte onvolledigheidswaarschuwing uit na gespreksafsluiting en vóór muziek.", dict(selection), []),
            "music_queue": ("Bewerk alleen de wachtrij; start nooit. play_next na het huidige volledige werk, after_this_track direct na dit nummer. Verwijder met stabiele item_id.", dict(selection) | {"action": {"type": "STRING", "enum": ["append", "play_next", "after_this_track", "list", "remove", "clear"]}, "item_id": {"type": "STRING"}}, ["action"]),
            "music_control": ("Muziek pause/stop bewaart plan. resume exact; next/previous precies een nummer binnen het plan en starten na gesprek. Geen routinebevestiging.", {"action": {"type": "STRING", "enum": ["pause", "stop", "resume", "next", "previous"]}}, ["action"]),
            "music_volume": ("Onafhankelijk muziekvolume: level 0–100 of direction up/down (stap 10). Nul is dempen, 100 geen versterking. Hervatten wordt uitsluitend door de host bepaald.", {"level": {"type": "INTEGER", "minimum": 0, "maximum": 100}, "direction": {"type": "STRING", "enum": ["up", "down"]}}, []),
            "music_status": ("Gevraagd lokaal muziekoverzicht: opname/album/werk/track, positie, wachtrij en volume. Start niets.", {}, []),
        }
        return [types.FunctionDeclaration(name=name, description=description, behavior=types.Behavior.BLOCKING, parameters=types.Schema.model_validate({"type": "OBJECT", "properties": fields, "required": required})) for name, (description, fields, required) in specs.items()]
