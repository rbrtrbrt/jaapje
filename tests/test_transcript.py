from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import stat
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from jaapje import __main__ as entry
from jaapje import agent as agent_module
from jaapje.config import ConfigurationError
from jaapje.gemini_events import FunctionCallRequest, ToolCall
from jaapje.tools import ToolRegistry
from jaapje.transcript import (
    ConversationTranscript,
    TranscriptConfig,
    TranscriptWriter,
    read_transcripts,
)


def wait_for_state(writer: TranscriptWriter, *states: str) -> None:
    deadline = time.monotonic() + 2
    while writer.snapshot()["state"] not in states:
        assert time.monotonic() < deadline, writer.snapshot()
        time.sleep(0.001)


def close(writer: TranscriptWriter, timeout: float = 2) -> bool:
    return asyncio.run(writer.close(timeout))


def records(directory: Path) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    for path in sorted([*directory.glob("transcript-*.jsonl"), *directory.glob("diagnostic-*")]):
        result.extend(json.loads(line) for line in path.read_text().splitlines())
    return result


def segment_name(number: int, profile: str = "opt_in") -> str:
    prefix = "transcript" if profile == "opt_in" else "diagnostic"
    return f"{prefix}-{'a' * 32}-{number:08d}.jsonl"


def mount_of(path: Path) -> Path:
    """The real filesystem boundary holding ``path`` (``/`` at the top)."""
    path = path.resolve()
    while path != path.parent and path.parent.stat().st_dev == path.stat().st_dev:
        path = path.parent
    return path


# Records exactly as the #34 (schema v1) writer produced them.
V1_SEGMENT = "\n".join(
    json.dumps(record)
    for record in [
        {
            "schema_version": 1,
            "run_id": "r1",
            "session_id": "s1",
            "turn_id": None,
            "sequence": 1,
            "timestamp_utc": "2026-10-17T08:00:00.000+00:00",
            "event": "session_start",
            "actor": None,
        },
        {
            "schema_version": 1,
            "run_id": "r1",
            "session_id": "s1",
            "turn_id": "t1",
            "sequence": 2,
            "timestamp_utc": "2026-10-17T08:00:01.000+00:00",
            "event": "text_delta",
            "actor": "user",
            "text": "Hoe laat is het?",
            "text_source": "input_transcription",
        },
        {
            "schema_version": 1,
            "run_id": "r1",
            "session_id": "s1",
            "turn_id": "t1",
            "sequence": 3,
            "timestamp_utc": "2026-10-17T08:00:02.000+00:00",
            "event": "text_delta",
            "actor": "agent",
            "text": "Twaalf uur.",
            "text_source": "generated_not_heard",
        },
        {
            "schema_version": 1,
            "run_id": "r1",
            "session_id": "s1",
            "turn_id": "t1",
            "sequence": 4,
            "timestamp_utc": "2026-10-17T08:00:03.000+00:00",
            "event": "turn_end",
            "actor": "agent",
            "status": "completed",
            "text_source": "generated_not_heard",
        },
        {
            "schema_version": 1,
            "run_id": "r1",
            "session_id": "s1",
            "turn_id": "t1",
            "sequence": 5,
            "timestamp_utc": "2026-10-17T08:00:04.000+00:00",
            "event": "session_end",
            "actor": None,
        },
    ]
)


def test_conversation_orders_deltas_and_completed_terminal(tmp_path: Path) -> None:
    writer = TranscriptWriter(TranscriptConfig(tmp_path / "logs"))
    conversation = ConversationTranscript(writer)
    session = conversation.start_session()
    conversation.input("Hello ")
    conversation.input("there")
    conversation.output("Good ")
    conversation.output("morning")
    conversation.complete_turn()
    conversation.complete_turn()
    conversation.end_session()
    assert close(writer)
    events = records(tmp_path / "logs")
    assert [event["event"] for event in events] == [
        "session_start",
        "text_delta",
        "text_delta",
        "text_delta",
        "text_delta",
        "turn_end",
        "session_end",
    ]
    assert [event["sequence"] for event in events] == list(range(1, 8))
    assert {event["session_id"] for event in events} == {session}
    assert len({event["run_id"] for event in events}) == 1
    assert len({event["turn_id"] for event in events[1:6]}) == 1
    assert events[1]["turn_id"] is not None
    assert [event["text"] for event in events[1:5]] == ["Hello ", "there", "Good ", "morning"]
    assert [event["actor"] for event in events[1:5]] == ["user", "user", "agent", "agent"]
    assert events[5]["status"] == "completed"
    assert all(event["text_source"] == "generated_not_heard" for event in events[3:5])
    assert all(event["schema_version"] == 3 for event in events)
    assert [event["kind"] for event in events] == ["lifecycle"] + ["content"] * 4 + [
        "lifecycle"
    ] * 2
    # Lifecycle records never carry an actor.
    assert [events[index]["actor"] for index in (0, 5, 6)] == [None, None, None]
    assert all(
        datetime.fromisoformat(str(event["timestamp_utc"])).utcoffset().total_seconds() == 0
        for event in events
    )
    assert all("final_text" not in event for event in events)


