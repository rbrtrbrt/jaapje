"""Per-file readiness, seek priority and terminal failures of progressive books."""

import asyncio
import threading
from pathlib import Path

import pytest

from providers.passend_lezen.module import book_validation
from providers.passend_lezen.module.book_validation import AudioValidation
from providers.passend_lezen.module.contracts import PLError
from providers.passend_lezen.module.source_models import SourceError


def book(directory: Path, *, checked: frozenset[str] = frozenset()) -> AudioValidation:
    # The inventory is deliberately not in playback order. The second use of a.mp3
    # needs more decoded time than its first clip; extra.mp3 is never played.
    ends = {"extra.mp3": 0.0, "d.mp3": 1.0, "c.mp3": 1.0, "b.mp3": 1.0, "a.mp3": 3.001}
    for name in ends:
        (directory / name).write_bytes(b"audio")
    return AudioValidation(
        ends,
        [(1.0, "a.mp3"), (2.0, "b.mp3"), (3.0, "c.mp3"), (4.0, "a.mp3"), (5.0, "d.mp3")],
        checked=checked,
    )


async def test_requested_clip_then_live_seeks_then_remaining_files_once(tmp_path, monkeypatch):
    gate = book(tmp_path)
    loop = asyncio.get_running_loop()
    started = asyncio.Queue()
    calls = []
    progress = []
    release = {name: threading.Event() for name in ("a.mp3", "d.mp3", "c.mp3")}

    def decode(path, *, cancel):
        calls.append(path.name)
        if path.name in release:
            loop.call_soon_threadsafe(started.put_nowait, path.name)
            assert release[path.name].wait(2)
        return 3.0

    monkeypatch.setattr(book_validation, "validate_mp3", decode)
    await gate.check_first(tmp_path, 1.0)
    await gate.check_first(tmp_path, 1.5)
    assert calls == ["b.mp3"]
    finish = asyncio.create_task(gate.finish(tmp_path, lambda n, total: progress.append((n, total))))
    try:
        assert await asyncio.wait_for(started.get(), 1) == "a.mp3"
        await asyncio.wait_for(gate.wait_for("b.mp3"), 1)
        stale = asyncio.create_task(gate.wait_for("extra.mp3"))
        seek = asyncio.create_task(gate.wait_for("d.mp3"))
        duplicate = asyncio.create_task(gate.wait_for("d.mp3"))
        await asyncio.sleep(0)
        stale.cancel()
        duplicate.cancel()
        for task in (stale, duplicate):
            with pytest.raises(asyncio.CancelledError):
                await task
        release["a.mp3"].set()
        assert await asyncio.wait_for(started.get(), 1) == "d.mp3"
        assert not seek.done()
        release["d.mp3"].set()
        assert await asyncio.wait_for(started.get(), 1) == "c.mp3"
        await asyncio.wait_for(seek, 1)
        assert not finish.done()
    finally:
        for event in release.values():
            event.set()
        await asyncio.wait_for(finish, 1)
    assert calls == ["b.mp3", "a.mp3", "d.mp3", "c.mp3", "extra.mp3"]
    assert progress == [(i, 5) for i in range(1, 6)]


async def test_extraction_decodes_count_toward_progress_and_are_not_repeated(tmp_path, monkeypatch):
    gate = book(tmp_path, checked=frozenset({"a.mp3", "c.mp3"}))
    calls = []
    progress = []

    def decode(path, *, cancel):
        calls.append(path.name)
        return 3.0

    monkeypatch.setattr(book_validation, "validate_mp3", decode)
    await gate.check_first(tmp_path, 3.5)
    await asyncio.wait_for(gate.wait_for("a.mp3"), 1)
    await gate.finish(tmp_path, lambda n, total: progress.append((n, total)))
    assert calls == ["b.mp3", "d.mp3", "extra.mp3"]
    assert progress == [(2, 5), (3, 5), (4, 5), (5, 5)]


async def test_first_file_must_cover_even_its_later_clips(tmp_path, monkeypatch):
    gate = book(tmp_path)
    monkeypatch.setattr(book_validation, "validate_mp3", lambda path, *, cancel: 2.999)
    with pytest.raises(PLError) as error:
        await gate.check_first(tmp_path, 0.0)
    assert error.value.reason == "invalid_artifact"
    with pytest.raises(PLError) as waiting:
        await asyncio.wait_for(gate.wait_for("a.mp3"), 1)
    assert waiting.value.reason == "invalid_artifact"


