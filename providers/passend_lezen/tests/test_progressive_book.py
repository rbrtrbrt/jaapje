"""Book playback and offline publication have different validation boundaries."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import replace
from pathlib import Path

import pytest

from providers.passend_lezen.module.contracts import PLError
from providers.passend_lezen.module.ports import BookPackage, SourceKey
from providers.passend_lezen.tests import test_service
from providers.passend_lezen.tests.test_service import Rig, book_query

rig = test_service.rig


class _Validation:
    """Two independent gates; the validator need not run on the test's event loop."""

    def __init__(self) -> None:
        self.requested = Future[float]()
        self.first = Future[None]()
        self.finishing = Future[None]()
        self.complete = Future[None]()
        self.first_file: str | None = None

    async def check_first(self, directory: Path, seconds: float) -> None:
        self.first_file = "book.mp3" if seconds < 300 else "part2.mp3"
        self.requested.set_result(seconds)
        await asyncio.wrap_future(self.first)

    async def finish(self, directory: Path, progress: Callable[[int, int], None]) -> None:
        self.finishing.set_result(None)
        await asyncio.wrap_future(self.complete)
        progress(2, 2)

    async def wait_for(self, filename: str) -> None:
        await asyncio.wrap_future(self.first if filename == self.first_file else self.complete)


def _damage() -> PLError:
    return PLError("source_error", "Beschadigde boekaudio.", reason="invalid_artifact")


@pytest.fixture
def validation(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> _Validation:
    gate = _Validation()
    book = rig.source.books["b3"].key
    rig.source.loans.add(book)
    download = rig.source.download_book

    async def download_book(book_key: SourceKey, staging: Path) -> BookPackage:
        package = await download(book_key, staging)
        if book_key != book:
            return package
        (staging / "part2.mp3").write_bytes(b"ID3" + bytes(1024))
        return replace(package, files=(*package.files, "part2.mp3"), validation=gate)

    monkeypatch.setattr(rig.source, "download_book", download_book)
    rig.build(inline=0.01)
    return gate


async def _listen(rig: Rig, gate: _Validation) -> dict:
    accepted = await rig.call("pl_listen", {
        "target": book_query("havelaar"), "mode": "play",
        "position": {"kind": "seconds", "value": 325},
    })
    assert accepted["status"] == "accepted", accepted
    assert await asyncio.wait_for(asyncio.wrap_future(gate.requested), 2) == 325
    assert rig.player.starts == []
    return accepted


async def _start(rig: Rig, gate: _Validation) -> dict:
    accepted = await _listen(rig, gate)
    gate.first.set_result(None)
    await asyncio.wait_for(asyncio.wrap_future(gate.finishing), 2)
    assert rig.player.playing and rig.player.media is not None
    assert rig.player.starts == [(rig.player.media.artifact_id, 325)]
    return accepted


async def _assert_still_validating(rig: Rig, accepted: dict) -> None:
    status = await rig.call("pl_status", {"include": ["jobs", "assets"], "job_id": accepted["job_id"]})
    job, = status["jobs"]["items"]
    assert job["state"] == "running"
    assert status["assets"]["items"] == []


async def test_play_starts_at_checked_position_but_offline_copy_waits_for_all_files(
    rig: Rig, validation: _Validation,
):
    accepted = await _start(rig, validation)
    await _assert_still_validating(rig, accepted)
    artifact_id = rig.player.starts[0][0]
    validation.complete.set_result(None)
    result = await rig.settle(accepted)
    assert result["status"] == "ready", result
    assert rig.player.playing and rig.player.starts == [(artifact_id, 325)]
    status = await rig.call("pl_status", {"include": ["assets"]})
    assert [row["artifact_id"] for row in status["assets"]["items"]] == [artifact_id]
    replay = await rig.settle(await rig.call("pl_listen", {
        "target": {"ids": [artifact_id]}, "mode": "play", "access": "local_only",
    }))
    assert replay["status"] == "ready", replay
    assert rig.source.calls.count("download_book") == 1


async def test_damaged_requested_file_never_starts(rig: Rig, validation: _Validation):
    accepted = await _listen(rig, validation)
    validation.first.set_exception(_damage())
    result = await rig.settle(accepted)
    assert result["error"]["reason"] == "invalid_artifact"
    assert rig.player.starts == []
    assert (await rig.call("pl_status", {"include": ["assets"]}))["assets"]["items"] == []


async def test_late_damage_stops_audio_and_marks_book_unavailable(rig: Rig, validation: _Validation):
    accepted = await _start(rig, validation)
    validation.complete.set_exception(_damage())
    result = await rig.settle(accepted)
    assert result["error"]["code"] == "source_error"
    assert result["error"]["reason"] == "invalid_artifact"
    assert not rig.player.playing
    status = await rig.call("pl_status", {"include": ["playback", "assets"]})
    assert status["playback"]["active"]["state"] == "unavailable"
    assert status["playback"]["last_error"]["reason"] == "validation_failed"
    assert status["assets"]["items"] == []


@pytest.mark.parametrize("started", [False, True])
async def test_cancel_validation_leaves_no_audio_or_offline_copy(
    rig: Rig, validation: _Validation, started: bool,
):
    accepted = await (_start if started else _listen)(rig, validation)
    await rig.call("pl_control", {"command": "cancel_job", "job_id": accepted["job_id"]})
    result = await rig.settle(accepted)
    assert result["status"] == "unavailable" and result["reason"] == "cancelled"
    assert not rig.player.playing
    assert (await rig.call("pl_status", {"include": ["assets"]}))["assets"]["items"] == []


async def test_late_damage_does_not_stop_a_replacement_book(rig: Rig, validation: _Validation):
    first = await _start(rig, validation)
    rig.source.loans.add(rig.source.books["b2"].key)
    second = await rig.settle(await rig.call("pl_listen", {
        "target": book_query("bewerking"), "mode": "play",
    }))
    assert second["status"] == "ready", second
    replacement = rig.player.media
    assert replacement is not None and replacement.artifact_id != rig.player.starts[0][0]
    validation.complete.set_exception(_damage())
    result = await rig.settle(first)
    assert result["error"]["reason"] == "invalid_artifact"
    assert rig.player.playing and rig.player.media == replacement
    status = await rig.call("pl_status", {"include": ["assets"]})
    assert [row["artifact_id"] for row in status["assets"]["items"]] == [replacement.artifact_id]


async def test_library_waits_for_full_validation_without_playing(rig: Rig, validation: _Validation):
    validation.first.set_result(None)
    accepted = await rig.call("pl_library", {"action": "prepare", "target": book_query("havelaar")})
    assert accepted["status"] == "accepted", accepted
    await asyncio.wait_for(asyncio.wrap_future(validation.finishing), 2)
    await _assert_still_validating(rig, accepted)
    assert rig.player.starts == []
    validation.complete.set_result(None)
    result = await rig.settle(accepted)
    assert result["status"] == "ready" and result["offline_ready"] is True
    assert rig.player.starts == []
