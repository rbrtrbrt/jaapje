from __future__ import annotations

import asyncio
import os
import struct
import wave
from pathlib import Path

from jaapje.conversation_archive import ArchiveConfig, ConversationArchive


def test_opt_in_survives_restart_and_stereo_audio_keeps_timeline(tmp_path: Path) -> None:
    config = ArchiveConfig(tmp_path / "recordings")
    archive = ConversationArchive(config)
    assert archive.wait_ready()
    assert archive.snapshot()["enabled"] is False
    assert archive.begin("idle", started_at_ns=0, timestamp_utc="2026-11-16T10:00:00Z") is None
    result = archive.set_enabled(True, str(archive.snapshot()["revision"]))
    assert result["status"] == "ok"
    assert asyncio.run(archive.close())

    archive = ConversationArchive(config)
    assert archive.wait_ready()
    assert archive.snapshot()["enabled"] is True
    recording_id = archive.begin(
        "activation-1", started_at_ns=1_000_000_000, timestamp_utc="2026-11-16T10:00:00Z"
    )
    assert recording_id is not None
    archive.capture_output(struct.pack("<hh", 21, 22), 1_000_125_000)
    archive.capture_input(struct.pack("<hh", 11, 12), 1_000_000_000)
    archive.finish(recording_id)
    assert asyncio.run(archive.close())
    archive = ConversationArchive(config)
    assert archive.wait_ready()
    asset = archive.open_audio(recording_id)
    assert asset is not None
    with os.fdopen(asset.fd, "rb") as stream, wave.open(stream) as audio:
        assert audio.getnchannels() == 2
        assert audio.getframerate() == 16000
        assert audio.getsampwidth() == 2
        assert audio.readframes(4) == struct.pack("<hhhhhhhh", 11, 0, 12, 0, 0, 21, 0, 22)
    detail = archive.recording(recording_id)
    assert detail is not None
    assert detail["outcome"] == "completed"
    assert detail["has_audio"] is True
    assert asyncio.run(archive.close())


def test_disable_fences_capture_and_stale_revision_cannot_enable(tmp_path: Path) -> None:
    archive = ConversationArchive(ArchiveConfig(tmp_path / "recordings"))
    assert archive.wait_ready()
    old_revision = str(archive.snapshot()["revision"])
    assert archive.set_enabled(True, old_revision)["status"] == "ok"
    recording_id = archive.begin(
        "activation", started_at_ns=0, timestamp_utc="2026-11-16T10:00:00Z"
    )
    assert recording_id is not None
    archive.capture_input(struct.pack("<h", 10), 0)
    assert archive.set_enabled(False, str(archive.snapshot()["revision"]))["status"] == "ok"
    archive.capture_input(struct.pack("<h", 99), 62_500)
    assert archive.set_enabled(True, old_revision)["status"] == "conflict"
    assert asyncio.run(archive.close())
    reopened = ConversationArchive(ArchiveConfig(tmp_path / "recordings"))
    assert reopened.wait_ready()
    assert reopened.snapshot()["enabled"] is False
    asset = reopened.open_audio(recording_id)
    assert asset is not None
    with os.fdopen(asset.fd, "rb") as stream, wave.open(stream) as audio:
        assert audio.readframes(2) == struct.pack("<hh", 10, 0)
    assert reopened.recording(recording_id)["outcome"] == "disabled"
    assert asyncio.run(reopened.close())


def test_missing_mount_and_unsafe_state_fail_closed_without_fallback(tmp_path: Path) -> None:
    directory = tmp_path / "missing-mount" / "recordings"
    archive = ConversationArchive(ArchiveConfig(directory, mount_point=directory.parent))
    assert not archive.wait_ready()
    assert archive.snapshot()["state"] == "failed"
    assert not directory.exists()
    assert asyncio.run(archive.close()) is False

    directory = tmp_path / "recordings"
    archive = ConversationArchive(ArchiveConfig(directory))
    assert archive.wait_ready()
    assert asyncio.run(archive.close())
    (directory / "archive-state.json").write_text('{"enabled":true}')
    archive = ConversationArchive(ArchiveConfig(directory))
    assert not archive.wait_ready()
    assert archive.snapshot()["enabled"] is False
    assert archive.snapshot()["failure_reason"] == "unsafe_state"
    assert asyncio.run(archive.close()) is False


