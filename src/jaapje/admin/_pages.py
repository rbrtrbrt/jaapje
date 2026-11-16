"""Server-rendered HTML for the panel: no scripts, no external assets.

Every dynamic value is escaped. The Dashboard shows only the health and
analysis snapshots and the habit review counts (categories, states, counts,
times and fixed topic names by construction, never secrets or memory
content); the Memory pages show file
names and raw record text; the Mission page shows the editable mission and the
code-owned extraction instructions read-only.
"""

from collections.abc import Mapping, Sequence
from datetime import datetime
from html import escape
from typing import cast
from urllib.parse import quote

from ..habit_analysis import StartResult
from ..habit_extraction import INSTRUCTIONS, LOCAL_ZONE
from ..memory import AdminDomain, HabitReview, MemoryResult, RawRecord, awaits_review

DASHBOARD_REFRESH_SECONDS = 10
_STYLE = (
    "body{font-family:system-ui,sans-serif;max-width:64rem;margin:1rem auto;padding:0 1rem}"
    "nav a{margin-right:1rem}table{border-collapse:collapse}"
    "td,th{border:1px solid #ccc;padding:.2rem .5rem;text-align:left;vertical-align:top}"
    "pre{white-space:pre-wrap;background:#f6f6f6;padding:.5rem;border:1px solid #ddd}"
    "textarea{box-sizing:border-box;width:100%;font-family:monospace}form{margin:.6rem 0}"
    "button,input,select{font:inherit}.line{white-space:pre-wrap;overflow-wrap:anywhere}"
    ".bad{color:#b00;font-weight:bold}.ok{color:#070}"
)


def page(
    title: str, body: str, *, refresh: int | None = None, refresh_url: str | None = None
) -> str:
    target = f";url={escape(refresh_url)}" if refresh_url else ""
    meta = f'<meta http-equiv="refresh" content="{refresh}{target}">' if refresh else ""
    return (
        '<!doctype html><html lang="nl"><head><meta charset="utf-8">'
        f"<title>Jaapje beheer: {escape(title)}</title>{meta}<style>{_STYLE}</style></head>"
        '<body><nav><a href="/">Dashboard</a><a href="/playback">Afspelen</a>'
        '<a href="/logs">Logs</a><a href="/memory">Geheugen</a>'
        '<a href="/conversations">Gesprekken</a>'
        '<a href="/preferences">Voorkeuren</a><a href="/mission">Missie</a>'
        '<a href="/progress">Voortgang</a><a href="/audio">Audio</a>'
        '<a href="/service">Service</a></nav>'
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


def value_html(value: object) -> str:
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        rows = "".join(
            f"<tr><th>{escape(str(key))}</th><td>{value_html(item)}</td></tr>"
            for key, item in mapping.items()
        )
        return f"<table>{rows}</table>" if rows else "—"
    if isinstance(value, list | tuple):
        items = [value_html(item) for item in cast(Sequence[object], value)]
        return ", ".join(items) if items else "—"
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.1f}"
    return escape(str(value))


def dashboard(
    snapshot: Mapping[str, object], analysis: Mapping[str, object], review: HabitReview | None
) -> str:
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
        f"<tr><th>Recente fouten</th><td>{value_html(snapshot.get('faults'))}</td></tr>"
        f"<tr><th>Geheugen</th><td>{_state(memory_state)}</td></tr>"
        "</table>"
    )
    return page(
        "Dashboard",
        f"{_alert(analysis)}{summary}<h2>Voorstellen van Jaapje</h2>{_review(review)}"
        f"<h2>Nachtelijke analyse</h2>{analysis_status(analysis)}"
        f"<h2>Volledige gezondheidsmomentopname</h2>{value_html(snapshot)}"
        '<h2>Operationele status herstellen</h2>'
        '<p>Alleen na verlies/corruptie. Herstel maakt geen conclusies of succes aan. '
        'Gewoontestatus herstellen sluit al het bewijs tot en met vandaag uit; '
        'bestaande geheugenregels blijven behouden.</p>'
        '<form method="post" action="/analysis/repair"><label>'
        '<input type="checkbox" name="confirm" value="repair" required> '
        'Ik bevestig herstel analysestatus.</label><button>Analysestatus herstellen</button></form>'
        '<form method="post" action="/habits/repair"><label>'
        '<input type="checkbox" name="confirm" value="repair" required> '
        'Ik bevestig herstel gewoontestatus en observatievloer vandaag.</label>'
        '<button>Gewoontestatus herstellen</button></form>',
        refresh=DASHBOARD_REFRESH_SECONDS,
    )


