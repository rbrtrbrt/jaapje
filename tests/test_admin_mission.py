"""Mission editor and analysis Dashboard over real HTTP forms (#56).

The panel runs on loopback against temporary memory, state, logs and mission
files; Gemini is a fake client. Requests run in threads so the event loop stays
free for the panel's snapshot, admission and storage calls.
"""

import asyncio
import contextlib
import fcntl
import http.client
import os
import re
import shutil
from collections.abc import AsyncIterator, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

from jaapje.admin import AdminPanel
from jaapje.habit_analysis import HabitAnalysis
from jaapje.habit_extraction import LOCAL_ZONE
from jaapje.health import RuntimeHealth
from jaapje.memory import MemoryStore, MemoryWorker, SetPreference
from jaapje.provenance import CallContext
from jaapje.transcript import TranscriptConfig

FIXTURE = Path(__file__).parent / "fixtures" / "habit_analysis"
MISSION = "# Missie\nZoek brede gewoontes; behoud eigennamen.\n"


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 10, 20, 3, tzinfo=LOCAL_ZONE)

    def __call__(self) -> datetime:
        return self.now


class Client:
    """A text client whose single call can be held open or fail."""

    def __init__(self, response: str | Exception | None = None, *, wait: bool = False) -> None:
        self.response = response or (FIXTURE / "response.json").read_text()
        self.wait = wait
        self.calls = 0
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.aio = SimpleNamespace(models=self, aclose=self.aclose)

    async def generate_content(self, **_kwargs: object) -> SimpleNamespace:
        self.calls += 1
        self.entered.set()
        if self.wait:
            await self.release.wait()
        if isinstance(self.response, Exception):
            raise self.response
        return SimpleNamespace(text=self.response)

    async def aclose(self) -> None:
        pass

    def close(self) -> None:
        pass


class Runtime:
    def __init__(self, tmp_path: Path, client: Client) -> None:
        self.mission = tmp_path / "habit-mission.txt"
        self.mission.write_text(MISSION, encoding="utf-8")
        logs = tmp_path / "logs"
        if not logs.exists():
            shutil.copytree(FIXTURE / "logs", logs)
        self.persistence = TranscriptConfig.diagnostic(logs, tmp_path)
        self.store = MemoryStore(tmp_path / "memory", tmp_path / "state")
        self.client = client
        self.clock = Clock()


@contextlib.asynccontextmanager
async def serving(runtime: Runtime) -> AsyncIterator[tuple[AdminPanel, HabitAnalysis]]:
    """One process lifetime: worker, initialized runner and panel."""
    health = RuntimeHealth()
    worker = MemoryWorker(runtime.store, clock=runtime.clock)
    await worker.initialize()
    analysis = HabitAnalysis(
        worker,
        runtime.persistence,
        lambda: runtime.client,  # type: ignore[arg-type, return-value]
        health=health,
        mission=runtime.mission,
        clock=runtime.clock,
    )
    await analysis.initialize()
    panel = AdminPanel(
        health, health.snapshot, worker, analysis=analysis, loop=asyncio.get_running_loop()
    )
    assert panel.start("lo", 0)
    try:
        yield panel, analysis
    finally:
        await panel.close()
        await analysis.close()
        await worker.close()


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


def revision_of(html: str) -> str:
    match = re.search(r'name="revision" value="([^"]*)"', html)
    assert match is not None
    return match.group(1)


async def settled(analysis: HabitAnalysis) -> None:
    while analysis.snapshot()["state"] == "running":
        await asyncio.sleep(0.01)


def test_mission_save_is_revision_checked_and_never_silently_overwrites(tmp_path: Path) -> None:
    runtime = Runtime(tmp_path, Client())

    async def scenario() -> None:
        async with serving(runtime) as (panel, _):
            status, page = await get(panel, "/mission")
            assert status == 200
            stale = revision_of(page)
            # Code-owned instructions are shown read-only, never in a form field.
            assert page.count("<textarea") == 1
            assert "TRUST AND ATTRIBUTION (immutable)" in page

            first = "# Missie\r\nAlleen kranten en radio.\r\n"
            status, page = await post(panel, "/mission", {"revision": stale, "text": first})
            assert status == 200
            assert runtime.mission.read_bytes() == b"# Missie\nAlleen kranten en radio.\n"
            assert revision_of(page) != stale

            status, page = await post(
                panel, "/mission", {"revision": stale, "text": "Verouderd voorstel"}
            )
            assert status == 409
            assert runtime.mission.read_bytes() == b"# Missie\nAlleen kranten en radio.\n"
            assert "Niet opgeslagen voorstel" in page
            assert "Verouderd voorstel" in page
            assert "Alleen kranten en radio." in page  # the current version is shown again

            status, _ = await post(panel, "/mission", {"revision": revision_of(page), "text": " "})
            assert status == 400
            assert runtime.mission.read_bytes() == b"# Missie\nAlleen kranten en radio.\n"

            runtime.mission.unlink()
            status, page = await get(panel, "/mission")
            assert status == 200
            assert "missing_mission" in page
            status, _ = await post(
                panel, "/mission", {"revision": revision_of(page), "text": MISSION}
            )
            assert status == 200
            assert runtime.mission.read_text(encoding="utf-8") == MISSION
            assert list(tmp_path.glob(".jaapje-*.tmp")) == []

    asyncio.run(scenario())


