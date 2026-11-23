"""Operational admin pages over real HTTP (#88 logs/state, #91 restart, #92 audio).

The panel runs on loopback against a temporary memory root with injected
fakes for the runtime-state provider, the restart request and the audio
diagnostics output; requests run in threads so the event loop stays free.
"""

import asyncio
import contextlib
import copy
import http.client
import logging
import re
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html import unescape
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from google import genai

from jaapje.admin import AdminPanel, AudioDiagnostics, LogRing, RouteInfo, ServiceInfo, ToneReport
from jaapje.habit_analysis import HabitAnalysis
from jaapje.health import RuntimeHealth
from jaapje.memory import MemoryStore, MemoryWorker

NOW = datetime(2026, 11, 16, 9, 0, tzinfo=UTC)
SERVICE = ServiceInfo(
    instance_id="a1b2c3d4e5f60718",
    pid=4242,
    started_at=NOW,
    version="v0.3-12-gabc1234",
    supervised=True,
)


@dataclass
class Fakes:
    logs: LogRing = field(default_factory=LogRing)
    state: Mapping[str, object] | Exception | None = None
    restarts: int = 0
    restart_error: Exception | None = None
    service: ServiceInfo = SERVICE
    extra: dict[str, Any] = field(default_factory=dict[str, Any])

    def runtime_state(self) -> Mapping[str, object]:
        if isinstance(self.state, Exception):
            raise self.state
        return self.state or {}

    def request_restart(self) -> None:
        self.restarts += 1
        if self.restart_error is not None:
            raise self.restart_error


@contextlib.asynccontextmanager
async def serving(
    tmp_path: Path, fakes: Fakes, **overrides: Any
) -> AsyncIterator[AdminPanel]:
    root = tmp_path / "memory"
    MemoryStore(root).initialize(NOW)
    health = RuntimeHealth()
    memory = MemoryWorker(MemoryStore(root))
    options: dict[str, Any] = {
        "logs": fakes.logs,
        "runtime_state": fakes.runtime_state,
        "service": fakes.service,
        "request_restart": fakes.request_restart,
        **fakes.extra,
        **overrides,
    }
    panel = AdminPanel(
        health,
        health.snapshot,
        memory,
        analysis=HabitAnalysis(memory, None, genai.Client),
        loop=asyncio.get_running_loop(),
        **options,
    )
    assert panel.start("lo", 0)
    try:
        yield panel
    finally:
        await panel.close()
        await memory.close()


def _request(
    port: int, path: str, fields: Mapping[str, str] | None, headers: Mapping[str, str]
) -> tuple[int, str]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        body = None if fields is None else urlencode(fields).encode()
        all_headers = dict(headers)
        if body is not None:
            all_headers["Content-Type"] = "application/x-www-form-urlencoded"
        connection.request("GET" if body is None else "POST", path, body, all_headers)
        response = connection.getresponse()
        return response.status, response.read().decode()
    finally:
        connection.close()


async def get(panel: AdminPanel, path: str) -> tuple[int, str]:
    return await asyncio.to_thread(_request, panel.port, path, None, {})


async def post(
    panel: AdminPanel,
    path: str,
    fields: Mapping[str, str],
    headers: Mapping[str, str] | None = None,
) -> tuple[int, str]:
    return await asyncio.to_thread(
        _request,
        panel.port,
        path,
        fields,
        {"Sec-Fetch-Site": "same-origin"} if headers is None else headers,
    )


def hidden(body: str, name: str) -> str:
    match = re.search(rf'name="{name}" value="([^"]*)"', body)
    assert match is not None, name
    return match.group(1)


def run[T](scenario: Callable[[], Any]) -> Any:
    return asyncio.run(scenario())


def log(ring: LogRing, message: str, level: int = logging.INFO) -> None:
    ring.handle(logging.LogRecord("jaapje.test", level, __file__, 1, message, None, None))


# --------------------------------------------------------------------------- logs


