"""Admin panel (#54): unfiltered administrator reads and the HTTP boundary.

The panel is served for real on the loopback interface against a temporary
memory root; requests run in worker threads so the event loop stays free to
answer the panel's snapshot and storage calls.
"""

import asyncio
import contextlib
import http.client
import socket
import time
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from google import genai

from jaapje.admin import MAX_BODY_BYTES, AdminPanel
from jaapje.habit_analysis import HabitAnalysis
from jaapje.health import RuntimeHealth
from jaapje.memory import MemoryStore, MemoryWorker

NOW = datetime(2026, 10, 20, 9, 0, tzinfo=UTC)
WILLEM = "people/_Willem Janssen.md"
WILLEM_TEXT = "# Willem Janssen\n- note: <script>alert(1)</script>\n- xxx afgewezen regel\n"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    root = tmp_path / "memory"
    MemoryStore(root).initialize(NOW)
    (root / WILLEM).write_text(WILLEM_TEXT, encoding="utf-8")
    (root / "people" / "Wim.md").write_text("# Wim\n", encoding="utf-8")
    (tmp_path / ".env").write_text("GEMINI_API_KEY=geheim\n", encoding="utf-8")
    return root


def plant_unsafe_entries(root: Path) -> None:
    """Every kind of file the panel must refuse, next to real records."""
    people = root / "people"
    for name in ("Wim.md.bak", "Wim.md~", ".Wim.md.tmp", "#Wim.md#"):
        (people / name).write_text("verborgen\n", encoding="utf-8")
    (people / "Link.md").symlink_to(root.parent / ".env")
    (root / "newspapers.md").symlink_to(root.parent / ".env")
    (root / "stray.md").write_text("geen geheugenbestand\n", encoding="utf-8")


def fetch(
    port: int,
    target: str,
    *,
    host: str | None = None,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    body: bytes = b"",
) -> tuple[int, str]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.putrequest(method, target, skip_host=True, skip_accept_encoding=True)
        connection.putheader("Host", host or f"127.0.0.1:{port}")
        for name, value in (headers or {}).items():
            connection.putheader(name, value)
        if "Content-Length" not in (headers or {}) and (body or method != "GET"):
            connection.putheader("Content-Length", str(len(body)))
        connection.endheaders(body or None)
        response = connection.getresponse()
        return response.status, response.read().decode("utf-8")
    finally:
        connection.close()


def disabled(memory: MemoryWorker) -> HabitAnalysis:
    """Learning off: the panel's analysis section without any Gemini client."""
    return HabitAnalysis(memory, None, genai.Client)


@contextlib.asynccontextmanager
async def serving(root: Path) -> AsyncIterator[tuple[AdminPanel, RuntimeHealth, MemoryWorker]]:
    """The panel over a real worker; the snapshot mirrors ``agent.health_snapshot``'s shape."""
    health = RuntimeHealth()
    memory = MemoryWorker(MemoryStore(root))

    def snapshot() -> Mapping[str, object]:
        return {**health.snapshot(), "memory": memory.snapshot()}

    panel = AdminPanel(
        health, snapshot, memory, analysis=disabled(memory), loop=asyncio.get_running_loop()
    )
    assert panel.start("lo", 0)
    try:
        yield panel, health, memory
    finally:
        await panel.close()
        await memory.close()


def get(panel: AdminPanel, target: str, **kwargs: Any) -> asyncio.Future[tuple[int, str]]:
    return asyncio.ensure_future(asyncio.to_thread(fetch, panel.port, target, **kwargs))


def test_raw_read_is_unfiltered_while_read_memory_stays_filtered(root: Path) -> None:
    store = MemoryStore(root)

    raw = store.read_raw(WILLEM)

    assert raw.status == "ok"
    assert raw.text == WILLEM_TEXT
    assert raw.revision == store.read(WILLEM).revision
    assert "afgewezen" not in str(store.read(WILLEM).data)


