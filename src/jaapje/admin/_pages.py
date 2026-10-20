"""Server-rendered HTML for the panel: no scripts, no external assets.

Every dynamic value is escaped. The Dashboard shows only the health snapshot
(categories, states and counts by construction, never secrets or memory
content); the Memory pages show file names and raw record text.
"""

from collections.abc import Mapping, Sequence
from html import escape
from typing import cast
from urllib.parse import quote

from ..memory import AdminDomain, RawRecord

DASHBOARD_REFRESH_SECONDS = 10
_STYLE = (
    "body{font-family:system-ui,sans-serif;max-width:64rem;margin:1rem auto;padding:0 1rem}"
    "nav a{margin-right:1rem}table{border-collapse:collapse}"
    "td,th{border:1px solid #ccc;padding:.2rem .5rem;text-align:left;vertical-align:top}"
    "pre{white-space:pre-wrap;background:#f6f6f6;padding:.5rem;border:1px solid #ddd}"
    ".bad{color:#b00;font-weight:bold}.ok{color:#070}"
)


def page(title: str, body: str, *, refresh: int | None = None) -> str:
    meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    return (
        '<!doctype html><html lang="nl"><head><meta charset="utf-8">'
        f"<title>Jaapje beheer: {escape(title)}</title>{meta}<style>{_STYLE}</style></head>"
        '<body><nav><a href="/">Dashboard</a><a href="/memory">Geheugen</a></nav>'
        f"<h1>{escape(title)}</h1>{body}</body></html>"
    )


def message(title: str, text: str) -> str:
    return page(title, f"<p>{escape(text)}</p>")


def _state(value: object) -> str:
    text = escape(str(value))
    good = value in {"healthy", "ready", "serving", "listening", "connected", "converged"}
    return f'<span class="{"ok" if good else "bad"}">{text}</span>'


def _uptime(seconds: object) -> str:
    if not isinstance(seconds, int | float):
        return "—"
    total = int(seconds)
    return (
        f"{total // 86400}d {total % 86400 // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d}"
    )


def _value(value: object) -> str:
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        rows = "".join(
            f"<tr><th>{escape(str(key))}</th><td>{_value(item)}</td></tr>"
            for key, item in mapping.items()
        )
        return f"<table>{rows}</table>" if rows else "—"
    if isinstance(value, list | tuple):
        items = [_value(item) for item in cast(Sequence[object], value)]
        return ", ".join(items) if items else "—"
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.1f}"
    return escape(str(value))


def dashboard(snapshot: Mapping[str, object]) -> str:
    memory = snapshot.get("memory")
    memory_state = (
        cast(Mapping[str, object], memory).get("state")
        if isinstance(memory, Mapping)
        else "uitgeschakeld"
    )
    summary = (
        "<table>"
        f"<tr><th>Toestand</th><td>{_state(snapshot.get('state'))}</td></tr>"
        f"<tr><th>Verbinding (Gemini)</th><td>{_state(snapshot.get('connection'))}</td></tr>"
        f"<tr><th>Looptijd</th><td>{_uptime(snapshot.get('uptime_seconds'))}</td></tr>"
        f"<tr><th>Recente fouten</th><td>{_value(snapshot.get('faults'))}</td></tr>"
        f"<tr><th>Geheugen</th><td>{_state(memory_state)}</td></tr>"
        "</table>"
    )
    return page(
        "Dashboard",
        f"{summary}<h2>Volledige gezondheidsmomentopname</h2>{_value(snapshot)}",
        refresh=DASHBOARD_REFRESH_SECONDS,
    )


def record_href(path: str) -> str:
    return "/memory/" + quote(path, safe="/")


def _pin(pinned: bool | None) -> str:
    if pinned is None:
        return "vast bestand"
    return "vastgezet" if pinned else "op aanvraag"


def _domain(domain: AdminDomain) -> str:
    heading = f"<h2>{escape(domain.title)} <small>({escape(domain.name or '/')})</small></h2>"
    if not domain.readable:
        return f'{heading}<p class="bad">Kon niet veilig gelezen worden (niet per se leeg).</p>'
    refused = (
        f'<p class="bad">{domain.refused} bestand(en) niet veilig leesbaar (symlink, map, '
        "ongeldige naam); herstel via SSH.</p>"
        if domain.refused
        else ""
    )
    if not domain.records:
        return f"{heading}<p>Leeg.</p>{refused}"
    rows = "".join(
        f'<tr><td><a href="{escape(record_href(record.path))}">{escape(record.path)}</a></td>'
        f"<td>{_pin(record.pinned)}</td><td>{escape(record.label or '')}</td></tr>"
        for record in domain.records
    )
    return (
        f"{heading}<table><tr><th>Bestand</th><th>Pin</th><th>Label</th></tr>{rows}</table>"
        f"{refused}"
    )


def memory_index(domains: Sequence[AdminDomain]) -> str:
    intro = (
        "<p>Alleen-lezen, ongefilterd (ook <code>xxx</code>-regels). Bestanden met een "
        "leidende <code>_</code> zijn vastgezet: hun inhoud zit in elke sessie.</p>"
    )
    return page("Geheugen", intro + "".join(_domain(domain) for domain in domains))


def record(raw: RawRecord) -> str:
    return page(
        raw.path,
        f"<p>Revisie <code>{escape(raw.revision or '')}</code></p><pre>{escape(raw.text)}</pre>",
    )