def test_interrupted_turn_is_terminal_without_manufacturing_turn(tmp_path: Path) -> None:
    writer = TranscriptWriter(TranscriptConfig(tmp_path))
    conversation = ConversationTranscript(writer)
    conversation.start_session()
    conversation.input("question")
    conversation.output("partial")
    conversation.interrupt()
    conversation.interrupt()
    conversation.output("late discarded transcription")
    conversation.complete_turn()
    conversation.complete_turn()
    conversation.input("next question")
    conversation.output("answer")
    conversation.complete_turn()
    conversation.end_session()
    assert close(writer)
    events = records(tmp_path)
    terminals = [event for event in events if event["event"] == "turn_end"]
    assert [event["status"] for event in terminals] == ["interrupted", "completed"]
    assert terminals[0]["turn_id"] != terminals[1]["turn_id"]
    assert not any(event.get("text") == "late discarded transcription" for event in events)
    assert len({event["turn_id"] for event in events if event["turn_id"]}) == 2


def test_next_turn_completes_when_interruption_has_no_trailing_completion(tmp_path: Path) -> None:
    writer = TranscriptWriter(TranscriptConfig(tmp_path))
    conversation = ConversationTranscript(writer)
    conversation.start_session()
    conversation.output("old answer")
    conversation.interrupt()
    conversation.input("new overlapping input")
    conversation.output("new answer")
    conversation.complete_turn()
    conversation.end_session()
    assert close(writer)
    events = records(tmp_path)
    new_input = next(event for event in events if event.get("text") == "new overlapping input")
    new_output = next(event for event in events if event.get("text") == "new answer")
    assert new_input["turn_id"] == new_output["turn_id"]
    terminals = [event for event in events if event["event"] == "turn_end"]
    assert [event["status"] for event in terminals] == ["interrupted", "completed"]
    assert terminals[1]["turn_id"] == new_output["turn_id"]
    assert terminals[1]["sequence"] > new_output["sequence"]


def test_reconnect_finishes_unfinished_turn_and_uses_unique_identity(tmp_path: Path) -> None:
    writer = TranscriptWriter(TranscriptConfig(tmp_path))
    conversation = ConversationTranscript(writer)
    first = conversation.start_session()
    conversation.input("question")
    conversation.output("partial answer")
    second = conversation.start_session()
    conversation.output("another answer")
    conversation.end_session()
    conversation.end_session()
    assert close(writer)
    events = records(tmp_path)
    assert first != second
    assert len({event["run_id"] for event in events}) == 1
    assert [event["status"] for event in events if event["event"] == "turn_end"] == [
        "unfinished",
        "unfinished",
    ]
    assert [event["session_id"] for event in events if event["event"] == "session_start"] == [
        first,
        second,
    ]
    first_end = next(index for index, event in enumerate(events) if event["event"] == "session_end")
    assert events[first_end + 1]["event"] == "session_start"
    assert events[first_end + 1]["turn_id"] is None
    assert [event["sequence"] for event in events] == list(range(1, len(events) + 1))


def test_disabled_conversation_and_empty_events_have_no_side_effects() -> None:
    conversation = ConversationTranscript(None)
    conversation.input("before session")
    conversation.output("before session")
    conversation.complete_turn()
    conversation.interrupt()
    first = conversation.start_session()
    conversation.input("")
    conversation.output("")
    conversation.end_session()
    assert conversation.start_session() != first
    conversation.end_session()


def test_tool_call_origin_freezes_input_time_without_persistence() -> None:
    spoken = datetime(2026, 10, 19, 21, 59, 58, tzinfo=UTC)
    later = datetime(2026, 10, 19, 22, 0, 5, tzinfo=UTC)
    now = [spoken]
    conversation = ConversationTranscript(None, clock=lambda: now[0])
    with pytest.raises(RuntimeError):
        conversation.tool_call_origin()
    session = conversation.start_session()
    conversation.input("Notitie voor morgen")
    now[0] = later
    conversation.output("Genoteerd")
    origin = conversation.tool_call_origin()
    assert (origin.session_id, origin.input_at) == (session, spoken)
    assert conversation.tool_call_origin() == origin
    conversation.complete_turn()
    # Without input transcription, a tool call opens its own turn at dispatch.
    unprompted = conversation.tool_call_origin()
    assert unprompted.turn_id != origin.turn_id
    assert (unprompted.run_id, unprompted.input_at) == (origin.run_id, later)


def test_tool_call_origin_uses_user_input_time_when_late_output_opened_the_turn() -> None:
    idle = datetime(2026, 10, 19, 21, 0, 0, tzinfo=UTC)
    spoken = datetime(2026, 10, 19, 22, 0, 30, tzinfo=UTC)
    now = [idle]
    conversation = ConversationTranscript(None, clock=lambda: now[0])
    conversation.start_session()
    conversation.input("Hallo")
    conversation.complete_turn()
    # A late generated delta opens the next turn long before the user speaks.
    conversation.output("nagekomen tekst")
    now[0] = spoken
    conversation.input("Notitie voor morgen")
    assert conversation.tool_call_origin().input_at == spoken