def _review(review: HabitReview | None) -> str:
    """Counts and record links only, never habit text."""
    if review is None:
        return '<p class="bad">De gewoonten konden nu niet gelezen worden.</p>'
    waiting = sum(count for _, count in review.proposals)
    links = "".join(
        f'<li><a href="{escape(record_href(path))}">{escape(path)}</a>: {count}</li>'
        for path, count in review.proposals
    )
    return (
        f"<p><strong>{waiting}</strong> voorstel(len) (<code>???</code>) wachten op je "
        "oordeel. Accepteren = <code>???</code> verwijderen; afwijzen = <code>???</code> "
        "vervangen door <code>xxx</code>.</p>"
        + (f"<ul>{links}</ul>" if links else "")
        + f"<p>{review.tentative} voorlopige gewoonte(n) (<code>~~~</code>): Jaapje gebruikt "
        "ze pas na bevestiging op 3 verschillende dagen (ter informatie).</p>"
    )


_OUTCOMES = {
    "never": "nog nooit gedraaid",
    "running": "bezig",
    "success": "geslaagd",
    "failed": "mislukt",
    "partial": "gedeeltelijk mislukt",
    "uncertain": "uitkomst onzeker",
    "skipped_insufficient_evidence": "overgeslagen: te weinig gesprekken",
    "skipped_no_eligible_candidates": "overgeslagen: geen bruikbare kandidaten",
    "busy": "overgeslagen: geheugen was bezig; geen automatische herhaling",
}
_ANALYSIS_STATES = {
    "idle": "wacht (dagelijks om 03:00)",
    "running": "bezig",
    "disabled": "uit: leren staat niet aan",
    "stopped": "gestopt",
    "unavailable": "onbeschikbaar: status niet leesbaar of schrijfbaar",
}
_RUN_RESULTS: dict[StartResult, str] = {
    "started": "Analyse gestart. Het Dashboard toont de uitkomst en ververst zichzelf.",
    "busy": "Er loopt al een analyse; er is geen tweede gestart. Wacht op de uitkomst.",
    "disabled": "Leren staat uit (geen diagnostisch logprofiel of opt-out); er is niets gestart.",
    "stopped": "Jaapje stopt; er is niets gestart.",
    "unavailable": "De analysestatus is niet beschikbaar; er is niets gestart. Zie de reden.",
}


def _when(value: object) -> str:
    if not isinstance(value, str):
        return "—"
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return escape(value)
    if moment.tzinfo is None:
        return escape(value)
    return escape(moment.astimezone(LOCAL_ZONE).strftime("%Y-%m-%d %H:%M"))


def _labelled(labels: Mapping[str, str], value: object) -> str:
    code = escape(str(value))
    label = labels.get(str(value))
    return f"{escape(label)} <code>{code}</code>" if label else f"<code>{code}</code>"


def _alert(analysis: Mapping[str, object]) -> str:
    if not analysis.get("alert"):
        return ""
    return (
        f'<p role="alert" class="bad">Let op: de nachtelijke analyse is '
        f"{value_html(analysis.get('failure_streak'))} keer achter elkaar mislukt (laatste reden "
        f"<code>{value_html(analysis.get('failure_reason'))}</code>, laatste poging "
        f"{_when(analysis.get('attempt_at'))}, laatste succes "
        f"{_when(analysis.get('success_at'))}). Dit blijft staan tot een geslaagde analyse; "
        "Jaapje meldt het nooit aan de gebruiker.</p>"
    )


