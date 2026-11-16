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
from .memory import (
    HABIT_STATE_RECORD,
    AnalysisStatus,
    AnalysisWrite,
    HabitPlan,
    HabitPublication,
    HabitsUnreadable,
    MemoryWorker,
    analysis_category,
    habit_plan_changes,
    merge_habits,
)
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
    # The SDK class suffix is not arbitrary exception text, but neither is it
    # a fixed category: never persist provider class names.
    if value and value.startswith("extraction_error:"):
        return "extraction_provider_error"
    return analysis_category(value) or "analysis_failure"


_PUBLICATION_FAILURES = {
    "partial": ("partial", "partial_publication"),
    "uncertain": ("uncertain", "publication_uncertain"),
}
"""Publication outcomes that are classes of their own; the rest are ``failed``."""


type StartResult = Literal["started", "busy", "disabled", "stopped", "unavailable"]


class HabitAnalysis:
    """Own the timer, manual tasks and text clients independently of Live sessions.

    Initialize once before serve/request_run. request_run is immediate, suitable
    for HTTP handlers marshalled onto the application event loop: an explicit
    manual run, admitted whenever no run holds the lock, never deduplicated by
    date. serve/trigger() run the 03:00 schedule once per local date, whatever
    manual runs happened that day. All runs share one lock and each freezes its
    own cutoff. No automatic retries, including restart that date.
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
        self._status: AnalysisStatus = AnalysisStatus()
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

    @property
    def mission(self) -> Path:
        """The configured mission file every run reads; the admin editor's only target."""
        return self._mission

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

    async def repair_state(self) -> AnalysisWrite:
        """Administrator repair of missing/corrupt operational status (D15).

        Replaces it with a record claiming no success, coverage or scheduled
        date: the next run reads the rolling window again, and replay floors
        live in the habit state, so old evidence cannot count twice. A no-op
        (``ok``) while status is available; ``busy`` while a run holds the lock.
        """
        if self._state_available:
            return "ok"
        if self._stopping or self._lock.locked():
            return "busy"
        repaired = AnalysisStatus(outcome="failed", failure_reason="analysis_state_repaired")
        written = await self._memory.write_analysis_state(repaired)
        if written == "ok":
            self._status = repaired
            self._state_available = True
        self._refresh()
        return written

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
        return self._committed(await self._memory.write_analysis_state(self._status))

    def _committed(self, written: AnalysisWrite) -> bool:
        if written == "ok":
            self._refresh()
            return True
        if written == "busy":
            # Nothing was written, so durable state is intact and analysis stays
            # available. The run is no better than its durable admission.
            self._status = replace(
                self._status,
                outcome="failed",
                failure_reason=self._status.failure_reason
                if self._status.outcome == "failed"
                else "busy",
                failure_streak=max(self._status.failure_streak, self._attempt_failure_streak),
            )
        else:
            self._state_available = False
            self._status = replace(
                self._status,
                outcome="failed",
                failure_reason="analysis_state_unavailable",
                failure_streak=max(self._status.failure_streak, self._attempt_failure_streak),
            )
        self._refresh()
        return False

    def request_run(self) -> StartResult:
        if self._stopping:
            return "stopped"
        if not self.enabled:
            return "disabled"
        if not self._ready or not self._state_available:
            return "unavailable"
        if self._lock.locked() or (self._manual is not None and not self._manual.done()):
            return "busy"
        self._manual = asyncio.create_task(self.trigger(manual=True), name="habit-analysis-manual")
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

    async def trigger(self, *, manual: bool = False) -> AnalysisStatus:
        """Run once now (``manual``) or as the schedule's run for today's date."""
        try:
            async with self._lock:
                return await self._attempt(manual)
        finally:
            # After release: health must not keep reporting a finished run.
            self._refresh()

    async def _attempt(self, manual: bool) -> AnalysisStatus:
        if self._stopping or not self.enabled or not self._ready or not self._state_available:
            return self._status
        now = self._clock().astimezone(LOCAL_ZONE)
        today = now.date()
        scheduled = self._status.scheduled_date
        if not manual and scheduled is not None and scheduled >= today:
            return self._status
        assert self._persistence is not None
        self._active = asyncio.current_task()
        previous = self._status
        self._attempt_failure_streak = previous.failure_streak + 1
        # Healthy runs cover their window; only failed nights since the last
        # one leave source days uncovered (before any healthy run, back to the
        # first failed window, recorded at its admission).
        uncovered = (
            previous.covered_cutoff
            if previous.covered_cutoff is not None
            else previous.window_start
        )
        rolling = today - timedelta(days=28)
        requested = min(rolling, uncovered) if uncovered is not None else rolling
        retention = today - timedelta(days=self._persistence.retention_days)
        # Pessimistic durable admission: a crash cannot erase a failed night.
        self._status = replace(
            previous,
            attempt_at=now,
            attempt_date=today,
            scheduled_date=scheduled if manual else today,
            attempt_cutoff=today,
            window_start=max(requested, retention),
            retention_gap=requested < retention,
            outcome="running",
            failure_streak=previous.failure_streak + 1,
            failure_reason="analysis_interrupted",
            published=(),
            failed=(),
            uncertain=(),
            rejections=(),
        )
        try:
            written = await self._memory.write_analysis_state(self._status)
            if written == "busy":
                # Refused before anything was written: the scheduled date
                # stays unclaimed; the timer re-admits at its next minute check.
                self._status = replace(previous, outcome="busy")
                return self._status
            if not self._committed(written):
                return self._status
            await self._analyse(today, previous)
        except asyncio.CancelledError:
            # A submitted native publication may settle; the worker bars
            # racing mutations. Never describe that outcome as absent.
            self._status = replace(
                self._status,
                outcome="failed",
                failure_reason="analysis_cancelled",
                uncertain=self._publishing,
            )
            await self._persist()
            raise
        except MissionError:
            self._status = replace(self._status, outcome="failed", failure_reason="missing_mission")
            await self._persist()
        except TimeoutError:
            self._status = replace(self._status, outcome="failed", failure_reason="timeout")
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
        return self._status

    async def _analyse(self, cutoff: date, previous: AnalysisStatus) -> None:
        snapshot = await self._memory.read_habits()
        if isinstance(snapshot, HabitsUnreadable):
            self._status = replace(
                self._status, outcome="failed", failure_reason=_reason(snapshot.reason)
            )
            await self._persist()
            return
        assert self._persistence is not None and self._status.window_start is not None
        persistence = self._persistence
        domain_floor = snapshot.state.scope_floors.get("habits")
        start = self._status.window_start
        if domain_floor is not None:
            start = max(start, domain_floor + timedelta(days=1))
        self._status = replace(
            self._status, generation=snapshot.state.generation, window_start=start
        )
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
            skipped_lines=log.skipped_lines,
            sequence_gaps=log.sequence_gaps,
            damaged_turns=log.damaged_turns,
        )
        if log.completed_user_turns < 10 or len(log.source_dates) < 3:
            # No extraction-derived publication, but due expiry and floors of
            # vanished habits are still published (D14).
            housekeeping = merge_habits(snapshot, (), cutoff)
            await self._publish(housekeeping, previous, cutoff, "skipped_insufficient_evidence")
            return
        client = self._client_factory()
        cleanup = Cleanup()
        try:
            extraction = await extract_habits(client, snapshot, log, mission, cutoff, self._config)
        finally:
            # Both SDK handles are independently attempted, even on cancellation
            # during either stage or a broken async closer. Native close cannot
            # stall the event loop.
            try:
                await cleanup.run("analysis async client", client.aio.aclose())
            finally:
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
        healthy = "success" if plan.accepted else "skipped_no_eligible_candidates"
        await self._publish(plan, previous, cutoff, healthy)

    async def _publish(
        self, plan: HabitPlan, previous: AnalysisStatus, cutoff: date, healthy: str
    ) -> None:
        """Publish ``plan`` if it changes anything; record ``healthy`` unless
        publication fails. Only success clears the failure streak; healthy
        skips neither increment nor clear it."""
        if self._stopping:
            raise asyncio.CancelledError
        publication = HabitPublication("unchanged")
        if habit_plan_changes(plan):
            records = tuple(f"habits/{topic}" for topic in sorted(plan.texts)) + (
                HABIT_STATE_RECORD,
            )
            # Journal the intent before handing work to a native thread. A crash
            # or shutdown cannot erase uncertainty about topics being written.
            self._status = replace(self._status, uncertain=records)
            if not await self._persist():
                return
            if self._stopping:
                raise asyncio.CancelledError

            def abandoned(started: bool) -> None:
                if not started:
                    self._publishing = ()  # withdrawn from the queue: nothing written

            self._publishing = records
            publication = await self._memory.publish_habits(plan, abandoned=abandoned)
            if publication.outcome == "uncertain" and not publication.uncertain:
                publication = replace(publication, uncertain=records)
            self._publishing = publication.uncertain
        written = {
            "published": publication.published,
            "failed": tuple(name for name, _ in publication.failed),
            "uncertain": publication.uncertain,
        }
        if publication.outcome not in {"published", "unchanged"}:
            outcome, reason = _PUBLICATION_FAILURES.get(
                publication.outcome, ("failed", _reason(publication.reason))
            )
            self._status = replace(self._status, outcome=outcome, failure_reason=reason, **written)
        elif healthy == "success":
            self._status = replace(
                self._status,
                outcome="success",
                success_at=self._clock(),
                success_cutoff=cutoff,
                covered_cutoff=cutoff,
                failure_streak=0,
                failure_reason=None,
                **written,
            )
        else:
            self._status = replace(
                self._status,
                outcome=healthy,
                covered_cutoff=cutoff,
                failure_streak=previous.failure_streak,
                failure_reason=previous.failure_reason,
                **written,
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
