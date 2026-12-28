"""Local playback plan, queue, settings, timers and checkpoints (network-free).

The reader owns *what* plays: the current item (a whole book, a book node
range or one article), the queued remainder, the pending-play generation and
the effective settings. It never resolves online content. Every pause, seek and
transition checkpoints canonical history; periodic checkpoints follow
``CheckpointPolicy`` so an abrupt failure replays at most five source seconds.
Local controls prepare silently and explicit starts pass through host tickets;
only an already-playing plan may continue naturally. Terminal transitions detach
the current item before player controls can synchronously report progress.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from .artifacts import ArtifactRecord, ArtifactStore, Lease
from .contracts import Json, Unavailable
from .jobs import new_id
from .ports import Clock, HostLink, PlayableMedia, PlayerPort, StartTicketPort
from .retention import Retention
from .state import CheckpointPolicy, HistoryStore, Identity

ItemState = Literal["pending", "preparing", "ready", "unavailable"]
Kind = Literal["book", "newspaper"]
SPEED_RANGE = (0.5, 2.0)


@dataclass(slots=True)
class PlanItem:
    """One playable unit: a whole book, a book node range or one article."""

    queue_item_id: str
    entity_id: str
    kind: Kind
    label: str
    owner_id: str
    """Artifact owner: the book id (also for node ranges) or the article id."""
    identity: Identity
    parent_id: str | None = None
    navigation_scope: str | None = None
    narration: Json = field(default_factory=lambda: {"kind": "recorded"})
    artifact_id: str | None = None
    state: ItemState = "pending"
    failure: Json | None = None
    start_seconds: float = 0.0
    range_start: float | None = None
    range_end: float | None = None
    access: Literal["online_allowed", "local_only"] = "online_allowed"
    reuse: Literal["prefer_cached", "require_cached"] = "prefer_cached"

    def to_json(self) -> Json:
        return {
            "queue_item_id": self.queue_item_id,
            "entity_id": self.entity_id,
            "kind": self.kind,
            "label": self.label,
            "owner_id": self.owner_id,
            "identity": self.identity.to_json(),
            "parent_id": self.parent_id,
            "navigation_scope": self.navigation_scope,
            "narration": copy.deepcopy(self.narration),
            "artifact_id": self.artifact_id,
            "state": self.state,
            "failure": copy.deepcopy(self.failure),
            "start_seconds": self.start_seconds,
            "range_start": self.range_start,
            "range_end": self.range_end,
            "access": self.access,
            "reuse": self.reuse,
        }

    @staticmethod
    def from_json(row: Json) -> PlanItem:
        return PlanItem(
            queue_item_id=row["queue_item_id"],
            entity_id=row["entity_id"],
            kind=row["kind"],
            label=row["label"],
            owner_id=row["owner_id"],
            identity=Identity.from_json(row["identity"]),
            parent_id=row.get("parent_id"),
            navigation_scope=row.get("navigation_scope"),
            narration=row.get("narration") or {"kind": "recorded"},
            artifact_id=row.get("artifact_id"),
            state=row.get("state", "pending"),
            failure=row.get("failure"),
            start_seconds=float(row.get("start_seconds", 0.0)),
            range_start=row.get("range_start"),
            range_end=row.get("range_end"),
            access=row.get("access", "online_allowed"),
            reuse=row.get("reuse", "prefer_cached"),
        )

    def public(self) -> Json:
        row = self.to_json()
        row.pop("identity")
        row["publication"] = self.identity.publication
        row["edition_date"] = self.identity.edition_date
        row["format"] = self.identity.format
        return row


@dataclass(slots=True)
class Settings:
    speed: float = 1.0
    volume: float = 1.0
    after_item: Literal["continue", "stop"] = "stop"
    navigation_unit: str = "seconds"
    step_seconds: float = 15.0
    skip: tuple[str, ...] = ()

    def to_json(self) -> Json:
        return {
            "speed": self.speed,
            "volume": self.volume,
            "after_item": self.after_item,
            "navigation_unit": self.navigation_unit,
            "step_seconds": self.step_seconds,
            "skip": list(self.skip),
        }

    @staticmethod
    def from_json(row: Json) -> Settings:
        return Settings(
            speed=float(row.get("speed", 1.0)),
            volume=float(row.get("volume", 1.0)),
            after_item=row.get("after_item", "stop"),
            navigation_unit=row.get("navigation_unit", "seconds"),
            step_seconds=float(row.get("step_seconds", 15.0)),
            skip=tuple(row.get("skip", ())),
        )


@dataclass(slots=True)
class Pending:
    """Pending-play ownership: reserved at invocation, fenced by stop/new play/cancel/timer."""

    generation: int
    job_id: str | None
    ticket: StartTicketPort
    kind: Kind
    deadline: float | None = None
    inhibited: bool = False
    replacing: bool = False


@dataclass(slots=True)
class Timer:
    kind: Literal["after", "boundary"]
    deadline: float | None = None
    seconds: int | None = None
    origin: Literal["now", "playback_start"] = "now"
    unit: str | None = None

    def to_json(self, now: float) -> Json:
        row: Json = {"kind": self.kind}
        if self.kind == "after":
            row.update(seconds=self.seconds, origin=self.origin)
            row["remaining_seconds"] = (
                None if self.deadline is None else max(0.0, self.deadline - now)
            )
        else:
            row["unit"] = self.unit
        return row


class Reader:
    """Single owner of the local plan; all methods are synchronous and network-free."""

    def __init__(
        self,
        *,
        player: PlayerPort,
        artifacts: ArtifactStore,
        retention: Retention,
        history: HistoryStore,
        host: HostLink,
        clock: Clock,
        policy: CheckpointPolicy | None = None,
        on_event: Callable[[Json], None] | None = None,
        on_advance: Callable[[], None] | None = None,
        authorize: Callable[[PlanItem], None] | None = None,
    ) -> None:
        self.player = player
        self.artifacts = artifacts
        self.retention = retention
        self.history = history
        self.host = host
        self.clock = clock
        self.policy = policy or CheckpointPolicy()
        self._on_event: Callable[[Json], None] = on_event or (lambda _event: None)
        self._on_advance = on_advance or (lambda: None)
        self._authorize: Callable[[PlanItem], None] = authorize or (lambda _item: None)
        self._resume_ticket: StartTicketPort | None = None
        self.current: PlanItem | None = None
        self.queue: list[PlanItem] = []
        self.settings = Settings()
        self.plan_id: str | None = None
        self.selection_id: str | None = None
        self.revision = 0
        self.generation = 0
        self.pending: Pending | None = None
        self.autoplay = False
        """True while the active plan may continue into its next item."""
        self.waiting = False
        self.timer: Timer | None = None
        self.interruption: Json | None = None
        self.undo_anchor: float | None = None
        self.replay_anchor: float | None = None
        self.last_error: Json | None = None
        self._last_saved: float | None = None
        self._lease: Lease | None = None
        self._started = False
        """The current item has been handed to the player at least once."""
        player.bind(self)

    # ------------------------------------------------------------------ projections
    def focus_ids(self) -> frozenset[str]:
        """Artifacts and owners retention must never evict (current, focused, queued-ready)."""
        ids: set[str] = set()
        if self.current:
            ids.add(self.current.owner_id)
            if self.current.artifact_id:
                ids.add(self.current.artifact_id)
        return frozenset(ids)

    def position(self) -> float | None:
        if not self.current or not self._started:
            return self.current.start_seconds if self.current else None
        return self.player.position()

    def state_label(self) -> str:
        if self.player.is_playing():
            if self.player.snapshot().get("state") == "waiting_for_validation":
                return "waiting_for_validation"
            return "playing"
        if self.pending is not None:
            return "preparing"
        if self.waiting:
            return "waiting_for_item"
        if self.current:
            return "paused"
        return "idle"

    def playback(self) -> Json:
        now = self.clock.monotonic()
        row: Json = {
            "state": self.state_label(),
            "revision": self.revision,
            "plan_id": self.plan_id,
            "selection_id": self.selection_id,
            "settings": {"effective": self.settings.to_json()},
            "timer": self.timer.to_json(now) if self.timer else None,
            "pending": None
            if self.pending is None
            else {
                "job_id": self.pending.job_id,
                "inhibited": self.pending.inhibited,
                "kind": self.pending.kind,
            },
            "interruption": copy.deepcopy(self.interruption),
            "last_error": copy.deepcopy(self.last_error),
        }
        if self.current:
            item = self.current
            seconds = self.position()
            record = self.artifacts.get(item.artifact_id) if item.artifact_id else None
            duration = record.duration_seconds if record else None
            end = item.range_end if item.range_end is not None else duration
            row["active"] = {
                **item.public(),
                "validating": bool(record and self.artifacts.validation(record.artifact_id)),
                "position_source_seconds": seconds,
                "position_accuracy": "player_reported_source_time",
                "artifact_duration_source_seconds": duration,
                "range_end_source_seconds": item.range_end,
                "remaining_source_seconds": None
                if end is None or seconds is None
                else max(0.0, end - seconds),
                "remaining_wall_seconds": None
                if end is None or seconds is None
                else max(0.0, end - seconds) / self.settings.speed,
                "node": self._node_at(record, seconds),
            }
        return row

    def queue_projection(self) -> Json:
        return {
            "items": [item.public() for item in self.queue],
            "count": len(self.queue),
            "ready": sum(item.state == "ready" for item in self.queue),
            "unavailable": sum(item.state == "unavailable" for item in self.queue),
        }

    @staticmethod
    def _node_at(record: ArtifactRecord | None, seconds: float | None) -> Json | None:
        if record is None or seconds is None:
            return None
        nodes = cast(list[Json], record.metadata.get("nodes", []))
        current: Json | None = None
        for node in nodes:
            if float(node["start_seconds"]) <= seconds + 1e-6:
                current = node
        return {k: v for k, v in current.items()} if current else None

    # ------------------------------------------------------------------ pending ownership
    def reserve(self, *, job_id: str | None, ticket: StartTicketPort, kind: Kind) -> Pending:
        """Reserve ownership at invocation without touching active media."""
        self._cancel_resume()
        if self.pending is not None:
            self.pending.ticket.cancel()
        self.generation += 1
        self.pending = Pending(self.generation, job_id, ticket, kind)
        if self.timer and self.timer.kind == "after" and self.timer.origin == "now":
            self.pending.deadline = self.timer.deadline
        return self.pending

    def owns(self, generation: int) -> bool:
        """Pending ownership (generation + timer deadline); host tickets are checked at start."""
        pending = self.pending
        if pending is None or pending.generation != generation:
            return False
        if pending.deadline is not None and self.clock.monotonic() >= pending.deadline:
            self._expire_timer()
            return False
        return True

    def fence(self) -> None:
        """Invalidate any pending start (stop, new play, cancel, timer, wake)."""
        self._cancel_resume()
        if self.pending is not None:
            self.pending.ticket.cancel()
            self.pending = None
        self.generation += 1

    def _cancel_resume(self) -> None:
        ticket, self._resume_ticket = self._resume_ticket, None
        if ticket is not None:
            ticket.cancel()

    def release_pending(self, generation: int) -> None:
        if self.pending is not None and self.pending.generation == generation:
            self.pending.ticket.cancel()
            self.pending = None

    # ------------------------------------------------------------------ plan commit/start
    def commit(
        self,
        generation: int,
        items: list[PlanItem],
        settings: Settings,
        *,
        selection_id: str | None,
        timer: Timer | None = None,
    ) -> bool:
        """Checkpoint and pause old media, then install the new plan (not yet started)."""
        if not self.owns(generation):
            return False
        self.autoplay = False
        self._cancel_resume()
        self._checkpoint(force=True)
        if self.player.is_playing():
            self.player.pause()
        self.player.stop()
        self._release_lease()
        self.current = items[0] if items else None
        self.queue = items[1:]
        self.settings = settings
        self.plan_id = new_id("plan")
        self.selection_id = selection_id
        if timer is not None:
            self.timer = timer
        self.autoplay = False
        self.waiting = False
        self.interruption = None
        self.undo_anchor = None
        self.replay_anchor = None
        self._started = False
        self._last_saved = None
        self.revision += 1
        self._save_plan()
        return True

    def start(self, generation: int) -> str:
        """Start the committed plan's current item through the host's fenced ticket."""
        pending = self.pending
        if pending is None or pending.generation != generation or not self.owns(generation):
            return "stale"
        if pending.inhibited:
            return "inhibited"
        if not pending.ticket.valid:
            # The host fenced this start (another source, outage, lost activation).
            self.pending = None
            return "stale"
        item = self.current
        if item is None or item.state != "ready":
            return "not_ready"
        self._authorize(item)

        def go() -> None:
            if self.pending is not None and self.pending.generation == generation:
                self.pending = None
            self._play(item, item.start_seconds)

        outcome = pending.ticket.commit(go)
        if (
            outcome in {"stale", "suspended"}
            and self.pending is not None
            and self.pending.generation == generation
        ):
            self.pending = None
        return outcome

    def _play(self, item: PlanItem, seconds: float) -> None:
        if item is not self.current or item.artifact_id is None:
            return
        record = self.artifacts.get(item.artifact_id)
        if record is None or (item.kind == "newspaper" and self.retention.is_expired(record)):
            item.state = "unavailable"
            item.failure = {"reason": "not_offline_ready" if record is None else "expired"}
            self.waiting = True
            self.autoplay = False
            self.revision += 1
            self._save_plan()
            return
        self._authorize(item)
        self._release_lease()
        self._lease = self.artifacts.lease(record.artifact_id, f"reader:{item.queue_item_id}")
        self.artifacts.touch(record.artifact_id)
        media = PlayableMedia(
            artifact_id=record.artifact_id,
            path=self.artifacts.path(record.artifact_id),
            files=record.files,
            duration_seconds=record.duration_seconds or 0.0,
            kind=item.kind,
            end_seconds=item.range_end,
            validation=self.artifacts.validation(record.artifact_id),
        )
        self.player.start(
            media, seconds=seconds, speed=self.settings.speed, volume=self.settings.volume
        )
        self._started = True
        self.autoplay = True
        self.waiting = False
        self._last_saved = None
        if self.timer and self.timer.kind == "after" and self.timer.deadline is None:
            self.timer.deadline = self.clock.monotonic() + float(self.timer.seconds or 0)
        self.revision += 1
        self._checkpoint(force=True)

    def _release_lease(self) -> None:
        if self._lease is not None:
            self._lease.release()
            self._lease = None

    # ------------------------------------------------------------------ queue edits
    def add(self, items: list[PlanItem], *, mode: Literal["append", "next"]) -> list[str]:
        """Append/next never start an idle player; returns duplicate entity ids skipped."""
        live = {item.entity_id for item in self.queue}
        if self.current:
            live.add(self.current.entity_id)
        duplicates = [item.entity_id for item in items if item.entity_id in live]
        fresh = [item for item in items if item.entity_id not in live]
        if mode == "append":
            self.queue.extend(fresh)
        else:
            self.queue[0:0] = fresh
        if fresh:
            self.revision += 1
            self._save_plan()
        return duplicates

    def item_ready(self, item: PlanItem) -> None:
        """Called by plan preparation when an item's artifact is published."""
        self.revision += 1
        self._save_plan()
        if item is self.current and self.waiting and self.autoplay:
            self._play(item, item.start_seconds)
        elif (
            self.queue
            and item is self.queue[0]
            and self.current is None
            and self.autoplay
            and self.waiting
        ):
            self._advance(start=True)

    # ------------------------------------------------------------------ controls
    def pause(self) -> bool:
        """Silence now, checkpoint, inhibit pending autoplay. Returns whether audio stopped."""
        was_playing = self.player.is_playing()
        self.autoplay = False
        self.replay_anchor = None
        self._cancel_resume()
        if self.pending is not None:
            self.pending.inhibited = True
        if was_playing:
            self.player.pause()
        self._checkpoint(force=True)
        self.revision += 1
        return was_playing

    def interrupt(self) -> None:
        """Host wake/barge-in: pause and remember the interruption anchor."""
        if self.current and self.player.is_playing():
            self.pause()
            self.interruption = {
                "queue_item_id": self.current.queue_item_id,
                "entity_id": self.current.entity_id,
                "artifact_id": self.current.artifact_id,
                "seconds": self.player.position(),
            }
            self._save_plan()
        else:
            self.pause()

    def stop(self, *, clear_queue: bool) -> Json:
        was_playing = self.player.is_playing()
        self.autoplay = False
        self._cancel_resume()
        self._checkpoint(force=True)
        self.player.stop()
        self._release_lease()
        self.fence()
        self.autoplay = False
        self.replay_anchor = None
        cleared = [item.queue_item_id for item in self.queue] if clear_queue else []
        if clear_queue:
            self.queue = []
        if self.current is not None:
            self.current.start_seconds = self._saved_seconds(self.current)
        self._started = False
        self.revision += 1
        self._save_plan()
        return {"stopped_audio": was_playing, "cleared_queue_item_ids": cleared}

    def resume(
        self, position: str | None, activation: object | None = None, *, authorized: bool = False
    ) -> str:
        """Prepare locally; only a committed host closure may start or resume output."""
        pending = self.pending
        if self.current is not None and (pending is None or pending.replacing):
            self._authorize(self.current)
        if position == "interruption":
            anchor = self.interruption
            if not anchor or not self.current or anchor["entity_id"] != self.current.entity_id:
                raise Unavailable("missing_context", detail="no_interruption_anchor")
            self.pause()
            self.current.start_seconds = float(anchor["seconds"])
            self._started = False
        if pending is not None:
            pending.inhibited = False
            if not pending.ticket.valid:
                pending.ticket = self.host.request_start(pending.kind, activation)
            if not pending.replacing:
                self.revision += 1
                return "pending"
            outcome = self.start(pending.generation)
            self.revision += 1
            if outcome in {"stale", "suspended"}:
                raise Unavailable("output_not_permitted", host_outcome=outcome)
            return outcome
        if self.current is None:
            if not self.queue:
                raise Unavailable("missing_context", detail="nothing_to_resume")
            self.autoplay = False
            self._advance(start=False)
            if self.current is None:
                raise Unavailable("waiting_for_item", queue=self.queue_projection())
        item = self.current
        if item.state != "ready":
            raise Unavailable(
                "not_offline_ready", item=item.public(), alternatives=["pl_listen"]
            )
        if item.kind == "newspaper" and self.retention.is_expired(self._record(item)):
            raise Unavailable("not_offline_ready", detail="expired")
        self._cancel_resume()
        ticket = None if authorized else self.host.request_start(item.kind, activation)
        self._resume_ticket = ticket
        generation = self.generation

        def go() -> None:
            if self.current is not item or self.generation != generation:
                return
            if ticket is not None:
                if self._resume_ticket is not ticket:
                    return
                self._resume_ticket = None
            if self._started and position != "interruption":
                self._authorize(item)
                self.player.resume()
                self.autoplay = True
                self._lease_current()
                self.revision += 1
            else:
                self._play(item, item.start_seconds)

        if ticket is None:
            go()
            return "started"
        outcome = ticket.commit(go)
        if outcome in {"stale", "suspended"}:
            self._cancel_resume()
            raise Unavailable("output_not_permitted", host_outcome=outcome)
        return outcome

    def _lease_current(self) -> None:
        if self.current and self.current.artifact_id and self._lease is None:
            self._lease = self.artifacts.lease(
                self.current.artifact_id, f"reader:{self.current.queue_item_id}"
            )

    def seek_to(self, seconds: float, *, remember: bool = True) -> float:
        item = self._require_current()
        record = self._record(item)
        duration = record.duration_seconds or 0.0
        lower = item.range_start or 0.0
        upper = item.range_end if item.range_end is not None else duration
        target = min(max(lower, seconds), upper)
        if remember:
            self.undo_anchor = self.position()
        if self._started:
            self.player.seek(target)
        else:
            item.start_seconds = target
        self.revision += 1
        self._checkpoint(force=True, position=target)
        return target

    def undo_seek(self) -> float:
        if self.undo_anchor is None:
            raise Unavailable("missing_context", detail="no_seek_to_undo")
        anchor, self.undo_anchor = self.undo_anchor, None
        here = self.position()
        target = self.seek_to(anchor, remember=False)
        self.undo_anchor = here
        return target

    def replay(self, seconds: float, activation: object | None = None) -> Json:
        """Prepare a replay while silent, then request the host's explicit start."""
        item = self._require_current()
        anchor = self.position() or 0.0
        if self.interruption and self.interruption.get("entity_id") == item.entity_id:
            anchor = float(self.interruption["seconds"])
        self.pause()
        start = max(item.range_start or 0.0, anchor - seconds)
        self.seek_to(start, remember=False)
        self.replay_anchor = anchor
        self.resume(None, activation)
        return {"from_source_seconds": start, "pause_at_source_seconds": anchor}

    def apply_settings(self, *, speed: float | None, volume: float | None) -> None:
        if speed is not None:
            self.settings.speed = speed
            self.player.set_speed(speed)
        if volume is not None:
            self.settings.volume = volume
            self.player.set_volume(volume)

    def set_timer(self, timer: Timer | None) -> None:
        self.timer = timer
        if self.pending is not None:
            self.pending.deadline = (
                timer.deadline if timer and timer.kind == "after" and timer.origin == "now" else None
            )
        self.revision += 1

    def poll_timers(self) -> None:
        timer = self.timer
        if (
            timer
            and timer.kind == "after"
            and timer.deadline is not None
            and self.clock.monotonic() >= timer.deadline
        ):
            self._expire_timer()

    def _expire_timer(self) -> None:
        if self.timer is None:
            return
        self.timer = None
        self.fence()
        stopped = self.pause()
        self._on_event({"kind": "pl_timer_elapsed", "stopped_audio": stopped, "revision": self.revision})

    def skip(self, activation: object | None = None) -> list[str]:
        """Move the plan while silent; a host ticket separately authorizes output."""
        self.pause()
        changed: list[str] = []
        if self.current:
            changed.append(self.current.queue_item_id)
            self.current = None
        elif self.queue:
            changed.append(self.queue.pop(0).queue_item_id)
        self._started = False
        self.player.stop()
        self._release_lease()
        self.waiting = False
        self.revision += 1
        self._advance(start=False)
        self._save_plan()
        if self.current is not None and self.current.state == "ready":
            self.resume(None, activation)
        return changed

    def remove(self, ids: list[str]) -> None:
        known = {item.queue_item_id for item in self.queue}
        if not set(ids) <= known:
            raise Unavailable("state_changed", unknown_queue_item_ids=sorted(set(ids) - known))
        self.queue = [item for item in self.queue if item.queue_item_id not in ids]
        self.revision += 1
        self._save_plan()

    def clear(self) -> list[str]:
        cleared = [item.queue_item_id for item in self.queue]
        self.queue = []
        self.revision += 1
        self._save_plan()
        return cleared

    def _require_current(self) -> PlanItem:
        if self.current is None or self.current.artifact_id is None:
            raise Unavailable("missing_context", detail="nothing_playing")
        return self.current

    def _record(self, item: PlanItem) -> ArtifactRecord:
        record = self.artifacts.get(item.artifact_id) if item.artifact_id else None
        if record is None:
            raise Unavailable("not_offline_ready", entity_id=item.entity_id)
        return record

    # ------------------------------------------------------------------ player listener
    def progress(self, seconds: float) -> None:
        item = self.current
        if item is None or not self._started:
            return
        if self.replay_anchor is not None and seconds >= self.replay_anchor:
            anchor, self.replay_anchor = self.replay_anchor, None
            self.player.pause()
            self.player.seek(anchor)
            self.autoplay = False
            self.revision += 1
            self._checkpoint(force=True, position=anchor)
            return
        if self.player.is_playing() and item.range_end is not None and seconds >= item.range_end:
            self._finish(item, seconds)
            return
        if (
            self.timer
            and self.timer.kind == "boundary"
            and self.timer.unit == "chapter"
            and self._crossed_chapter(item, seconds)
        ):
            self.timer = None
            self.pause()
            self._on_event({"kind": "pl_timer_elapsed", "boundary": "chapter"})
            return
        self.poll_timers()
        if self.policy.due(self._last_saved, seconds):
            self._checkpoint(position=seconds)

    def _crossed_chapter(self, item: PlanItem, seconds: float) -> bool:
        if self._last_saved is None or item.artifact_id is None:
            return False
        record = self.artifacts.get(item.artifact_id)
        if record is None:
            return False
        starts = [
            float(node["start_seconds"])
            for node in cast(list[Json], record.metadata.get("nodes", []))
            if node.get("kind") in {"chapter", "part"}
        ]
        return any(self._last_saved < start <= seconds for start in starts)

    def ended(self) -> None:
        item = self.current
        if item is None:
            return
        record = self.artifacts.get(item.artifact_id) if item.artifact_id else None
        end = item.range_end if item.range_end is not None else (
            record.duration_seconds if record and record.duration_seconds else 0.0
        )
        self._finish(item, end)

    def reject_book(self, item: PlanItem, reason: str) -> None:
        """Invalidate only this provisional copy, never a later play or its pending ticket."""
        if item is not self.current or item.state == "unavailable":
            return
        self._cancel_resume()
        self.autoplay = False
        self.waiting = True
        item.state = "unavailable"
        item.failure = {"reason": reason}
        if self._started:
            item.start_seconds = self.player.position()
            self.player.stop()
            self._started = False
        self._release_lease()
        self.last_error = {"code": "source_error", "reason": reason}
        self.revision += 1
        self._save_plan()
        self._on_event({"kind": "pl_playback_failed", "reason": reason})

    def failed(self, reason: str) -> None:
        if reason == "validation_failed" and self.current is not None:
            self.reject_book(self.current, reason)
            return
        self.last_error = {"code": "output_unavailable", "reason": reason}
        self.autoplay = False
        self._checkpoint(force=True)
        self.revision += 1
        self._on_event({"kind": "pl_playback_failed", "reason": reason})

    def _finish(self, item: PlanItem, seconds: float) -> None:
        if item is not self.current:
            return
        # Player controls synchronously report their final position. Detach the
        # completed item before invoking them so the same endpoint cannot finish
        # recursively or be attributed to the next item.
        self.current = None
        self._started = False
        self.replay_anchor = None
        if item.range_end is not None:
            self.player.pause()
        self.history.complete(item.identity, seconds=seconds)
        self._release_lease()
        self.player.stop()
        self.revision += 1
        boundary = self.timer.unit if self.timer and self.timer.kind == "boundary" else None
        next_item = self.queue[0] if self.queue else None
        stop_here = (
            boundary in {"article", "book", "chapter"}
            or (
                boundary == "edition"
                and next_item is not None
                and next_item.parent_id != item.parent_id
            )
            or self.settings.after_item == "stop"
        )
        if boundary and stop_here:
            self.timer = None
            self._on_event({"kind": "pl_timer_elapsed", "boundary": boundary})
        if stop_here or not self.autoplay:
            self.autoplay = False
            self._save_plan()
            self.retention.expire()
            return
        self._advance(start=True)
        self._save_plan()
        self.retention.expire()

    def _advance(self, *, start: bool) -> None:
        while self.queue:
            item = self.queue[0]
            if item.state == "unavailable":
                if "unavailable" in self.settings.skip:
                    self.queue.pop(0)
                    continue
                self.waiting = True
                self.autoplay = False
                self.revision += 1
                return
            if "completed" in self.settings.skip:
                record = self.history.get(item.entity_id)
                if record is not None and record.completion == "completed":
                    self.queue.pop(0)
                    continue
            if item.state != "ready":
                self.waiting = True
                self._on_advance()
                return
            if not start:
                self._authorize(item)
            self.current = self.queue.pop(0)
            self._started = False
            self._last_saved = None
            self.waiting = False
            if start:
                self._play(self.current, self.current.start_seconds)
            else:
                self.autoplay = False
                self.revision += 1
                self._save_plan()
            self._on_advance()
            return
        self.autoplay = False
        self.waiting = False

    # ------------------------------------------------------------------ checkpoints
    def _saved_seconds(self, item: PlanItem) -> float:
        record = self.history.get(item.entity_id)
        if record is not None and record.seconds is not None:
            return record.seconds
        return item.start_seconds

    def _checkpoint(self, *, force: bool = False, position: float | None = None) -> None:
        item = self.current
        if item is None or item.artifact_id is None:
            return
        seconds = position if position is not None else self.position()
        if seconds is None:
            return
        if not self._started and position is None:
            return
        if not force and not self.policy.due(self._last_saved, seconds):
            return
        anchor = None
        record = self.artifacts.get(item.artifact_id)
        node = self._node_at(record, seconds)
        if node is not None:
            anchor = {"node_id": node.get("node_id"), "path": node.get("path")}
        self.history.checkpoint(item.identity, seconds, anchor=anchor)
        self._last_saved = seconds
        self._save_plan()

    def _save_plan(self) -> None:
        if self.current is None and not self.queue:
            self.history.clear_plan("last")
            return
        self.history.save_plan("last", self.snapshot_plan())

    def snapshot_plan(self) -> Json:
        current: Json | None = None
        if self.current is not None:
            current = self.current.to_json()
            seconds = self.position()
            if seconds is not None:
                current["start_seconds"] = seconds
        return {
            "plan_id": self.plan_id,
            "selection_id": self.selection_id,
            "current": current,
            "queue": [item.to_json() for item in self.queue],
            "settings": self.settings.to_json(),
            "interruption": copy.deepcopy(self.interruption),
            "saved_at": self.clock.now().isoformat(),
        }

    def restore(self) -> None:
        """Restore the last plan exactly, always paused; never autoplay."""
        saved = self.history.load_plan("last")
        if not saved:
            return
        current = cast(Json | None, saved.get("current"))
        self.current = PlanItem.from_json(current) if current else None
        self.queue = [PlanItem.from_json(row) for row in cast(list[Json], saved.get("queue", []))]
        self.settings = Settings.from_json(cast(Json, saved.get("settings", {})))
        self.plan_id = cast(str | None, saved.get("plan_id"))
        self.interruption = cast(Json | None, saved.get("interruption"))
        for item in ([self.current] if self.current else []) + self.queue:
            if item.state == "preparing":
                item.state = "pending"
            if item.artifact_id and self.artifacts.get(item.artifact_id) is None:
                item.state = "unavailable"
                item.failure = {"reason": "not_offline_ready", "detail": "artifact_missing"}
        if self.current is not None:
            record = self.history.get(self.current.entity_id)
            if record is not None and record.seconds is not None:
                self.current.start_seconds = max(self.current.start_seconds, record.seconds)
        self.autoplay = False
        self._started = False
        self.revision += 1

    def close(self) -> None:
        self.autoplay = False
        self._cancel_resume()
        try:
            self._checkpoint(force=True)
        finally:
            self.player.stop()
            self._release_lease()


def clamp_speed(value: float) -> float:
    return min(SPEED_RANGE[1], max(SPEED_RANGE[0], value))


def any_json(value: Any) -> Json:
    return cast(Json, value)