def test_audio_reader_rejects_symlinks_hardlinks_and_bad_ids(tmp_path: Path) -> None:
    import pytest

    archive = ConversationArchive(ArchiveConfig(tmp_path / "recordings"))
    assert archive.wait_ready()
    assert archive.set_enabled(True, str(archive.snapshot()["revision"]))["status"] == "ok"
    recording_id = archive.begin("a", started_at_ns=0, timestamp_utc="2026-11-16T10:00:00Z")
    assert recording_id is not None
    archive.capture_input(b"\x01\x00", 0)
    archive.finish(recording_id)
    assert asyncio.run(archive.close())
    archive = ConversationArchive(ArchiveConfig(tmp_path / "recordings"))
    assert archive.wait_ready()
    asset = archive.open_audio(recording_id)
    assert asset is not None
    os.close(asset.fd)
    audio_path = tmp_path / "recordings" / f"recording-{recording_id}.wav"
    os.link(audio_path, tmp_path / "linked.wav")
    assert archive.open_audio(recording_id) is None
    assert archive.recording(recording_id)["has_audio"] is False
    assert archive.recording(recording_id)["audio_unavailable_reason"] == "unsafe_audio"
    (tmp_path / "linked.wav").unlink()
    audio_path.unlink()
    audio_path.symlink_to(tmp_path / "unrelated.wav")
    assert archive.open_audio(recording_id) is None
    with pytest.raises(ValueError):
        archive.open_audio("../unrelated")
    assert asyncio.run(archive.close())


def test_invalid_pcm_and_duration_limits_are_honest_without_stopping_producers(tmp_path: Path) -> None:
    archive = ConversationArchive(ArchiveConfig(tmp_path / "recordings", max_session_seconds=1))
    assert archive.wait_ready()
    assert archive.set_enabled(True, str(archive.snapshot()["revision"]))["status"] == "ok"
    recording_id = archive.begin("a", started_at_ns=0, timestamp_utc="2026-11-16T10:00:00Z")
    assert recording_id is not None
    archive.capture_input(b"\x01\x00", 0)
    archive.capture_input(b"odd", 0)
    archive.capture_output(b"\x02\x00", 1_000_000_000)
    archive.capture_input(b"\x03\x00", 2_000_000_000)
    archive.finish(recording_id)
    assert asyncio.run(archive.close())
    reopened = ConversationArchive(ArchiveConfig(tmp_path / "recordings", max_session_seconds=1))
    assert reopened.wait_ready()
    detail = reopened.recording(recording_id)
    assert detail is not None
    assert detail["complete"] is False
    assert detail["outcome"] == "limited"
    assert detail["dropped_chunks"] == 2
    assert set(detail["gap_reasons"]) == {"invalid_pcm", "duration_limit"}
    assert asyncio.run(reopened.close())


def test_bounded_queue_marks_gaps_and_producers_do_no_filesystem_io(tmp_path: Path, monkeypatch) -> None:
    import threading

    archive = ConversationArchive(ArchiveConfig(tmp_path / "recordings", queue_capacity=1))
    assert archive.wait_ready()
    assert archive.set_enabled(True, str(archive.snapshot()["revision"]))["status"] == "ok"
    blocked = threading.Event()
    release = threading.Event()
    original = os.pwrite
    main_thread = threading.get_ident()

    def stalled_write(fd, data, offset):
        assert threading.get_ident() != main_thread
        if offset >= 44:
            blocked.set()
            assert release.wait(3)
        return original(fd, data, offset)

    monkeypatch.setattr(os, "pwrite", stalled_write)
    recording_id = archive.begin("a", started_at_ns=0, timestamp_utc="2026-11-16T10:00:00Z")
    assert recording_id is not None
    archive.capture_input(b"\x01\x00", 0)
    assert blocked.wait(3)
    archive.capture_input(b"\x02\x00", 62_500)
    archive.capture_input(b"\x03\x00", 125_000)
    archive.finish(recording_id)
    assert archive.snapshot()["dropped_chunks"] == 1
    release.set()
    assert asyncio.run(archive.close())
    reopened = ConversationArchive(ArchiveConfig(tmp_path / "recordings"))
    assert reopened.wait_ready()
    detail = reopened.recording(recording_id)
    assert detail is not None
    assert detail["complete"] is False
    assert detail["gap_reasons"] == ["queue_full"]
    assert asyncio.run(reopened.close())


