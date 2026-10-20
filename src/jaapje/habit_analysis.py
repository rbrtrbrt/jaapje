"""Startup-owned nightly analysis; timer and administrator share one admission lock."""

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Literal

from google import genai

from .habit_extraction import (
    DEFAULT_CONFIG,
    LOCAL_ZONE,
    MISSION_PATH,
    ExtractionConfig,
    ExtractionFailed,
    MissionError,
    extract_habits,
    read_mission,
    reconstruct_log,
)
from .health import RuntimeHealth
from .lifecycle import Cleanup, blocking
from .memory import AnalysisStatus, HabitsUnreadable, MemoryWorker, merge_habits
from .transcript import TranscriptConfig, read_transcripts


def _now() -> datetime:
    return datetime.now(UTC)


def midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, LOCAL_ZONE)


def next_run(now: datetime) -> datetime:
    """Construct local wall times, not 24-hour intervals (23/25-hour DST days)."""
    local = now.astimezone(LOCAL_ZONE)
    day = local.date()
    candidate = datetime.combine(day, time(3), LOCAL_ZONE)
    if candidate <= local:
        candidate = datetime.combine(day + timedelta(days=1), time(3), LOCAL_ZONE)
    return candidate


def _reason(value: str | None) -> str:
    # The SDK class suffix is not arbitrary exception text; normalize it to a
    # fixed category rather than persisting provider messages or class names.
    if value and value.startswith("extraction_error:"):
        return "extraction_provider_error"
    allowed = {
        "extraction_timeout",
        "invalid_configuration",
        "prompt_budget_exceeded",
        "malformed_schema",
        "missing_mission",
        "state_corrupt",
        "split_topic",
        "undecodable",
        "timeout",
        "busy",
        "unavailable",
        "record_changed",
        "storage_error",
        "outcome_uncertain",
        "analysis_cancelled",
    }
    return value if value in allowed else "analysis_failure"


type StartResult = Literal[
    "started", "busy", "already_attempted", "disabled", "stopped", "unavailable"
]