def test_raw_read_serves_only_allowlisted_root_files(root: Path) -> None:
    store = MemoryStore(root)
    plant_unsafe_entries(root)

    registry = store.read_raw("person-attributes.md")

    assert registry.status == "ok"
    assert registry.text.startswith("# Persoonsattributen")
    assert store.read_raw("newspapers.md").status == "refused"  # symlink
    for path in ("stray.md", ".lock", "../.env", "/etc/passwd", "people"):
        assert store.read_raw(path).status == "refused", path
    (root / "newspapers.md").unlink()
    assert store.read_raw("newspapers.md").status == "missing"


def test_overview_lists_every_domain_with_pin_state_and_root_files(root: Path) -> None:
    plant_unsafe_entries(root)

    domains = {domain.name: domain for domain in MemoryStore(root).admin_overview()}

    assert set(domains) == {"people", "books", "preferences", "notes", "habits", ""}
    people = domains["people"]
    assert [(r.path, r.pinned) for r in people.records] == [
        (WILLEM, True),
        ("people/Wim.md", False),
    ]
    assert people.refused == 1  # the symlink; backups and temps are not records
    assert {r.path for r in domains["habits"].records} >= {"habits/_dagritme.md"}
    assert [(r.path, r.pinned) for r in domains[""].records] == [("person-attributes.md", None)]
    assert domains[""].refused == 1


def test_dashboard_renders_the_runtime_health_snapshot(root: Path) -> None:
    async def scenario() -> tuple[int, str, dict[str, object]]:
        async with serving(root) as (panel, health, memory):
            await memory.initialize()
            health.connection("listening")
            health.fault("stale_capture")
            status, body = await get(panel, "/")
            return status, body, health.snapshot()

    status, body, after = asyncio.run(scenario())

    assert status == 200
    assert "listening" in body
    assert "stale_capture" in body
    assert '<span class="ok">ready</span>' in body  # memory state
    assert "serving" in body  # the panel's own health
    assert after["counters"] == {"faults": 1, "admin_requests": 1}


def test_memory_browser_lists_and_renders_records_escaped(root: Path) -> None:
    async def scenario() -> tuple[tuple[int, str], tuple[int, str]]:
        async with serving(root) as (panel, _, _):
            index = await get(panel, "/memory")
            record = await get(panel, "/memory/people/_Willem%20Janssen.md")
            return index, record

    (index_status, index), (record_status, record) = asyncio.run(scenario())

    assert index_status == 200
    assert 'href="/memory/people/_Willem%20Janssen.md"' in index
    assert "vastgezet" in index and "op aanvraag" in index
    assert record_status == 200
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in record
    assert "<script>" not in record
    assert "xxx afgewezen regel" in record


@pytest.mark.parametrize(
    ("target", "status"),
    [
        ("/memory/people/Wim.md.bak", 403),
        ("/memory/people/Wim.md~", 403),
        ("/memory/people/.Wim.md.tmp", 403),
        ("/memory/people/%23Wim.md%23", 403),
        ("/memory/people/Link.md", 403),
        ("/memory/newspapers.md", 403),
        ("/memory/stray.md", 403),
        ("/memory/.lock", 403),
        ("/memory/../.env", 403),
        ("/memory/people/..%2F..%2F.env", 403),
        ("/memory/%2E%2E/.env", 403),
        ("/memory/people/%FF.md", 400),
        ("/memory/people/Gone.md", 404),
        ("/.env", 404),
    ],
)
def test_memory_endpoints_refuse_unsafe_paths(root: Path, target: str, status: int) -> None:
    plant_unsafe_entries(root)

    async def scenario() -> tuple[int, str]:
        async with serving(root) as (panel, _, _):
            return await get(panel, target)

    got, body = asyncio.run(scenario())

    assert got == status
    assert "geheim" not in body and "verborgen" not in body


def test_requests_must_name_the_panel_host(root: Path) -> None:
    short = socket.gethostname().split(".")[0]

    async def scenario() -> list[int]:
        async with serving(root) as (panel, _, _):
            hosts = ("evil.example", "127.0.0.1.evil.example", f"{short}.tailnet-x.ts.net")
            return [(await get(panel, "/memory", host=host))[0] for host in hosts]

    assert asyncio.run(scenario()) == [403, 403, 200]


