from __future__ import annotations

import asyncio
from pathlib import Path

from jaapje.transcript import (
    ConversationTranscript,
    TranscriptBrowser,
    TranscriptConfig,
    TranscriptWriter,
)


def test_browser_reads_canonical_text_without_audio_and_preserves_generated_not_heard(
    tmp_path: Path,
) -> None:
    config = TranscriptConfig(tmp_path / "transcripts")
    writer = TranscriptWriter(config)
    conversation = ConversationTranscript(writer)
    assert conversation.session_identity is None
    conversation.start_session()
    identity = conversation.session_identity
    assert identity is not None
    conversation.input("Hoe laat is het?")
    conversation.output("Twaalf uur.")
    conversation.complete_turn()
    conversation.rendered("unknown")
    conversation.end_session()
    assert conversation.session_identity is None
    assert asyncio.run(writer.close())

    browser = TranscriptBrowser(config)
    sessions = browser.sessions()
    assert sessions["unavailable"] is False
    assert [(item["run_id"], item["session_id"]) for item in sessions["items"]] == [identity]
    page = browser.events(*identity)
    assert [item["text"] for item in page["items"] if item["event"] == "text_delta"] == [
        "Hoe laat is het?", "Twaalf uur."
    ]
    generated = next(item for item in page["items"] if item.get("actor") == "agent")
    assert generated["text_source"] == "generated_not_heard"
    assert next(item for item in page["items"] if item["event"] == "render_end")["status"] == "unknown"


def test_browser_rejects_cross_session_cursor_and_reports_disabled(tmp_path: Path) -> None:
    import pytest

    assert TranscriptBrowser(None).sessions()["unavailable"] is True
    config = TranscriptConfig(tmp_path / "transcripts")
    writer = TranscriptWriter(config)
    conversation = ConversationTranscript(writer)
    conversation.start_session()
    first = conversation.session_identity
    assert first is not None
    conversation.input("first")
    conversation.end_session()
    conversation.start_session()
    second = conversation.session_identity
    assert second is not None
    conversation.input("second")
    conversation.end_session()
    assert asyncio.run(writer.close())
    browser = TranscriptBrowser(config)
    page = browser.events(*second, limit=1)
    assert page["next_cursor"] is not None
    with pytest.raises(ValueError):
        browser.events(*first, cursor=page["next_cursor"])
    with pytest.raises(ValueError):
        browser.events("../escape", second[1])
    with pytest.raises(ValueError):
        browser.sessions(cursor="A" * 10000)


def test_session_identity_is_readonly_and_does_not_fabricate_turn() -> None:
    import pytest

    conversation = ConversationTranscript(None)
    assert conversation.session_identity is None
    session_id = conversation.start_session()
    assert conversation.session_identity[1] == session_id
    with pytest.raises(AttributeError):
        conversation.session_identity = ("fake", "fake")
    conversation.end_session()
    assert conversation.session_identity is None


def _canonical_line(sequence: int, *, version: int = 3, text: str = "hello") -> bytes:
    import json

    record = {
        "schema_version": version, "run_id": "historic-run", "session_id": "historic-session",
        "turn_id": "turn", "sequence": sequence, "timestamp_utc": "2026-11-16T10:00:00Z",
        "event": "text_delta", "actor": "agent", "text": text,
        "text_source": "generated_not_heard",
    }
    if version >= 2:
        record["kind"] = "content"
    return json.dumps(record).encode() + b"\n"


def test_browser_bounds_scan_and_paginates_older_events_without_duplication(tmp_path: Path) -> None:
    directory = tmp_path / "transcripts"
    directory.mkdir(mode=0o700)
    segment = directory / f"transcript-{'a' * 32}-00000001.jsonl"
    segment.write_bytes(b"".join(_canonical_line(n, text="x" * 20_000) for n in range(1, 161)))
    segment.chmod(0o600)
    browser = TranscriptBrowser(TranscriptConfig(directory))
    sessions = browser.sessions()
    assert sessions["scanned_bytes"] <= 2 * 1024 * 1024
    assert sessions["next_cursor"] is not None
    assert sessions["coverage"] == "partial"
    newest = browser.events("historic-run", "historic-session", limit=100)
    assert newest["scanned_bytes"] <= 2 * 1024 * 1024
    assert newest["next_cursor"] is not None
    older = browser.events("historic-run", "historic-session",
                           cursor=newest["next_cursor"], limit=100)
    sequences = [item["sequence"] for item in older["items"] + newest["items"]]
    assert sequences == list(range(1, 161))
    assert all(item["text_source"] == "generated_not_heard" for item in newest["items"])


