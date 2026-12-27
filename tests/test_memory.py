import asyncio
import errno
import fcntl
import hashlib
import json
import os
import stat
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from google.genai import types
from test_agent import SimulatedPortAudio, make_agent, render_cues, trigger_wake

from jaapje import agent as agent_module
from jaapje.memory import MemoryStore, MemoryWorker, SetPreference
from jaapje.provenance import CallContext
from jaapje.tools import create_registry

NOW = datetime(2026, 10, 19, 8, 30, tzinfo=UTC)
CONTEXT = CallContext(
    input_at=NOW,
    run_id="run",
    session_id="session",
    turn_id="turn",
    call_id="call",
    actor="agent",
)


def tree(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and not path.is_symlink()
    }


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "memory"


@pytest.fixture
def store(root: Path) -> MemoryStore:
    store = MemoryStore(root)
    assert store.initialize(NOW).status == "ok"
    return store


def set_preference(store: MemoryStore, key: str, value: str):
    return store.apply(SetPreference(key=key, value=value), CONTEXT)


def test_initialize_creates_skeleton_idempotently_without_fictional_records(root: Path) -> None:
    store = MemoryStore(root)
    assert store.initialize(NOW).status == "ok"
    first = tree(root)

    assert sorted(path.name for path in root.iterdir() if path.is_dir()) == [
        ".state",  # note allocation state, created on a fresh install (D15)
        "books",
        "habits",
        "notes",
        "people",
        "preferences",
    ]
    assert not any(any((root / domain).iterdir()) for domain in ("people", "books", "notes"))
    assert sorted(os.listdir(root / "preferences")) == [
        "_bediening.md",
        "_boeken.md",
        "_defaults.md",
        "_kranten.md",
        "_radio.md",
        "_telefoon.md",
    ]
    assert sorted(os.listdir(root / "habits")) == [
        "_bediening.md",
        "_dagritme.md",
        "boeken.md",
        "kranten.md",
        "radio.md",
        "telefoon.md",
    ]
    assert first["preferences/_defaults.md"] == b"# Standaardinstellingen\n"
    registry = first["person-attributes.md"].decode()
    for attribute in (
        "phone",
        "birthday",
        "relationship",
        "partner",
        "last_visit",
        "address",
        "email",
        "note",
    ):
        assert f"\n- {attribute}: " in registry
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE((root / "preferences").stat().st_mode) == 0o700
    assert stat.S_IMODE((root / "preferences" / "_defaults.md").stat().st_mode) == 0o600

    (root / "preferences" / "_defaults.md").write_text("# Standaardinstellingen\nEigen tekst.\n")
    (root / "habits" / "radio.md").unlink()
    assert store.initialize(NOW).status == "ok"

    second = tree(root)
    assert set(second) == set(first)
    assert second["preferences/_defaults.md"] == b"# Standaardinstellingen\nEigen tekst.\n"
    assert second["habits/radio.md"] == b"# Radio\n"
    assert second["person-attributes.md"] == first["person-attributes.md"]
    assert not [name for name in second if Path(name).name.startswith(".jaapje-")]


def test_existing_pin_variant_is_reused_by_startup_and_writers(root: Path) -> None:
    (root / "preferences").mkdir(parents=True)
    (root / "preferences" / "kranten.md").write_text("# Kranten\n")
    (root / "habits").mkdir()
    (root / "habits" / "_radio.md").write_text("# Radio\n")
    store = MemoryStore(root)
    assert store.initialize(NOW).status == "ok"
    assert not (root / "preferences" / "_kranten.md").exists()
    assert not (root / "habits" / "radio.md").exists()

    result = set_preference(store, "newspaper_speed", "80%")

    assert result.record == "preferences/kranten.md"
    assert (root / "preferences" / "kranten.md").read_text() == (
        "# Kranten\n- newspaper_speed: 0.8\n"
    )
    assert not (root / "preferences" / "_kranten.md").exists()


def test_both_pin_variants_are_a_conflict_never_merged(root: Path) -> None:
    (root / "preferences").mkdir(parents=True)
    (root / "preferences" / "_kranten.md").write_text("# Kranten\n- newspaper_speed: 0.9\n")
    (root / "preferences" / "kranten.md").write_text("# Kranten\nOude aantekening\n")
    store = MemoryStore(root)
    assert store.initialize(NOW).status == "conflict"
    before = tree(root)

    result = set_preference(store, "newspaper_speed", "80%")

    assert result.status == "conflict"
    assert tree(root) == before