def test_crash_recovery_keeps_interrupted_audio_and_never_claims_complete(tmp_path: Path) -> None:
    import subprocess
    import sys

    directory = tmp_path / "recordings"
    program = """
import os, sys, time
from pathlib import Path
from jaapje.conversation_archive import ArchiveConfig, ConversationArchive
archive = ConversationArchive(ArchiveConfig(Path(sys.argv[1])))
assert archive.wait_ready()
assert archive.set_enabled(True, str(archive.snapshot()['revision']))['status'] == 'ok'
rid = archive.begin('a', started_at_ns=0, timestamp_utc='2026-11-16T10:00:00Z')
archive.capture_input(b'\\x01\\x00', 0)
deadline = time.monotonic() + 3
while not list(Path(sys.argv[1]).glob('*.wav')) or next(Path(sys.argv[1]).glob('*.wav')).stat().st_size < 48:
    assert time.monotonic() < deadline
    time.sleep(0.001)
print(rid, flush=True)
os._exit(0)
"""
    result = subprocess.run([sys.executable, "-c", program, str(directory)],
                            check=True, capture_output=True, text=True, timeout=5)
    recording_id = result.stdout.strip()
    archive = ConversationArchive(ArchiveConfig(directory))
    assert archive.wait_ready()
    detail = archive.recording(recording_id)
    assert detail is not None
    assert detail["outcome"] == "interrupted"
    assert detail["complete"] is False
    assert detail["has_audio"] is True
    asset = archive.open_audio(recording_id)
    assert asset is not None
    with os.fdopen(asset.fd, "rb") as stream, wave.open(stream) as audio:
        assert audio.readframes(1) == b"\x01\x00\x00\x00"
    assert asyncio.run(archive.close())


def test_retention_preserves_active_and_unrelated_files(tmp_path: Path) -> None:
    directory = tmp_path / "recordings"
    config = ArchiveConfig(directory, max_total_bytes=14_000)
    archive = ConversationArchive(config)
    assert archive.wait_ready()
    unrelated = directory / "family.wav"
    unrelated.write_bytes(b"not owned")
    assert archive.set_enabled(True, str(archive.snapshot()["revision"]))["status"] == "ok"
    first = archive.begin("first", started_at_ns=0, timestamp_utc="2026-11-16T10:00:00Z")
    assert first is not None
    archive.capture_input(bytes(4000), 0)
    archive.finish(first)
    assert asyncio.run(archive.close())
    archive = ConversationArchive(config)
    assert archive.wait_ready()
    second = archive.begin("second", started_at_ns=0, timestamp_utc="2026-11-16T10:01:00Z")
    assert second is not None
    archive.capture_input(bytes(4000), 0)
    archive.finish(second)
    assert asyncio.run(archive.close())
    archive = ConversationArchive(config)
    assert archive.wait_ready()
    assert archive.recording(first) is None
    assert archive.recording(second)["has_audio"] is True
    assert unrelated.read_bytes() == b"not owned"
    assert asyncio.run(archive.close())


def test_failed_durable_disable_exposes_partial_failure_and_keeps_capture_fenced(tmp_path: Path, monkeypatch) -> None:
    archive = ConversationArchive(ArchiveConfig(tmp_path / "recordings"))
    assert archive.wait_ready()
    assert archive.set_enabled(True, str(archive.snapshot()["revision"]))["status"] == "ok"

    def fail_replace(*args, **kwargs):
        raise OSError("private path must not escape")

    monkeypatch.setattr(os, "replace", fail_replace)
    result = archive.set_enabled(False, str(archive.snapshot()["revision"]))
    assert result["status"] == "partial_failure"
    assert result["enabled"] is False
    assert result["persisted_enabled"] is True
    assert result["state"] == "failed"
    assert "private path" not in str(result)
    assert archive.begin("a", started_at_ns=0, timestamp_utc="2026-11-16T10:00:00Z") is None
    archive.capture_input(b"\x01\x00", 0)
    assert asyncio.run(archive.close()) is False


def test_malformed_owned_metadata_fails_closed(tmp_path: Path) -> None:
    import json

    directory = tmp_path / "recordings"
    archive = ConversationArchive(ArchiveConfig(directory))
    assert archive.wait_ready()
    assert archive.set_enabled(True, str(archive.snapshot()["revision"]))["status"] == "ok"
    recording_id = archive.begin("a", started_at_ns=0, timestamp_utc="2026-11-16T10:00:00Z")
    assert recording_id is not None
    archive.capture_input(b"\x01\x00", 0)
    archive.finish(recording_id)
    assert asyncio.run(archive.close())
    metadata = directory / f"recording-{recording_id}.json"
    value = json.loads(metadata.read_text())
    value["duration_seconds"] = float("nan")
    metadata.write_text(json.dumps(value))
    archive = ConversationArchive(ArchiveConfig(directory))
    assert not archive.wait_ready()
    assert archive.snapshot()["enabled"] is False
    assert archive.snapshot()["failure_reason"] == "unsafe_metadata"
    assert asyncio.run(archive.close()) is False