def analysis_status(analysis: Mapping[str, object], *, run_form: bool = True) -> str:
    raw_rejections = analysis.get("rejections")
    rejections = (
        "<table>"
        + "".join(
            f"<tr><th>{value_html(pair[0])}</th><td>{value_html(pair[1])}</td></tr>"
            for pair in cast(Sequence[Sequence[object]], raw_rejections)
        )
        + "</table>"
        if isinstance(raw_rejections, list | tuple) and raw_rejections
        else "—"
    )
    rows = (
        ("Toestand", _labelled(_ANALYSIS_STATES, analysis.get("state"))),
        ("Geplande datum", value_html(analysis.get("scheduled_date"))),
        ("Laatste poging", _when(analysis.get("attempt_at"))),
        ("Laatste succes", _when(analysis.get("success_at"))),
        ("Uitkomst", _labelled(_OUTCOMES, analysis.get("outcome"))),
        ("Reden (laatste mislukking)", value_html(analysis.get("failure_reason"))),
        ("Mislukkingen op rij", value_html(analysis.get("failure_streak"))),
        ("Afwijzingen per reden", rejections),
        ("Gepubliceerde onderwerpen", value_html(analysis.get("published"))),
        ("Mislukte onderwerpen", value_html(analysis.get("failed"))),
        ("Onzekere onderwerpen", value_html(analysis.get("uncertain"))),
        (
            "Bronvenster",
            f"{_when(analysis.get('window_start'))} tot {_when(analysis.get('attempt_cutoff'))}",
        ),
    )
    table = "<table>" + "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in rows) + "</table>"
    if not run_form:
        return table
    return (
        table + '<form method="post" action="/analysis/run">'
        '<button name="action" value="run">Analyse nu starten</button></form>'
        "<p>Handmatige runs mogen na afronding dezelfde dag opnieuw. De nachtelijke "
        "planning blijft eenmaal per lokale datum. Runs lopen op de achtergrond zonder "
        'automatische retries. Stuur de analyse bij via de <a href="/mission">missie</a>.</p>'
    )


def analysis_run(result: StartResult, analysis: Mapping[str, object]) -> str:
    return page(
        "Analyse starten",
        f'<p role="status" class="{"ok" if result == "started" else "bad"}">'
        f"{escape(_RUN_RESULTS[result])}</p>{_alert(analysis)}"
        f"{analysis_status(analysis, run_form=False)}"
        '<p><a href="/">Naar het Dashboard</a></p>',
    )


def _notice(result: MemoryResult | None) -> str:
    if result is None:
        return ""
    return (
        f'<p role="status" class="{"ok" if result.status == "ok" else "bad"}">'
        f"{escape(result.message)}</p>"
    )


def _unsaved(result: MemoryResult | None, submitted: str | None) -> str:
    if submitted is None or result is None or result.status == "ok":
        return ""
    return (
        "<h2>Niet opgeslagen voorstel</h2><p>Kopieer zo nodig je wijzigingen. "
        "Hieronder staat opnieuw de actuele versie; er is niets stil overschreven.</p>"
        f"<pre>{escape(submitted)}</pre>"
    )


def mission(
    raw: RawRecord, *, result: MemoryResult | None = None, submitted: str | None = None
) -> str:
    missing = (
        '<p class="bad">Het missiebestand ontbreekt: elke analyse mislukt '
        "(<code>missing_mission</code>) tot hier een missie is opgeslagen.</p>"
        if raw.status == "missing"
        else ""
    )
    editor = (
        '<form method="post" action="/mission">'
        f"{hidden('revision', raw.revision or '')}"
        '<label for="text">Missie (platte tekst)</label>'
        f'<textarea id="text" name="text" rows="30">\n{escape(raw.text)}</textarea>'
        "<button>Missie opslaan</button></form>"
    )
    return page(
        f"Missie ({raw.path})",
        f"{_notice(result)}{missing}"
        "<p>De missie stuurt alleen <em>wat</em> de nachtelijke analyse zoekt. Elke analyse "
        "leest dit bestand opnieuw. De vaste extractie-instructies, het uitvoerschema, de zes "
        "onderwerpen, de drempels en alle bevoegdheden staan in de code: ze zijn hier niet "
        "bewerkbaar en de missie kan ze niet uitbreiden of versoepelen.</p>"
        f"<p>Actuele revisie <code>{escape(raw.revision or '')}</code></p>"
        f"{_unsaved(result, submitted)}{editor}"
        "<details><summary>Vaste extractie-instructies (alleen lezen)</summary>"
        f"<pre>{escape(INSTRUCTIONS)}</pre></details>",
    )


def record_href(path: str) -> str:
    return "/memory/" + quote(path, safe="/")


def _pin(pinned: bool | None) -> str:
    if pinned is None:
        return "vast bestand"
    return "vastgezet" if pinned else "op aanvraag"