def test_browser_supports_history_and_reports_torn_tail(tmp_path: Path) -> None:
    directory = tmp_path / "transcripts"
    directory.mkdir(mode=0o700)
    segment = directory / f"transcript-{'a' * 32}-00000001.jsonl"
    segment.write_bytes(
        _canonical_line(1, version=1) + _canonical_line(2, version=2) +
        _canonical_line(3, version=3) + b'{"schema_version":3'
    )
    segment.chmod(0o600)
    page = TranscriptBrowser(TranscriptConfig(directory)).events("historic-run", "historic-session")
    assert [item["schema_version"] for item in page["items"]] == [1, 2, 3]
    assert page["skipped_lines"] == 1
    assert page["coverage"] == "partial"


def test_browser_refuses_symlink_and_hardlink_segments_without_text_leak(tmp_path: Path) -> None:
    import os

    directory = tmp_path / "transcripts"
    directory.mkdir(mode=0o700)
    target = tmp_path / "private.jsonl"
    target.write_bytes(_canonical_line(1, text="must not leak"))
    target.chmod(0o600)
    segment = directory / f"transcript-{'a' * 32}-00000001.jsonl"
    segment.symlink_to(target)
    browser = TranscriptBrowser(TranscriptConfig(directory))
    assert browser.sessions()["unavailable"] is True
    segment.unlink()
    os.link(target, segment)
    page = browser.events("historic-run", "historic-session")
    assert page["unavailable"] is True
    assert page["items"] == []


def test_oversized_line_does_not_trap_older_history_pagination(tmp_path: Path) -> None:
    directory = tmp_path / "transcripts"
    directory.mkdir(mode=0o700)
    segment = directory / f"transcript-{'a' * 32}-00000001.jsonl"
    segment.write_bytes(_canonical_line(1) + b"x" * (3 * 1024 * 1024) + b"\n" + _canonical_line(2))
    segment.chmod(0o600)
    browser = TranscriptBrowser(TranscriptConfig(directory))
    first = browser.events("historic-run", "historic-session")
    assert first["next_cursor"] is not None
    older = browser.events("historic-run", "historic-session", cursor=first["next_cursor"])
    assert [item["sequence"] for item in older["items"] + first["items"]] == [1, 2]
    assert older["next_cursor"] is None


def test_segment_scan_cap_returns_continuation_instead_of_hiding_older_history(tmp_path: Path) -> None:
    directory = tmp_path / "transcripts"
    directory.mkdir(mode=0o700)
    for number in range(1, 36):
        segment = directory / f"transcript-{'a' * 32}-{number:08d}.jsonl"
        segment.write_bytes(_canonical_line(number))
        segment.chmod(0o600)
    browser = TranscriptBrowser(TranscriptConfig(directory))
    first = browser.events("historic-run", "historic-session")
    assert first["scanned_segments"] == 32
    assert first["next_cursor"] is not None
    older = browser.events("historic-run", "historic-session", cursor=first["next_cursor"])
    assert len(older["items"]) == 3


def test_directory_discovery_and_body_reads_are_actually_bounded_and_all_history_reachable(
    tmp_path: Path, monkeypatch,
) -> None:
    import os

    directory = tmp_path / "transcripts"
    directory.mkdir(mode=0o700)
    for number in range(1, 81):
        segment = directory / f"transcript-{'a' * 32}-{number:08d}.jsonl"
        segment.write_bytes(_canonical_line(number))
        segment.chmod(0o600)
        (directory / f"unrelated-{number}").write_bytes(b"not transcript history")
    counters = {"entries": 0, "stats": 0, "bytes": 0}
    native_listdir, native_scandir = os.listdir, os.scandir
    native_stat, native_pread = os.stat, os.pread

    def measured_listdir(path):
        names = native_listdir(path)
        counters["entries"] += len(names)
        return names

    class MeasuredScan:
        def __init__(self, path):
            self.scan = native_scandir(path)

        def __iter__(self):
            return self

        def __next__(self):
            entry = next(self.scan)
            counters["entries"] += 1
            return entry

        def close(self):
            self.scan.close()

    def measured_stat(path, *args, **kwargs):
        if isinstance(path, str) and path.startswith("transcript-"):
            counters["stats"] += 1
        return native_stat(path, *args, **kwargs)

    def measured_pread(fd, amount, offset):
        data = native_pread(fd, amount, offset)
        counters["bytes"] += len(data)
        return data

    monkeypatch.setattr(os, "listdir", measured_listdir)
    monkeypatch.setattr(os, "scandir", MeasuredScan)
    monkeypatch.setattr(os, "stat", measured_stat)
    monkeypatch.setattr(os, "pread", measured_pread)
    browser = TranscriptBrowser(TranscriptConfig(directory))
    cursor = None
    sequences = []
    try:
        for _ in range(20):
            counters.update(entries=0, stats=0, bytes=0)
            page = browser.events("historic-run", "historic-session", cursor=cursor)
            assert counters["entries"] <= 32
            assert counters["stats"] <= 32
            assert counters["bytes"] <= 2 * 1024 * 1024
            assert page["unavailable"] is False
            sequences.extend(item["sequence"] for item in page["items"])
            cursor = page["next_cursor"]
            if cursor is None:
                break
        else:
            raise AssertionError("bounded discovery hid history behind endless continuation")
        assert sorted(sequences) == list(range(1, 81))
        assert len(sequences) == len(set(sequences))
    finally:
        browser.close()