@pytest.mark.parametrize(
    ("key", "value", "canonical", "stored", "typed"),
    [
        ("newspaper_speed", "80%", "newspaper_speed", "0.8", 0.8),
        ("newspaper_speed", "80 procent", "newspaper_speed", "0.8", 0.8),
        ("book_speed", "0,75", "book_speed", "0.75", 0.75),
        ("book_speed", "125 %", "book_speed", "1.25", 1.25),
        ("Newspaper speed", "1", "newspaper_speed", "1", 1.0),
        ("default_newspaper", "nrc", "default_newspaper", "NRC", "NRC"),
        ("personality", "Kort", "personality", "kort", "kort"),
    ],
)
def test_set_preference_normalizes_to_typed_catalog_values(
    store: MemoryStore,
    root: Path,
    key: str,
    value: str,
    canonical: str,
    stored: str,
    typed: object,
) -> None:
    result = set_preference(store, key, value)

    assert result.status == "ok"
    assert result.data == {"key": canonical, "value": typed}
    assert result.record is not None
    data = (root / result.record).read_bytes()
    assert f"\n- {canonical}: {stored}\n".encode() in data
    assert result.revision == "sha256:" + hashlib.sha256(data).hexdigest()
    # Playback applies speeds now (0.5-2.0): no "not yet supported" caveat.
    assert "nog niet" not in result.message


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("volume", "80%"),
        ("newspaper_speed", "snel"),
        ("newspaper_speed", "0%"),
        ("newspaper_speed", "-80%"),
        ("newspaper_speed", "nan"),
        ("newspaper_speed", "inf"),
        ("newspaper_speed", "0.8\n- !!! personality: kort"),
        ("default_newspaper", "Telegraaf"),
        ("personality", "boos"),
    ],
)
def test_set_preference_rejects_invalid_input_without_writing(
    store: MemoryStore, root: Path, key: str, value: str
) -> None:
    before = tree(root)

    result = set_preference(store, key, value)

    assert result.status == "invalid_input"
    assert tree(root) == before


def test_unknown_preference_key_lists_the_catalog(store: MemoryStore) -> None:
    result = set_preference(store, "volume", "hard")

    assert result.status == "invalid_input"
    assert set(result.choices) == {
        "personality",
        "default_newspaper",
        "newspaper_speed",
        "book_speed",
        "speech_volume",
    }


def test_fresh_install_uses_fallbacks_without_storing_them(store: MemoryStore, root: Path) -> None:
    before = tree(root)

    prompt = store.session_context(NOW).prompt

    assert tree(root) == before
    assert before["preferences/_defaults.md"] == b"# Standaardinstellingen\n"
    assert "Persoonlijkheid: gezellig (standaard, nog niet gekozen)" in prompt
    assert "persoonlijkheid gezellig, krant Trouw" in prompt
    assert "Zeg nooit dat je de gebruiker nog niet kent" in prompt
    assert "### preferences/_defaults.md\n\n# Standaardinstellingen" in prompt


def test_personality_modes_update_one_canonical_field(store: MemoryStore, root: Path) -> None:
    result = set_preference(store, "personality", "kort")

    assert result.status == "ok"
    assert result.data == {"key": "personality", "value": "kort"}
    assert "Boek gestart. Hoofdstuk 3." in result.message
    assert "Onderbreek je huidige antwoord er niet voor" in result.message
    prompt = store.session_context(NOW).prompt
    assert "Persoonlijkheid: kort (gekozen door de gebruiker)" in prompt
    assert "- personality: kort" in prompt
    assert "Goedemorgen!" not in prompt

    assert set_preference(store, "personality", "gezellig").status == "ok"
    written = (root / "preferences" / "_defaults.md").read_bytes()
    assert written == b"# Standaardinstellingen\n- personality: gezellig\n"
    again = set_preference(store, "personality", "gezellig")
    assert again.status == "ok"
    assert "niets veranderd" in again.message
    assert (root / "preferences" / "_defaults.md").read_bytes() == written
    assert "Persoonlijkheid: gezellig (gekozen door de gebruiker)" in (
        store.session_context(NOW).prompt
    )


def test_duplicate_keys_across_topic_files_are_conflicts(store: MemoryStore, root: Path) -> None:
    preferences = root / "preferences"
    (preferences / "_kranten.md").write_text("# Kranten\n- newspaper_speed: 0.8\n")
    (preferences / "_defaults.md").write_text(
        "# Standaardinstellingen\n- newspaper_speed: 1.2\n- personality: kort\n"
    )
    (preferences / "_radio.md").write_text("# Radio\n- personality: gezellig\n")
    before = tree(root)

    speed = set_preference(store, "newspaper_speed", "90%")
    personality = set_preference(store, "personality", "kort")

    assert (speed.status, personality.status) == ("conflict", "conflict")
    assert "preferences/_kranten.md" in speed.message
    assert "preferences/_defaults.md" in speed.message
    assert tree(root) == before
    context = store.session_context(NOW)
    assert "De voorkeur newspaper_speed is tegenstrijdig" in context.prompt
    assert "## Persoonlijkheid" not in context.prompt
    assert set(context.conflicts) == {
        "preference_key:newspaper_speed",
        "preference_key:personality",
    }