def test_startup_failure_degrades_health_without_raising(root: Path) -> None:
    async def scenario() -> list[dict[str, object]]:
        snapshots: list[dict[str, object]] = []
        memory = MemoryWorker(MemoryStore(root))
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            for interface, port in (("nonexistent0", 0), ("lo", taken.getsockname()[1])):
                health = RuntimeHealth()
                panel = AdminPanel(
                    health,
                    health.snapshot,
                    memory,
                    analysis=disabled(memory),
                    loop=asyncio.get_running_loop(),
                )
                assert panel.start(interface, port) is False
                await panel.close()
                snapshots.append(health.snapshot())
        await memory.close()
        return snapshots

    missing, taken = asyncio.run(scenario())

    assert missing["admin_panel"] == {"state": "failed", "reason": "interface_unavailable"}
    assert taken["admin_panel"] == {"state": "failed", "reason": "bind_failed"}
    assert missing["state"] == taken["state"] == "degraded"


def test_an_idle_preopened_connection_does_not_delay_requests(root: Path) -> None:
    """Browsers open spare connections and send nothing on them."""

    async def scenario() -> tuple[int, float]:
        async with serving(root) as (panel, _, _):
            idle = [socket.create_connection(("127.0.0.1", panel.port)) for _ in range(2)]
            await asyncio.sleep(0.2)
            started = time.monotonic()
            status, _ = await get(panel, "/memory")
            elapsed = time.monotonic() - started
            for connection in idle:
                connection.close()
            return status, elapsed

    status, elapsed = asyncio.run(scenario())

    assert status == 200
    assert elapsed < 2.0  # well under the 5 s read timeout an idle socket would cost


def test_cross_site_writes_are_refused_before_routing(root: Path) -> None:
    async def scenario() -> list[int]:
        async with serving(root) as (panel, _, _):
            own = f"http://127.0.0.1:{panel.port}"
            attempts = [
                {"Origin": "http://evil.example", "Sec-Fetch-Site": "cross-site"},
                {"Origin": "http://evil.example"},
                {},  # provenance unknown
                {"Origin": own, "Sec-Fetch-Site": "same-site"},
                {"Origin": f"http://127.0.0.1:{panel.port + 1}"},
                {"Sec-Fetch-Site": "same-origin"},
                {"Origin": own},
                {"Origin": own, "Content-Length": str(MAX_BODY_BYTES + 1)},
            ]
            statuses: list[int] = []
            for headers in attempts:
                body = b"" if "Content-Length" in headers else b"a=1"
                status, _ = await get(panel, "/memory", method="POST", headers=headers, body=body)
                statuses.append(status)
            return statuses

    # Forged or unprovable writes: 403. The panel's own origin passes the gate
    # and reaches /memory, which accepts no POST (405); oversized: 413.
    assert asyncio.run(scenario()) == [403, 403, 403, 403, 403, 405, 405, 413]


def test_shutdown_is_bounded_with_stalled_clients(root: Path) -> None:
    async def scenario() -> tuple[float, object, int]:
        health = RuntimeHealth()
        memory = MemoryWorker(MemoryStore(root))
        panel = AdminPanel(
            health,
            health.snapshot,
            memory,
            analysis=disabled(memory),
            loop=asyncio.get_running_loop(),
        )
        assert panel.start("lo", 0)
        stalled = [socket.create_connection(("127.0.0.1", panel.port)) for _ in range(3)]
        for connection in stalled[:2]:
            connection.sendall(b"GET / HTTP/1.0\r\n")  # never finishes its headers
        await asyncio.sleep(0.2)
        started = time.monotonic()
        await panel.close()
        elapsed = time.monotonic() - started
        for connection in stalled:
            connection.close()
        await memory.close()
        with socket.socket() as probe:
            refused = probe.connect_ex(("127.0.0.1", panel.port))
        return elapsed, health.snapshot()["admin_panel"], refused

    elapsed, state, refused = asyncio.run(scenario())

    assert elapsed < 1.0
    assert state == {"state": "stopped", "reason": None}
    assert refused != 0