def _domain(domain: AdminDomain) -> str:
    heading = f"<h2>{escape(domain.title)} <small>({escape(domain.name or '/')})</small></h2>"
    reset = (
        f'<p><a href="/reset/{quote(domain.name, safe="")}">Dit domein resetten…</a></p>'
        if domain.name and domain.name != "books" and domain.revision and domain.readable
        else ""
    )
    if not domain.readable:
        return f'{heading}<p class="bad">Kon niet veilig gelezen worden (niet per se leeg).</p>'
    refused = (
        f'<p class="bad">{domain.refused} bestand(en) niet veilig leesbaar (symlink, map, '
        "ongeldige naam); herstel via SSH.</p>"
        if domain.refused
        else ""
    )
    if not domain.records:
        return f"{heading}<p>Leeg.</p>{refused}{reset}"
    rows = "".join(
        f'<tr><td><a href="{escape(record_href(record.path))}">{escape(record.path)}</a></td>'
        f"<td>{_pin(record.pinned)}</td><td>{escape(record.label or '')}</td></tr>"
        for record in domain.records
    )
    return (
        f"{heading}<table><tr><th>Bestand</th><th>Pin</th><th>Label</th></tr>{rows}</table>"
        f"{refused}{reset}"
    )


def memory_index(
    domains: Sequence[AdminDomain], *, preferences: bool = False, notice: str = ""
) -> str:
    intro = (
        "<p>Ongefilterde Markdown, ook <code>xxx</code>-regels. Bestanden met een "
        "leidende <code>_</code> zijn vastgezet: hun inhoud zit in elke sessie. "
        'Open een bestand om te bewerken. <a href="/progress">Canonieke luistervoortgang '
        'bekijken/corrigeren</a> (geen raw geheugenwriter).</p>'
    )
    if preferences:
        domains = tuple(domain for domain in domains if domain.name in {"preferences", "habits"})
    if notice:
        intro = f'<p role="status">{escape(notice)}</p>' + intro
    return page(
        "Voorkeuren en gewoonten" if preferences else "Geheugen",
        intro + "".join(_domain(domain) for domain in domains),
    )


def hidden(name: str, value: str) -> str:
    return f'<input type="hidden" name="{escape(name)}" value="{escape(value)}">'


def _form(path: str, revision: str, body: str) -> str:
    return (
        f'<form method="post" action="{escape(record_href(path))}">'
        f"{hidden('revision', revision)}{body}</form>"
    )


def record(
    raw: RawRecord, *, result: MemoryResult | None = None, submitted: str | None = None
) -> str:
    revision = raw.revision or ""
    editor = _form(
        raw.path,
        revision,
        '<label for="text">Volledige Markdown</label>'
        f'<textarea id="text" name="text" rows="18">\n{escape(raw.text)}</textarea>'
        '<button name="action" value="save">Opslaan (sigils behouden)</button>',
    )
    lines = "".join(
        "<tr>"
        f'<td>{number}</td><td class="line">{escape(line)}</td><td>'
        + _form(
            raw.path,
            revision,
            hidden("line", str(number))
            + (
                '<button name="action" value="accept">Accepteren (verwijder alleen ???)</button> '
                '<button name="action" value="clear_tentative">Tentatief opheffen (alleen ~~~)</button> '
                if awaits_review(line)
                else ""
            )
            + '<button name="action" value="reject">Afwijzen xxx</button> '
            '<button name="action" value="restore">Herstellen (verwijder xxx)</button> '
            '<button name="action" value="authoritative">Autoritatief markeren !!!</button>',
        )
        + "</td></tr>"
        for number, line in enumerate(raw.text.removesuffix("\n").split("\n"), 1)
    )
    pin = ""
    rename = ""
    if "/" in raw.path:
        pinned = raw.path.partition("/")[2].startswith("_")
        pin = _form(
            raw.path,
            revision,
            f'<button name="action" value="{"unpin" if pinned else "pin"}">'
            f"{'Losmaken' if pinned else 'Vastzetten'} (pin)</button>",
        )
    if raw.path.startswith("people/"):
        rename = (
            "<h2>Persoonsidentiteit wijzigen</h2><p>Gebruik dit voor een andere naam, "
            "extra alias of relatie; het bestand wordt veilig mee hernoemd.</p>"
            + _form(
                raw.path,
                revision,
                '<label>Attribuut <select name="attribute">'
                '<option value="full_name">Volledige naam</option>'
                '<option value="aliases">Alias toevoegen</option>'
                '<option value="relationship">Relatie</option></select></label> '
                '<label>Waarde <input name="value" required></label> '
                '<button name="action" value="rename">Wijzigen en hernoemen</button>',
            )
        )
    reset = _form(
        raw.path,
        revision,
        '<label><input type="checkbox" name="confirm" value="reset" required> '
        "Ik bevestig: dit record verwijderen/resetten.</label> "
        '<button name="action" value="reset">Record resetten</button>',
    )
    managed = raw.path == "newspapers.md" or raw.path.startswith("books/")
    if managed:
        lines = ""
        reset = "<p>Beheerde voortgang kan niet raw gereset worden.</p>"
        editor = (
            "<p>Beheerde provider/history-projectie: alleen eigen annotaties buiten "
            "voortgangsblokken zijn bewerkbaar. Correcties vereisen gevalideerde "
            'provider/history-operaties met actuele bronidentiteit. '
            '<a href="/progress">Canonieke luistervoortgang corrigeren</a>.</p>' + editor
        )
    return page(
        raw.path,
        f"{_notice(result)}<p>Actuele revisie <code>{escape(revision)}</code></p>"
        "<p>Raw opslaan behoudt bestaande sigils; nieuwe of gewijzigde regels krijgen niet "
        "automatisch !!!. Gebruik aparte markerknoppen. Accepteren verwijdert alleen ???, "
        "laat ~~~ staan en voegt nooit !!! toe. Tentatief opheffen en autoritatief markeren "
        "zijn afzonderlijke acties. Wijzigingen gelden bij volgende lezing/verbinding.</p>"
        f"{_unsaved(result, submitted)}{editor}{pin}{rename}"
        "<h2>Ongefilterde regels</h2><table><tr><th>Regel</th><th>Markdown</th>"
        f"<th>Markering</th></tr>{lines}</table><h2>Reset</h2>{reset}",
    )