def test_logs_page_live_mode_refreshes_to_the_newest_entry_and_escapes(tmp_path: Path) -> None:
    fakes = Fakes()
    log(fakes.logs, "<b>start</b>")
    log(fakes.logs, "verbinding open")

    async def scenario() -> tuple[int, str]:
        async with serving(tmp_path, fakes) as panel:
            return await get(panel, "/logs")

    status, body = run(scenario)

    assert status == 200
    assert "&lt;b&gt;start&lt;/b&gt;" in body and "<b>start</b>" not in body
    assert body.index("start") < body.index("verbinding open")  # newest at the bottom
    assert re.search(r'<meta http-equiv="refresh" content="5;url=/logs\?[^"]*#end">', body)
    assert 'id="end"' in body
    assert f'href="/logs?level=INFO&amp;q=&amp;ring={fakes.logs.instance_id}&amp;before=3"' in body


def test_paused_logs_page_is_frozen_at_its_cursor_without_refresh(tmp_path: Path) -> None:
    fakes = Fakes()
    for number in range(1, 4):
        log(fakes.logs, f"regel {number}")

    async def scenario() -> tuple[int, str]:
        async with serving(tmp_path, fakes) as panel:
            log(fakes.logs, "regel 4 na pauze")
            return await get(panel, f"/logs?level=INFO&q=&ring={fakes.logs.instance_id}&before=4")

    status, body = run(scenario)

    assert status == 200
    assert "regel 3" in body and "regel 4 na pauze" not in body
    assert 'http-equiv="refresh"' not in body
    assert "Gepauzeerd" in body
    assert f'href="/logs?level=INFO&amp;q=&amp;ring={fakes.logs.instance_id}&amp;after=3"' in body
    assert 'href="/logs?level=INFO&amp;q="' in body  # resume live


def test_logs_page_filters_severity_and_text_and_refuses_bad_cursors(tmp_path: Path) -> None:
    fakes = Fakes()
    log(fakes.logs, "Gemini verbonden", logging.INFO)
    log(fakes.logs, "Gemini verbroken", logging.WARNING)
    log(fakes.logs, "Geheugen fout", logging.ERROR)

    async def scenario() -> list[tuple[int, str]]:
        async with serving(tmp_path, fakes) as panel:
            return [
                await get(panel, "/logs?level=WARNING&q=gemini"),
                await get(panel, "/logs?before=x"),
                await get(panel, "/logs?level=LOUD"),
            ]

    (status, body), (bad_cursor, _), (bad_level, _) = run(scenario)

    assert status == 200
    assert "Gemini verbroken" in body
    assert "Gemini verbonden" not in body and "Geheugen fout" not in body
    assert (bad_cursor, bad_level) == (400, 400)


def test_logs_page_shows_sanitized_text_and_evictions(tmp_path: Path) -> None:
    fakes = Fakes(logs=LogRing(capacity=2))
    log(fakes.logs, "eerste")
    log(fakes.logs, "token=supergeheim123")
    log(fakes.logs, "derde")

    async def scenario() -> tuple[int, str]:
        async with serving(tmp_path, fakes) as panel:
            return await get(panel, "/logs")

    _, body = run(scenario)

    assert "supergeheim123" not in body
    assert "1 oudere regel(s) zijn al uit het geheugen" in body


def test_logs_page_without_a_log_ring_says_unavailable(tmp_path: Path) -> None:
    async def scenario() -> tuple[int, str]:
        async with serving(tmp_path, Fakes(), logs=None) as panel:
            return await get(panel, "/logs")

    status, body = run(scenario)

    assert status == 503
    assert "niet aangesloten" in body


def test_playback_and_dashboard_render_injected_suspended_state_without_mutating_it(tmp_path: Path) -> None:
    state = {"host": {"focus": "music", "suspended": True, "players": {
        "music": {"state": "paused", "identity": "Bach", "position_seconds": 12, "queue": ["Suite"]}}},
        "conversation": {"connection": "disconnected", "activity": "idle"},
        "outage": {"state": "suspended"}, "stale": True}
    fakes = Fakes(state=state)
    baseline = copy.deepcopy(state)

    async def scenario() -> tuple[str, str]:
        async with serving(tmp_path, fakes) as panel:
            return (await get(panel, "/playback"))[1], (await get(panel, "/"))[1]

    playback, dashboard = run(scenario)
    assert "Bach" in playback and "Suite" in playback and "paused" in playback
    assert "12" in playback and "stale" in playback and "suspended" in dashboard
    assert fakes.state == baseline and fakes.restarts == 0