def test_symlinked_mission_is_neither_served_nor_written_through(tmp_path: Path) -> None:
    runtime = Runtime(tmp_path, Client())
    target = tmp_path / "elders.txt"
    target.write_text("niet de missie\n", encoding="utf-8")
    runtime.mission.unlink()
    runtime.mission.symlink_to(target)

    async def scenario() -> tuple[int, int]:
        async with serving(runtime) as (panel, _):
            read, _ = await get(panel, "/mission")
            write, _ = await post(panel, "/mission", {"revision": "missing", "text": "x"})
            return read, write

    assert asyncio.run(scenario()) == (503, 503)
    assert target.read_text(encoding="utf-8") == "niet de missie\n"


def test_run_is_admitted_immediately_and_a_concurrent_trigger_is_refused(tmp_path: Path) -> None:
    runtime = Runtime(tmp_path, Client(wait=True))

    async def scenario() -> None:
        async with serving(runtime) as (panel, analysis):
            status, page = await post(panel, "/analysis/run", {"action": "run"})
            # The response came back while the Gemini call is still held open.
            assert status == 202
            assert "Analyse gestart" in page
            await runtime.client.entered.wait()
            status, dashboard = await get(panel, "/")
            assert status == 200
            assert "<code>running</code>" in dashboard

            second, page = await post(panel, "/analysis/run", {"action": "run"})
            assert second == 409
            assert "er is geen tweede gestart" in page

            runtime.client.release.set()
            await settled(analysis)
            assert runtime.client.calls == 1
            status, dashboard = await get(panel, "/")
            assert "<code>success</code>" in dashboard
            assert "habits/boeken" in dashboard  # published topics are listed

            again, page = await post(panel, "/analysis/run", {"action": "run"})
            assert again == 202
            assert "Analyse gestart" in page
            await settled(analysis)
            assert runtime.client.calls == 2

    asyncio.run(scenario())


def test_failure_alert_persists_across_restart_and_clears_only_on_success(
    tmp_path: Path,
) -> None:
    runtime = Runtime(tmp_path, Client(RuntimeError("PRIVATE provider detail")))

    async def fail_three_nights() -> str:
        async with serving(runtime) as (panel, analysis):
            for _ in range(3):
                status, _ = await post(panel, "/analysis/run", {"action": "run"})
                assert status == 202
                await settled(analysis)
                runtime.clock.now += timedelta(days=1)
            _, dashboard = await get(panel, "/")
            return dashboard

    async def after_restart() -> tuple[str, str]:
        async with serving(runtime) as (panel, analysis):
            _, before = await get(panel, "/")
            runtime.client.response = (FIXTURE / "response.json").read_text()
            assert (await post(panel, "/analysis/run", {"action": "run"}))[0] == 202
            await settled(analysis)
            _, after = await get(panel, "/")
            return before, after

    failed = asyncio.run(fail_three_nights())
    assert 'role="alert"' in failed
    assert "3 keer achter elkaar mislukt" in failed
    assert "extraction_provider_error" in failed
    assert "PRIVATE" not in failed

    restarted, recovered = asyncio.run(after_restart())
    assert 'role="alert"' in restarted
    assert "3 keer achter elkaar mislukt" in restarted
    assert 'role="alert"' not in recovered
    assert "<code>success</code>" in recovered