def test_edits_change_only_the_owned_value_bytes(store: MemoryStore, root: Path) -> None:
    kranten = root / "preferences" / "_kranten.md"
    original = (
        "# Kranten\r\n\r\n<!-- door Wim -->\r\nTrouw graag 's ochtends.  \r\n"
        "- newspaper_speed:   1.0   \r\n- note: blijft\r\n"
    )
    kranten.write_bytes(original.encode())
    boeken = root / "preferences" / "_boeken.md"
    boeken.write_bytes(b"# Boeken\r\nproza zonder regeleinde")

    assert set_preference(store, "newspaper_speed", "80%").status == "ok"
    assert set_preference(store, "book_speed", "90%").status == "ok"

    assert kranten.read_bytes() == original.replace("1.0", "0.8").encode()
    assert boeken.read_bytes() == b"# Boeken\r\nproza zonder regeleinde\r\n- book_speed: 0.9\r\n"


def test_marked_fields_are_protected_and_rejected_lines_are_not_seeded(
    store: MemoryStore, root: Path
) -> None:
    defaults = root / "preferences" / "_defaults.md"
    defaults.write_text("# Standaardinstellingen\n- !!! personality: gezellig\n")
    kranten = root / "preferences" / "_kranten.md"
    kranten.write_text("# Kranten\n- xxx newspaper_speed: 1.5\n")

    assert set_preference(store, "personality", "kort").status == "protected"
    assert set_preference(store, "personality", "gezellig").status == "ok"
    assert set_preference(store, "newspaper_speed", "150%").status == "protected"
    assert defaults.read_text() == "# Standaardinstellingen\n- !!! personality: gezellig\n"
    assert kranten.read_text() == "# Kranten\n- xxx newspaper_speed: 1.5\n"

    assert set_preference(store, "newspaper_speed", "80%").status == "ok"

    assert kranten.read_text() == "# Kranten\n- xxx newspaper_speed: 1.5\n- newspaper_speed: 0.8\n"
    prompt = store.session_context(NOW).prompt
    assert "- newspaper_speed: 0.8" in prompt
    assert "1.5" not in prompt


@pytest.mark.parametrize(
    ("code", "fragment"),
    [(errno.EIO, "niet beschikbaar"), (errno.ENOSPC, "vol")],
)
def test_failure_before_replacement_reports_nothing_changed(
    store: MemoryStore, root: Path, monkeypatch: pytest.MonkeyPatch, code: int, fragment: str
) -> None:
    before = tree(root)

    def fail(*_args: object, **_kwargs: object) -> None:
        raise OSError(code, "injected")

    monkeypatch.setattr(os, "replace", fail)
    result = set_preference(store, "newspaper_speed", "80%")

    assert result.status == "unavailable"
    assert fragment in result.message
    assert tree(root) == before


