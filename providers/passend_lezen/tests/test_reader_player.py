"""Reader + production LocalPlayer, real storage/ffmpeg, fake physical emission.

Seam: public Reader commands and PlayerListener callbacks compose unchanged;
SpeechOutput supplies actual emission receipts, never fabricated progress ticks.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import wave
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Literal

import pytest

from providers.passend_lezen.module.artifacts import ArtifactStore, require_ssd_root
from providers.passend_lezen.module.contracts import Unavailable
from providers.passend_lezen.module.local_player import LocalPlayer
from providers.passend_lezen.module.ports import PlayableMedia
from providers.passend_lezen.module.reader import PlanItem, Reader, Settings
from providers.passend_lezen.module.retention import Retention, RetentionConfig
from providers.passend_lezen.module.state import HistoryStore, Identity, ProgressRecord
from providers.passend_lezen.tests.pl_fakes import FakeClock, RecordingHost
from providers.passend_lezen.tests.test_local_player import Output, queued


class ObservedHistory(HistoryStore):
    def __init__(self, root: Path, *, clock: FakeClock) -> None:
        super().__init__(root, clock=clock)
        self.completions: list[str] = []

    def complete(self, identity: Identity, *, seconds: float) -> ProgressRecord:
        self.completions.append(identity.entity_id)
        return super().complete(identity, seconds=seconds)


class ObservedPlayer(LocalPlayer):
    def __init__(self, output: Output) -> None:
        super().__init__(output)
        self.starts: list[str] = []

    def start(self, media: PlayableMedia, *, seconds: float, speed: float, volume: float) -> None:
        self.starts.append(media.artifact_id)
        super().start(media, seconds=seconds, speed=speed, volume=volume)


class Rig:
    def __init__(self, root: Path, *, authorize: Callable[[PlanItem], None] | None = None) -> None:
        self.root = require_ssd_root(root, None)
        self.clock = FakeClock()
        self.output = Output()
        self.player = ObservedPlayer(self.output)
        self.host = RecordingHost()
        self.history = ObservedHistory(root / "history", clock=self.clock)
        self.artifacts = ArtifactStore(self.root, clock=self.clock)
        self.retention = Retention(self.artifacts, RetentionConfig(), clock=self.clock,
            book_progress=lambda _owner: "unplayed", protected=lambda: frozenset())
        self.reader = Reader(player=self.player, artifacts=self.artifacts, retention=self.retention,
                             history=self.history, host=self.host, clock=self.clock, authorize=authorize)

    def item(self, name: str, *, duration: float = 1, chapter_end: float | None = None) -> PlanItem:
        kind = "book" if chapter_end is not None else "newspaper"
        with self.artifacts.staging() as staging:
            if kind == "book":
                subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    "sine=frequency=220:sample_rate=16000", "-t", str(duration), "-ac", "1",
                    str(staging.path / "one.mp3")], check=True, capture_output=True)
                with zipfile.ZipFile(staging.path / "original.zip", "w") as archive:
                    archive.writestr("watermark.txt", "synthetic personal watermark")
                (staging.path / "daisy-playback.json").write_text(json.dumps({"schema": 1,
                    "archive": "original.zip", "source_version": "synthetic-v1", "duration_seconds": duration,
                    "clips": [{"file": "one.mp3", "clip_begin": 0, "clip_end": duration,
                               "source_start": 0, "source_end": duration}], "nodes": []}))
            else:
                with wave.open(str(staging.path / "audio.wav"), "wb") as audio:
                    audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
                    audio.writeframes(b"\x01\x00" * round(16000 * duration))
            record = self.artifacts.publish(staging,
                kind="book_audio" if kind == "book" else "article_audio", owner_id=name,
                identity={"source_key": name, "label": name}, source_version="synthetic-v1",
                narration=None, duration_seconds=duration, metadata={"nodes": []}, restrictions={}, expires_at=None)
        identity = Identity(name, "node" if chapter_end is not None else "article", name, name,
                            source_version="synthetic-v1", artifact_id=record.artifact_id)
        return PlanItem(name, name, kind, name, name, identity, artifact_id=record.artifact_id,
                        state="ready", range_start=0 if chapter_end is not None else None, range_end=chapter_end)

    def begin(self, items: list[PlanItem], *, after_item: Literal["continue", "stop"] = "continue") -> None:
        ticket = self.host.request_start(items[0].kind, None)
        pending = self.reader.reserve(job_id=None, ticket=ticket, kind=items[0].kind)
        settings = Settings(after_item=after_item)
        assert self.reader.commit(pending.generation, items, settings, selection_id=None)
        assert self.reader.start(pending.generation) == "started"

    async def emit_until(self, condition: Callable[[], bool]) -> None:
        async with asyncio.timeout(15):
            while not condition():
                if self.output.queue:
                    self.output.emit()
                    await asyncio.sleep(0)
                else:
                    await asyncio.sleep(.005)

    async def close(self) -> None:
        self.reader.close()
        await self.player.close()
        self.history.close()


def test_selected_chapter_endpoint_completes_once_and_starts_next_once(tmp_path: Path) -> None:
    async def run() -> None:
        rig = Rig(tmp_path)
        chapter, following = rig.item("chapter", chapter_end=.2), rig.item("following")
        try:
            rig.begin([chapter, following])
            await queued(rig.output)
            await rig.emit_until(lambda: rig.reader.current is following)
            assert rig.history.completions == ["chapter"]
            assert rig.player.starts == [chapter.artifact_id, following.artifact_id]
            await queued(rig.output)
            saved = rig.history.get("following")
            assert saved is not None and saved.completion != "completed"
            assert rig.reader.current is following
            rig.reader.pause()
            assert rig.history.completions == ["chapter"]
        finally:
            await rig.close()
    asyncio.run(run())


def test_crash_after_six_seconds_uses_real_player_cadence_and_replays_at_most_five(tmp_path: Path) -> None:
    async def run() -> None:
        rig = Rig(tmp_path)
        article = rig.item("long", duration=12)
        try:
            rig.begin([article], after_item="stop")
            await rig.emit_until(lambda: rig.player.position() >= 6)
            actual = rig.player.position()
            # Reopen before pause/close: neither graceful final checkpoint nor
            # fabricated one-second listener ticks may hide the composed cadence.
            reopened = HistoryStore(tmp_path / "history", clock=rig.clock)
            try:
                saved = reopened.get(article.entity_id)
                assert saved is not None and saved.seconds is not None
                assert 0 < actual - saved.seconds <= 5
                assert rig.output.emitted_bytes >= 6 * 32000
            finally:
                reopened.close()
        finally:
            await rig.close()
    asyncio.run(run())


@pytest.mark.parametrize("command", ["skip", "replay", "queue_resume"])
def test_wake_paused_local_controls_emit_nothing_until_host_commit(tmp_path: Path, command: str) -> None:
    async def run() -> None:
        rig = Rig(tmp_path)
        first, following = rig.item("first", duration=.5), rig.item("following", duration=.5)
        try:
            rig.begin([first, following], after_item="stop")
            if command == "queue_resume":
                await rig.emit_until(lambda: rig.reader.current is None)
            else:
                await rig.emit_until(lambda: rig.player.position() >= .1)
                rig.reader.interrupt()
            rig.host.defer = True
            emitted = rig.output.emitted_bytes
            starts = len(rig.player.starts)
            if command == "skip":
                rig.reader.skip()
            elif command == "replay":
                rig.reader.replay(.1)
            else:
                assert rig.reader.resume(None, activation="wake") == "deferred"
            assert not rig.player.is_playing()
            assert not rig.output.queue
            assert len(rig.player.starts) == starts
            assert rig.output.emitted_bytes == emitted
            assert rig.host.tickets[-1].deferred is not None
            rig.host.close_conversation()
            await queued(rig.output)
            rig.output.emit()
            await asyncio.sleep(0)
            assert rig.output.emitted_bytes > emitted
            assert rig.player.is_playing()
        finally:
            await rig.close()
    asyncio.run(run())


def test_paused_seek_to_selected_endpoint_does_not_complete_or_start_next(tmp_path: Path) -> None:
    async def run() -> None:
        rig = Rig(tmp_path)
        chapter, following = rig.item("chapter", chapter_end=.2), rig.item("following")
        try:
            rig.begin([chapter, following])
            await rig.emit_until(lambda: rig.player.position() > 0)
            rig.reader.interrupt()
            starts = len(rig.player.starts)
            rig.reader.seek_to(.2)
            assert rig.reader.current is chapter
            assert rig.history.completions == []
            assert len(rig.player.starts) == starts
            assert not rig.output.queue
            assert not rig.player.is_playing()
        finally:
            await rig.close()
    asyncio.run(run())


@pytest.mark.parametrize("cancel", ["pause", "stop"])
def test_cancelled_deferred_replay_cannot_emit_after_conversation(tmp_path: Path, cancel: str) -> None:
    async def run() -> None:
        rig = Rig(tmp_path)
        try:
            rig.begin([rig.item("first")], after_item="stop")
            await rig.emit_until(lambda: rig.player.position() >= .1)
            rig.reader.interrupt()
            rig.host.defer = True
            rig.reader.replay(.1, activation="wake")
            if cancel == "pause":
                rig.reader.pause()
            else:
                rig.reader.stop(clear_queue=False)
            emitted = rig.output.emitted_bytes
            rig.host.close_conversation()
            await asyncio.sleep(0)
            assert not rig.player.is_playing()
            assert not rig.output.queue
            assert rig.output.emitted_bytes == emitted
        finally:
            await rig.close()
    asyncio.run(run())


def test_authorization_is_rechecked_at_actual_resume_and_next_start(tmp_path: Path) -> None:
    denied: set[str] = set()
    def authorize(item: PlanItem) -> None:
        if item.entity_id in denied:
            raise Unavailable("access_revoked")
    async def run() -> None:
        rig = Rig(tmp_path, authorize=authorize)
        first, following = rig.item("first", duration=.5), rig.item("following")
        try:
            rig.begin([first, following])
            await rig.emit_until(lambda: rig.player.position() >= .1)
            rig.reader.interrupt()
            history_before = rig.history.records()
            artifacts_before = rig.artifacts.records()
            position_before = rig.player.position()
            emitted_before = rig.output.emitted_bytes
            queued_before = rig.reader.queue_projection()
            denied.add("first")
            with pytest.raises(Unavailable):
                rig.reader.resume(None, authorized=True)
            assert not rig.player.is_playing()
            assert not rig.output.queue
            assert rig.player.position() == position_before
            assert rig.output.emitted_bytes == emitted_before
            assert rig.history.records() == history_before
            assert rig.artifacts.records() == artifacts_before
            assert rig.reader.queue_projection() == queued_before
            denied.clear()
            rig.host.defer = True
            assert rig.reader.resume(None) == "deferred"
            denied.add("first")
            with pytest.raises(Unavailable):
                rig.host.close_conversation()
            assert not rig.player.is_playing() and not rig.output.queue
            assert rig.player.position() == position_before
            assert rig.output.emitted_bytes == emitted_before
            assert rig.history.records() == history_before
            assert rig.artifacts.records() == artifacts_before
            assert rig.reader.queue_projection() == queued_before
            rig.host.defer = False
            denied.clear()
            denied.add("following")
            rig.reader.resume(None, authorized=True)
            await rig.emit_until(lambda: rig.reader.current is following)
            assert not rig.player.is_playing()
            assert rig.player.starts == [first.artifact_id]
            assert rig.history.completions == ["first"]
        finally:
            await rig.close()
    asyncio.run(run())
