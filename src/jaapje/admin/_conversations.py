"""Bounded caregiver views of the canonical text ledger and optional audio archive."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from typing import TYPE_CHECKING, cast
from urllib.parse import quote, urlencode

from . import _pages
from ._network import Request

if TYPE_CHECKING:
    from ..conversation_archive import ConversationArchive
    from ..transcript import TranscriptBrowser


def _items(batch: Mapping[str, object]) -> list[Mapping[str, object]]:
    return cast(list[Mapping[str, object]], batch.get("items", []))


def _coverage(batch: Mapping[str, object]) -> str:
    return _pages.value_html({key: value for key, value in batch.items() if key != "items"})


def _continuation(path: str, batch: Mapping[str, object], parameter: str = "cursor") -> str:
    cursor = batch.get("next_cursor")
    if not isinstance(cursor, str) or not cursor:
        return ""
    href = path + "?" + urlencode({parameter: cursor})
    return f'<p><a href="{escape(href)}">Volgende begrensde pagina</a></p>'


def transcript_href(run: object, session: object) -> str:
    return f"/conversations/transcripts/{quote(str(run), safe='')}/{quote(str(session), safe='')}"


def overview(
    recordings: ConversationArchive | None,
    transcripts: TranscriptBrowser | None,
    values: Mapping[str, str],
) -> tuple[HTTPStatus, str]:
    body = (
        "<p>Privé gespreksdiagnostiek. Tekst komt uit het bestaande canonieke transcript; "
        "gegenereerde tekst bewijst niet dat iemand die heeft gehoord.</p>"
        "<h2>Audio-opnamen</h2>"
    )
    if recordings is None:
        body += "<p>Audio-opname niet aangesloten; bestaande tekst blijft inspecteerbaar.</p>"
    else:
        body += recording_settings(recordings.snapshot())
        batch = recordings.list_recordings(cursor=values.get("audio_cursor"), limit=25)
        body += _coverage(batch) + "<ul>"
        for item in _items(batch):
            identifier = str(item.get("id", ""))
            href = "/conversations/recordings/" + quote(identifier, safe="")
            body += (
                f'<li><a href="{escape(href)}">'
                f'{escape(str(item.get("timestamp_utc", "onbekend")))} — '
                f'{escape(str(item.get("duration_seconds", "?")))} s</a> '
                f'{escape(str(item.get("outcome", "unknown")))}; '
                f'volledig: {escape(str(item.get("complete", False)))} '
                f'<small>({escape(identifier)})</small></li>'
            )
        body += "</ul>" + _continuation("/conversations", batch, "audio_cursor")
    body += "<h2>Canonieke transcripties</h2>"
    if transcripts is None:
        body += "<p>Tekstopslag niet aangesloten / niet beschikbaar.</p>"
    else:
        batch = transcripts.sessions(cursor=values.get("text_cursor"), limit=25)
        body += _coverage(batch) + "<ul>"
        for item in _items(batch):
            href = transcript_href(item.get("run_id"), item.get("session_id"))
            body += (
                f'<li><a href="{escape(href)}">{escape(str(item.get("timestamp_utc", "onbekend")))} '
                f'— {escape(str(item.get("session_id", "onbekend")))}</a> '
                f'{escape(str(item.get("status", "unknown")))}</li>'
            )
        body += "</ul>" + _continuation("/conversations", batch, "text_cursor")
    return HTTPStatus.OK, _pages.page("Gesprekken", body)


def transcript(
    browser: TranscriptBrowser | None, run: str, session: str, values: Mapping[str, str],
) -> tuple[HTTPStatus, str]:
    if browser is None:
        return HTTPStatus.SERVICE_UNAVAILABLE, _pages.message("Transcript", "Tekstopslag niet aangesloten.")
    batch = browser.events(run, session, cursor=values.get("cursor"), limit=100)
    body = (
        '<p><a href="/conversations">Gesprekken</a></p>'
        "<p>user = invoertranscriptie; agent = gegenereerde tekst/tooluitvoer. "
        "generated_not_heard = gegenereerd, niet bewezen gehoord. "
        "render_end beschrijft fysieke uitvoer, nooit bewezen horen. "
        "interrupted = onderbroken; unfinished = onaf; unknown = onbekend. "
        "Ontbrekend bewijs is geen bewijs van voltooiing.</p>"
        + _coverage(batch)
    )
    for item in _items(batch):
        actor = {"user": "Gebruiker", "agent": "Jaapje"}.get(
            str(item.get("actor")), "Gebeurtenis"
        )
        body += (
            "<article><h2>" + actor + " — "
            + escape(str(item.get("event", "unknown"))) + "</h2>"
            + "<p>" + escape(str(item.get("timestamp_utc", "onbekend")))
            + " · " + escape(str(item.get("status") or item.get("outcome") or ""))
            + "</p>"
        )
        if item.get("text"):
            body += "<pre>" + escape(str(item["text"])) + "</pre>"
        if item.get("text_source") == "generated_not_heard":
            body += "<p>Gegenereerd; niet bewezen gehoord.</p>"
        if item.get("event") in {"tool_call", "tool_result"}:
            body += _pages.value_html({
                key: item.get(key) for key in ("name", "arguments", "result", "outcome")
                if item.get(key) is not None
            })
        body += (
            "<details><summary>Technische details</summary>"
            + _pages.value_html(item) + "</details></article>"
        )
    body += _continuation(transcript_href(run, session), batch)
    return HTTPStatus.OK, _pages.page("Transcript", body)


def recording_settings(snapshot: Mapping[str, object]) -> str:
    body = (
        "<p>Alleen geactiveerde gesprekken, geen doorlopende kameropname. "
        "Toestemming van aanwezigen blijft vereist. Inschakelen geldt vanaf de volgende "
        "activatie; uitschakelen stopt nieuwe audio direct en wist oude opnamen niet. "
        "Audio en canonieke tekst hebben afzonderlijke bewaartermijnen.</p>"
        + _pages.value_html(snapshot)
    )
    revision = snapshot.get("revision")
    if snapshot.get("state") == "ready" and isinstance(revision, str) and revision:
        body += (
            '<form method="post" action="/conversations/recording">'
            f'<input type="hidden" name="revision" value="{escape(revision)}">'
            '<label>Audio-opname <select name="enabled">'
            f'<option value="off"{" selected" if not snapshot.get("enabled") else ""}>Uit</option>'
            f'<option value="on"{" selected" if snapshot.get("enabled") else ""}>Aan</option>'
            '</select></label> <label><input type="checkbox" name="confirm" '
            'value="recording" required> Ik bevestig deze opname-instelling en toestemming.'
            '</label><button>Instelling opslaan</button></form>'
        )
    return body


def setting(
    recordings: ConversationArchive | None, fields: Mapping[str, str],
) -> tuple[HTTPStatus, str]:
    if recordings is None:
        return HTTPStatus.SERVICE_UNAVAILABLE, _pages.message("Audio-opname", "Niet aangesloten.")
    if (
        set(fields) != {"enabled", "revision", "confirm"}
        or fields.get("enabled") not in {"on", "off"}
        or fields.get("confirm") != "recording"
        or not fields.get("revision") or len(fields["revision"]) > 256
    ):
        raise ValueError("Bevestig een geldige instelling met de actuele revisie.")
    try:
        result = recordings.set_enabled(fields["enabled"] == "on", fields["revision"])
    except Exception:
        # A native persistent mutation may already have happened: do not retry.
        return HTTPStatus.SERVICE_UNAVAILABLE, _pages.message(
            "Uitkomst onzeker",
            "Opslaguitkomst onbekend (outcome_uncertain). Herlaad de toestand; herhaal niet blind.",
        )
    status = result.get("status")
    code = (
        HTTPStatus.OK if status == "ok" else
        HTTPStatus.CONFLICT if status == "conflict" else HTTPStatus.SERVICE_UNAVAILABLE
    )
    notice = (
        "<p>Instelling duurzaam opgeslagen.</p>" if status == "ok" else
        "<p>Niet bevestigd. Bij outcome_uncertain/partial_failure kan de toestand gedeeltelijk "
        "gewijzigd zijn; herlaad de toestand en herhaal niet blind.</p>"
    )
    return code, _pages.page(
        "Audio-opname", notice + _pages.value_html(result)
        + '<p><a href="/conversations\">Actuele toestand herladen</a></p>',
    )


def recording(
    archive: ConversationArchive | None, identifier: str,
) -> tuple[HTTPStatus, str]:
    if archive is None:
        return HTTPStatus.SERVICE_UNAVAILABLE, _pages.message("Opname", "Audio-opslag niet aangesloten.")
    item = archive.recording(identifier)
    if item is None:
        return HTTPStatus.NOT_FOUND, _pages.message("Opname", "Opname niet gevonden of verlopen.")
    body = (
        '<p><a href="/conversations">Gesprekken</a></p>'
        "<p>Stereo WAV: microfoon links; werkelijk door het apparaat uitgevoerde spraak rechts. "
        "Uitvoer bewijst geen horen. Stilte kan een pauze zijn; gaten/verlies en onvolledigheid "
        "staan in de metadata. complete=false / partial / unknown betekent geen bewezen "
        "volledige opname.</p>"
        + _pages.value_html({
            key: item.get(key) for key in (
                "timestamp_utc", "duration_seconds", "outcome", "complete", "gap_reasons"
            )
        })
    )
    if item.get("has_audio"):
        path = "/conversations/audio/" + quote(identifier, safe="") + ".wav"
        body += (
            f'<audio controls preload="none" src="{escape(path)}"></audio>'
            f'<p><a href="{escape(path)}?download=1" download>WAV downloaden</a></p>'
        )
    else:
        body += "<p>Audio niet beschikbaar (bijvoorbeeld nog actief, ontbrekend of opslagfout).</p>"
    if item.get("transcript_run_id") and item.get("transcript_session_id"):
        href = transcript_href(item["transcript_run_id"], item["transcript_session_id"])
        body += f'<p><a href="{escape(href)}">Gekoppeld canoniek transcript</a></p>'
    else:
        body += "<p>Geen gekoppeld transcript: bijvoorbeeld activering mislukt of tekstopslag uit.</p>"
    body += (
        "<details><summary>Technische opnamemetadata</summary>"
        + _pages.value_html(item) + "</details>"
    )
    return HTTPStatus.OK, _pages.page("Gespreksopname", body)


def _byte_range(value: str | None, size: int) -> tuple[int, int, HTTPStatus]:
    if value is None:
        return 0, size, HTTPStatus.OK
    match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", value)
    if match is None or not any(match.groups()) or size == 0:
        raise ValueError("Ongeldig bereik.")
    first, last = match.groups()
    if not first:
        count = int(last)
        if count == 0:
            raise ValueError("Leeg bereik.")
        start, stop = max(0, size - count), size
    else:
        start = int(first)
        stop = min(size, int(last) + 1) if last else size
        if start >= size or stop <= start:
            raise ValueError("Bereik buiten opname.")
    return start, stop, HTTPStatus.PARTIAL_CONTENT


def _audio_headers(
    handler: BaseHTTPRequestHandler, status: HTTPStatus, length: int, *,
    content_range: str | None = None, disposition: str | None = None,
) -> None:
    handler.send_response(status)
    for name, value in (
        ("Content-Type", "audio/wav"), ("Cache-Control", "no-store"),
        ("X-Content-Type-Options", "nosniff"), ("Accept-Ranges", "bytes"),
        ("Referrer-Policy", "no-referrer"), ("X-Frame-Options", "DENY"),
        ("Content-Security-Policy", "default-src 'none'"),
        ("Content-Length", str(length)),
    ):
        handler.send_header(name, value)
    if content_range is not None:
        handler.send_header("Content-Range", content_range)
    if disposition is not None:
        handler.send_header("Content-Disposition", disposition)
    handler.end_headers()


def audio(
    handler: BaseHTTPRequestHandler, request: Request,
    archive: ConversationArchive | None, identifier: str, values: Mapping[str, str],
) -> None:
    """Only called after common admission; streams outside the serialized route lock."""
    if request.headers.get("sec-fetch-site") not in {None, "same-origin", "none"}:
        _audio_headers(handler, HTTPStatus.FORBIDDEN, 0)
        return
    if request.method not in {"GET", "HEAD"}:
        _audio_headers(handler, HTTPStatus.METHOD_NOT_ALLOWED, 0)
        return
    if set(values) - {"download"} or values.get("download", "1") != "1":
        _audio_headers(handler, HTTPStatus.BAD_REQUEST, 0)
        return
    if archive is None:
        _audio_headers(handler, HTTPStatus.SERVICE_UNAVAILABLE, 0)
        return
    try:
        asset = archive.open_audio(identifier)
    except ValueError:
        _audio_headers(handler, HTTPStatus.BAD_REQUEST, 0)
        return
    except Exception:
        _audio_headers(handler, HTTPStatus.SERVICE_UNAVAILABLE, 0)
        return
    if asset is None:
        _audio_headers(handler, HTTPStatus.NOT_FOUND, 0)
        return
    try:
        if re.fullmatch(r"[A-Za-z0-9_.-]{1,128}\.wav", asset.filename) is None:
            _audio_headers(handler, HTTPStatus.SERVICE_UNAVAILABLE, 0)
            return
        try:
            start, stop, status = _byte_range(request.headers.get("range"), asset.size)
        except ValueError:
            _audio_headers(
                handler, HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, 0,
                content_range=f"bytes */{asset.size}",
            )
            return
        disposition = "attachment" if "download" in values else "inline"
        _audio_headers(
            handler, status, stop - start,
            content_range=f"bytes {start}-{stop - 1}/{asset.size}" if status == 206 else None,
            disposition=f'{disposition}; filename="{asset.filename}"',
        )
        if request.method == "HEAD":
            return
        while start < stop:
            chunk = os.pread(asset.fd, min(64 * 1024, stop - start), start)
            if not chunk:
                raise OSError("Audio ended before declared size")
            handler.wfile.write(chunk)
            start += len(chunk)
    finally:
        os.close(asset.fd)