def test_competing_writer_and_unsafe_root_are_refused(tmp_path: Path) -> None:
    directory = tmp_path / "recordings"
    archive = ConversationArchive(ArchiveConfig(directory))
    assert archive.wait_ready()
    competing = ConversationArchive(ArchiveConfig(directory))
    assert not competing.wait_ready()
    assert competing.snapshot()["enabled"] is False
    assert competing.snapshot()["failure_reason"] == "storage_busy"
    assert asyncio.run(competing.close()) is False
    assert asyncio.run(archive.close())
    directory.chmod(0o755)
    unsafe = ConversationArchive(ArchiveConfig(directory))
    assert not unsafe.wait_ready()
    assert unsafe.snapshot()["failure_reason"] == "unsafe_root"
    assert asyncio.run(unsafe.close()) is False


def test_root_identity_replacement_does_not_redirect_audio_reads(tmp_path: Path) -> None:
    directory = tmp_path / "recordings"
    archive = ConversationArchive(ArchiveConfig(directory))
    assert archive.wait_ready()
    assert archive.set_enabled(True, str(archive.snapshot()["revision"]))["status"] == "ok"
    recording_id = archive.begin("a", started_at_ns=0, timestamp_utc="2026-11-16T10:00:00Z")
    assert recording_id is not None
    archive.capture_input(b"\x01\x00", 0)
    archive.finish(recording_id)
    assert asyncio.run(archive.close())
    archive = ConversationArchive(ArchiveConfig(directory))
    assert archive.wait_ready()
    directory.rename(tmp_path / "moved")
    directory.mkdir(mode=0o700)
    assert archive.open_audio(recording_id) is None
    assert archive.list_recordings()["unavailable"] is True
    assert asyncio.run(archive.close())


def test_callback_jitter_keeps_contiguous_pcm_without_false_gaps(tmp_path: Path) -> None:
    archive = ConversationArchive(ArchiveConfig(tmp_path / "recordings"))
    assert archive.wait_ready()
    assert archive.set_enabled(True, str(archive.snapshot()["revision"]))["status"] == "ok"
    recording_id = archive.begin("jitter", started_at_ns=0, timestamp_utc="2026-11-16T10:00:00Z")
    assert recording_id is not None
    for value, timestamp in [(1, 0), (2, 45_000_000), (3, 70_000_000), (4, 130_000_000)]:
        archive.capture_input(struct.pack("<h", value) * 640, timestamp)
    archive.finish(recording_id)
    assert asyncio.run(archive.close())
    archive = ConversationArchive(ArchiveConfig(tmp_path / "recordings"))
    assert archive.wait_ready()
    detail = archive.recording(recording_id)
    assert detail["complete"] is True
    assert detail["dropped_chunks"] == 0
    assert detail["timing_adjusted_chunks"] == 3
    assert detail["timing"] == "sample_continuity_with_approximate_callback_anchors"
    asset = archive.open_audio(recording_id)
    assert asset is not None
    with os.fdopen(asset.fd, "rb") as stream, wave.open(stream) as audio:
        assert audio.getnframes() == 2560
        frames = audio.readframes(2560)
        assert frames == b"".join(struct.pack("<hh", value, 0) * 640 for value in [1, 2, 3, 4])
    assert asyncio.run(archive.close())


def test_missing_callback_and_out_of_order_backfill_preserve_positions(tmp_path: Path) -> None:
    archive = ConversationArchive(ArchiveConfig(tmp_path / "recordings"))
    assert archive.wait_ready()
    assert archive.set_enabled(True, str(archive.snapshot()["revision"]))["status"] == "ok"
    recording_id = archive.begin("backfill", started_at_ns=0, timestamp_utc="2026-11-16T10:00:00Z")
    assert recording_id is not None
    archive.capture_input(struct.pack("<h", 3) * 640, 80_000_000)
    archive.capture_output(struct.pack("<h", 9) * 640, 0)
    archive.capture_input(struct.pack("<h", 1) * 640, 0)
    archive.capture_input(struct.pack("<h", 1) * 640, 0)
    archive.capture_input(struct.pack("<h", 4) * 640, 120_000_000)
    archive.capture_input(struct.pack("<h", 6) * 640, 200_000_000)
    archive.finish(recording_id)
    assert asyncio.run(archive.close())
    archive = ConversationArchive(ArchiveConfig(tmp_path / "recordings"))
    assert archive.wait_ready()
    detail = archive.recording(recording_id)
    assert detail["complete"] is False
    assert detail["duplicate_chunks"] == 1
    assert detail["input_missing_frames"] == 640
    asset = archive.open_audio(recording_id)
    assert asset is not None
    with os.fdopen(asset.fd, "rb") as stream, wave.open(stream) as audio:
        assert audio.getnframes() == 3840
        assert audio.readframes(3840) == b"".join(
            struct.pack("<hh", left, right) * 640
            for left, right in [(1, 9), (0, 0), (3, 0), (4, 0), (0, 0), (6, 0)]
        )
    assert asyncio.run(archive.close())