def test_private_modes_and_nested_directory_creation(tmp_path: Path) -> None:
    directory = tmp_path / "new" / "logs"
    writer = TranscriptWriter(TranscriptConfig(directory))
    assert writer.submit({"text": "private"})
    assert close(writer)
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    paths = list(directory.iterdir())
    assert len(paths) == 1
    assert stat.S_IMODE(paths[0].stat().st_mode) == 0o600
    assert records(directory) == [{"text": "private"}]


def test_existing_modes_are_secured(tmp_path: Path) -> None:
    directory = tmp_path / "logs"
    directory.mkdir(mode=0o755)
    old = directory / segment_name(1)
    old.write_text("{}\n")
    old.chmod(0o644)
    writer = TranscriptWriter(TranscriptConfig(directory))
    assert close(writer)
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(old.stat().st_mode) == 0o600


@pytest.mark.parametrize("ancestor", [False, True])
def test_symlink_directory_is_rejected(tmp_path: Path, ancestor: bool) -> None:
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    writer = TranscriptWriter(TranscriptConfig(link / "logs" if ancestor else link))
    assert not close(writer)
    assert writer.snapshot()["state"] == "failed"
    assert list(target.iterdir()) == []


@pytest.mark.parametrize("kind", ["symlink", "fifo", "directory", "hardlink"])
def test_unsafe_matching_segments_fail_closed(tmp_path: Path, kind: str) -> None:
    directory = tmp_path / "logs"
    directory.mkdir()
    outside = tmp_path / "outside"
    outside.write_text("keep private")
    target = directory / segment_name(1)
    if kind == "symlink":
        target.symlink_to(outside)
    elif kind == "fifo":
        os.mkfifo(target)
    elif kind == "directory":
        target.mkdir()
    else:
        os.link(outside, target)
    writer = TranscriptWriter(TranscriptConfig(directory))
    assert not close(writer)
    assert writer.snapshot()["failure_reason"] == "storage_failed"
    assert outside.read_text() == "keep private"
    assert not writer.submit({"text": "must not persist"})


def test_foreign_owned_directory_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "logs"
    directory.mkdir()
    actual_uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: actual_uid + 1)
    writer = TranscriptWriter(TranscriptConfig(directory))
    assert not close(writer)
    assert writer.snapshot()["state"] == "failed"


@pytest.mark.parametrize("profile", ["opt_in", "diagnostic"])
def test_rotation_retention_and_total_cap_only_touch_matching_names(
    tmp_path: Path, profile: str
) -> None:
    old = tmp_path / segment_name(1, profile)
    old.write_text("old\n")
    yesterday = time.time() - 3 * 86400
    os.utime(old, (yesterday, yesterday))
    # The other profile's segments in the same directory are never pruned.
    foreign = tmp_path / segment_name(1, "diagnostic" if profile == "opt_in" else "opt_in")
    foreign.write_text("other profile\n" * 20)
    os.utime(foreign, (yesterday, yesterday))
    unrelated = tmp_path / "notes.jsonl"
    unrelated.write_text("not ours")
    unrelated_link = tmp_path / "unrelated-link.jsonl"
    unrelated_link.symlink_to(unrelated)
    base = (
        TranscriptConfig(tmp_path)
        if profile == "opt_in"
        else TranscriptConfig.diagnostic(tmp_path, mount_of(tmp_path))
    )
    writer = TranscriptWriter(
        dataclasses.replace(base, max_segment_bytes=70, max_total_bytes=110, retention_days=1)
    )
    for index in range(12):
        assert writer.submit({"index": index, "text": "x" * 15})
    assert close(writer)
    segments = list(tmp_path.glob(segment_name(0, profile).split("-")[0] + "-*.jsonl"))
    assert not old.exists()
    assert all(path.stat().st_size <= 70 for path in segments)
    assert sum(path.stat().st_size for path in segments) <= 110
    assert writer.snapshot()["written"] == 12
    assert writer.snapshot()["pruned_segments"] > 0
    assert unrelated.read_text() == "not ours"
    assert unrelated_link.is_symlink()
    assert foreign.read_text() == "other profile\n" * 20
    assert json.loads(sorted(segments)[-1].read_text().splitlines()[-1])["index"] == 11


def test_total_cap_can_prune_current_segment(tmp_path: Path) -> None:
    writer = TranscriptWriter(
        TranscriptConfig(tmp_path, max_segment_bytes=1000, max_total_bytes=55)
    )
    for index in range(5):
        assert writer.submit({"index": index, "text": "x" * 10})
    assert close(writer)
    assert sum(path.stat().st_size for path in tmp_path.iterdir()) <= 55
    assert records(tmp_path) == [{"index": 4, "text": "x" * 10}]
    assert writer.snapshot()["pruned_segments"] == 4


def test_record_cap_invalid_input_and_serialization_are_observable(tmp_path: Path) -> None:
    writer = TranscriptWriter(TranscriptConfig(tmp_path, max_segment_bytes=80))
    assert not writer.submit({"text": "x" * 1000})
    assert not writer.submit({"text": "😀" * 30})
    assert not writer.submit({"value": object()})
    assert not writer.submit({"value": float("nan")})
    assert writer.submit({"text": "okay"})
    assert close(writer)
    snapshot = writer.snapshot()
    assert snapshot["oversized_records"] == 2
    assert snapshot["invalid_records"] == 2
    assert snapshot["rejected"] == 4
    assert snapshot["record_limit_bytes"] == 80
    assert records(tmp_path) == [{"text": "okay"}]