def test_scan_cursor_scope_reuse_expiry_and_explicit_close_release_directory_fds(
    tmp_path: Path, monkeypatch,
) -> None:
    import os
    import time

    import pytest

    directory = tmp_path / "transcripts"
    directory.mkdir(mode=0o700)
    for number in range(1, 36):
        segment = directory / f"transcript-{'a' * 32}-{number:08d}.jsonl"
        segment.write_bytes(_canonical_line(number))
        segment.chmod(0o600)
    opened = []
    closed = []
    roots = []
    native_scandir = os.scandir

    class TrackingScan:
        def __init__(self, path):
            self.scan = native_scandir(path)
            self.number = len(opened)
            opened.append(self.number)
            roots.append(path)

        def __iter__(self):
            return self

        def __next__(self):
            return next(self.scan)

        def close(self):
            self.scan.close()
            closed.append(self.number)

    monkeypatch.setattr(os, "scandir", TrackingScan)
    browser = TranscriptBrowser(TranscriptConfig(directory))
    first = browser.events("historic-run", "historic-session")
    cursor = first["next_cursor"]
    assert cursor is not None
    with pytest.raises(ValueError):
        browser.events("historic-run", "other-session", cursor=cursor)
    with pytest.raises(ValueError):
        browser.sessions(cursor=cursor)
    rest = browser.events("historic-run", "historic-session", cursor=cursor)
    assert len(rest["items"]) == 3
    assert browser.events(
        "historic-run", "historic-session", cursor=cursor,
    )["coverage"] == "cursor_expired"
    assert len(closed) == 1
    for _ in range(12):
        assert browser.sessions(limit=1)["next_cursor"] is not None
        assert len(opened) - len(closed) <= 8
    browser.close()
    browser.close()
    assert sorted(opened) == sorted(closed)
    assert browser.sessions()["unavailable"] is True
    for fd in set(roots):
        with pytest.raises(OSError):
            os.fstat(fd)

    monkeypatch.setattr(TranscriptBrowser, "_CURSOR_TTL_SECONDS", 0.03)
    expiring = TranscriptBrowser(TranscriptConfig(directory))
    issued = expiring.sessions(limit=1)["next_cursor"]
    assert issued is not None
    deadline = time.monotonic() + 1
    while len(opened) != len(closed) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert sorted(opened) == sorted(closed)
    assert expiring.sessions(cursor=issued)["coverage"] == "cursor_expired"
    expiring.close()


def test_current_writer_segment_hint_exposes_live_text_before_directory_discovery(
    tmp_path: Path,
) -> None:
    import time

    config = TranscriptConfig(tmp_path / "transcripts")
    writer = TranscriptWriter(config)
    conversation = ConversationTranscript(writer)
    conversation.start_session()
    identity = conversation.session_identity
    assert identity is not None
    conversation.input("live newest text")
    deadline = time.monotonic() + 3
    while writer.snapshot()["written"] < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert writer.current_segment is not None
    browser = TranscriptBrowser(config, current_segment=lambda: writer.current_segment)
    try:
        page = browser.events(*identity, limit=1)
        assert page["items"][0]["text"] == "live newest text"
        assert page["navigation"] == "continuation"
        assert page["order"] == "segment_discovery; chronological_within_segment"
    finally:
        browser.close()
        assert asyncio.run(writer.close())
