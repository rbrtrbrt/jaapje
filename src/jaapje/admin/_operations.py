"""Bounded, script-free operational views. Providers, never transcripts, own state."""

import logging
from collections.abc import Mapping, Sequence
from html import escape
from typing import cast
from urllib.parse import urlencode

from ._audio_diag import ROUTE_LABELS, DiagnosticStatus, RouteInfo
from ._logs import LogPage, sanitize
from ._pages import hidden, page, value_html
from ._service import RestartControl

LEVELS = {name: getattr(logging, name) for name in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")}


def logs(batch: LogPage, level: str, search: str, before: int | None, after: int | None) -> str:
    base = "/logs?" + urlencode({"level": level, "q": search})
    cursor_base = base + "&ring=" + batch.instance_id
    live = before is None
    cursor = batch.entries[-1].seq if batch.entries else (after or batch.newest_seq)
    # Every response contains at most PAGE_LIMIT entries; clients retain no server buffer.
    refresh = cursor_base + f"&after={cursor}#end"
    rows = "".join(
        f'<tr><td>{entry.seq}</td><td>{escape(entry.level)}</td>'
        f'<td>{escape(sanitize(entry.logger))}</td><td><pre>{escape(entry.message)}</pre></td></tr>'
        for entry in batch.entries
    )
    options = "".join(
        f'<option{" selected" if name == level else ""}>{name}</option>' for name in LEVELS
    )
    controls = (
        f'<a href="{escape(cursor_base + f"&before={cursor + 1}")}">Pauzeer scrollen</a>' if live else
        f'Gepauzeerd · <a href="{escape(base)}">Hervat live</a> · '
        f'<a href="{escape(cursor_base + f"&after={cursor}")}">Nieuw sinds pauze</a>'
    )
    older = (
        f'<a href="{escape(cursor_base + f"&before={batch.entries[0].seq}")}">Oudere regels</a>'
        if batch.more_before and batch.entries else ""
    )
    return page(
        "Logs",
        '<form method="get" action="/logs"><label>Minimaal <select name="level">'
        f'{options}</select></label> <label>Zoeken <input name="q" maxlength="200" '
        f'value="{escape(search)}"></label><button>Filteren</button></form>'
        f'<p>{controls} {older}</p><p>{batch.dropped} oudere regel(s) zijn al uit het geheugen.</p>'
        f'<table><tr><th>Cursor</th><th>Niveau</th><th>Bron</th><th>Bericht</th></tr>{rows}</table>'
        '<p id="end">Einde van deze begrensde pagina. Geen transcriptrecorder.</p>',
        refresh=5 if live else None, refresh_url=refresh if live else None,
    )


def playback(snapshot: Mapping[str, object]) -> str:
    current = dict(snapshot)
    current.setdefault("conversation", {"state": "unknown", "activity": "unknown"})
    current.setdefault("outage", {"state": "unknown"})
    current.setdefault("stale", "unknown")
    raw_host = current.get("host")
    host = dict(cast(Mapping[str, object], raw_host)) if isinstance(raw_host, Mapping) else {}
    host.setdefault("focus", "unknown")
    raw_players = host.get("players")
    players: dict[str, object] = {}
    if isinstance(raw_players, Mapping):
        for name, raw in cast(Mapping[str, object], raw_players).items():
            fields = dict(cast(Mapping[str, object], raw)) if isinstance(raw, Mapping) else {}
            for field in ("identity", "state", "position_seconds", "duration_seconds", "queue"):
                if fields.get(field) is None:
                    fields[field] = "unknown"
            players[name] = fields
    host["players"] = players or "unknown"
    current["host"] = host
    return page(
        "Afspelen en gesprek",
        '<p>Werkelijke host/provider-momentopname; onbekend/onbeschikbaar is geen idle. '
        'Een wachtrij of rendered samples bewijst geen fysieke hoorbaarheid. '
        'Verversen verandert de luistertoestand niet.</p>' + value_html(current), refresh=10,
    )


def service(control: RestartControl, token: str | None, previous: str | None, enabled: bool) -> str:
    info = control.info
    proof = ""
    if previous:
        proof = (
            '<p role="status">Voltooid: een nieuwe procesinstantie antwoordt. '
            'Controleer de versie hieronder; inhoud blijft gepauzeerd.</p>'
            if previous != info.instance_id else
            '<p role="status">Onzeker: dezelfde procesinstantie antwoordt nog; herstart niet bewezen.</p>'
        )
    form = ""
    if token and enabled:
        form = (
            '<form method="post" action="/service/restart">'
            + hidden("token", token) + hidden("instance", info.instance_id)
            + '<label><input type="checkbox" name="confirm" value="restart" required> '
            'Ik bevestig: herstart onderbreekt spraak, inhoud en HTTP. '
            'Posities worden bewaard; geen automatisch hervatten.</label> '
            '<button>Veilig herstarten</button></form>'
        )
    elif not enabled:
        form = '<p>Herstart onbeschikbaar: geen beheerde runtime/herstartcallback.</p>'
    return page(
        "Service", proof + value_html({"instance_id": info.instance_id, "pid": info.pid,
        "started_at": info.started_at.isoformat(), "version": info.version or "onbekend",
        "supervised": info.supervised, "restart": control.state}) + form
        + '<p>Geaccepteerd is niet voltooid. Verbindingsverlies bewijst nooit succes.</p>',
    )


def restart_result(control: RestartControl, admission: str) -> str:
    accepted = admission == "admitted"
    link = "/service?" + urlencode({"previous": control.info.instance_id})
    return page(
        "Herstart", f'<p role="status">{"Geaccepteerd" if accepted else "Geweigerd"}: '
        f'{escape(admission)}; toestand {control.state}. Nog geen voltooide herstart.</p>'
        '<p>HTTP-verlies is geen succes. Na opnieuw verbinden moet een nieuwe procesinstantie '
        'antwoorden; zonder antwoord blijft de uitkomst onzeker.</p>'
        f'<p><a href="{escape(link)}">Controleer teruggekeerde instantie en versie</a></p>',
    )


def audio(routes: Sequence[RouteInfo], status: DiagnosticStatus, token: str, notice: str = "") -> str:
    rows = "".join(
        f'<tr><th>{ROUTE_LABELS[info.route]}</th><td>{escape(sanitize(info.device or "onbekend"))}</td>'
        f'<td>{"beschikbaar" if info.available else "onbeschikbaar"} '
        f'{escape(sanitize(info.reason or ""))}</td><td>'
        '<form method="post" action="/audio">' + hidden("token", token)
        + hidden("route", info.route)
        + '<label><input type="checkbox" name="confirm" value="test" required> '
        'Ik bevestig hoorbaar geluid en onderbreking.</label> '
        '<button name="action" value="test">Test</button></form></td></tr>'
        for info in routes
    )
    return page(
        "Audio", f'<p role="status">{escape(notice)}</p>'
        '<p>Alleen na bevestiging: 2 seconden 440 Hz, −20 dBFS piek, 20 ms fades; '
        'spraak 16 kHz mono, hi-fi 44,1 kHz stereo PCM16. Geen automatische test of fallback. '
        'Inhoud blijft gepauzeerd. Controleer zelf route/geluid; geen akoestische kwalificatie.</p>'
        f'<table>{rows}</table>' + value_html({"state": status.state, "test_id": status.test_id,
        "route": status.route, "rendered_seconds": status.rendered_seconds,
        "reason": sanitize(status.reason or "")})
        + '<form method="post" action="/audio"><button name="action" value="stop">Stop</button></form>'
        '<p><a href="/audio">Status verversen (stil)</a>. Geaccepteerd/queued is geen '
        'bewijs van geluid; voltooid betekent uitsluitend gerapporteerde renderframes.</p>',
    )