def test_dashboard_counts_proposals_per_record_and_tentative_lines(tmp_path: Path) -> None:
    runtime = Runtime(tmp_path, Client())
    habits = tmp_path / "memory" / "habits"

    async def scenario() -> str:
        async with serving(runtime) as (panel, _):
            (habits / "kranten.md").write_text(
                "# Kranten\n- ??? Leest Trouw.\n- ??? ~~~ Leest NRC.\n- ~~~ Leest AD.\n"
            )
            (habits / "_dagritme.md").write_text(
                "# Dagritme\n- ??? Slikt pillen.\n- xxx ??? Afgewezen.\n- xxx ~~~ Weg.\n"
            )
            status, dashboard = await get(panel, "/")
            assert status == 200
            return dashboard

    dashboard = asyncio.run(scenario())

    assert "<strong>3</strong> voorstel(len)" in dashboard
    assert '<a href="/memory/habits/kranten.md">habits/kranten.md</a>: 2' in dashboard
    assert '<a href="/memory/habits/_dagritme.md">habits/_dagritme.md</a>: 1' in dashboard
    assert "2 voorlopige gewoonte(n)" in dashboard
    assert "Trouw" not in dashboard and "pillen" not in dashboard  # counts, never content


def test_cross_site_mission_and_run_posts_are_refused(tmp_path: Path) -> None:
    runtime = Runtime(tmp_path, Client())

    async def scenario() -> list[int]:
        async with serving(runtime) as (panel, analysis):
            _, page = await get(panel, "/mission")
            forged = {"Origin": "http://evil.example", "Sec-Fetch-Site": "cross-site"}
            statuses = [
                (await post(panel, "/mission", {"revision": revision_of(page), "text": "x"}, h))[0]
                for h in (forged, {})
            ]
            statuses += [
                (await post(panel, "/analysis/run", {"action": "run"}, h))[0] for h in (forged, {})
            ]
            assert analysis.snapshot()["attempt_at"] is None
            return statuses

    assert asyncio.run(scenario()) == [403, 403, 403, 403]
    assert runtime.mission.read_text(encoding="utf-8") == MISSION
    assert runtime.client.calls == 0


def test_mission_saves_never_touch_memory_write_health(tmp_path: Path) -> None:
    runtime = Runtime(tmp_path, Client())
    context = CallContext(
        input_at=runtime.clock.now,
        run_id="run",
        session_id="session",
        turn_id="turn",
        call_id="call",
        actor="agent",
    )

    async def failing_voice_write_stays_degraded() -> None:
        worker = MemoryWorker(runtime.store, clock=runtime.clock)
        try:
            await worker.initialize()
            descriptor = os.open(tmp_path / "memory" / ".lock", os.O_RDWR | os.O_CREAT)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX)
                command = SetPreference(key="book_speed", value="0.9")
                failed = await worker.apply(command, context)
            finally:
                os.close(descriptor)
            assert failed.status == "unavailable"
            degraded = worker.snapshot()
            assert degraded["failures"] == {"write": "write_unavailable"}
            current = await worker.read_mission(runtime.mission)
            assert current.revision is not None
            saved = await worker.save_mission(runtime.mission, current.revision, "Nieuw\n")
            assert saved.status == "ok"
            assert worker.snapshot() == degraded  # not cleared, not counted as a write
        finally:
            await worker.close()

    async def failing_mission_save_leaves_memory_ready() -> None:
        worker = MemoryWorker(runtime.store, clock=runtime.clock)
        try:
            await worker.initialize()
            healthy = worker.snapshot()
            assert healthy["state"] == "ready"
            absent = tmp_path / "absent" / "habit-mission.txt"
            assert (await worker.save_mission(absent, "missing", "x\n")).status == "unavailable"
            stale = await worker.save_mission(runtime.mission, "missing", "x\n")
            assert stale.status == "conflict"
            assert worker.snapshot() == healthy
        finally:
            await worker.close()

    asyncio.run(failing_voice_write_stays_degraded())
    asyncio.run(failing_mission_save_leaves_memory_ready())


def test_repair_controls_require_confirmation_and_restore_unavailable_analysis_state(tmp_path: Path) -> None:
    runtime = Runtime(tmp_path, Client())

    async def scenario() -> None:
        async with serving(runtime):
            pass
        (tmp_path / "state" / "habit-analysis.md").write_text("corrupt")
        async with serving(runtime) as (panel, analysis):
            assert analysis.snapshot()["state"] == "unavailable"
            status, body = await get(panel, "/")
            assert status == 200 and 'action="/analysis/repair"' in body
            assert 'action="/habits/repair"' in body
            assert (await post(panel, "/analysis/repair", {}))[0] == 400
            assert analysis.snapshot()["state"] == "unavailable"
            status, body = await post(panel, "/analysis/repair", {"confirm": "repair"})
            assert status == 200 and "ok" in body and analysis.snapshot()["state"] != "unavailable"
            assert (await post(panel, "/habits/repair", {"confirm": "repair"}, {}))[0] == 403
            assert (await post(panel, "/habits/repair", {}))[0] == 400
            status, body = await post(panel, "/habits/repair", {"confirm": "repair"})
            assert status == 200 and "Herstel" in body

    asyncio.run(scenario())