def test_blocked_sink_full_queue_and_close_remain_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = threading.Event()
    release = threading.Event()
    actual_write = os.write

    def blocked_write(descriptor: int, data: bytes) -> int:
        entered.set()
        assert release.wait(3)
        return actual_write(descriptor, data)

    monkeypatch.setattr(os, "write", blocked_write)
    writer = TranscriptWriter(TranscriptConfig(tmp_path, queue_capacity=1))
    try:
        assert writer.submit({"index": 1})
        assert entered.wait(2)
        assert writer.submit({"index": 2})
        started = time.monotonic()
        assert not writer.submit({"index": 3})
        assert time.monotonic() - started < 0.1
        assert not close(writer, 0.02)
        assert time.monotonic() - started < 0.3
        assert writer._thread.daemon
        snapshot = writer.snapshot()
        assert snapshot["queue_full"] == 1
        assert snapshot["queue_depth"] == 1
        assert snapshot["close_timeouts"] == 1
        assert snapshot["failure_reason"] == "close_timeout"
        assert not writer.submit({"index": 4})
    finally:
        release.set()
        assert close(writer)
    assert close(writer, 0)
    assert records(tmp_path) == [{"index": 1}, {"index": 2}]


def test_failing_sink_drops_pending_records_and_sanitizes_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = threading.Event()
    release = threading.Event()

    def failing_write(_descriptor: int, _data: bytes) -> int:
        entered.set()
        assert release.wait(3)
        raise OSError("secret credentials and transcript text")

    monkeypatch.setattr(os, "write", failing_write)
    writer = TranscriptWriter(TranscriptConfig(tmp_path))
    assert writer.submit({"text": "secret transcript"})
    assert entered.wait(2)
    assert writer.submit({"text": "also secret"})
    release.set()
    assert not close(writer)
    assert not close(writer, 0)
    snapshot = writer.snapshot()
    assert snapshot["write_errors"] == 1
    assert snapshot["dropped"] == 2
    assert snapshot["queue_depth"] == 0
    assert snapshot["failure_reason"] == "storage_failed"
    assert "secret" not in json.dumps(snapshot)
    assert str(tmp_path) not in json.dumps(snapshot)
    assert not writer.submit({"text": "rejected"})


def test_partial_writes_preserve_jsonl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    actual_write = os.write

    def partial_write(descriptor: int, data: bytes) -> int:
        return actual_write(descriptor, data[:3])

    monkeypatch.setattr(os, "write", partial_write)
    writer = TranscriptWriter(TranscriptConfig(tmp_path))
    assert writer.submit({"text": "één\nline"})
    assert close(writer)
    assert records(tmp_path) == [{"text": "één\nline"}]