def test_restart_requires_fresh_confirmed_instance_token_and_accepts_only_once(tmp_path: Path) -> None:
    fakes = Fakes()

    async def scenario() -> None:
        async with serving(tmp_path, fakes) as panel:
            _, first = await get(panel, "/service")
            assert SERVICE.version in first and "4242" in first
            fields = {"instance": hidden(first, "instance"), "token": hidden(first, "token")}
            assert (await post(panel, "/service/restart", fields))[0] == 409
            _, second = await get(panel, "/service")
            old = {**fields, "confirm": "restart"}
            assert (await post(panel, "/service/restart", old))[0] == 409
            _, fresh = await get(panel, "/service")
            confirmed = {"instance": hidden(fresh, "instance"), "token": hidden(fresh, "token"),
                         "confirm": "restart"}
            assert (await post(panel, "/service/restart", confirmed, {}))[0] == 403
            status, body = await post(panel, "/service/restart", confirmed)
            assert status == 202 and "Geaccepteerd" in body and "Nog geen voltooide" in body
            assert (await post(panel, "/service/restart", confirmed))[0] == 409
            _, same = await get(panel, f"/service?previous={SERVICE.instance_id}")
            assert "Onzeker: dezelfde procesinstantie" in same and "Voltooid:" not in same
            _, other = await get(panel, "/service?previous=0000000000000000")
            assert "Voltooid: een nieuwe procesinstantie" in other and SERVICE.version in other

    run(scenario)
    assert fakes.restarts == 1


def test_restart_callback_failure_is_not_reported_as_completed(tmp_path: Path) -> None:
    fakes = Fakes(restart_error=RuntimeError("password=private"))

    async def scenario() -> None:
        async with serving(tmp_path, fakes) as panel:
            _, form = await get(panel, "/service")
            status, body = await post(panel, "/service/restart", {
                "token": hidden(form, "token"), "instance": hidden(form, "instance"),
                "confirm": "restart"})
            assert status == 503 and "failed" in body
            assert "private" not in body and "Voltooid:" not in body

    run(scenario)