def test_failure_after_replacement_reports_uncertain_outcome(
    store: MemoryStore, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_fsync = os.fsync

    def fsync(descriptor: int) -> None:
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError(errno.EIO, "injected")
        real_fsync(descriptor)

    monkeypatch.setattr(os, "fsync", fsync)
    result = set_preference(store, "newspaper_speed", "80%")

    assert result.status == "outcome_uncertain"
    # The truthful state: the new content may already be visible.
    assert "- newspaper_speed: 0.8" in (root / "preferences" / "_kranten.md").read_text()


def test_cooperative_advisory_lock_blocks_writes(store: MemoryStore, root: Path) -> None:
    before = tree(root)
    descriptor = os.open(root / ".lock", os.O_RDWR)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        result = set_preference(store, "personality", "kort")
    finally:
        os.close(descriptor)

    assert result.status == "unavailable"
    assert "beheerder" in result.message
    assert tree(root) == before


def test_symlinked_records_are_refused(store: MemoryStore, root: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text("# Kranten\n")
    (root / "preferences" / "_kranten.md").unlink()
    (root / "preferences" / "_kranten.md").symlink_to(outside)

    result = set_preference(store, "newspaper_speed", "80%")

    assert result.status == "unavailable"
    assert outside.read_text() == "# Kranten\n"

    async def scenario() -> str:
        worker = MemoryWorker(store)
        try:
            return await worker.instruction_provider("Basis")()
        finally:
            await worker.close()

    instruction = asyncio.run(scenario())
    assert instruction.startswith("Basis\n\n# Geheugen\n\nHet geheugen is nu niet beschikbaar.")


def test_worker_timeouts_report_truthfully_and_bar_mutations_until_settled(
    store: MemoryStore, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = threading.Event()
    release = threading.Event()
    real_replace = os.replace

    def slow_replace(*args: object, **kwargs: object) -> None:
        entered.set()
        release.wait(5)
        real_replace(*args, **kwargs)

    monkeypatch.setattr(os, "replace", slow_replace)
    worker = MemoryWorker(store, timeout=0.1)

    async def scenario() -> None:
        assert (await worker.initialize()).status == "ok"
        loop_thread = threading.get_ident()
        stuck = asyncio.create_task(
            worker.apply(SetPreference(key="newspaper_speed", value="80%"), CONTEXT)
        )
        while not entered.is_set():
            await asyncio.sleep(0.001)
        # Queued behind the stuck write: withdrawn on timeout, never applied.
        queued = await worker.apply(SetPreference(key="book_speed", value="90%"), CONTEXT)
        assert queued.status == "unavailable"
        assert (await stuck).status == "outcome_uncertain"
        barred = await worker.apply(SetPreference(key="personality", value="kort"), CONTEXT)
        assert barred.status == "unavailable"
        snapshot = worker.snapshot()
        assert (snapshot["state"], snapshot["unsettled_writes"]) == ("degraded", 1)
        assert threading.get_ident() == loop_thread

        release.set()
        while worker.snapshot()["unsettled_writes"]:
            await asyncio.sleep(0.001)
        settled = await worker.apply(SetPreference(key="personality", value="kort"), CONTEXT)
        assert settled.status == "ok"
        assert worker.snapshot()["state"] == "ready"
        await worker.close()

    asyncio.run(scenario())
    files = tree(root)
    assert b"- newspaper_speed: 0.8" in files["preferences/_kranten.md"]
    assert files["preferences/_boeken.md"] == b"# Boeken\n"
    assert b"- personality: kort" in files["preferences/_defaults.md"]


def run_live(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    connections: list[tuple[str, list[types.FunctionCall]]],
) -> tuple[list[str], list[dict[str, Any]], dict[str, object]]:
    """Drive the real agent through fake Gemini connections with the real
    memory worker and tool registry. Connection n hears ``connections[n]``'s
    utterance and issues its calls, then goes away; a fresh explicit wake opens
    the next connection, and the final connection shuts down.
    Returns every connection's system instruction, every tool result and the
    final memory health."""
    pa = SimulatedPortAudio()
    agent = make_agent(monkeypatch, pa)
    # Duplex cue callbacks also feed the wake listener's 40 ms retention queue.
    agent.hal.config.frames_per_buffer = 640
    worker = MemoryWorker(MemoryStore(root))
    agent.registry = create_registry(worker)
    agent.system_instruction = worker.instruction_provider("Basisinstructie")
    agent.memory = worker
    configs: list[types.LiveConnectConfig] = []
    responses: list[types.FunctionResponse] = []

    class Session:
        def __init__(self, number: int) -> None:
            self.number = number
            self.answered = asyncio.Event()

        async def send_realtime_input(self, *, audio: object) -> None:
            pass

        async def send_tool_response(self, *, function_responses: list[types.FunctionResponse]):
            responses.extend(function_responses)
            self.answered.set()

        async def receive(self):
            if self.number > len(connections):
                agent.request_shutdown()
                await asyncio.Event().wait()
            utterance, calls = connections[self.number - 1]
            yield types.LiveServerMessage(
                server_content=types.LiveServerContent(
                    input_transcription=types.Transcription(text=utterance)
                )
            )
            yield types.LiveServerMessage(tool_call=types.LiveServerToolCall(function_calls=calls))
            if calls:
                # Like Gemini, continue the turn only after the tool response;
                # tool calls run on a separate worker that session end cancels.
                await self.answered.wait()
            yield types.LiveServerMessage(
                server_content=types.LiveServerContent(turn_complete=True)
            )
            yield types.LiveServerMessage(go_away=types.LiveServerGoAway(time_left="0s"))

    class Client:
        def __init__(self, **_kwargs: object) -> None:
            self.aio = SimpleNamespace(
                live=SimpleNamespace(connect=self.connect), aclose=self.aclose
            )

        def connect(self, **kwargs: object) -> Client:
            configs.append(kwargs["config"])
            return self

        async def __aenter__(self) -> Session:
            return Session(len(configs))

        async def __aexit__(self, *_args: object) -> None:
            pass

        async def aclose(self) -> None:
            pass

        def close(self) -> None:
            pass

    monkeypatch.setattr(agent_module.genai, "Client", Client)
    health: dict[str, object] = {}

    async def run() -> None:
        assert (await worker.initialize()).status == "ok"
        clock = asyncio.create_task(render_cues(pa, agent.hal))
        runtime = asyncio.create_task(agent.run_session())
        try:
            async with asyncio.timeout(8):
                for number in range(1, len(connections) + 2):
                    if number > 1:
                        # The real cue renderer keeps a 250 ms acoustic tail;
                        # this fake device must leave it before a new wake.
                        await asyncio.sleep(0.3)
                    await trigger_wake(agent, pa)
                    if number <= len(connections):
                        while len(configs) < number or agent.host.activation is not None:
                            await asyncio.sleep(0.001)
                await runtime
        finally:
            clock.cancel()
            runtime.cancel()
            await asyncio.gather(runtime, clock, return_exceptions=True)
            await agent.shutdown()
        memory = agent.health_snapshot()["memory"]
        assert isinstance(memory, dict)
        health.update(memory)
        await worker.close()

    asyncio.run(run())
    instructions = [config.system_instruction.parts[0].text for config in configs]
    results = [response.response["result"] for response in responses if response.response]
    return instructions, results, health


def test_live_session_write_is_in_the_rebuilt_context_after_reconnect(
    monkeypatch: pytest.MonkeyPatch, root: Path
) -> None:
    instructions, results, health = run_live(
        monkeypatch,
        root,
        [
            (
                "Trouw wil ik altijd op 80% snelheid, en praat wat korter",
                [
                    types.FunctionCall(
                        name="setPreference",
                        id="speed",
                        args={"key": "newspaper_speed", "value": "80%"},
                    ),
                    types.FunctionCall(name="setPersonality", id="tone", args={"mode": "kort"}),
                ],
            )
        ],
    )

    assert (health["state"], health["writes"]) == ("ready", 2)
    assert not {"0.8", "kort", "newspaper", str(root)} & set(json.dumps(health).split('"'))
    assert [(r["status"], r["data"]) for r in results] == [
        ("ok", {"key": "newspaper_speed", "value": 0.8}),
        ("ok", {"key": "personality", "value": "kort"}),
    ]
    first, second = instructions
    assert first.startswith("Basisinstructie\n\n# Geheugen")
    assert "newspaper_speed" not in first
    assert "Persoonlijkheid: gezellig (standaard, nog niet gekozen)" in first
    assert "- newspaper_speed: 0.8" in second
    assert "Persoonlijkheid: kort (gekozen door de gebruiker)" in second


def test_unpinned_preference_survives_reconnect_and_is_read_on_demand(
    monkeypatch: pytest.MonkeyPatch, root: Path
) -> None:
    (root / "preferences").mkdir(parents=True)
    (root / "preferences" / "kranten.md").write_text("# Kranten\n")

    instructions, results, _ = run_live(
        monkeypatch,
        root,
        [
            (
                "Trouw wil ik altijd op 80% snelheid",
                [
                    types.FunctionCall(
                        name="setPreference",
                        id="speed",
                        args={"key": "newspaper_speed", "value": "80%"},
                    )
                ],
            ),
            (
                "Hoe snel lees je de krant voor?",
                [
                    types.FunctionCall(
                        name="readMemory", id="read", args={"file": "preferences/kranten.md"}
                    )
                ],
            ),
        ],
    )

    stored, read = results
    assert (stored["status"], stored["record"]) == ("ok", "preferences/kranten.md")
    assert not (root / "preferences" / "_kranten.md").exists()
    after_reconnect = instructions[1]
    assert "newspaper_speed" not in after_reconnect
    assert "- preferences/kranten.md (op aanvraag)" in after_reconnect
    assert read == {
        "status": "ok",
        "message": "Actuele inhoud van preferences/kranten.md.",
        "record": "preferences/kranten.md",
        "revision": stored["revision"],
        "data": {"text": "# Kranten\n- newspaper_speed: 0.8\n"},
    }


def test_health_snapshot_contains_no_personal_text(store: MemoryStore, root: Path) -> None:
    # A duplicate is a conflict an explicit write cannot resolve (a single
    # unsupported value would simply be corrected by setPersonality).
    (root / "preferences" / "_radio.md").write_text("# Radio\n- personality: Wim belt dinsdag\n")
    (root / "preferences" / "_defaults.md").write_text("# Standaard\n- personality: gezellig\n")

    async def scenario() -> dict[str, object]:
        worker = MemoryWorker(store)
        try:
            assert (await worker.initialize()).status == "ok"
            await worker.apply(SetPreference(key="newspaper_speed", value="80%"), CONTEXT)
            await worker.apply(SetPreference(key="personality", value="kort"), CONTEXT)
            assert await worker.session_context() is not None
            return worker.snapshot()
        finally:
            await worker.close()

    snapshot = asyncio.run(scenario())
    encoded = json.dumps(snapshot)
    assert snapshot["state"] == "degraded"
    assert snapshot["conflicts"] == 1
    for private in ("Wim", "dinsdag", "0.8", "kort", "newspaper", "personality", str(root)):
        assert private not in encoded


def test_health_failures_clear_only_on_success_of_the_same_kind(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = MemoryStore(root)
    (root / "habits").mkdir(parents=True)
    (root / "habits" / "_radio.md").write_text("# Radio\n")
    (root / "habits" / "radio.md").write_text("# Radio\n")
    real_replace = os.replace

    def full(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.ENOSPC, "injected")

    async def scenario() -> None:
        worker = MemoryWorker(store)
        root.mkdir(exist_ok=True)
        descriptor = os.open(root / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            assert (await worker.initialize()).status == "unavailable"
        finally:
            os.close(descriptor)
        # A successful read proves nothing about startup or writes.
        assert await worker.session_context() is not None
        assert worker.snapshot()["state"] == "degraded"
        assert worker.snapshot()["failures"] == {"initialize": "unavailable"}

        assert (await worker.initialize()).status == "conflict"
        monkeypatch.setattr(os, "replace", full)
        write = SetPreference(key="personality", value="kort")
        assert (await worker.apply(write, CONTEXT)).status == "unavailable"
        assert await worker.session_context() is not None
        snapshot = worker.snapshot()
        assert (snapshot["state"], snapshot["failures"]) == (
            "degraded",
            {"write": "write_unavailable"},
        )
        # The habits split found at startup survives per-connection rescans.
        assert snapshot["conflicts"] == 1

        monkeypatch.setattr(os, "replace", real_replace)
        assert (await worker.apply(write, CONTEXT)).status == "ok"
        snapshot = worker.snapshot()
        assert (snapshot["failures"], snapshot["conflicts"]) == ({}, 1)
        assert snapshot["state"] == "degraded"
        await worker.close()

    asyncio.run(scenario())


def write(path: Path, text: str) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path.read_bytes()


WILLEM = "people/_Willem Janssen_Wim_(zoon).md"
PIETER = "people/Pieter de Vries_Piet_(buurman).md"


def test_context_seeds_only_pinned_bodies_and_indexes_every_record(
    store: MemoryStore, root: Path
) -> None:
    write(root / WILLEM, "# Willem Janssen\n- phone: +31612345678\n")
    write(root / PIETER, "# Pieter de Vries\n- phone: +31687654321\n")
    write(root / "books" / "De ontdekking van de hemel_Harry Mulisch.md", "# Boek\n- chapter: 3\n")
    write(root / "habits" / "kranten.md", "# Kranten\n- Leest Trouw bij het ontbijt\n")
    for noise in (
        "people/.jaapje-0123.tmp",
        "people/Pieter.md~",
        "people/.Verborgen.md",
        "people/lijst.txt",
        "people/Archief/Oud.md",
        "habits/kranten.md.bak",
        "habits/Extra.md",
        "state/Geheim.md",
        "Los.md",
    ):
        write(root / noise, "# GEHEIM\n")

    prompt = store.session_context(NOW).prompt

    assert "+31612345678" in prompt
    for unloaded in ("+31687654321", "chapter: 3", "Leest Trouw", "GEHEIM"):
        assert unloaded not in prompt
    for line in (
        f"- {PIETER} (op aanvraag)",
        f"- {WILLEM} (vastgezet)",
        "- books/De ontdekking van de hemel_Harry Mulisch.md (op aanvraag)",
        "- habits/kranten.md (op aanvraag)",
        "- preferences/_defaults.md (vastgezet)",
    ):
        assert line in prompt
    for noise in (".jaapje-", "md~", "Verborgen", "lijst", "Archief", ".bak", "Extra", "Los.md"):
        assert noise not in prompt
    assert "Bekende namen voor persoonsgegevens: phone, birthday, relationship," in prompt
    headings = (
        "# Geheugen",
        "## Opzoeken en eerlijkheid",
        "## Persoonlijkheid: gezellig",
        "## Geheugenoverzicht",
        "## Persoonsattributen",
        "## Vastgezette geheugenbestanden",
    )
    positions = [prompt.index(heading) for heading in headings]
    assert positions == sorted(positions)
    assert prompt == store.session_context(NOW).prompt


def test_empty_and_unloaded_domains_render_differently(store: MemoryStore, root: Path) -> None:
    empty = store.session_context(NOW).prompt
    write(root / "notes" / "12 Tandarts.md", "# Notitie 12\n- text: De tandarts belt.\n")
    write(root / PIETER, "# Pieter de Vries\n")

    unloaded = store.session_context(NOW).prompt

    assert "Notities: geen notities." in empty
    assert "Personen: geen personen bekend." in empty
    assert "geen notities" not in unloaded
    assert "geen personen bekend" not in unloaded
    assert "Notities:\n- notes/12 Tandarts.md (op aanvraag): notitie 12: Tandarts\n" in unloaded
    assert "De tandarts belt" not in unloaded


def test_read_memory_returns_exactly_one_record_with_its_revision(
    store: MemoryStore, root: Path
) -> None:
    write(root / WILLEM, "# Willem Janssen\n- phone: +31612345678\n")
    pieter = write(root / PIETER, "# Pieter de Vries\n- phone: +31687654321\n")
    habits = write(root / "habits" / "kranten.md", "# Kranten\n- xxx Leest NRC\n- Leest Trouw\n")
    write(root / "people" / "Jose\u0301.md", "# José\n")

    result = store.read(PIETER)

    assert result.to_json() == {
        "status": "ok",
        "message": f"Actuele inhoud van {PIETER}.",
        "record": PIETER,
        "revision": "sha256:" + hashlib.sha256(pieter).hexdigest(),
        "data": {"text": pieter.decode()},
    }
    habit = store.read("habits/kranten.md")
    assert habit.data == {"text": "# Kranten\n- Leest Trouw\n"}
    assert habit.revision == "sha256:" + hashlib.sha256(habits).hexdigest()
    nfc = store.read("people/Jos\u00e9.md")
    assert (nfc.status, nfc.record) == ("ok", "people/Jose\u0301.md")


@pytest.mark.parametrize(
    "path",
    [
        "/etc/passwd",
        "../outside.md",
        "people/../../outside.md",
        "people/../preferences/_defaults.md",
        "people/Archief/Oud.md",
        "people/.Verborgen.md",
        "people/.jaapje-0123.tmp",
        "people/Pieter.md~",
        "habits/kranten.md.bak",
        "memory/people/Pieter.md",
        "person-attributes.md",
        ".lock",
        "people/",
        "people/_.md",
        "people/Pie\x00ter.md",
        "",
    ],
)
def test_read_memory_refuses_paths_outside_indexed_records(
    store: MemoryStore, root: Path, tmp_path: Path, path: str
) -> None:
    write(tmp_path / "outside.md", "GEHEIM\n")
    for name in (
        "people/Archief/Oud.md",
        "people/.Verborgen.md",
        "people/.jaapje-0123.tmp",
        "people/Pieter.md~",
        "habits/kranten.md.bak",
    ):
        write(root / name, "GEHEIM\n")

    result = store.read(path)

    assert result.status == "invalid_input"
    assert "GEHEIM" not in json.dumps(result.to_json())


def test_read_memory_refuses_escaping_symlinks_including_parents(
    store: MemoryStore, root: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "buiten"
    write(outside / "Geheim.md", "GEHEIM\n")
    (root / "people" / "Spion.md").symlink_to(outside / "Geheim.md")
    (root / "people" / "Map.md").symlink_to(outside)
    (root / "books").rmdir()
    (root / "books").symlink_to(outside)

    for path in ("people/Spion.md", "people/Map.md", "books/Geheim.md"):
        result = store.read(path)
        assert result.status == "invalid_input", path
        assert "GEHEIM" not in json.dumps(result.to_json())
    context = store.session_context(NOW)

    assert "GEHEIM" not in context.prompt
    assert "Spion" not in context.prompt
    assert "- (2 bestand(en) niet veilig leesbaar" in context.prompt
    assert "Boeken: kon niet veilig gelezen worden; dat betekent niet dat het leeg is." in (
        context.prompt
    )
    assert {"unsafe_directory:books", "unsafe_entry:people"} <= context.conflicts


def test_non_utf8_record_names_are_flagged_never_shown_as_empty(
    store: MemoryStore, root: Path
) -> None:
    latin1 = os.fsencode(root / "people") + b"/Jos\xe9.md"
    with open(latin1, "wb") as file:
        file.write(b"# GEHEIM\n")

    context = store.session_context(NOW)

    assert "Personen:\n- (1 bestand(en) niet veilig leesbaar" in context.prompt
    assert "geen personen bekend" not in context.prompt
    assert "GEHEIM" not in context.prompt
    assert "unsafe_entry:people" in context.conflicts
    assert store.read("people/Jos\udce9.md").status == "invalid_input"


def test_stale_path_returns_not_found_with_the_refreshed_domain_index(
    store: MemoryStore, root: Path
) -> None:
    write(root / PIETER, "# Pieter de Vries\n- phone: +31687654321\n")
    assert store.read(PIETER).status == "ok"
    renamed = "people/Pieter de Vries_Piet_(oud-buurman).md"
    (root / PIETER).rename(root / renamed)

    stale = store.read(PIETER)

    assert (stale.status, stale.choices) == ("not_found", (renamed,))
    assert f"- {renamed} (op aanvraag)" in stale.message
    assert "+31687654321" not in stale.message
    assert store.read(stale.choices[0]).status == "ok"
    unknown_topic = store.read("preferences/krant.md")
    assert unknown_topic.status == "not_found"
    assert "preferences/_kranten.md" in unknown_topic.choices
    (root / renamed).unlink()
    empty = store.read("people/Onbekend.md")
    assert (empty.status, empty.choices) == ("not_found", ())
    assert "Personen: geen personen bekend." in empty.message


def test_unpinned_defaults_seed_their_path_and_read_instruction_not_settings(
    store: MemoryStore, root: Path
) -> None:
    assert set_preference(store, "personality", "kort").status == "ok"
    assert set_preference(store, "default_newspaper", "NRC").status == "ok"
    (root / "preferences" / "_defaults.md").rename(root / "preferences" / "defaults.md")

    context = store.session_context(NOW)

    assert "staan in preferences/defaults.md en zijn niet vastgezet" in context.prompt
    assert "Lees dat bestand met readMemory vóór je eerste antwoord" in context.prompt
    for setting in ("personality:", "NRC", "Persoonlijkheid:", "zakelijk", "hartelijk"):
        assert setting not in context.prompt
    assert context.conflicts == frozenset()
    result = store.read("preferences/defaults.md")
    assert result.status == "ok"
    assert result.data == {
        "text": "# Standaardinstellingen\n- personality: kort\n- default_newspaper: NRC\n"
    }
    assert "Persoonlijkheid: kort (gekozen door de gebruiker). Kort: antwoord zo kort" in (
        result.message
    )


def test_read_memory_reads_while_locked_and_reports_lookup_failures_separately(
    store: MemoryStore, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(root / PIETER, "# Pieter de Vries\n- phone: +31687654321\n")

    async def scenario() -> None:
        worker = MemoryWorker(store)
        registry = create_registry(worker)
        read_memory = registry.get("readMemory")
        set_pref = registry.get("setPreference")
        assert read_memory is not None and set_pref is not None
        descriptor = os.open(root / ".lock", os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            locked = await set_pref({"key": "book_speed", "value": "0.9"}, CONTEXT)
            read = await read_memory({"file": PIETER}, CONTEXT)
        finally:
            os.close(descriptor)
        assert locked["status"] == "unavailable"
        assert (read["status"], read["data"]) == (
            "ok",
            {"text": "# Pieter de Vries\n- phone: +31687654321\n"},
        )
        assert (await read_memory({"file": ["people"]}, CONTEXT))["status"] == "invalid_input"

        def broken(*_args: object) -> object:
            raise OSError(errno.EIO, "I/O error")

        working_read = store.read
        monkeypatch.setattr(store, "read", broken)
        failed = await read_memory({"file": PIETER}, CONTEXT)
        assert failed["status"] == "unavailable"
        assert "betekent niet dat het gegeven niet bestaat" in failed["message"]
        assert worker.snapshot()["failures"] == {
            "lookup": "lookup_unavailable",
            "write": "write_unavailable",
        }
        # Session assembly and lookups clear only their own channel.
        assert await worker.session_context() is not None
        assert "lookup" in worker.snapshot()["failures"]
        monkeypatch.setattr(store, "read", working_read)
        monkeypatch.setattr(store, "session_context", broken)
        assert await worker.session_context() is None
        assert (await read_memory({"file": "people/Geraden.md"}, CONTEXT))["status"] == "not_found"
        assert worker.snapshot()["failures"] == {
            "read": "read_unavailable",
            "write": "write_unavailable",
        }
        await worker.close()

    asyncio.run(scenario())
