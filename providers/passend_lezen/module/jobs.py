"""Bounded background jobs, completion events and trusted-invocation idempotency.

A tool call gets exactly one FunctionResponse. Work that finishes inside the
short inline window is returned directly; otherwise the call returns
``accepted`` with job/operation ids and the job later emits one bounded
``pl_job_completed`` host event correlated to the originating call.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal, cast
from uuid import uuid4

from .contracts import Json, Ledger, PLError, Unavailable, invalid
from .ports import Clock

JobState = Literal["queued", "running", "completed", "failed", "cancelled"]
Stage = Literal[
    "resolving",
    "acquiring",
    "fetching",
    "extracting",
    "downloading",
    "generating",
    "validating",
    "ready",
    "cancelled",
]
JobKind = Literal["preparation", "discovery", "inspection", "lending"]


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


@dataclass(slots=True)
class Job:
    job_id: str
    operation_id: str
    tool: str
    kind: JobKind
    origin_call_id: str | None
    created_at: str
    ledger: Ledger
    state: JobState = "queued"
    stage: Stage = "resolving"
    completed_units: int = 0
    total_units: int | None = None
    finished_at: str | None = None
    result: Json | None = None
    detached: bool = False
    """True once the caller received ``accepted`` (completion becomes a host event)."""
    artifact_ids: list[str] = field(default_factory=list[str])

    def public(self) -> Json:
        return {
            "job_id": self.job_id,
            "operation_id": self.operation_id,
            "tool": self.tool,
            "kind": self.kind,
            "state": self.state,
            "stage": self.stage,
            "progress": {"completed": self.completed_units, "total": self.total_units},
            "effects": self.ledger.to_json(),
            "artifact_ids": list(self.artifact_ids),
            "created_at": self.created_at,
            "finished_at": self.finished_at,
        }


Work = Callable[[Job], Awaitable[Json]]
FailureResult = Callable[[Job, BaseException], Json]


class JobManager:
    """Owns job tasks, their bounded history and the bounded completion-event queue."""

    def __init__(
        self,
        clock: Clock,
        *,
        failure: FailureResult,
        max_active: int = 32,
        retain: int = 100,
        max_events: int = 64,
    ) -> None:
        self._clock = clock
        self._failure = failure
        self._max_active = max_active
        self._retain = retain
        self.jobs: OrderedDict[str, Job] = OrderedDict()
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self.events: asyncio.Queue[Json] = asyncio.Queue(maxsize=max_events)
        self.dropped_events = 0
        self._closed = False

    def active(self) -> list[Job]:
        return [job for job in self.jobs.values() if job.state in {"queued", "running"}]

    def get(self, job_id: str) -> Job | None:
        return self.jobs.get(job_id)

    def ensure_capacity(self) -> None:
        """Reject before a caller reserves ownership or consumes a confirmation."""
        if self._closed:
            raise Unavailable("provider_closed")
        if len(self.active()) >= self._max_active:
            raise PLError(
                "quota_exceeded",
                f"Er lopen al {self._max_active} Passend Lezen-taken; wacht of annuleer er een.",
                retry="backoff",
            )

    async def run(
        self,
        *,
        tool: str,
        kind: JobKind,
        operation_id: str,
        origin_call_id: str | None,
        ledger: Ledger,
        work: Work,
        inline_seconds: float,
        accepted: Callable[[Job], Json],
    ) -> Json:
        """Run ``work``; return its result if done within the inline window, else ``accepted``."""
        self.ensure_capacity()
        job = Job(
            job_id=new_id("job"),
            operation_id=operation_id,
            tool=tool,
            kind=kind,
            origin_call_id=origin_call_id,
            created_at=self._clock.now().isoformat(),
            ledger=ledger,
        )
        self.jobs[job.job_id] = job
        task = asyncio.create_task(self._execute(job, work), name=f"pl-{job.job_id}")
        self._tasks[job.job_id] = task
        done, _ = await asyncio.wait({task}, timeout=inline_seconds)
        if done and job.result is not None:
            # Answered inline: the job never becomes a host event.
            self.jobs.pop(job.job_id, None)
            self._tasks.pop(job.job_id, None)
            return job.result
        job.detached = True
        if task.done():
            self._emit(job)
        return accepted(job)

    async def _execute(self, job: Job, work: Work) -> None:
        job.state = "running"
        try:
            result = await work(job)
            job.state = "completed"
            job.stage = "ready"
        except asyncio.CancelledError:
            job.state, job.stage = "cancelled", "cancelled"
            result = {
                "status": "unavailable",
                "reason": "cancelled",
                "operation_id": job.operation_id,
                "effects": job.ledger.to_json(),
            }
            if any(effect.state == "unknown" for effect in job.ledger.effects):
                result = PLError(
                    "outcome_unknown", "De taak is geannuleerd, maar een verzonden wijziging kan zijn uitgevoerd.",
                    retry="reconcile", details={"operation_id": job.operation_id},
                ).envelope(operation_id=job.operation_id, effects=job.ledger.effects, revisions={})
                result["cancelled"] = True
        except Exception as exc:  # noqa: BLE001 -- converted to a sanitized result
            job.state = "failed"
            result = self._failure(job, exc)
        job.result = result
        job.finished_at = self._clock.now().isoformat()
        if job.detached:
            self._emit(job)
        self._trim()

    def _emit(self, job: Job) -> None:
        if self._closed or job.result is None:
            return
        event: Json = {
            "kind": "pl_job_completed",
            "job_id": job.job_id,
            "operation_id": job.operation_id,
            "origin_function_call_id": job.origin_call_id,
            "result": job.result,
        }
        if self.events.full():
            # Bounded: the oldest undelivered completion is dropped, never the newest.
            with contextlib.suppress(asyncio.QueueEmpty):
                self.events.get_nowait()
                self.dropped_events += 1
        self.events.put_nowait(event)

    def _trim(self) -> None:
        finished = [key for key, job in self.jobs.items() if job.state not in {"queued", "running"}]
        for key in finished[: max(0, len(finished) - self._retain)]:
            self.jobs.pop(key, None)
            self._tasks.pop(key, None)

    def cancel(self, job_id: str) -> str:
        """Request cancellation; returns ``cancelling`` or the job's final state."""
        job = self.jobs.get(job_id)
        if job is None:
            raise Unavailable("expired_reference", reference=job_id)
        task = self._tasks.get(job_id)
        if task is None or task.done():
            return job.state
        task.cancel()
        return "cancelling"

    async def wait(self, job_id: str) -> Json | None:
        task = self._tasks.get(job_id)
        if task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(task)
        job = self.jobs.get(job_id)
        return job.result if job else None

    async def close(self) -> None:
        self._closed = True
        tasks = [task for task in self._tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


class Redelivery:
    """Trusted host invocation id → original response; conflicting arguments reject."""

    def __init__(self, capacity: int = 500) -> None:
        self._capacity = capacity
        self._seen: OrderedDict[str, tuple[str, str, Json | None]] = OrderedDict()
        self._waiters: dict[str, asyncio.Event] = {}

    @staticmethod
    def _fingerprint(args: Json) -> str:
        return json.dumps(args, sort_keys=True, ensure_ascii=False, separators=(",", ":"))

    async def lookup(self, invocation_id: str, tool: str, args: Json) -> Json | None:
        """The stored response for a redelivery, or None when this is the first delivery."""
        seen = self._seen.get(invocation_id)
        if seen is None:
            if len(self._seen) >= self._capacity:
                completed = next((key for key, row in self._seen.items() if row[2] is not None), None)
                if completed is None:
                    raise PLError("quota_exceeded", "Er lopen te veel gelijktijdige aanroepen.", retry="backoff")
                self._seen.pop(completed)
            self._seen[invocation_id] = (tool, self._fingerprint(args), None)
            self._waiters[invocation_id] = asyncio.Event()
            return None
        if (seen[0], seen[1]) != (tool, self._fingerprint(args)):
            raise invalid("Deze aanroep-ID is al gebruikt met andere argumenten.")
        if seen[2] is None:
            waiter = self._waiters.get(invocation_id)
            if waiter is not None:
                await waiter.wait()
            seen = self._seen.get(invocation_id, seen)
        return cast(Json, seen[2])

    def store(self, invocation_id: str, response: Json) -> None:
        seen = self._seen.get(invocation_id)
        if seen is None:
            return
        self._seen[invocation_id] = (seen[0], seen[1], response)
        waiter = self._waiters.pop(invocation_id, None)
        if waiter is not None:
            waiter.set()


class BoundedLog:
    """A tiny bounded deque of JSON rows (status/admin observability)."""

    def __init__(self, capacity: int = 50) -> None:
        self._rows: deque[Json] = deque(maxlen=capacity)

    def add(self, row: Json) -> None:
        self._rows.append(row)

    def rows(self) -> list[Json]:
        return list(self._rows)