@pytest.mark.parametrize("reason, expected", [
    ("decoder_unavailable", "decoder_unavailable"),
    ("decoder_timeout", "decoder_timeout"),
    ("invalid_audio", "invalid_artifact"),
])
async def test_late_failure_closes_all_gates_without_leaking_details(tmp_path, monkeypatch, reason, expected):
    gate = book(tmp_path)
    progress = []

    def decode(path, *, cancel):
        if path.name == "c.mp3":
            raise SourceError(f"private decoder output: {path}", reason=reason)
        return 3.0

    monkeypatch.setattr(book_validation, "validate_mp3", decode)
    await gate.check_first(tmp_path, 0)
    blocked = [asyncio.create_task(gate.wait_for(name)) for name in ("c.mp3", "d.mp3")]
    await asyncio.sleep(0)
    with pytest.raises(PLError) as failure:
        await gate.finish(tmp_path, lambda n, total: progress.append(n))
    assert progress == [1]
    assert failure.value.code == "source_error"
    assert failure.value.reason == expected
    assert "private decoder output" not in str(failure.value.envelope())
    assert str(tmp_path) not in str(failure.value.envelope())
    for waiter in [*blocked, gate.wait_for("a.mp3")]:
        with pytest.raises(PLError) as waiting:
            await asyncio.wait_for(waiter, 1)
        assert waiting.value.envelope() == failure.value.envelope()


async def test_library_checks_unreferenced_audio_before_success(tmp_path, monkeypatch):
    gate = book(tmp_path)
    calls = []
    progress = []

    def decode(path, *, cancel):
        calls.append(path.name)
        if path.name == "extra.mp3":
            raise SourceError("broken", reason="invalid_audio")
        return 3.0

    monkeypatch.setattr(book_validation, "validate_mp3", decode)
    with pytest.raises(PLError) as failure:
        await gate.finish(tmp_path, lambda n, total: progress.append(n))
    assert failure.value.reason == "invalid_artifact"
    assert calls == ["a.mp3", "b.mp3", "c.mp3", "d.mp3", "extra.mp3"]
    assert progress == [0, 1, 2, 3, 4]


async def test_cancel_reaps_worker_and_releases_waiters_even_on_second_cancel(tmp_path, monkeypatch):
    gate = book(tmp_path)
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    stopping = asyncio.Event()
    release = threading.Event()
    stopped = threading.Event()
    progress = []

    def decode(path, *, cancel):
        loop.call_soon_threadsafe(started.set)
        assert cancel.wait(2)
        loop.call_soon_threadsafe(stopping.set)
        assert release.wait(2)
        stopped.set()
        raise SourceError("cancelled")

    monkeypatch.setattr(book_validation, "validate_mp3", decode)
    finish = asyncio.create_task(gate.finish(tmp_path, lambda n, total: progress.append(n)))
    await asyncio.wait_for(started.wait(), 1)
    seek = asyncio.create_task(gate.wait_for("c.mp3"))
    try:
        finish.cancel()
        await asyncio.wait_for(stopping.wait(), 1)
        finish.cancel()
        await asyncio.sleep(0)
        assert not finish.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(finish, 1)
    assert stopped.is_set()
    assert progress == [0]
    with pytest.raises(PLError) as error:
        await asyncio.wait_for(seek, 1)
    assert error.value.reason == "cancelled"


async def test_cancel_during_progress_never_strands_a_seek(tmp_path, monkeypatch):
    gate = book(tmp_path)
    monkeypatch.setattr(book_validation, "validate_mp3", lambda path, *, cancel: 3.0)
    seek = asyncio.create_task(gate.wait_for("d.mp3"))
    await asyncio.sleep(0)

    def progress(done, total):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await gate.finish(tmp_path, progress)
    with pytest.raises(PLError) as error:
        await asyncio.wait_for(seek, 1)
    assert error.value.reason == "cancelled"


@pytest.mark.parametrize("when", ["before", "during", "after", "directory", "completion"])
async def test_replaced_audio_is_not_granted_or_published(tmp_path, monkeypatch, when):
    directory = tmp_path / "staged"
    directory.mkdir()
    gate = book(directory)
    progress = []

    def replace(name):
        replacement = tmp_path / "replacement"
        replacement.write_bytes(b"other")
        replacement.replace(directory / name)

    def decode(path, *, cancel):
        if when == "during" and path.name == "b.mp3":
            replace("b.mp3")
        if when == "completion" and path.name == "extra.mp3":
            replace("a.mp3")
        return 3.0

    monkeypatch.setattr(book_validation, "validate_mp3", decode)
    await gate.check_first(directory, 0)
    if when == "directory":
        original = directory.rename(tmp_path / "original")
        directory.symlink_to(original, target_is_directory=True)
    if when == "before":
        replace("b.mp3")
    if when == "after":
        replace("a.mp3")
    with pytest.raises(PLError) as failure:
        if when in {"after", "directory"}:
            await gate.wait_for("a.mp3")
        else:
            await gate.finish(directory, lambda n, total: progress.append(n))
    assert failure.value.reason == "invalid_artifact"
