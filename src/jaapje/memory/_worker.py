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
from typing import Any

from ._preferences import FALLBACK_NEWSPAPER, FALLBACK_PERSONALITY, PERSONALITY_STYLES
from ._results import MemoryContext, MemoryResult, WriteContext
from ._store import MemoryCommand, MemoryStore, outcome_uncertain, unavailable

logger = logging.getLogger(__name__)

STORAGE_TIMEOUT_SECONDS = 3.0
QUEUE_CAPACITY = 8

UNAVAILABLE_INSTRUCTION = f"""# Geheugen

Het geheugen is nu niet beschikbaar. Gebruik de standaardinstellingen (persoonlijkheid \
{FALLBACK_PERSONALITY}, krant {FALLBACK_NEWSPAPER}) zonder te zeggen dat je de gebruiker niet \
kent. Mislukt het opslaan van een voorkeur, zeg dat dan eerlijk.

{PERSONALITY_STYLES[FALLBACK_PERSONALITY]}"""

_BUSY = MemoryResult(
    status="unavailable",
    message="Een eerdere wijziging in het geheugen is nog niet afgerond; er is niets "
    "opgeslagen. Probeer het straks opnieuw.",
)

type _Job = tuple[Callable[[MemoryStore], Any], concurrent.futures.Future[Any]]


class _RejectedError(Exception):
    def __init__(self, category: str) -> None:
        super().__init__(category)
        self.category = category


class _TimeoutError(Exception):
    def __init__(self, *, started: bool) -> None:
        super().__init__("memory operation timed out")
        self.started = started


def _consume(task: asyncio.Future[Any]) -> None:
    if not task.cancelled():
        task.exception()


class MemoryWorker:
    """Async facade over ``MemoryStore`` for the runtime and tool handlers.

    ``snapshot()`` is health-safe: states, counts and fixed categories only,
    never paths, keys, values or exception text.
    """

    def __init__(
        self,
        store: MemoryStore,
        *,
        timeout: float = STORAGE_TIMEOUT_SECONDS,
        capacity: int = QUEUE_CAPACITY,
    ) -> None:
        self._store = store
        self._timeout = timeout
        self._capacity = capacity
        self._condition = threading.Condition()
        self._queue: deque[_Job] = deque()
        self._closing = False
        self._unsettled = 0
        self._initialized: bool | None = None
        self._conflicts = 0
        self._failure: str | None = None
        self._counters = {
            "writes": 0,
            "write_failures": 0,
            "uncertain_writes": 0,
            "rejected": 0,
            "read_failures": 0,
        }
        self._thread = threading.Thread(target=self._run, name="memory-storage", daemon=True)
        self._thread.start()

    async def initialize(self) -> MemoryResult:
        try:
            result: MemoryResult = await self._submit(MemoryStore.initialize, mutation=True)
        except _RejectedError as exc:
            result = unavailable(exc.category)
        except _TimeoutError as exc:
            result = outcome_uncertain() if exc.started else unavailable("timeout")
        except Exception as exc:
            logger.error("[Geheugen] Initialiseren mislukt (%s)", type(exc).__name__)
            result = unavailable("storage_error")
        with self._condition:
            self._initialized = result.status in {"ok", "conflict"}
            if self._initialized:
                self._conflicts = int(result.data.get("conflicts") or 0)
            else:
                self._failure = "initialize_failed"
        if not self._initialized:
            logger.error("[Geheugen] Initialiseren mislukt (%s)", result.status)
        return result

    async def apply(self, command: MemoryCommand, context: WriteContext) -> MemoryResult:
        with self._condition:
            busy = self._unsettled > 0
        if busy:
            self._failed("busy", "rejected")
            return _BUSY
        try:
            result: MemoryResult = await self._submit(
                lambda store: store.apply(command, context), mutation=True
            )
        except _RejectedError as exc:
            self._failed(exc.category, "rejected")
            return unavailable(exc.category)
        except _TimeoutError as exc:
            if exc.started:
                self._failed("write_timeout", "uncertain_writes")
                return outcome_uncertain()
            self._failed("timeout", "rejected")
            return unavailable("timeout")
        except Exception as exc:
            logger.error("[Geheugen] Opslaan mislukt (%s)", type(exc).__name__)
            self._failed("write_error", "uncertain_writes")
            return outcome_uncertain()
        if result.status == "unavailable":
            self._failed("write_unavailable", "write_failures")
        elif result.status == "outcome_uncertain":
            self._failed("write_uncertain", "uncertain_writes")
        elif result.status == "ok":
            with self._condition:
                self._counters["writes"] += 1
                self._failure = None
        return result

    async def session_context(self) -> MemoryContext | None:
        """The current memory context, or None when storage cannot be read."""
        try:
            context: MemoryContext = await self._submit(MemoryStore.session_context, mutation=False)
        except Exception as exc:
            category = exc.category if isinstance(exc, _RejectedError) else "read_unavailable"
            logger.error("[Geheugen] Lezen mislukt (%s)", type(exc).__name__)
            self._failed(category, "read_failures")
            return None
        with self._condition:
            self._conflicts = len(context.conflicts)
            self._failure = None
        return context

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
            if self._closing:
                state = "closed"
            elif self._failure or self._unsettled or self._conflicts:
                state = "degraded"
            elif self._initialized is None:
                state = "starting"
            else:
                state = "ready"
            return {
                "state": state,
                "initialized": bool(self._initialized),
                "last_failure": self._failure,
                "conflicts": self._conflicts,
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

    def _failed(self, category: str, counter: str) -> None:
        with self._condition:
            self._failure = category
            self._counters[counter] += 1

    async def _submit[T](self, operation: Callable[[MemoryStore], T], *, mutation: bool) -> T:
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
            done, _ = await asyncio.wait((waiter,), timeout=self._timeout)
        except BaseException:
            self._abandon(future, waiter, mutation=mutation)
            raise
        if done:
            return waiter.result()
        if future.done():
            return future.result()
        raise _TimeoutError(started=self._abandon(future, waiter, mutation=mutation))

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
