"""Local stereo music. Decoder lookahead is bounded; only callback pulls advance progress.

No SDK/session owns this player. The host authorizes starts; this module never discovers
new tracks at natural end. Storage/decoder work stays off the PortAudio callback.
"""
from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import BinaryIO, Protocol
from uuid import uuid4

from jaapje.content_host import ContentKind, ContentUnavailable
from jaapje.music.catalog import Catalog, SourceUnavailableError, TrackId
from jaapje.music.plan_store import Plan, PlanError, PlannedTrack, PlanStore
from jaapje.music.recency import RecencyError, RecencyStore
from jaapje.music.resolve import ListeningSelection
from jaapje.music.tags import Codec

RATE = 44100
FRAME_BYTES = 4
LOOKAHEAD_FRAMES = RATE * 2
CHECKPOINT_FRAMES = RATE
MAX_UNSAVED_FRAMES = RATE * 4


class MusicOutput(Protocol):
    def start(self, render: Callable[[int], bytes], on_error: Callable[[str], None], *,
              on_emitted: Callable[[int], None] | None = None) -> None: ...
    def stop(self) -> None: ...
    def set_level(self, level: int) -> None: ...


class Decoder(Protocol):
    continuity_unverified: bool
    diagnostics: tuple[str, ...]
    def read(self, frames: int) -> bytes: ...
    def close(self) -> None: ...


class DecoderFactory(Protocol):
    def __call__(self, handle: BinaryIO, *, start_frame: int = 0, codec: Codec | None = None) -> Decoder: ...


@dataclass(slots=True)
class _Chunk:
    index: int
    frame: int
    pcm: bytes
    offset: int = 0
    end: bool = False


@dataclass(slots=True)
class _Receipt:
    index: int
    frame: int
    frames: int
    end: bool = False