def test_audio_browsing_is_silent_and_fresh_confirmed_test_and_stop_are_single_flight(tmp_path: Path) -> None:
    async def scenario() -> None:
        events: list[str] = []
        rendering = asyncio.Event()
        async def pause() -> None:
            events.append("pause")
        async def render(route, pcm, fmt) -> ToneReport:
            events.append(route)
            rendering.set()
            await asyncio.Event().wait()
            return ToneReport("completed", len(pcm) // (fmt.channels * 2))
        diagnostics = AudioDiagnostics(
            routes=lambda: (RouteInfo("speech", "XVF3800 fake", True),
                            RouteInfo("hifi", "PCM2704 fake", True)),
            conversation_active=lambda: False, pause_content=pause, play_tone=render)
        fakes = Fakes(extra={"diagnostics": diagnostics})
        try:
            async with serving(tmp_path, fakes) as panel:
                _, form = await get(panel, "/audio")
                assert "XVF3800 fake" in form and "PCM2704 fake" in form and events == []
                assert (await post(panel, "/audio", {"action": "test", "route": "hifi",
                       "token": hidden(form, "token")}))[0] == 400
                _, form = await get(panel, "/audio")
                fields = {"action": "test", "route": "hifi", "token": hidden(form, "token"),
                          "confirm": "test"}
                assert (await post(panel, "/audio", fields, {}))[0] == 403
                assert events == []
                assert (await post(panel, "/audio", fields))[0] == 202
                await asyncio.wait_for(rendering.wait(), 2)
                assert (await post(panel, "/audio", fields))[0] == 400
                assert (await post(panel, "/audio", {"action": "stop"}))[0] == 200
                assert diagnostics.status().state == "stopped"
                await get(panel, "/audio")
                assert events == ["pause", "hifi"]
        finally:
            await diagnostics.close()

    run(scenario)


def test_playback_missing_fields_are_unknown_and_provider_failure_is_unavailable(tmp_path: Path) -> None:
    async def scenario() -> None:
        fakes = Fakes(state={"host": {"players": {"music": {"state": "paused"}}}})
        async with serving(tmp_path, fakes) as panel:
            _, body = await get(panel, "/playback")
            for label in ("identity", "position_seconds", "duration_seconds", "queue", "conversation", "outage"):
                assert label in body
            assert "unknown" in body and "paused" in body
            fakes.state = RuntimeError("token=private")
            _, failed = await get(panel, "/playback")
            assert "unavailable" in failed and "snapshot_failed" in failed
            assert "private" not in failed

    run(scenario)


def test_generated_live_cursor_from_previous_ring_does_not_hide_new_process_logs(tmp_path: Path) -> None:
    previous = Fakes()
    for number in range(1000):
        log(previous.logs, f"oude regel {number}")
    current = Fakes()
    log(current.logs, "nieuwe procesregel")

    async def scenario() -> None:
        async with serving(tmp_path, previous) as panel:
            _, first = await get(panel, "/logs")
            match = re.search(r'content="5;url=([^"]+)"', first)
            assert match is not None
            old_poll = unescape(match.group(1))
            assert "after=1000" in old_poll
        async with serving(tmp_path, current) as panel:
            status, body = await get(panel, old_poll.removesuffix("#end"))
            assert status == 200 and "nieuwe procesregel" in body
            assert "oude regel" not in body

    run(scenario)


def test_logs_http_never_exposes_dedicon_capability_path(tmp_path: Path) -> None:
    fakes = Fakes()
    log(fakes.logs, "reader https://resources.dedicon.nl/contentEKT/private-path/ncc.html failed")

    async def scenario() -> None:
        async with serving(tmp_path, fakes) as panel:
            status, body = await get(panel, "/logs")
            assert status == 200 and "resources.dedicon.nl/" in body and "failed" in body
            assert "contentEKT" not in body and "private-path" not in body and "ncc.html" not in body

    run(scenario)


@dataclass
class CanonicalProgress:
    revision: int = 7
    completion: str = "unheard"
    calls: list[tuple[str, int, str]] = field(default_factory=list[tuple[str, int, str]])

    async def snapshot(self) -> dict[str, Any]:
        return {"revision": self.revision, "items": [
            {"entity_id": "edition:exact/article:42", "label": "Artikel <exact>",
             "kind": "article", "completion": self.completion, "seconds": 12.5,
             "source_version": "edition-v3"},
        ]}

    async def correct(self, entity_id: str, revision: int, state: str) -> dict[str, Any]:
        self.calls.append((entity_id, revision, state))
        if revision != self.revision:
            return {"status": "conflict"}
        self.completion = state
        self.revision += 1
        return {"status": "ok", "revision": self.revision}


def test_progress_form_forwards_exact_identity_revision_and_confirmation_without_raw_edit_or_playback(
    tmp_path: Path,
) -> None:
    history = CanonicalProgress()
    fakes = Fakes(state={"host": {"focus": "newspaper", "state": "paused"}})
    baseline = copy.deepcopy(fakes.state)

    async def scenario() -> None:
        async with serving(tmp_path, fakes, progress_snapshot=history.snapshot,
                           correct_progress=history.correct) as panel:
            (tmp_path / "memory" / "newspapers.md").write_text("# Kranten\nEigen annotatie.\n")
            _, raw_before = await get(panel, "/memory/newspapers.md")
            assert 'href="/progress"' in raw_before
            assert 'href="/progress"' in (await get(panel, "/memory"))[1]
            status, body = await get(panel, "/progress")
            assert status == 200 and "Artikel &lt;exact&gt;" in body and "edition-v3" in body
            assert history.calls == []
            fields = {key: hidden(body, key) for key in ("token", "entity_id", "revision")}
            status, result = await post(panel, "/progress", {
                **fields, "state": "completed", "confirm": "correct"})
            assert status == 200 and "ok" in result
            assert history.calls == [("edition:exact/article:42", 7, "completed")]
            assert history.completion == "completed"
            _, raw_after = await get(panel, "/memory/newspapers.md")
            assert hidden(raw_after, "revision") == hidden(raw_before, "revision")
            assert "Eigen annotatie." in raw_after
        assert fakes.state == baseline and fakes.restarts == 0

    run(scenario)


def test_progress_stale_concurrent_update_conflicts_preserves_proposal_and_fences_replay(tmp_path: Path) -> None:
    history = CanonicalProgress()

    async def scenario() -> None:
        async with serving(tmp_path, Fakes(), progress_snapshot=history.snapshot,
                           correct_progress=history.correct) as panel:
            _, body = await get(panel, "/progress")
            fields = {key: hidden(body, key) for key in ("token", "entity_id", "revision")}
            history.revision = 8  # canonical player/history changed after the displayed snapshot
            fields.update(state="completed", confirm="correct")
            status, conflict = await post(panel, "/progress", fields)
            assert status == 409 and "conflict" in conflict
            assert "edition:exact/article:42" in conflict and "completed" in conflict and "7" in conflict
            assert "herlaad" in conflict.lower() and "<form" not in conflict
            assert history.completion == "unheard"
            assert (await post(panel, "/progress", fields))[0] == 409
            assert history.calls == [("edition:exact/article:42", 7, "completed")]

    run(scenario)


def test_progress_refuses_unconfirmed_invalid_and_cross_site_writes_and_absent_provider(tmp_path: Path) -> None:
    history = CanonicalProgress()

    async def scenario() -> None:
        async with serving(tmp_path, Fakes(), progress_snapshot=history.snapshot,
                           correct_progress=history.correct) as panel:
            for changes, expected in (({"confirm": ""}, 400), ({"state": "playing"}, 400),
                                      ({"entity_id": "arbitrary-target"}, 400),
                                      ({"revision": "99"}, 409)):
                _, body = await get(panel, "/progress")
                fields = {key: hidden(body, key) for key in ("token", "entity_id", "revision")}
                fields.update(state="completed", confirm="correct")
                assert (await post(panel, "/progress", {**fields, **changes}))[0] == expected
            _, body = await get(panel, "/progress")
            fields = {key: hidden(body, key) for key in ("token", "entity_id", "revision")}
            fields.update(state="unheard", confirm="correct")
            assert (await post(panel, "/progress", fields, {}))[0] == 403
            assert (await post(panel, "/progress", fields,
                {"Origin": "http://evil.example", "Sec-Fetch-Site": "cross-site"}))[0] == 403
            assert history.calls == []
        async with serving(tmp_path, Fakes()) as panel:
            assert (await get(panel, "/progress"))[0] == 503
            assert (await post(panel, "/progress", {"confirm": "correct"}))[0] == 503

    run(scenario)


def test_progress_browse_caps_displayed_targets_and_reports_source_failure_without_secrets(tmp_path: Path) -> None:
    history = CanonicalProgress()

    async def large_snapshot() -> dict[str, Any]:
        return {"revision": 7, "items": [
            {"entity_id": f"item:{index}", "label": f"Bronitem {index}", "kind": "article",
             "completion": "unheard", "seconds": 0}
            for index in range(105)
        ]}

    async def failed_snapshot() -> dict[str, Any]:
        raise RuntimeError("password=private")

    async def scenario() -> None:
        async with serving(tmp_path, Fakes(), progress_snapshot=large_snapshot,
                           correct_progress=history.correct) as panel:
            status, body = await get(panel, "/progress")
            assert status == 200 and body.count('name="entity_id"') == 100
            assert "Bronitem 99" in body and "Bronitem 100" not in body
            assert "Overzicht begrensd" in body
            assert (await post(panel, "/progress", {"token": hidden(body, "token"),
                "entity_id": "item:100", "revision": "7", "state": "completed",
                "confirm": "correct"}))[0] == 400
            assert history.calls == []
        async with serving(tmp_path, Fakes(), progress_snapshot=failed_snapshot,
                           correct_progress=history.correct) as panel:
            status, body = await get(panel, "/progress")
            assert status == 503 and "onbeschikbaar" in body and "private" not in body
            assert "<form" not in body

    run(scenario)
