from __future__ import annotations

import asyncio
import json
import os
import stat
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from jaapje.transcript import ConversationTranscript, TranscriptConfig, TranscriptWriter


def wait_for_state(writer: TranscriptWriter, *states: str) -> None:
    deadline = time.monotonic() + 2
    while writer.snapshot()["state"] not in states:
        assert time.monotonic() < deadline, writer.snapshot()
        time.sleep(0.001)


def close(writer: TranscriptWriter, timeout: float = 2) -> bool:
    return asyncio.run(writer.close(timeout))


def records(directory: Path) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    for path in sorted(directory.glob("transcript-*.jsonl")):
        result.extend(json.loads(line) for line in path.read_text().splitlines())
    return result


def segment_name(number: int) -> str:
    return f"transcript-{'a' * 32}-{number:08d}.jsonl"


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
    assert all(event["text_source"] == "generated_not_heard" for event in events[3:6])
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


def test_rotation_retention_and_total_cap_only_touch_matching_names(tmp_path: Path) -> None:
    old = tmp_path / segment_name(1)
    old.write_text("old\n")
    yesterday = time.time() - 3 * 86400
    os.utime(old, (yesterday, yesterday))
    unrelated = tmp_path / "notes.jsonl"
    unrelated.write_text("not ours")
    unrelated_link = tmp_path / "unrelated-link.jsonl"
    unrelated_link.symlink_to(unrelated)
    writer = TranscriptWriter(
        TranscriptConfig(tmp_path, max_segment_bytes=70, max_total_bytes=110, retention_days=1)
    )
    for index in range(12):
        assert writer.submit({"index": index, "text": "x" * 15})
    assert close(writer)
    segments = list(tmp_path.glob("transcript-*.jsonl"))
    assert not old.exists()
    assert all(path.stat().st_size <= 70 for path in segments)
    assert sum(path.stat().st_size for path in segments) <= 110
    assert writer.snapshot()["written"] == 12
    assert writer.snapshot()["pruned_segments"] > 0
    assert records(tmp_path)[-1]["index"] == 11
    assert unrelated.read_text() == "not ours"
    assert unrelated_link.is_symlink()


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
    assert ConversationTranscript(None).snapshot() == {"enabled": False}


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