def test_rejected_tail_still_occupies_timeline_silence(tmp_path: Path, monkeypatch) -> None:
    import threading

    archive = ConversationArchive(ArchiveConfig(tmp_path / "recordings", queue_capacity=1))
    assert archive.wait_ready()
    assert archive.set_enabled(True, str(archive.snapshot()["revision"]))["status"] == "ok"
    blocked, release = threading.Event(), threading.Event()
    original = os.pwrite

    def stall(fd, data, offset):
        if offset >= 44:
            blocked.set()
            assert release.wait(3)
        return original(fd, data, offset)

    monkeypatch.setattr(os, "pwrite", stall)
    recording_id = archive.begin("a", started_at_ns=0, timestamp_utc="2026-11-16T10:00:00Z")
    assert recording_id is not None
    archive.capture_input(b"\x01\x00", 0)
    assert blocked.wait(3)
    archive.capture_input(b"\x02\x00", 62_500)
    archive.capture_input(b"\x03\x00", 125_000)
    archive.finish(recording_id)
    release.set()
    assert asyncio.run(archive.close())
    archive = ConversationArchive(ArchiveConfig(tmp_path / "recordings"))
    assert archive.wait_ready()
    asset = archive.open_audio(recording_id)
    assert asset is not None
    with os.fdopen(asset.fd, "rb") as stream, wave.open(stream) as audio:
        assert audio.getnframes() == 3
        assert audio.readframes(3) == struct.pack("<hhhhhh", 1, 0, 2, 0, 0, 0)
    assert archive.recording(recording_id)["dropped_chunks"] == 1
    assert asyncio.run(archive.close())