class HabitAnalysis:
    """Own the timer, manual tasks and text clients independently of Live sessions.

    Initialize once before serve/request_run. request_run is immediate, suitable
    for HTTP handlers marshalled onto the application event loop. trigger awaits
    the same date-deduplicated runner. No retries, including restart that date.
    """

    def __init__(
        self,
        memory: MemoryWorker,
        persistence: TranscriptConfig | None,
        client_factory: Callable[[], genai.Client],
        *,
        health: RuntimeHealth | None = None,
        mission: Path = MISSION_PATH,
        extraction_config: ExtractionConfig = DEFAULT_CONFIG,
        clock: Callable[[], datetime] = _now,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._memory = memory
        self._persistence = persistence
        self._client_factory = client_factory
        self._health = health
        self._mission = mission
        self._config = extraction_config
        self._clock = clock
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._status = AnalysisStatus()
        self._attempt_failure_streak = 0
        self._ready = False
        self._stopping = False
        self._state_available = True
        self._active: asyncio.Task[object] | None = None
        self._manual: asyncio.Task[AnalysisStatus] | None = None
        self._timer: asyncio.Task[None] | None = None
        self._publishing: tuple[str, ...] = ()
        self._refresh()

    @property
    def enabled(self) -> bool:
        return self._persistence is not None and self._persistence.learning

    async def initialize(self) -> None:
        saved = await self._memory.read_analysis_state()
        self._ready = True
        if saved is None:
            self._state_available = False
            self._status = replace(
                self._status, outcome="failed", failure_reason="analysis_state_unavailable"
            )
        else:
            self._status = saved
            if saved.outcome == "running":
                # Admission durably counts an interrupted attempt once. It must
                # not become an invented success or a same-night retry.
                self._status = replace(
                    saved, outcome="failed", failure_reason="analysis_interrupted"
                )
                await self._persist()
        self._refresh()

    def snapshot(self) -> dict[str, object]:
        return {**self._status.snapshot(), "state": self._state()}

    def _state(self) -> str:
        if self._stopping:
            return "stopped"
        if not self.enabled:
            return "disabled"
        if not self._state_available:
            return "unavailable"
        return (
            "running"
            if self._lock.locked() or (self._manual is not None and not self._manual.done())
            else "idle"
        )

    def _refresh(self) -> None:
        if self._health is not None:
            self._health.habit_analysis(self._status, state=self._state())

    async def _persist(self) -> bool:
        result = await self._memory.write_analysis_state(self._status)
        if result.status != "ok":
            self._state_available = False
            self._status = replace(
                self._status,
                outcome="failed",
                failure_reason="analysis_state_unavailable",
                failure_streak=max(self._status.failure_streak, self._attempt_failure_streak),
            )
            self._refresh()
            return False
        self._refresh()
        return True

    def request_run(self) -> StartResult:
        if self._stopping:
            return "stopped"
        if not self.enabled:
            return "disabled"
        if not self._ready or not self._state_available:
            return "unavailable"
        if self._lock.locked() or (self._manual is not None and not self._manual.done()):
            return "busy"
        if (
            self._status.attempt_date is not None
            and self._status.attempt_date >= self._clock().astimezone(LOCAL_ZONE).date()
        ):
            return "already_attempted"
        self._manual = asyncio.create_task(self.trigger(), name="habit-analysis-manual")
        self._manual.add_done_callback(self._manual_done)
        self._refresh()
        return "started"

    def _manual_done(self, task: asyncio.Task[AnalysisStatus]) -> None:
        if not task.cancelled() and task.exception() is not None:
            self._status = replace(
                self._status, outcome="failed", failure_reason="analysis_failure"
            )
            self._state_available = False
        self._refresh()

    async def serve(self) -> None:
        self._timer = asyncio.current_task()
        try:
            while not self._stopping:
                now = self._clock().astimezone(LOCAL_ZONE)
                if now.hour >= 3:
                    await self.trigger()
                target = next_run(self._clock())
                delay = (target.astimezone(UTC) - self._clock().astimezone(UTC)).total_seconds()
                # Recheck wall clock at least every minute (clock adjustment).
                await self._sleep(max(0.01, min(delay, 60.0)))
        finally:
            self._timer = None

    async def trigger(self) -> AnalysisStatus:
        async with self._lock:
            if self._stopping or not self.enabled or not self._ready or not self._state_available:
                return self._status
            now = self._clock().astimezone(LOCAL_ZONE)
            today = now.date()
            if self._status.attempt_date is not None and self._status.attempt_date >= today:
                return self._status
            self._active = asyncio.current_task()
            previous = self._status
            self._attempt_failure_streak = previous.failure_streak + 1
            # Pessimistic durable admission: a crash cannot erase a failed night.
            self._status = replace(
                previous,
                attempt_at=now,
                attempt_date=today,
                attempt_cutoff=today,
                outcome="running",
                failure_streak=previous.failure_streak + 1,
                failure_reason="analysis_interrupted",
                published=(),
                failed=(),
                uncertain=(),
                rejections=(),
            )
            try:
                if not await self._persist():
                    return self._status
                await self._analyse(today, previous)
            except asyncio.CancelledError:
                self._status = replace(
                    self._status, outcome="failed", failure_reason="analysis_cancelled"
                )
                # An already submitted native publication may settle; the worker
                # bars racing mutations. Never describe that outcome as absent.
                if self._memory.snapshot()["unsettled_writes"]:
                    self._status = replace(
                        self._status, uncertain=self._publishing or ("state/habits.md",)
                    )
                await self._persist()
                raise
            except MissionError:
                self._status = replace(
                    self._status, outcome="failed", failure_reason="missing_mission"
                )
                await self._persist()
            except OSError:
                self._status = replace(
                    self._status, outcome="failed", failure_reason="diagnostic_log_unavailable"
                )
                await self._persist()
            except Exception:
                self._status = replace(
                    self._status, outcome="failed", failure_reason="analysis_failure"
                )
                await self._persist()
            finally:
                self._active = None
                self._publishing = ()
                self._refresh()
            return self._status

    async def _analyse(self, cutoff: date, previous: AnalysisStatus) -> None:
        snapshot = await self._memory.read_habits()
        if isinstance(snapshot, HabitsUnreadable):
            self._status = replace(
                self._status, outcome="failed", failure_reason=_reason(snapshot.reason)
            )
            await self._persist()
            return
        assert self._persistence is not None
        persistence = self._persistence
        rolling = cutoff - timedelta(days=28)
        uncovered = previous.success_cutoff
        if uncovered is None and previous.failure_streak:
            uncovered = previous.window_start or previous.attempt_cutoff
        requested = min(rolling, uncovered) if uncovered is not None else rolling
        retention = cutoff - timedelta(days=self._persistence.retention_days)
        domain_floor = snapshot.state.scope_floors.get("habits")
        floor = domain_floor + timedelta(days=1) if domain_floor is not None else retention
        start = max(requested, retention, floor)
        self._status = replace(
            self._status,
            generation=snapshot.state.generation,
            window_start=start,
            retention_gap=requested < retention,
        )
        if not await self._persist():
            return
        mission, log = await blocking(
            lambda: (
                read_mission(self._mission),
                reconstruct_log(
                    read_transcripts(
                        persistence.directory, since=midnight(start), until=midnight(cutoff)
                    )
                ),
            ),
            timeout=60.0,
        )
        # Source dates are determined from completed user input, not terminal
        # timestamps or assistant context crossing the frozen midnight.
        log = replace(
            log, turns=tuple(t for t in log.turns if start <= t.observation_date < cutoff)
        )
        self._status = replace(
            self._status,
            generation=snapshot.state.generation,
            window_start=start,
            retention_gap=requested < retention,
            skipped_lines=log.skipped_lines,
            sequence_gaps=log.sequence_gaps,
            damaged_turns=log.damaged_turns,
        )
        if log.completed_user_turns < 10 or len(log.source_dates) < 3:
            await self._skip("skipped_insufficient_evidence", previous)
            return
        client = self._client_factory()
        cleanup = Cleanup()
        try:
            extraction = await extract_habits(client, snapshot, log, mission, cutoff, self._config)
        finally:
            # Both SDK handles are independently attempted, even on cancellation
            # or a broken async closer. Native close cannot stall the event loop.
            await cleanup.run("analysis async client", client.aio.aclose())
            await cleanup.run("analysis sync client", blocking(client.close))
        if cleanup.errors:
            raise ExceptionGroup("analysis client cleanup failed", cleanup.errors)
        current = asyncio.current_task()
        if self._stopping or (current is not None and current.cancelling()):
            raise asyncio.CancelledError
        if isinstance(extraction, ExtractionFailed):
            self._status = replace(
                self._status, outcome="failed", failure_reason=_reason(extraction.reason)
            )
            await self._persist()
            return
        plan = merge_habits(snapshot, extraction.observations, cutoff)
        reasons = Counter(extraction.rejection_counts()) + Counter(plan.rejection_counts())
        self._status = replace(self._status, rejections=tuple(sorted(reasons.items())))
        if not plan.accepted:
            await self._skip("skipped_no_eligible_candidates", previous)
            return
        if self._stopping:
            raise asyncio.CancelledError
        self._publishing = tuple(f"habits/{topic}" for topic in sorted(plan.texts)) + (
            "state/habits.md",
        )
        # Journal the intent before handing work to a native thread. A crash or
        # shutdown cannot erase uncertainty about topics already being written.
        self._status = replace(self._status, uncertain=self._publishing)
        if not await self._persist():
            return
        if self._stopping:
            raise asyncio.CancelledError
        publication = await self._memory.publish_habits(plan)
        if publication.outcome == "uncertain" and not publication.uncertain:
            publication = replace(publication, uncertain=self._publishing)
        self._publishing = ()
        success = publication.outcome in {"published", "unchanged"}
        self._status = replace(
            self._status,
            outcome="success" if success else "failed",
            success_at=self._clock() if success else previous.success_at,
            success_cutoff=cutoff if success else previous.success_cutoff,
            failure_streak=0 if success else self._status.failure_streak,
            failure_reason=None if success else _reason(publication.reason),
            published=publication.published,
            failed=tuple(name for name, _ in publication.failed),
            uncertain=publication.uncertain,
        )
        await self._persist()

    async def _skip(self, outcome: str, previous: AnalysisStatus) -> None:
        self._status = replace(
            self._status,
            outcome=outcome,
            failure_streak=previous.failure_streak,
            failure_reason=previous.failure_reason,
        )
        await self._persist()

    def request_shutdown(self) -> None:
        self._stopping = True
        for task in {self._active, self._manual, self._timer}:
            if (
                task is not None
                and task is not asyncio.current_task()
                and not task.done()
                and not task.cancelling()
            ):
                task.cancel()
        self._refresh()

    async def close(self) -> None:
        self.request_shutdown()
        tasks = {
            task
            for task in (self._active, self._manual, self._timer)
            if task is not None and task is not asyncio.current_task()
        }
        if tasks:
            done, pending = await asyncio.wait(tasks, timeout=6.0)
            for task in done:
                if not task.cancelled():
                    task.result()
            if pending:
                raise TimeoutError("analysis shutdown uncertain")
