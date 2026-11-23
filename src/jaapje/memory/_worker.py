"""Bounded storage worker: memory I/O off the event-loop and PortAudio threads.

One daemon thread runs every store operation, so application writers are
serialized. A caller's timeout cannot cancel native I/O already in progress:
such a write reports ``outcome_uncertain`` and bars further mutations until it
settles. A timed-out operation that never started is withdrawn and reported
``unavailable`` (nothing changed).
"""

import asyncio
import concurrent.futures
import logging
import threading
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

from ..provenance import CallContext
from . import _mission
from ._admin import AdminDomain, RawRecord
from ._admin_edit import AdminCommand
from ._analysis_state import AnalysisStatus
from ._context import UNAVAILABLE_INSTRUCTION
from ._habit_merge import HabitPlan, HabitSnapshot
from ._habit_publish import HabitPublication, HabitsUnreadable
from ._habits import HabitReview
from ._preferences import EffectivePreference
from ._progress import CurrentProgress, ProgressSnapshot, ProjectionResult
from ._results import (
    MemoryContext,
    MemoryResult,
    outcome_uncertain,
    read_unavailable,
    unavailable,
)
from ._store import MemoryCommand, MemoryStore

logger = logging.getLogger(__name__)

STORAGE_TIMEOUT_SECONDS = 3.0
HABIT_TIMEOUT_SECONDS = 60.0
"""Habit publication backs up and replaces up to six topics plus the state,
each fsynced, on the SD card: far more than one voice write."""
QUEUE_CAPACITY = 8

type _Job = tuple[Callable[[MemoryStore], Any], concurrent.futures.Future[Any]]
type _Channel = Literal["initialize", "write", "read", "lookup", "projection", "progress"]
"""``read`` is session-context assembly; ``lookup`` is ``readMemory``;
``projection`` provider progress projection; ``progress`` the trusted
current-progress source of the summaries."""
type AnalysisWrite = Literal["ok", "busy", "unavailable", "uncertain"]
"""``busy``: refused before anything was written (an unsettled mutation, a
full or closing queue, or a deadline before the write started), so a retry
is safe. ``unavailable``: storage refused it; ``uncertain``: it may persist."""


def _utc_now() -> datetime:
    return datetime.now(UTC)


class _RejectedError(Exception):
    def __init__(self, category: str) -> None:
        super().__init__(category)
        self.category = category


class _DeadlineError(Exception):
    def __init__(self, *, started: bool) -> None:
        super().__init__("memory operation timed out")
        self.started = started


def _consume(task: asyncio.Future[Any]) -> None:
    if not task.cancelled():
        task.exception()