def test_disable_fence_survives_an_already_running_enable_write(tmp_path: Path, monkeypatch) -> None:
    import threading

    archive = ConversationArchive(ArchiveConfig(tmp_path / "recordings"))
    assert archive.wait_ready()
    revision = str(archive.snapshot()["revision"])
    entered, release = threading.Event(), threading.Event()
    original = os.replace

    def stalled_replace(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        return original(*args, **kwargs)

    monkeypatch.setattr(os, "replace", stalled_replace)
    enabled = []
    thread = threading.Thread(target=lambda: enabled.append(archive.set_enabled(True, revision)))
    thread.start()
    assert entered.wait(3)
    disabled = archive.set_enabled(False, revision)
    assert disabled["status"] == "unavailable"
    assert disabled["enabled"] is False
    release.set()
    thread.join(3)
    assert not thread.is_alive()
    snapshot = archive.snapshot()
    assert snapshot["enabled"] is False
    assert snapshot["persisted_enabled"] is True
    assert snapshot["failure_reason"] == "off_not_durable"
    assert archive.begin("a", started_at_ns=0, timestamp_utc="2026-11-16T10:00:00Z") is None
    assert archive.set_enabled(False, str(snapshot["revision"]))["status"] == "ok"
    assert archive.snapshot()["persisted_enabled"] is False
    assert asyncio.run(archive.close())


def test_duplicate_setting_keys_are_not_guessed_enabled(tmp_path: Path) -> None:
    directory = tmp_path / "recordings"
    archive = ConversationArchive(ArchiveConfig(directory))
    assert archive.wait_ready()
    revision = str(archive.snapshot()["revision"])
    assert asyncio.run(archive.close())
    (directory / "archive-state.json").write_text(
        '{"version":1,"revision":"' + revision + '","enabled":false,"enabled":true}'
    )
    archive = ConversationArchive(ArchiveConfig(directory))
    assert not archive.wait_ready()
    assert archive.snapshot()["enabled"] is False
    assert archive.snapshot()["failure_reason"] == "unsafe_state"
    assert asyncio.run(archive.close()) is False


def test_jittered_preroll_arriving_after_live_pcm_preserves_every_sample(tmp_path: Path, monkeypatch) -> None:
    import threading

    archive = ConversationArchive(ArchiveConfig(tmp_path / "recordings"))
    assert archive.wait_ready()
    assert archive.set_enabled(True, str(archive.snapshot()["revision"]))["status"] == "ok"
    recording_id = archive.begin("ordered", started_at_ns=0, timestamp_utc="2026-11-16T10:00:00Z")
    assert recording_id is not None
    live_written = threading.Event()
    original = os.pwrite

    def observe_write(fd, data, offset):
        count = original(fd, data, offset)
        if offset == 44 + 1120 * 4:
            live_written.set()
        return count

    monkeypatch.setattr(os, "pwrite", observe_write)
    archive.capture_input(struct.pack("<h", 3) * 640, 70_000_000)
    assert live_written.wait(3)
    archive.capture_output(struct.pack("<h", 9) * 640, 70_000_000)
    archive.capture_input(struct.pack("<h", 1) * 640, 0)
    archive.capture_input(struct.pack("<h", 2) * 640, 45_000_000)
    archive.finish(recording_id)
    assert asyncio.run(archive.close())
    archive = ConversationArchive(ArchiveConfig(tmp_path / "recordings"))
    assert archive.wait_ready()
    detail = archive.recording(recording_id)
    assert detail is not None
    assert detail["complete"] is True
    assert detail["dropped_chunks"] == 0
    asset = archive.open_audio(recording_id)
    assert asset is not None
    with os.fdopen(asset.fd, "rb") as stream, wave.open(stream) as audio:
        assert audio.getnframes() == 1920
        samples = struct.unpack("<" + "h" * 3840, audio.readframes(1920))
        assert samples[0::2] == (1,) * 640 + (2,) * 640 + (3,) * 640
        assert samples[1::2] == (0,) * 1120 + (9,) * 640 + (0,) * 160
    assert asyncio.run(archive.close())


def test_binding_after_initial_metadata_is_durable_before_crash(tmp_path: Path) -> None:
    import subprocess
    import sys

    program = """
import os, sys, time
from pathlib import Path
from jaapje.conversation_archive import ArchiveConfig, ConversationArchive
archive = ConversationArchive(ArchiveConfig(Path(sys.argv[1])))
assert archive.wait_ready()
assert archive.set_enabled(True, str(archive.snapshot()['revision']))['status'] == 'ok'
rid = archive.begin('binding', started_at_ns=0, timestamp_utc='2026-11-16T10:00:00Z')
archive.capture_input(b'\\x01\\x00', 0)
deadline = time.monotonic() + 3
while archive.recording(rid) is None:
    assert time.monotonic() < deadline
    time.sleep(0.001)
archive.bind_transcript(rid, 'a' * 32, 'b' * 32)
while archive.recording(rid)['transcript_session_id'] != 'b' * 32:
    assert time.monotonic() < deadline, 'binding was not persisted while active'
    time.sleep(0.001)
print(rid, flush=True)
os._exit(0)
"""
    result = subprocess.run([sys.executable, "-c", program, str(tmp_path / "recordings")],
                            check=True, capture_output=True, text=True, timeout=5)
    archive = ConversationArchive(ArchiveConfig(tmp_path / "recordings"))
    assert archive.wait_ready()
    detail = archive.recording(result.stdout.strip())
    assert detail is not None
    assert detail["outcome"] == "interrupted"
    assert detail["transcript_run_id"] == "a" * 32
    assert detail["transcript_session_id"] == "b" * 32
    assert asyncio.run(archive.close())


def test_binding_after_durable_off_updates_only_the_exact_finalized_recording(tmp_path: Path) -> None:
    import time

    archive = ConversationArchive(ArchiveConfig(tmp_path / "recordings"))
    assert archive.wait_ready()
    try:
        assert archive.set_enabled(True, str(archive.snapshot()["revision"]))["status"] == "ok"
        unrelated = archive.begin(
            "other", started_at_ns=0, timestamp_utc="2026-11-16T09:00:00Z"
        )
        assert unrelated is not None
        archive.capture_input(b"\x07\x00", 0)
        archive.finish(unrelated)
        deadline = time.monotonic() + 3
        while archive.snapshot()["active_recording"] is not None:
            assert time.monotonic() < deadline
            time.sleep(0.001)
        recording_id = archive.begin("late", started_at_ns=0, timestamp_utc="2026-11-16T10:00:00Z")
        assert recording_id is not None
        archive.capture_input(b"\x01\x00", 0)
        assert archive.set_enabled(False, str(archive.snapshot()["revision"]))["status"] == "ok"
        deadline = time.monotonic() + 3
        while archive.snapshot()["active_recording"] is not None:
            assert time.monotonic() < deadline
            time.sleep(0.001)
        archive.bind_transcript(recording_id, "c" * 32, "d" * 32)
        while True:
            # Async atomic replacement may make the safe inode-checked reader
            # temporarily unavailable; only the published identity is success.
            detail = archive.recording(recording_id)
            if detail is not None and detail["transcript_session_id"] == "d" * 32:
                break
            assert time.monotonic() < deadline, "late binding was not persisted"
            time.sleep(0.001)
        assert archive.snapshot()["enabled"] is False
        assert archive.snapshot()["active_recording"] is None
        archive.capture_input(b"\x63\x00", 62_500)
        assert archive.begin("forbidden", started_at_ns=0, timestamp_utc="2026-11-16T10:01:00Z") is None
    finally:
        assert asyncio.run(archive.close())
    archive = ConversationArchive(ArchiveConfig(tmp_path / "recordings"))
    assert archive.wait_ready()
    try:
        detail = archive.recording(recording_id)
        assert detail["transcript_run_id"] == "c" * 32
        assert detail["transcript_session_id"] == "d" * 32
        assert detail["outcome"] == "disabled"
        asset = archive.open_audio(recording_id)
        assert asset is not None
        with os.fdopen(asset.fd, "rb") as stream, wave.open(stream) as audio:
            assert audio.readframes(2) == b"\x01\x00\x00\x00"
        other = archive.recording(unrelated)
        assert other["transcript_run_id"] is None
        assert other["transcript_session_id"] is None
        asset = archive.open_audio(unrelated)
        assert asset is not None
        with os.fdopen(asset.fd, "rb") as stream, wave.open(stream) as audio:
            assert audio.readframes(2) == b"\x07\x00\x00\x00"
    finally:
        assert asyncio.run(archive.close())


def test_recording_discovery_is_bounded_and_continuation_reaches_every_recording(tmp_path: Path, monkeypatch) -> None:
    import threading
    import time

    directory = tmp_path / "recordings"
    archive = ConversationArchive(ArchiveConfig(directory))
    assert archive.wait_ready()
    assert archive.set_enabled(True, str(archive.snapshot()["revision"]))["status"] == "ok"
    expected = set()
    for number in range(3):
        recording_id = archive.begin(str(number), started_at_ns=0, timestamp_utc="2026-11-16T10:00:00Z")
        assert recording_id is not None
        expected.add(recording_id)
        archive.capture_input(b"\x01\x00", 0)
        archive.finish(recording_id)
        deadline = time.monotonic() + 3
        while archive.snapshot()["active_recording"] is not None:
            assert time.monotonic() < deadline
            time.sleep(0.001)
    for number in range(600):
        (directory / f"unrelated-{number}.txt").write_text("untouched")
    original = os.scandir
    main_thread = threading.get_ident()
    scanned = []

    class CountedDirectory:
        def __init__(self, entries):
            self.entries = entries

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.entries.close()

        def __iter__(self):
            return self

        def __next__(self):
            entry = next(self.entries)
            if threading.get_ident() == main_thread:
                scanned.append(entry.name)
            return entry

    monkeypatch.setattr(os, "scandir", lambda *args, **kwargs: CountedDirectory(original(*args, **kwargs)))
    found = set()
    cursor = None
    for _ in range(10):
        scanned.clear()
        page = archive.list_recordings(cursor=cursor, limit=1)
        assert page["unavailable"] is False
        assert len(scanned) <= 256, "a bounded page must not enumerate the whole directory"
        for item in page["items"]:
            assert item["id"] not in found
            found.add(item["id"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    else:
        raise AssertionError("recording pagination did not terminate")
    assert found == expected
    assert (directory / "unrelated-0.txt").read_text() == "untouched"
    assert asyncio.run(archive.close())


def test_disabled_archive_periodically_prunes_expired_recordings_without_new_audio(tmp_path: Path, monkeypatch) -> None:
    import time
    from types import SimpleNamespace

    from jaapje import conversation_archive as archive_module

    directory = tmp_path / "recordings"
    archive = ConversationArchive(ArchiveConfig(directory, retention_days=1))
    assert archive.wait_ready()
    assert archive.set_enabled(True, str(archive.snapshot()["revision"]))["status"] == "ok"
    recording_id = archive.begin("expiring", started_at_ns=0, timestamp_utc="2026-11-16T10:00:00Z")
    assert recording_id is not None
    archive.capture_input(b"\x01\x00", 0)
    assert archive.set_enabled(False, str(archive.snapshot()["revision"]))["status"] == "ok"
    assert asyncio.run(archive.close())
    unrelated = directory / "family.wav"
    unrelated.write_bytes(b"not owned")
    wall = [time.time()]
    clock = SimpleNamespace(time=lambda: wall[0], monotonic=time.monotonic)
    monkeypatch.setattr(archive_module, "time", clock)
    monkeypatch.setattr(archive_module, "_MAINTENANCE_SECONDS", 0.01, raising=False)
    archive = ConversationArchive(ArchiveConfig(directory, retention_days=1))
    assert archive.wait_ready()
    assert archive.snapshot()["enabled"] is False
    assert archive.recording(recording_id) is not None
    wall[0] += 2 * 86400
    deadline = time.monotonic() + 3
    while archive.recording(recording_id) is not None:
        assert time.monotonic() < deadline, "disabled worker never maintained retention"
        time.sleep(0.001)
    assert archive.snapshot()["enabled"] is False
    assert archive.snapshot()["active_recording"] is None
    assert not (directory / f"recording-{recording_id}.wav").exists()
    assert unrelated.read_bytes() == b"not owned"
    assert asyncio.run(archive.close())


def test_hardware_loss_marking_is_nonblocking_scoped_and_fixed_category(tmp_path: Path) -> None:
    archive = ConversationArchive(ArchiveConfig(tmp_path / "recordings"))
    assert archive.wait_ready()
    archive.mark_incomplete("input_overflow")
    assert archive.set_enabled(True, str(archive.snapshot()["revision"]))["status"] == "ok"
    recording_id = archive.begin("loss", started_at_ns=0, timestamp_utc="2026-11-16T10:00:00Z")
    assert recording_id is not None
    archive.capture_input(b"\x01\x00", 0)
    archive.mark_incomplete("input_overflow")
    archive.mark_incomplete("output_underflow")
    archive.mark_incomplete("private exception contents must never persist")
    archive.finish(recording_id)
    assert asyncio.run(archive.close())
    archive = ConversationArchive(ArchiveConfig(tmp_path / "recordings"))
    assert archive.wait_ready()
    detail = archive.recording(recording_id)
    assert detail is not None
    assert detail["complete"] is False
    assert set(detail["gap_reasons"]) == {"input_overflow", "output_underflow"}
    assert detail["hardware_loss_events"] == 2
    assert "private exception" not in str(detail)
    assert asyncio.run(archive.close())


def test_discovery_cursor_is_consumed_and_abandoned_reader_closes_with_archive(tmp_path: Path, monkeypatch) -> None:
    import time

    import pytest

    archive = ConversationArchive(ArchiveConfig(tmp_path / "recordings"))
    assert archive.wait_ready()
    assert archive.set_enabled(True, str(archive.snapshot()["revision"]))["status"] == "ok"
    recording_id = archive.begin("cursor", started_at_ns=0, timestamp_utc="2026-11-16T10:00:00Z")
    assert recording_id is not None
    archive.capture_input(b"\x01\x00", 0)
    archive.finish(recording_id)
    deadline = time.monotonic() + 3
    while archive.snapshot()["active_recording"] is not None:
        assert time.monotonic() < deadline
        time.sleep(0.001)
    original = os.scandir
    closed = []

    class TrackedDirectory:
        def __init__(self, entries):
            self.entries = entries

        def __enter__(self):
            return self

        def __exit__(self, *args):
            closed.append(True)
            self.entries.close()

        def __iter__(self):
            return self

        def __next__(self):
            return next(self.entries)

    monkeypatch.setattr(os, "scandir", lambda *args, **kwargs: TrackedDirectory(original(*args, **kwargs)))
    first = archive.list_recordings(limit=1)
    cursor = first["next_cursor"]
    assert cursor is not None
    archive.list_recordings(cursor=cursor, limit=1)
    with pytest.raises(ValueError):
        archive.list_recordings(cursor=cursor, limit=1)
    abandoned = archive.list_recordings(limit=1)
    assert abandoned["next_cursor"] is not None
    before = len(closed)
    assert asyncio.run(archive.close())
    assert len(closed) == before + 1