def reset_domain(domain: AdminDomain) -> str:
    return page(
        f"Domein {domain.name} resetten",
        "<p>Dit verwijdert alle records in dit domein. Vaste onderwerpen worden leeg "
        "opnieuw aangemaakt. Een gewoonte-reset blokkeert oude waarnemingen; diagnostische "
        "logs blijven bestaan.</p>"
        f"<p>Actuele revisie <code>{escape(domain.revision)}</code></p>"
        f'<form method="post" action="/reset/{quote(domain.name, safe="")}">'
        f"{hidden('revision', domain.revision)}"
        '<label><input type="checkbox" name="confirm" value="reset" required> '
        "Ik bevestig: het hele domein resetten.</label> "
        "<button>Definitief resetten</button></form>"
        '<p><a href="/memory">Annuleren</a></p>',
    )


def mutation_result(
    result: MemoryResult,
    *,
    submitted: str | None = None,
    refresh_failed: bool = False,
    current: tuple[str, str] = ("/memory", "Actueel overzicht"),
) -> str:
    match result.status:
        case "ok":
            title, proposal = "Wijziging opgeslagen", "Ingediend voorstel"
        case "outcome_uncertain":
            title, proposal = "Uitkomst onzeker", "Ingediend voorstel — opslag onzeker"
        case "partial_failure":
            title, proposal = "Wijziging niet volledig afgerond", "Ingediend voorstel"
        case _:
            title, proposal = "Wijziging niet opgeslagen", "Niet opgeslagen voorstel"
    body = (
        f'<p role="status" class="{"ok" if result.status == "ok" else "bad"}">'
        f"{escape(result.message)}</p>"
    )
    if refresh_failed:
        body += (
            "<p>De actuele inhoud kon niet worden herladen. Bovenstaande uitkomst van de "
            "wijziging blijft gelden. Herlaad de actuele inhoud voordat je een nieuwe "
            "wijziging indient.</p>"
        )
    if result.status == "outcome_uncertain":
        body += (
            "<p>Wacht tot de bewerking is afgerond en herlaad de actuele inhoud vóór "
            "opnieuw indienen. Een timeout draait een gestarte wijziging niet terug.</p>"
        )
    if result.revision:
        body += f"<p>Revisie van de uitkomst <code>{escape(result.revision)}</code></p>"
    if submitted is not None:
        body += f"<h2>{proposal}</h2><pre>{escape(submitted)}</pre>"
    if result.record and "/" in result.record:
        body += f'<p><a href="{escape(record_href(result.record))}">Herlaad bestand</a></p>'
    return page(title, body + f'<p><a href="{current[0]}">{escape(current[1])}</a></p>')