class MusicPlayer:
    kind = ContentKind.MUSIC

    def __init__(self, catalog: Callable[[], Catalog | None], output: MusicOutput,
                 store: PlanStore, recency: RecencyStore, *,
                 decoder_factory: DecoderFactory | None = None,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        if decoder_factory is None:
            from jaapje.music.decode import FfmpegDecoder
            decoder_factory = FfmpegDecoder
        self._catalog = catalog
        self._output = output
        self._store = store
        self._recency = recency
        self._factory = decoder_factory
        self._clock = clock
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._save_lock = threading.Lock()
        self._problem: str | None = None
        self._store_problem = False
        try:
            self._plan = store.load()
        except PlanError as exc:
            self._plan = Plan()
            self._problem = str(exc)
            self._store_problem = True
        self._playing = False
        self._chunks: deque[_Chunk] = deque()
        self._buffered = 0
        self._generation = 0
        self._thread: threading.Thread | None = None
        self._decoder: Decoder | None = None
        self._emissions: dict[TrackId, datetime] = {}
        self._last_emitted_index: int | None = None
        self._emitted_total = 0
        self._saved_total = 0
        self._diagnostics: dict[str, tuple[str, ...]] = {}
        self._pending: deque[_Receipt] = deque()
        self._output_epoch = 0
        self._output.set_level(self._plan.level)

    def is_playing(self) -> bool:
        with self._lock:
            return self._playing

    def has_resumable(self) -> bool:
        with self._lock:
            return bool(self._plan.tracks) and not self._plan.ended

    def replace(self, selection: ListeningSelection) -> None:
        """Install an already-resolved immutable selection, paused, never start it."""
        tracks = self._resolve_tracks(selection)
        self.pause()
        with self._lock:
            self._plan = Plan(tracks, level=self._plan.level)
            self._problem = None
        self.checkpoint()

    def _resolve_tracks(self, selection: ListeningSelection) -> tuple[PlannedTrack, ...]:
        catalog = self._catalog()
        if catalog is None or not selection.track_ids:
            raise ContentUnavailable("De muziekbibliotheek is niet beschikbaar.")
        item_id = "q_" + uuid4().hex
        result: list[PlannedTrack] = []
        for identity in selection.track_ids:
            track = catalog.tracks.get(identity)
            if track is None:
                raise ContentUnavailable("Die exacte muziekopname is niet meer beschikbaar.")
            result.append(PlannedTrack(item_id, identity, track.album_id, track.recording_id,
                                       catalog.albums[track.album_id].title or "Onbekend album",
                                       track.tags.work_title, track.tags.title or "Onbekend nummer",
                                       track.codec, track.duration_seconds, selection.label, selection.kind,
                                       bool(selection.warnings)))
        return tuple(result)

    def resume(self) -> None:
        if self.is_playing():
            return
        if not self.has_resumable():
            raise ContentUnavailable("Er is geen muziek om verder mee te gaan.")
        if self._store_problem:
            raise ContentUnavailable(self._problem or "Het muziekplan is niet beschikbaar.")
        with self._lock:
            self._generation += 1
            generation = self._generation
            self._output_epoch += 1
            epoch = self._output_epoch
            self._pending.clear()
            self._chunks.clear()
            self._buffered = 0
            self._last_emitted_index = None
            self._problem = None
            self._playing = True
            self._thread = threading.Thread(target=self._produce, args=(generation,), daemon=True, name="music-decode")
            self._thread.start()
            # A ready start has a small prebuffer; producer continues across tracks.
            deadline = time.monotonic() + 0.8
            while self._playing and self._buffered < RATE // 4 and not any(c.end for c in self._chunks):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._fail_locked("De muziekdecoder is niet op tijd klaar.")
                    break
                self._condition.wait(remaining)
            if not self._playing:
                raise ContentUnavailable(self._problem or "De muziek kan niet worden afgespeeld.")
        try:
            self._output.start(lambda frames: self.render(frames, epoch=epoch), self.output_failed,
                               on_emitted=lambda frames: self.emitted(frames, epoch=epoch))
        except Exception as exc:
            self.output_failed(str(exc))
            raise ContentUnavailable(str(exc)) from exc

    def pause(self) -> None:
        # This fences the callback before waiting for any disk/decoder work.
        self._output.stop()
        with self._condition:
            self._playing = False
            self._generation += 1
            self._output_epoch += 1
            self._pending.clear()
            decoder = self._decoder
            self._decoder = None
            self._chunks.clear()
            self._buffered = 0
            self._condition.notify_all()
        if decoder is not None:
            decoder.close()
        self.checkpoint()

    def stop(self) -> None:
        self.pause()

    def close(self) -> None:
        self.pause()

    def navigation_available(self, delta: int) -> None:
        if delta not in (-1, 1):
            raise ValueError("navigation moves exactly one track")
        with self._lock:
            target = self._plan.index + delta
            if not 0 <= target < len(self._plan.tracks):
                raise ContentUnavailable("Er is geen volgend nummer in dit luisterplan." if delta > 0 else "Er is geen vorig nummer in dit luisterplan.")

    def navigate(self, delta: int) -> None:
        self.navigation_available(delta)
        self.pause()
        with self._lock:
            self._plan = replace(self._plan, index=self._plan.index + delta, frame=0, ended=False)
        self.checkpoint()
        self.resume()

    def set_volume(self, *, level: int | None = None, direction: str | None = None) -> int:
        if (level is None) == (direction is None):
            raise ValueError("choose absolute level or relative direction")
        if level is not None and (type(level) is not int or not 0 <= level <= 100):
            raise ValueError("music level must be 0–100")
        if direction is not None and direction not in ("up", "down"):
            raise ValueError("direction must be up or down")
        with self._lock:
            value = level if level is not None else max(0, min(100, self._plan.level + (10 if direction == "up" else -10)))
            self._plan = replace(self._plan, level=value)
        self._output.set_level(value)
        self.checkpoint()
        return value

    def output_failed(self, reason: str) -> None:
        self._output.stop()
        with self._condition:
            self._fail_locked(reason or "De hi-fi-uitgang is niet beschikbaar. Hervat na herstel expliciet.")
        with suppress(ContentUnavailable):
            self.checkpoint()

    def _fail_locked(self, reason: str) -> None:
        self._problem = reason
        self._playing = False
        self._generation += 1
        self._condition.notify_all()

    def checkpoint(self) -> None:
        """Persist callback-confirmed progress and recency, off the audio callback."""
        with self._save_lock:
            with self._lock:
                if self._store_problem:
                    raise ContentUnavailable(self._problem or "Het muziekplan is niet leesbaar.")
                plan, total = self._plan, self._emitted_total
                emissions = dict(self._emissions)
            try:
                self._store.save(plan)
                for track_id, when in emissions.items():
                    self._recency.record_emitted(track_id, when)
            except (PlanError, RecencyError) as exc:
                with self._condition:
                    self._fail_locked(str(exc))
                self._output.stop()
                raise ContentUnavailable(str(exc)) from exc
            with self._lock:
                self._saved_total = total
                for track_id, when in emissions.items():
                    if self._emissions.get(track_id) == when:
                        del self._emissions[track_id]

    def _produce(self, generation: int, index: int | None = None, frame: int | None = None) -> None:
        with self._lock:
            index = self._plan.index if index is None else index
            frame = self._plan.frame if frame is None else frame
        try:
            while True:
                with self._condition:
                    if generation != self._generation or not self._playing:
                        return
                    plan = self._plan
                    needs_save = self._emitted_total - self._saved_total >= CHECKPOINT_FRAMES or bool(self._emissions)
                    if self._buffered >= LOOKAHEAD_FRAMES and not needs_save:
                        self._condition.wait(0.05)
                        continue
                    if index >= len(plan.tracks):
                        self._condition.wait(0.05)
                        needs_save = True
                if needs_save:
                    self.checkpoint()
                if index >= len(plan.tracks):
                    continue
                catalog = self._catalog()
                if catalog is None:
                    raise ContentUnavailable("De muziekbron is niet beschikbaar.")
                planned = plan.tracks[index]
                with catalog.open_track(TrackId(planned.track_id)) as handle:
                    decoder = self._factory(handle, start_frame=frame, codec=Codec(planned.codec))
                    with self._lock:
                        if generation != self._generation:
                            decoder.close()
                            return
                        self._decoder = decoder
                        if decoder.continuity_unverified:
                            self._diagnostics[planned.track_id] = ("continuity_unverified", *decoder.diagnostics)
                    try:
                        while True:
                            with self._condition:
                                while generation == self._generation and self._playing and self._buffered >= LOOKAHEAD_FRAMES:
                                    self._condition.wait(0.025)
                                    if self._emitted_total - self._saved_total >= CHECKPOINT_FRAMES or self._emissions:
                                        break
                                if generation != self._generation or not self._playing:
                                    return
                                needs_save = self._emitted_total - self._saved_total >= CHECKPOINT_FRAMES or bool(self._emissions)
                                available = LOOKAHEAD_FRAMES - self._buffered
                            if needs_save:
                                self.checkpoint()
                            if available <= 0:
                                continue
                            pcm = decoder.read(min(4096, available))
                            if len(pcm) % FRAME_BYTES:
                                raise ContentUnavailable("De muziekdecoder gaf ongeldige stereo-audio.")
                            with self._condition:
                                if generation != self._generation or not self._playing:
                                    return
                                if not pcm:
                                    self._chunks.append(_Chunk(index, frame, b"", end=True))
                                    self._condition.notify_all()
                                    break
                                self._chunks.append(_Chunk(index, frame, pcm))
                                count = len(pcm) // FRAME_BYTES
                                frame += count
                                self._buffered += count
                                self._condition.notify_all()
                    finally:
                        decoder.close()
                        with self._lock:
                            if self._decoder is decoder:
                                self._decoder = None
                index += 1
                frame = 0
        except Exception as exc:
            with self._condition:
                if generation != self._generation:
                    return
                reason = "Die exacte muziekbron is verdwenen of gewijzigd." if isinstance(exc, SourceUnavailableError) else str(exc)
                self._fail_locked(reason or "De muziek kan niet worden gedecodeerd.")
            self._output.stop()
        finally:
            with suppress(ContentUnavailable):
                self.checkpoint()

    def render(self, frames: int, *, epoch: int | None = None) -> bytes:
        """Reserve decoded PCM. Only the output's emitted receipt confirms progress."""
        result = bytearray()
        with self._condition:
            if not self._playing or (epoch is not None and epoch != self._output_epoch):
                return b""
            remaining = min(frames, MAX_UNSAVED_FRAMES - (self._emitted_total - self._saved_total))
            if remaining <= 0:
                self._fail_locked("Ik kan de muziekpositie niet tijdig bewaren; de muziek is gepauzeerd.")
                return b""
            while self._chunks:
                chunk = self._chunks[0]
                if chunk.end:
                    self._chunks.popleft()
                    self._pending.append(_Receipt(chunk.index, chunk.frame, 0, end=True))
                    continue
                if remaining <= 0:
                    break
                count = min(remaining, (len(chunk.pcm) - chunk.offset) // FRAME_BYTES)
                end = chunk.offset + count * FRAME_BYTES
                result.extend(memoryview(chunk.pcm)[chunk.offset:end])
                self._pending.append(_Receipt(chunk.index, chunk.frame + chunk.offset // FRAME_BYTES, count))
                chunk.offset = end
                self._buffered -= count
                remaining -= count
                if end == len(chunk.pcm):
                    self._chunks.popleft()
            if remaining > 0 and not any(receipt.end and receipt.index == len(self._plan.tracks) - 1 for receipt in self._pending):
                self._fail_locked("De muziektoevoer is onderbroken; hervat de muziek expliciet.")
            self._condition.notify_all()
        return bytes(result)

    def emitted(self, frames: int, *, epoch: int | None = None) -> None:
        """Output receipt, after callback fencing/gain succeeded; no disk work here."""
        with self._condition:
            if epoch is not None and epoch != self._output_epoch:
                return
            remaining = frames
            while self._pending:
                receipt = self._pending[0]
                if receipt.end:
                    self._pending.popleft()
                    if receipt.index == len(self._plan.tracks) - 1:
                        self._plan = replace(self._plan, index=receipt.index, frame=receipt.frame, ended=True)
                        self._playing = False
                    continue
                if remaining <= 0:
                    break
                count = min(remaining, receipt.frames)
                identity = TrackId(self._plan.tracks[receipt.index].track_id)
                if self._last_emitted_index != receipt.index:
                    self._last_emitted_index = receipt.index
                    self._emissions[identity] = self._clock()
                receipt.frame += count
                receipt.frames -= count
                self._plan = replace(self._plan, index=receipt.index, frame=receipt.frame)
                self._emitted_total += count
                remaining -= count
                if not receipt.frames:
                    self._pending.popleft()
            self._condition.notify_all()

    def snapshot(self) -> Mapping[str, object]:
        with self._lock:
            plan = self._plan
            current = plan.tracks[plan.index] if plan.tracks else None
            return {"state": "playing" if self._playing else "paused", "ended": plan.ended,
                    "track_id": current.track_id if current else None,
                    "album_id": current.album_id if current else None,
                    "recording_id": current.recording_id if current else None,
                    "album": current.album if current else None, "work": current.work if current else None,
                    "track": current.title if current else None,
                    "selection": current.selection if current else None,
                    "position_seconds": plan.frame / RATE, "duration_seconds": current.duration if current else None,
                    "level": plan.level, "queue": self.queue(), "error": self._problem,
                    "buffered_frames": self._buffered,
                    "warning_required": any(t.warning_required for t in plan.tracks[plan.index:]),
                    "diagnostics": dict(self._diagnostics)}

    def queue(self) -> list[dict[str, object]]:
        with self._lock:
            items: dict[str, dict[str, object]] = {}
            for track in self._plan.tracks[self._plan.index + 1:]:
                if track.item_id not in items:
                    items[track.item_id] = {"id": track.item_id, "label": track.selection, "track_ids": []}
                ids = items[track.item_id]["track_ids"]
                assert isinstance(ids, list)
                ids.append(track.track_id)
            return list(items.values())

    def enqueue(self, selection: ListeningSelection, *, placement: str = "append") -> str:
        tracks = self._resolve_tracks(selection)
        with self._lock:
            plan = self._plan
            if not plan.tracks:
                self._plan = Plan(tracks, level=plan.level)
            else:
                insertion = len(plan.tracks)
                if placement in ("play_next", "after_this_track"):
                    insertion = plan.index + 1
                    recording = plan.tracks[plan.index].recording_id
                    if placement == "play_next" and recording is not None:
                        while insertion < len(plan.tracks) and plan.tracks[insertion].recording_id == recording:
                            insertion += 1
                elif placement != "append":
                    raise ValueError("unknown queue placement")
                combined = list(plan.tracks[:insertion] + tracks + plan.tracks[insertion:])
                # Splitting an item gives its later fragment a fresh stable identity.
                if insertion < len(plan.tracks) and insertion > plan.index + 1 and plan.tracks[insertion - 1].item_id == plan.tracks[insertion].item_id:
                    original = plan.tracks[insertion].item_id
                    replacement = "q_" + uuid4().hex
                    for index in range(insertion + len(tracks), len(combined)):
                        if combined[index].item_id != original:
                            break
                        combined[index] = replace(combined[index], item_id=replacement)
                self._edit_tracks(tuple(combined), changed_at=insertion)
        self.checkpoint()
        return tracks[0].item_id

    def remove(self, item_id: str) -> None:
        with self._lock:
            plan = self._plan
            matches = [i for i in range(plan.index + 1, len(plan.tracks)) if plan.tracks[i].item_id == item_id]
            if not matches:
                raise ContentUnavailable("Dat wachtrijonderdeel bestaat niet meer. Vraag de wachtrij opnieuw op.")
            tracks = plan.tracks[:plan.index + 1] + tuple(t for t in plan.tracks[plan.index + 1:] if t.item_id != item_id)
            self._edit_tracks(tracks, changed_at=matches[0])
        self.checkpoint()

    def clear_queue(self) -> None:
        with self._lock:
            self._edit_tracks(self._plan.tracks[:self._plan.index + 1], changed_at=self._plan.index + 1)
        self.checkpoint()

    def _edit_tracks(self, tracks: tuple[PlannedTrack, ...], *, changed_at: int) -> None:
        """Keep buffered unchanged prefix; re-decode only the edited suffix."""
        self._plan = replace(self._plan, tracks=tracks,
                             ended=self._plan.ended and len(tracks) <= self._plan.index + 1)
        if not self._playing:
            return
        self._generation += 1
        self._chunks = deque(c for c in self._chunks if c.index < changed_at)
        self._buffered = sum((len(c.pcm) - c.offset) // FRAME_BYTES for c in self._chunks)
        index, frame = self._plan.index, self._plan.frame
        if self._chunks:
            last = self._chunks[-1]
            index, frame = (last.index + 1, 0) if last.end else (last.index, last.frame + len(last.pcm) // FRAME_BYTES)
        generation = self._generation
        self._condition.notify_all()
        self._thread = threading.Thread(target=self._produce, args=(generation, index, frame),
                                        name="music-decode", daemon=True)
        self._thread.start()
