"""Confirmed correction of displayed canonical history; never a memory writer."""

import secrets
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any, cast

from ._logs import sanitize
from ._pages import hidden, page, value_html

MAX_ITEMS = 100
MAX_ID_CHARS = 256


def _revision(value: object) -> bool:
    return type(value) is int and 0 <= value < 10**20


@dataclass(frozen=True)
class _Form:
    token: str
    revision: int
    identities: frozenset[str]


class ProgressControl:
    """One bounded displayed snapshot/token; callbacks execute on the runtime loop."""

    def __init__(
        self,
        snapshot: Callable[[], Awaitable[dict[str, Any]]] | None,
        correct: Callable[[str, int, str], Awaitable[dict[str, Any]]] | None,
    ) -> None:
        self._snapshot = snapshot
        self._correct = correct
        self._form: _Form | None = None

    def unavailable(self) -> tuple[HTTPStatus, str]:
        return HTTPStatus.SERVICE_UNAVAILABLE, page(
            "Voortgang", "<p>Gevalideerde provider/history-correctie onbeschikbaar. "
            "Er wordt geen onafhankelijke geheugenvoortgang geschreven.</p>"
        )

    async def browse(self) -> tuple[HTTPStatus, str]:
        self._form = None
        if self._snapshot is None or self._correct is None:
            return self.unavailable()
        try:
            snapshot = await self._snapshot()
            revision, raw_items = snapshot["revision"], snapshot["items"]
            if not _revision(revision) or not isinstance(raw_items, list | tuple):
                return self.unavailable()
            entries = cast(Sequence[object], raw_items)
            items: list[dict[str, object]] = []
            identities: set[str] = set()
            for raw in entries[:MAX_ITEMS]:
                if not isinstance(raw, Mapping):
                    return self.unavailable()
                fields = cast(Mapping[str, object], raw)
                entity_id = fields.get("entity_id")
                if (
                    not isinstance(entity_id, str) or not 1 <= len(entity_id) <= MAX_ID_CHARS
                    or any(ord(char) < 32 or ord(char) == 127 for char in entity_id)
                    or entity_id in identities
                ):
                    return self.unavailable()
                identities.add(entity_id)
                item: dict[str, object] = {"entity_id": entity_id}
                for name in ("label", "kind", "completion", "seconds", "source_version"):
                    value = fields.get(name)
                    item[name] = "unknown" if value is None else sanitize(str(value))[:500]
                items.append(item)
            token = secrets.token_urlsafe(18)
            self._form = _Form(token, revision, frozenset(identities))
            truncated = bool(snapshot.get("truncated")) or len(entries) > MAX_ITEMS
        except Exception:
            return self.unavailable()
        rows: list[str] = []
        for item in items:
            entity_id = str(item["entity_id"])
            rows.append(
                "<tr><td>" + value_html(item) + '</td><td><form method="post" action="/progress">'
                + hidden("entity_id", entity_id) + hidden("revision", str(revision))
                + hidden("token", token)
                + '<label>Nieuwe toestand <select name="state">'
                '<option value="unheard">Niet beluisterd (unheard)</option>'
                '<option value="completed">Afgerond (completed)</option></select></label> '
                '<label><input type="checkbox" name="confirm" value="correct" required> '
                'Ik bevestig correctie van dit exacte bronitem; dit start geen audio.</label> '
                '<button>Voortgang corrigeren</button></form></td></tr>'
            )
        return HTTPStatus.OK, page(
            "Voortgang", f"<p>Canonieke history-revisie: {revision}. Maximaal {MAX_ITEMS} items. "
            "Alleen brongebonden provider/history-correcties; geen raw geheugenwriter. "
            "Een correctie bewijst niet dat audio gehoord is en start geen afspelen.</p>"
            + ("<p>Overzicht begrensd: alleen de recentste items worden getoond.</p>" if truncated else "")
            + '<table><tr><th>Exact bronitem en actuele toestand</th><th>Bevestigde correctie</th></tr>'
            + "".join(rows) + "</table>" + ("<p>Geen corrigeerbare bronitems.</p>" if not items else "")
        )

    async def apply(self, fields: Mapping[str, str]) -> tuple[HTTPStatus, str]:
        if self._snapshot is None or self._correct is None:
            return self.unavailable()
        form, self._form = self._form, None
        if form is None or not secrets.compare_digest(form.token, fields.get("token", "")):
            return self._result("conflict", fields)
        revision_text = fields.get("revision", "")
        if (
            fields.get("confirm") != "correct" or fields.get("state") not in {"unheard", "completed"}
            or fields.get("entity_id") not in form.identities
            or not revision_text.isascii() or not revision_text.isdigit() or len(revision_text) > 20
        ):
            return HTTPStatus.BAD_REQUEST, page("Geweigerd", "<p>Bevestig een exact weergegeven bronitem/toestand.</p>")
        if int(revision_text) != form.revision:
            return self._result("conflict", fields)
        try:
            result = await self._correct(fields["entity_id"], form.revision, fields["state"])
            status = result.get("status")
            if status not in {"ok", "conflict", "busy", "unavailable", "outcome_uncertain", "partial_failure"}:
                status = "outcome_uncertain"
        except Exception:
            # A callback can fail after committing; never invite an unsafe blind retry.
            status = "outcome_uncertain"
        return self._result(str(status), fields)

    def _result(self, status: str, fields: Mapping[str, str]) -> tuple[HTTPStatus, str]:
        code = (HTTPStatus.OK if status == "ok" else HTTPStatus.CONFLICT
                if status in {"conflict", "busy"} else HTTPStatus.SERVICE_UNAVAILABLE)
        proposal = {name: sanitize(fields.get(name, "")[:500]) for name in ("entity_id", "revision", "state")}
        return code, page(
            "Voortgang corrigeren", "<p>Uitkomst: " + status + ". "
            "Herlaad de actuele canonieke history voordat je opnieuw beslist. "
            "Bij onzekere uitkomst: wacht en herhaal niet blind.</p>"
            + "<h2>Ingediende correctie</h2>" + value_html(proposal)
            + '<p><a href="/progress">Canonieke history herladen</a></p>'
        )