class MemoryWorker:
    """Async facade over ``MemoryStore`` for the runtime and tool handlers.

    ``clock`` supplies the ``now`` passed to ``initialize``/``session_context``;
    writes take their time from ``CallContext.input_at`` instead. ``snapshot()``
    is health-safe: states, counts and fixed categories only, never paths,
    keys, values or exception text.
    """

    def __init__(
        self,
        store: MemoryStore,
        *,
        clock: Callable[[], datetime] = _utc_now,
        timeout: float = STORAGE_TIMEOUT_SECONDS,
        habit_timeout: float = HABIT_TIMEOUT_SECONDS,
        capacity: int = QUEUE_CAPACITY,
    ) -> None:
        self._store = store
        self._clock = clock
        self._timeout = timeout
        self._habit_timeout = habit_timeout
        self._capacity = capacity
        self._condition = threading.Condition()
        self._queue: deque[_Job] = deque()
        self._closing = False
        self._unsettled = 0
        self._initialized: bool | None = None
        # Startup sees every fixed topic; each connection rescans preferences.
        self._skeleton_conflicts: frozenset[str] = frozenset()
        self._context_conflicts: frozenset[str] = frozenset()
        # Each channel's failure clears only on that channel's next success.
        self._failures: dict[_Channel, str] = {}
        self._counters = {
            "writes": 0,
            "write_failures": 0,
            "uncertain_writes": 0,
            "rejected": 0,
            "read_failures": 0,
            "lookup_failures": 0,
            "projections": 0,
            "projection_failures": 0,
            "progress_failures": 0,
        }
        self._progress_source: Callable[[], CurrentProgress] | None = None
        self._thread = threading.Thread(target=self._run, name="memory-storage", daemon=True)
        self._thread.start()

    async def initialize(self) -> MemoryResult:
        now = self._clock()
        try:
            result: MemoryResult = await self._submit(
                lambda store: store.initialize(now), mutation=True
            )
        except _RejectedError as exc:
            result = unavailable(exc.category)
        except _DeadlineError as exc:
            result = outcome_uncertain() if exc.started else unavailable("timeout")
        except Exception as exc:
            logger.error("[Geheugen] Initialiseren mislukt (%s)", type(exc).__name__)
            result = unavailable("storage_error")
        initialized = result.status in {"ok", "conflict"}
        with self._condition:
            self._initialized = initialized
            if initialized:
                self._failures.pop("initialize", None)
                self._skeleton_conflicts = frozenset(
                    f"split_topic:{record}" for record in result.choices
                )
            else:
                self._failures["initialize"] = result.status
        if not initialized:
            logger.error("[Geheugen] Initialiseren mislukt (%s)", result.status)
        return result

    async def apply(self, command: MemoryCommand, context: CallContext) -> MemoryResult:
        return await self._write(lambda store: store.apply(command, context))

    async def admin_apply(self, command: AdminCommand) -> MemoryResult:
        """Administrator-only mutation; the worker supplies the reset clock."""
        now = self._clock()
        return await self._write(lambda store: store.admin_apply(command, now))

    async def set_pinned(
        self, record: str, pinned: bool, *, revision: str | None = None
    ) -> MemoryResult:
        """Administrator pin/unpin (``MemoryStore.set_pinned``), serialized
        with every other writer; never exposed to Gemini."""
        return await self._write(lambda store: store.set_pinned(record, pinned, revision=revision))

    async def _write(self, operation: Callable[[MemoryStore], MemoryResult]) -> MemoryResult:
        with self._condition:
            busy = self._unsettled > 0
        if busy:
            self._failed("write", "busy", "rejected")
            return unavailable("busy")
        try:
            result: MemoryResult = await self._submit(operation, mutation=True)
        except _RejectedError as exc:
            self._failed("write", exc.category, "rejected")
            return unavailable(exc.category)
        except _DeadlineError as exc:
            if exc.started:
                self._failed("write", "write_timeout", "uncertain_writes")
                return outcome_uncertain()
            self._failed("write", "timeout", "rejected")
            return unavailable("timeout")
        except Exception as exc:
            logger.error("[Geheugen] Opslaan mislukt (%s)", type(exc).__name__)
            self._failed("write", "write_error", "uncertain_writes")
            return outcome_uncertain()
        if result.status == "unavailable":
            self._failed("write", "write_unavailable", "write_failures")
        elif result.status == "outcome_uncertain":
            self._failed("write", "write_uncertain", "uncertain_writes")
        elif result.status == "partial_failure":
            self._failed("write", "write_partial", "write_failures")
        elif result.status == "ok":
            with self._condition:
                self._counters["writes"] += 1
                self._failures.pop("write", None)
        return result

    def set_progress_source(self, source: Callable[[], CurrentProgress] | None) -> None:
        """The host/provider callable returning trusted current progress for
        each connection's summaries (focus and last-emitted state). Called on
        the event loop before every context assembly; it must not block. A
        source that raises makes the summaries say "unknown"."""
        self._progress_source = source

    def _current_progress(self) -> CurrentProgress | None:
        source = self._progress_source
        if source is None:
            return None
        try:
            progress = source()
        except Exception as exc:
            logger.warning("[Geheugen] Voortgang onbekend (%s)", type(exc).__name__)
            self._failed("progress", "progress_unavailable", "progress_failures")
            return None
        with self._condition:
            self._failures.pop("progress", None)
        return progress

    async def session_context(self) -> MemoryContext | None:
        """The current memory context, or None when storage cannot be read."""
        now = self._clock()
        progress = self._current_progress()
        try:
            context: MemoryContext = await self._submit(
                lambda store: store.session_context(now, progress), mutation=False
            )
        except Exception as exc:
            category = exc.category if isinstance(exc, _RejectedError) else "read_unavailable"
            logger.error("[Geheugen] Lezen mislukt (%s)", type(exc).__name__)
            self._failed("read", category, "read_failures")
            return None
        with self._condition:
            self._context_conflicts = context.conflicts
            self._failures.pop("read", None)
        return context

    def submit_progress(
        self, snapshot: ProgressSnapshot
    ) -> concurrent.futures.Future[ProjectionResult]:
        """Queue one trusted provider snapshot for projection; callable from
        any thread, never blocks or raises. The returned future always
        resolves to a ``ProjectionResult`` (failures included) and every
        failure shows in health (channel ``projection``). Provider history
        stays the authority: a dropped or failed projection is rebuilt by a
        later snapshot for the same identity."""
        outcome: concurrent.futures.Future[ProjectionResult] = concurrent.futures.Future()
        job: concurrent.futures.Future[ProjectionResult] = concurrent.futures.Future()
        with self._condition:
            if self._closing:
                refused = "closed"
            elif self._unsettled:
                refused = "busy"
            elif len(self._queue) >= self._capacity:
                refused = "queue_full"
            else:
                refused = None
                now = self._clock()
                self._queue.append(
                    (lambda store: store.apply_progress_snapshot(snapshot, now), job)
                )
                self._condition.notify()
        if refused is not None:
            outcome.set_result(self._projected(ProjectionResult(status="unavailable", reason=refused)))
            return outcome

        def settle(done: concurrent.futures.Future[ProjectionResult]) -> None:
            try:
                result = done.result()
            except Exception as exc:
                logger.error("[Geheugen] Voortgang projecteren mislukt (%s)", type(exc).__name__)
                result = ProjectionResult(status="unavailable", reason="projection_error")
            outcome.set_result(self._projected(result))

        job.add_done_callback(settle)
        return outcome

    def _projected(self, result: ProjectionResult) -> ProjectionResult:
        with self._condition:
            if result.failed:
                self._failures["projection"] = result.reason or result.status
                self._counters["projection_failures"] += 1
            elif result.status != "stale":
                self._failures.pop("projection", None)
                self._counters["projections"] += 1
        return result

    async def effective_preference(self, key: str) -> EffectivePreference:
        """``MemoryStore.effective_preference`` for consumers (players, host);
        ``unavailable`` when storage cannot be read in time."""
        try:
            return await self._submit(
                lambda store: store.effective_preference(key), mutation=False
            )
        except (_RejectedError, _DeadlineError, OSError) as exc:
            logger.warning("[Geheugen] Voorkeur lezen mislukt (%s)", type(exc).__name__)
            return EffectivePreference(
                key=key, status="unavailable", message="De voorkeuren konden niet gelezen worden."
            )

    async def repair_note_state(self, next_id: int) -> MemoryResult:
        """Administrator repair of note allocation state (``MemoryStore``),
        serialized with every other writer; never exposed to Gemini."""
        return await self._write(lambda store: store.repair_note_state(next_id))

    async def repair_habit_state(self, today: date) -> MemoryResult:
        """Administrator repair of habit analysis state (``MemoryStore``),
        serialized with every other writer; never exposed to Gemini."""
        return await self._write(lambda store: store.repair_habit_state(today))

    async def read(self, indexed_path: str) -> MemoryResult:
        """``readMemory`` (health channel ``lookup``). Reads are never barred by
        an unsettled write; a failure is reported as a lookup failure, never as
        an absent record."""
        try:
            result: MemoryResult = await self._submit(
                lambda store: store.read(indexed_path), mutation=False
            )
        except Exception as exc:
            category = exc.category if isinstance(exc, _RejectedError) else "lookup_unavailable"
            logger.error("[Geheugen] Opzoeken mislukt (%s)", type(exc).__name__)
            self._failed("lookup", category, "lookup_failures")
            return read_unavailable()
        if result.status == "unavailable":
            self._failed("lookup", "lookup_unavailable", "lookup_failures")
        else:
            with self._condition:
                self._failures.pop("lookup", None)
        return result

    async def admin_overview(self) -> tuple[AdminDomain, ...] | None:
        """The admin panel's listing of every domain, or None when storage
        cannot be read. Administrator reads are not a voice health channel:
        the panel shows their failures itself."""
        try:
            return await self._submit(lambda store: store.admin_overview(), mutation=False)
        except Exception as exc:
            logger.warning("[Geheugen] Beheeroverzicht mislukt (%s)", type(exc).__name__)
            return None

    async def read_raw(self, path: str) -> RawRecord:
        """The admin panel's unfiltered read of one record (see ``MemoryStore.read_raw``)."""
        try:
            return await self._submit(lambda store: store.read_raw(path), mutation=False)
        except _RejectedError as exc:
            return RawRecord("unreadable", path, category=exc.category)
        except Exception as exc:
            logger.warning("[Geheugen] Beheerlezen mislukt (%s)", type(exc).__name__)
            return RawRecord("unreadable", path, category="lookup_unavailable")

    async def habit_review(self) -> HabitReview | None:
        """The Dashboard's ``???``/``~~~`` summary (see ``MemoryStore.habit_review``),
        or None when the habits cannot be read."""
        try:
            return await self._submit(lambda store: store.habit_review(), mutation=False)
        except Exception as exc:
            logger.warning("[Geheugen] Gewoonte-overzicht mislukt (%s)", type(exc).__name__)
            return None

    async def read_mission(self, path: Path) -> RawRecord:
        """The configured habit mission's text and byte revision (``_mission``).
        ``path`` is startup configuration, never request data."""
        try:
            return await self._submit(lambda _store: _mission.read(path), mutation=False)
        except _RejectedError as exc:
            return RawRecord("unreadable", path.name, category=exc.category)
        except Exception as exc:
            logger.warning("[Geheugen] Missie lezen mislukt (%s)", type(exc).__name__)
            return RawRecord("unreadable", path.name, category="mission_unavailable")

    async def save_mission(self, path: Path, revision: str, text: str) -> MemoryResult:
        """Revision-checked atomic mission save, serialized with every writer.
        The mission is not memory: it never touches the voice ``write`` health
        channel. Like a write, a started save that times out is
        ``outcome_uncertain`` and bars further mutations until it settles."""
        with self._condition:
            busy = self._unsettled > 0
        if busy:
            return unavailable("busy")
        try:
            return await self._submit(
                lambda _store: _mission.save(path, revision, text), mutation=True
            )
        except _RejectedError as exc:
            return unavailable(exc.category)
        except _DeadlineError as exc:
            return outcome_uncertain() if exc.started else unavailable("timeout")
        except Exception as exc:
            logger.error("[Geheugen] Missie opslaan mislukt (%s)", type(exc).__name__)
            return outcome_uncertain()

    async def read_habits(self) -> HabitSnapshot | HabitsUnreadable:
        """``MemoryStore.read_habits`` for the nightly job. Analysis is not a
        voice health channel: its caller reports failures itself."""
        try:
            return await self._submit(
                lambda store: store.read_habits(), mutation=False, timeout=self._habit_timeout
            )
        except _RejectedError as exc:
            return HabitsUnreadable(exc.category)
        except _DeadlineError:
            return HabitsUnreadable("timeout")
        except Exception as exc:
            logger.warning("[Geheugen] Gewoontes lezen mislukt (%s)", type(exc).__name__)
            return HabitsUnreadable("storage_error")

    async def publish_habits(
        self, plan: HabitPlan, *, abandoned: Callable[[bool], None] | None = None
    ) -> HabitPublication:
        """``MemoryStore.publish_habits``, serialized with voice writes. Like
        a write, a publication that times out after starting is ``uncertain``
        and bars further mutations until it settles. On cancellation
        ``abandoned`` learns whether this publication had already started."""
        with self._condition:
            busy = self._unsettled > 0
        if busy:
            return HabitPublication("failed", reason="busy")
        try:
            return await self._submit(
                lambda store: store.publish_habits(plan),
                mutation=True,
                timeout=self._habit_timeout,
                abandoned=abandoned,
            )
        except _RejectedError as exc:
            return HabitPublication("failed", reason=exc.category)
        except _DeadlineError as exc:
            return HabitPublication("uncertain" if exc.started else "failed", reason="timeout")
        except Exception as exc:
            logger.error("[Geheugen] Gewoontes publiceren mislukt (%s)", type(exc).__name__)
            return HabitPublication("uncertain", reason="storage_error")

    async def read_analysis_state(self) -> AnalysisStatus | None:
        try:
            return await self._submit(lambda store: store.read_analysis_state(), mutation=False)
        except Exception:
            return None

    async def write_analysis_state(self, status: AnalysisStatus) -> AnalysisWrite:
        """Scheduler state is not a voice write health channel."""
        with self._condition:
            if self._unsettled:
                return "busy"
        try:
            result: MemoryResult = await self._submit(
                lambda store: store.write_analysis_state(status), mutation=True
            )
        except _RejectedError:
            return "busy"
        except _DeadlineError as exc:
            return "uncertain" if exc.started else "busy"
        except Exception:
            return "uncertain"
        if result.status == "ok":
            return "ok"
        return "uncertain" if result.status == "outcome_uncertain" else "unavailable"

    def instruction_provider(self, base: str) -> Callable[[], Awaitable[str]]:
        """A per-connection ``SystemInstructionProvider``: base personality plus
        current memory, degrading to an explicit notice rather than failing."""

        async def provide() -> str:
            context = await self.session_context()
            memory = context.prompt if context is not None else UNAVAILABLE_INSTRUCTION
            return f"{base.rstrip()}\n\n{memory}"

        return provide

    def snapshot(self) -> dict[str, object]:
        with self._condition:
            conflicts = len(self._skeleton_conflicts | self._context_conflicts)
            if self._closing:
                state = "closed"
            elif self._failures or self._unsettled or conflicts or self._initialized is False:
                state = "degraded"
            elif self._initialized is None:
                state = "starting"
            else:
                state = "ready"
            return {
                "state": state,
                "initialized": bool(self._initialized),
                "failures": dict(sorted(self._failures.items())),
                "conflicts": conflicts,
                "unsettled_writes": self._unsettled,
                "queue_depth": len(self._queue),
                **self._counters,
            }

    async def close(self) -> None:
        """Stop admission and wait for accepted operations to settle; bound
        this with the caller's cleanup deadline."""
        with self._condition:
            self._closing = True
            self._condition.notify()
        while self._thread.is_alive():
            await asyncio.sleep(0.01)

    def _failed(self, channel: _Channel, category: str, counter: str) -> None:
        with self._condition:
            self._failures[channel] = category
            self._counters[counter] += 1

    async def _submit[T](
        self,
        operation: Callable[[MemoryStore], T],
        *,
        mutation: bool,
        timeout: float | None = None,
        abandoned: Callable[[bool], None] | None = None,
    ) -> T:
        future: concurrent.futures.Future[T] = concurrent.futures.Future()
        with self._condition:
            if self._closing:
                raise _RejectedError("closed")
            if len(self._queue) >= self._capacity:
                raise _RejectedError("queue_full")
            self._queue.append((operation, future))
            self._condition.notify()
        waiter = asyncio.wrap_future(future)
        try:
            done, _ = await asyncio.wait(
                (waiter,), timeout=self._timeout if timeout is None else timeout
            )
        except BaseException:
            started = self._abandon(future, waiter, mutation=mutation)
            if abandoned is not None:
                abandoned(started)
            raise
        if done:
            return waiter.result()
        if future.done():
            return future.result()
        raise _DeadlineError(started=self._abandon(future, waiter, mutation=mutation))

    def _abandon(
        self,
        future: concurrent.futures.Future[Any],
        waiter: asyncio.Future[Any],
        *,
        mutation: bool,
    ) -> bool:
        """Withdraw a queued operation; True when it already started."""
        waiter.add_done_callback(_consume)
        if future.cancel():
            return False
        if mutation:
            with self._condition:
                self._unsettled += 1
            future.add_done_callback(self._settled)
        return True

    def _settled(self, _future: concurrent.futures.Future[Any]) -> None:
        with self._condition:
            self._unsettled -= 1

    def _run(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: bool(self._queue) or self._closing)
                if not self._queue:
                    return
                operation, future = self._queue.popleft()
            if not future.set_running_or_notify_cancel():
                continue
            try:
                result = operation(self._store)
            except BaseException as exc:
                future.set_exception(exc)
            else:
                future.set_result(result)