def test_close_failure_is_visible(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    writer = TranscriptWriter(TranscriptConfig(tmp_path))
    assert writer.submit({"text": "written"})
    wait_for_state(writer, "ready")
    deadline = time.monotonic() + 2
    while writer.snapshot()["written"] != 1:
        assert time.monotonic() < deadline
        time.sleep(0.001)
    actual_close = os.close
    file_descriptor = writer._file_fd

    def failing_close(descriptor: int) -> None:
        actual_close(descriptor)
        if descriptor == file_descriptor:
            raise OSError("secret close failure")

    monkeypatch.setattr(os, "close", failing_close)
    assert not close(writer)
    assert writer.snapshot()["close_errors"] == 1
    assert writer.snapshot()["failure_reason"] == "close_failed"
    assert "secret" not in json.dumps(writer.snapshot())


@pytest.mark.parametrize(
    "field", ["max_segment_bytes", "retention_days", "max_total_bytes", "queue_capacity"]
)
def test_config_rejects_unbounded_limits(tmp_path: Path, field: str) -> None:
    with pytest.raises(ValueError, match="positive"):
        TranscriptConfig(tmp_path, **{field: 0})


def test_directory_descriptor_survives_path_replacement(tmp_path: Path) -> None:
    directory = tmp_path / "logs"
    writer = TranscriptWriter(TranscriptConfig(directory))
    wait_for_state(writer, "ready")
    moved = tmp_path / "moved"
    directory.rename(moved)
    outside = tmp_path / "outside"
    outside.mkdir()
    directory.symlink_to(outside, target_is_directory=True)
    assert writer.submit({"text": "pinned directory"})
    assert close(writer)
    assert records(moved) == [{"text": "pinned directory"}]
    assert list(outside.iterdir()) == []


def test_segment_symlink_swap_during_setup_is_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "logs"
    directory.mkdir()
    segment = directory / segment_name(1)
    segment.write_text("{}\n")
    outside = tmp_path / "outside"
    outside.write_text("private target")
    outside.chmod(0o644)
    actual_open = os.open

    def swapping_open(
        path: str, flags: int, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> int:
        if path == segment.name:
            segment.unlink()
            segment.symlink_to(outside)
        return actual_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", swapping_open)
    writer = TranscriptWriter(TranscriptConfig(directory))
    assert not close(writer)
    assert outside.read_text() == "private target"
    assert stat.S_IMODE(outside.stat().st_mode) == 0o644


def test_blocked_setup_is_asynchronous_and_close_does_not_need_queue_room(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = threading.Event()
    release = threading.Event()
    actual_open = os.open

    def blocked_open(path: str, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        entered.set()
        assert release.wait(3)
        return actual_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", blocked_open)
    started = time.monotonic()
    writer = TranscriptWriter(TranscriptConfig(tmp_path / "logs", queue_capacity=1))
    try:
        assert time.monotonic() - started < 0.2
        assert entered.wait(2)
        assert writer.submit({"index": 1})
        assert not writer.submit({"index": 2})
        assert not close(writer, 0.02)
        assert time.monotonic() - started < 0.4
    finally:
        release.set()
        assert close(writer)
    assert records(tmp_path / "logs") == [{"index": 1}]


def test_thread_start_failure_is_isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable_thread(_thread: threading.Thread) -> None:
        raise RuntimeError("cannot start thread")

    monkeypatch.setattr(threading.Thread, "start", unavailable_thread)
    writer = TranscriptWriter(TranscriptConfig(tmp_path / "logs"))
    assert not writer.submit({"text": "not accepted"})
    assert not close(writer)
    assert writer.snapshot()["state"] == "failed"
    assert writer.snapshot()["write_errors"] == 1
    assert not (tmp_path / "logs").exists()


def test_conversation_snapshot_reports_disabled_without_writer() -> None:
    # No writer (--no-transcripts or the default) also means no learning input.
    assert ConversationTranscript(None).snapshot() == {"enabled": False, "learning": False}


def test_conversation_snapshot_exposes_writer_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable_thread(_thread: threading.Thread) -> None:
        raise RuntimeError("cannot start thread")

    monkeypatch.setattr(threading.Thread, "start", unavailable_thread)
    writer = TranscriptWriter(TranscriptConfig(tmp_path / "logs"))
    conversation = ConversationTranscript(writer)
    assert conversation.snapshot() == writer.snapshot()
    assert conversation.snapshot()["state"] == "failed"
    assert conversation.snapshot()["write_errors"] == 1
    assert not close(writer)


def test_tool_events_are_agent_actions_linked_to_their_turn(tmp_path: Path) -> None:
    writer = TranscriptWriter(TranscriptConfig(tmp_path))
    conversation = ConversationTranscript(writer)
    session = conversation.start_session()
    conversation.input("Onthoud dat ik van thee houd")
    origin = conversation.tool_call_origin()
    # Generated arguments that imitate provenance stay data, never the user's words.
    arguments: dict[str, object] = {"text": "houdt van thee", "actor": "user"}
    conversation.tool_call(origin, "call-1", "addNote", arguments)
    conversation.tool_result(origin, "call-1", "addNote", "Opgeslagen", "ok")
    conversation.tool_call(origin, None, "missing", {})
    conversation.tool_result(origin, None, "missing", "Onbekende functie: missing", "unknown_tool")
    conversation.output("Genoteerd")
    conversation.complete_turn()
    conversation.end_session()
    assert close(writer)
    log = read_transcripts(tmp_path, profile="opt_in")
    assert log.skipped_lines == 0
    user = next(event for event in log.events if event.actor == "user")
    tools = [event for event in log.events if event.event.startswith("tool_")]
    assert [(event.event, event.call_id, event.outcome) for event in tools] == [
        ("tool_call", "call-1", None),
        ("tool_result", "call-1", "ok"),
        ("tool_call", None, None),
        ("tool_result", None, "unknown_tool"),
    ]
    assert all(event.actor == "agent" and event.kind == "content" for event in tools)
    assert {(event.session_id, event.turn_id, event.caused_by_turn_id) for event in tools} == {
        (session, user.turn_id, user.turn_id)
    }
    assert tools[0].arguments == arguments
    assert tools[1].result == "Opgeslagen"
    assert [event.event for event in log.events][-3:] == ["text_delta", "turn_end", "session_end"]
    assert [event.sequence for event in log.events] == list(range(1, len(log.events) + 1))


def test_cancelled_tool_call_is_recorded_before_the_session_ends(tmp_path: Path) -> None:
    writer = TranscriptWriter(TranscriptConfig(tmp_path))
    conversation = ConversationTranscript(writer)
    started = asyncio.Event()
    other_requests: list[bool] = []

    async def stuck(_args: dict[str, Any], _context: object) -> str:
        started.set()
        await asyncio.Event().wait()
        return "never"

    registry = ToolRegistry()
    registry.register("stuck", stuck)
    agent: Any = SimpleNamespace(
        transcript=conversation,
        registry=registry,
        tool_call_count=0,
        say=lambda _text: None,
        cancelled_tool_calls=set(),
        conversation_active=False,
        activation=None,
        record_other_request=lambda: other_requests.append(True),
    )

    async def run() -> None:
        conversation.start_session()
        conversation.input("Doe iets")
        call = ToolCall((FunctionCallRequest("stuck", {}, "call-9"),))
        task = asyncio.create_task(agent_module._handle_tool_calls(None, call, agent))
        async with asyncio.timeout(2):
            while not started.is_set():
                if task.done():
                    await task
                await asyncio.sleep(0)
        # Session teardown cancels the receiver before ending the ledger session.
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        conversation.end_session()
        assert await writer.close()

    asyncio.run(run())
    events = [event.event for event in read_transcripts(tmp_path, profile="opt_in").events]
    assert events == [
        "session_start",
        "text_delta",
        "tool_call",
        "tool_result",
        "turn_end",
        "session_end",
    ]
    result = read_transcripts(tmp_path, profile="opt_in").events[3]
    assert (result.outcome, result.result, result.call_id) == ("cancelled", None, "call-9")


def test_reader_normalizes_v1_records_and_counts_unreadable_lines(tmp_path: Path) -> None:
    writer = TranscriptWriter(TranscriptConfig(tmp_path))
    conversation = ConversationTranscript(writer)
    conversation.start_session()
    conversation.input("Nieuwe vraag")
    conversation.end_session()
    assert close(writer)
    user_tool_call = {
        "schema_version": 2,
        "run_id": "r1",
        "session_id": "s1",
        "turn_id": "t1",
        "sequence": 6,
        "timestamp_utc": "2026-10-17T08:00:05.000+00:00",
        "event": "tool_call",
        "kind": "content",
        "actor": "user",
        "call_id": "c1",
        "name": "addNote",
        "arguments": {},
        "caused_by_turn_id": "t1",
    }
    (tmp_path / segment_name(1)).write_text(
        V1_SEGMENT
        + "\n"
        + json.dumps({"schema_version": 99, "event": "future"})
        + "\n"
        + json.dumps(user_tool_call)
        + '\n{"schema_version": 1, "run_id": "r1", "seq'
    )
    (tmp_path / "notes.jsonl").write_text(V1_SEGMENT)
    (tmp_path / f"transcript-{'b' * 32}-00000001.jsonl").symlink_to(tmp_path / "notes.jsonl")
    log = read_transcripts(tmp_path, profile="opt_in")
    assert log.skipped_lines == 3
    old = [event for event in log.events if event.schema_version == 1]
    new = [event for event in log.events if event.schema_version == 3]
    # Runs are ordered by their first event; the v1 run is older.
    assert log.events[: len(old)] == tuple(old)
    assert [(event.event, event.kind, event.actor) for event in old] == [
        ("session_start", "lifecycle", None),
        ("text_delta", "content", "user"),
        ("text_delta", "content", "agent"),
        ("turn_end", "lifecycle", None),
        ("session_end", "lifecycle", None),
    ]
    assert old[1].text == "Hoe laat is het?"
    assert old[2].text_source == "generated_not_heard"
    assert old[3].status == "completed"
    assert old[0].timestamp == datetime(2026, 10, 17, 8, 0, tzinfo=UTC)
    assert [event.event for event in new] == [
        "session_start",
        "text_delta",
        "turn_end",
        "session_end",
    ]


def test_reader_window_keeps_whole_turns_and_skips_stale_segments(tmp_path: Path) -> None:
    stale = tmp_path / segment_name(1)
    # Written up to 09:00; its trailing torn line shows whether it was opened.
    stale.write_text(V1_SEGMENT + '\n{"torn')
    long_ago = datetime(2026, 10, 17, 9, 0, tzinfo=UTC).timestamp()
    os.utime(stale, (long_ago, long_ago))
    current = tmp_path / segment_name(2)
    current.write_text(V1_SEGMENT.replace('"r1"', '"r2"') + "\n")
    window = read_transcripts(
        tmp_path,
        profile="opt_in",
        since=datetime(2026, 10, 17, 8, 0, 1, tzinfo=UTC),
        until=datetime(2026, 10, 17, 8, 0, 3, tzinfo=UTC),
    )
    assert window.skipped_lines == 1
    # The turn starts inside the window, so its turn_end at ``until`` stays.
    assert [(event.run_id, event.sequence) for event in window.events] == [
        ("r1", 2),
        ("r1", 3),
        ("r1", 4),
        ("r2", 2),
        ("r2", 3),
        ("r2", 4),
    ]
    later = read_transcripts(
        tmp_path, profile="opt_in", since=datetime(2026, 10, 18, 10, 0, tzinfo=UTC)
    )
    assert later.events == ()
    # Segments last modified over a day before ``since`` are not opened.
    assert later.skipped_lines == 0


def test_diagnostic_profile_writes_on_the_validated_mount(tmp_path: Path) -> None:
    config = TranscriptConfig.diagnostic(tmp_path / "logs", mount_of(tmp_path))
    assert (config.retention_days, config.max_total_bytes) == (365, 5_000_000_000)
    assert config.learning and not TranscriptConfig(tmp_path).learning
    writer = TranscriptWriter(config)
    assert writer.submit({"text": "on the ssd"})
    assert close(writer)
    assert records(tmp_path / "logs") == [{"text": "on the ssd"}]
    snapshot = writer.snapshot()
    assert (snapshot["profile"], snapshot["learning"]) == ("diagnostic", True)


@pytest.mark.parametrize("present", [True, False])
def test_unmounted_ssd_refuses_profile_without_fallback(tmp_path: Path, present: bool) -> None:
    # An unmounted device leaves a plain directory on the SD card (or nothing).
    ssd = tmp_path / "ssd"
    if present:
        ssd.mkdir()
    writer = TranscriptWriter(TranscriptConfig.diagnostic(ssd / "jaapje" / "logs", ssd))
    assert not close(writer)
    snapshot = writer.snapshot()
    assert (snapshot["state"], snapshot["failure_reason"]) == ("failed", "mount_unavailable")
    assert snapshot["learning"] is False
    assert not writer.submit({"text": "must not reach the sd card"})
    assert list(tmp_path.rglob("*")) == ([ssd] if present else [])
    assert str(tmp_path) not in json.dumps(snapshot)


def test_directory_on_another_device_than_the_mount_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    foreign = logs.stat().st_ino
    actual_fstat = os.fstat

    def other_device(descriptor: int) -> os.stat_result:
        info = actual_fstat(descriptor)
        if info.st_ino != foreign:
            return info
        fields = list(info[:10])
        fields[stat.ST_DEV] = info.st_dev + 1
        return os.stat_result(fields)

    monkeypatch.setattr(os, "fstat", other_device)
    writer = TranscriptWriter(TranscriptConfig.diagnostic(logs, mount_of(tmp_path)))
    assert not close(writer)
    assert writer.snapshot()["failure_reason"] == "mount_mismatch"
    assert list(logs.iterdir()) == []


def test_config_requires_directory_inside_its_mount(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="inside its mount point"):
        TranscriptConfig.diagnostic(tmp_path / "logs", tmp_path / "ssd")
    with pytest.raises(ValueError, match="requires a mount point"):
        TranscriptConfig(tmp_path, profile="diagnostic")


def _parse(argv: tuple[str, ...]) -> Any:
    values: dict[str, Any] = {
        "transcript_dir": None,
        "diagnostic_log_dir": None,
        "diagnostic_mount": None,
    }
    for flag, value in zip(argv[::2], argv[1::2], strict=True):
        values[flag.removeprefix("--").replace("-", "_")] = Path(value)
    return SimpleNamespace(**values)


def test_cli_profiles_keep_34_defaults_and_require_a_mount(tmp_path: Path) -> None:
    assert entry.transcript_config(_parse(())) is None
    opt_in = entry.transcript_config(_parse(("--transcript-dir", str(tmp_path))))
    assert opt_in == TranscriptConfig(tmp_path)
    assert (opt_in.retention_days, opt_in.max_total_bytes, opt_in.learning) == (
        30,
        100 * 1024 * 1024,
        False,
    )
    diagnostic = entry.transcript_config(
        _parse(
            ("--diagnostic-log-dir", str(tmp_path / "logs"), "--diagnostic-mount", str(tmp_path))
        )
    )
    assert diagnostic == TranscriptConfig.diagnostic(tmp_path / "logs", tmp_path)
    for argv in (
        ("--diagnostic-log-dir", str(tmp_path)),
        ("--diagnostic-mount", str(tmp_path)),
        ("--diagnostic-log-dir", str(tmp_path), "--diagnostic-mount", str(tmp_path / "ssd")),
    ):
        with pytest.raises(ConfigurationError):
            entry.transcript_config(_parse(argv))


def test_cli_rejects_profile_without_mount_before_hardware(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def no_hardware(_config: object) -> None:
        raise AssertionError("audio initialized")

    monkeypatch.setattr(entry, "AudioHAL", no_hardware)
    monkeypatch.setattr(entry, "load_dotenv", lambda _path: None)
    monkeypatch.setattr(sys, "argv", ["jaapje", "--diagnostic-log-dir", str(tmp_path)])
    with pytest.raises(SystemExit) as exited:
        asyncio.run(entry.main_async())
    assert exited.value.code == 2
    assert list(tmp_path.iterdir()) == []


def test_turn_crossing_the_window_edge_is_whole_or_excluded(tmp_path: Path) -> None:
    base = datetime(2026, 10, 18, 23, 59, 50, tzinfo=UTC)
    now = [base]
    writer = TranscriptWriter(TranscriptConfig(tmp_path))
    conversation = ConversationTranscript(writer, clock=lambda: now[0])

    def at(seconds: int) -> None:
        now[0] = base + timedelta(seconds=seconds)

    conversation.start_session()
    at(5)
    conversation.input("Vlak voor ")
    at(15)
    conversation.input("middernacht")
    at(16)
    conversation.output("Goed")
    conversation.complete_turn()
    at(30)
    conversation.input("Na middernacht")
    conversation.complete_turn()
    conversation.end_session()
    assert close(writer)
    midnight = datetime(2026, 10, 19, tzinfo=UTC)
    before = read_transcripts(tmp_path, profile="opt_in", until=midnight)
    after = read_transcripts(tmp_path, profile="opt_in", since=midnight)
    # Consecutive nightly windows: the straddling turn appears once, complete.
    assert [event.text for event in before.events if event.text] == [
        "Vlak voor ",
        "middernacht",
        "Goed",
    ]
    assert [event.status for event in before.events if event.event == "turn_end"] == ["completed"]
    assert [event.text for event in after.events if event.text] == ["Na middernacht"]
    assert not {event.sequence for event in before.events} & {
        event.sequence for event in after.events
    }


def test_turn_whose_start_is_missing_is_excluded(tmp_path: Path) -> None:
    def record(sequence: int, event: str, turn: str | None, **fields: object) -> str:
        return json.dumps(
            {
                "schema_version": 2,
                "run_id": "r",
                "session_id": "s",
                "turn_id": turn,
                "sequence": sequence,
                "timestamp_utc": f"2026-10-18T08:00:{sequence:02d}.000+00:00",
                "event": event,
                "kind": "content" if event == "text_delta" else "lifecycle",
                **fields,
            }
        )

    user = {"actor": "user", "text_source": "input_transcription"}
    (tmp_path / segment_name(1, "diagnostic")).write_text(
        "\n".join(
            [
                record(1, "session_start", None, actor=None),
                # Sequence 2, this turn's opening words, was lost.
                record(3, "text_delta", "t1", text="rest van de zin", **user),
                record(4, "turn_end", "t1", actor=None, status="completed"),
                record(5, "text_delta", "t2", text="Volledige vraag", **user),
                record(6, "turn_end", "t2", actor=None, status="completed"),
                record(7, "text_delta", "t3", actor=[], text="kapot", text_source="x"),
            ]
        )
        + "\n"
    )
    log = read_transcripts(tmp_path)
    assert [(event.sequence, event.turn_id) for event in log.events] == [
        (1, None),
        (5, "t2"),
        (6, "t2"),
    ]
    # A malformed actor (a JSON list) is skipped, never raised.
    assert log.skipped_lines == 1
    assert log.sequence_gaps == 1
    assert log.damaged_turns == 1

    # Filtering the session start must not hide the lost opening sequence.
    window = read_transcripts(tmp_path, since=datetime(2026, 10, 18, 8, 0, 2, tzinfo=UTC))
    assert [event.sequence for event in window.events] == [5, 6]
    assert window.sequence_gaps == window.damaged_turns == 1


def test_learning_reader_ignores_opt_in_segments_in_the_same_directory(tmp_path: Path) -> None:
    for config in (
        TranscriptConfig(tmp_path),
        TranscriptConfig.diagnostic(tmp_path, mount_of(tmp_path)),
    ):
        writer = TranscriptWriter(config)
        conversation = ConversationTranscript(writer)
        conversation.start_session()
        conversation.input(config.profile)
        conversation.end_session()
        assert close(writer)
    for profile in ("diagnostic", "opt_in"):
        log = read_transcripts(tmp_path, profile=profile)
        assert [event.text for event in log.events if event.text] == [profile]


def test_render_terminal_is_recorded_once_and_only_for_the_finished_turn(tmp_path: Path) -> None:
    writer = TranscriptWriter(TranscriptConfig(tmp_path))
    conversation = ConversationTranscript(writer)
    conversation.rendered("completed")  # no session: nothing to attach to
    conversation.start_session()
    conversation.input("Lees de krant voor")
    conversation.output("Zal ik beginnen met Trouw?")
    conversation.rendered("completed")  # turn still open: playback may continue
    conversation.complete_turn()
    conversation.rendered("completed")
    conversation.rendered("interrupted")  # a later cut cannot rewrite the terminal
    conversation.input("Ja")
    conversation.rendered("completed")  # the new turn is open: no stale drain
    conversation.output("Goed.")
    conversation.complete_turn()
    conversation.end_session()
    conversation.rendered("completed")  # after the session: nothing
    assert close(writer)
    saved = records(tmp_path)
    assert {record["schema_version"] for record in saved} == {3}
    renders = [record for record in saved if record["event"] == "render_end"]
    assert len(renders) == 1
    first_turn = next(record["turn_id"] for record in saved if record["event"] == "text_delta")
    assert renders[0] | {"timestamp_utc": None, "run_id": None, "session_id": None} == {
        "schema_version": 3,
        "run_id": None,
        "session_id": None,
        "turn_id": first_turn,
        "sequence": 5,
        "timestamp_utc": None,
        "event": "render_end",
        "kind": "lifecycle",
        "actor": None,
        "status": "completed",
    }
    log = read_transcripts(tmp_path, profile="opt_in")
    assert log.skipped_lines == 0
    (event,) = (event for event in log.events if event.event == "render_end")
    assert (event.render, event.status, event.actor) == ("completed", None, None)


def test_reader_refuses_render_end_in_older_schemas_and_unknown_render_status(
    tmp_path: Path,
) -> None:
    base = {
        "run_id": "r1",
        "session_id": "s1",
        "turn_id": "t1",
        "sequence": 1,
        "timestamp_utc": "2026-10-17T08:00:00.000+00:00",
        "event": "render_end",
        "kind": "lifecycle",
        "actor": None,
    }
    lines = [
        base | {"schema_version": 3, "status": "interrupted"},
        base | {"schema_version": 2, "status": "completed", "sequence": 2},
        base | {"schema_version": 3, "status": "heard", "sequence": 3},
        base | {"schema_version": 3, "status": "completed", "actor": "agent", "sequence": 4},
    ]
    (tmp_path / segment_name(1, "diagnostic")).write_text(
        "\n".join(json.dumps(line) for line in lines) + "\n"
    )
    log = read_transcripts(tmp_path)
    assert log.skipped_lines == 3
    assert [(event.sequence, event.render) for event in log.events] == [(1, "interrupted")]
