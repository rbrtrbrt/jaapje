"""Global outage policy: two-minute grace, suspension, prerecorded feedback, recovery.

`OutageController` is the single owner of service availability. States:

- ``available``: normal local wake listening.
- ``grace``: the first qualifying failure started a monotonic, non-resetting
  `GRACE_SECONDS` budget. Activations still try Live; each failed user
  activation hears one short prerecorded notice. Unpaused local content may
  continue. Bounded backoff probes look for recovery.
- ``suspended``: at the grace deadline the content host was suspended (all
  content paused and fenced), actual output stayed silent for
  `SILENCE_BEFORE_LOSS_SECONDS`, and the prerecorded loss message played.
  `accepts_activation()` is False: wake detection opens no conversation.

Recovery is proven only by a Live connection that opened (a requested
activation, `report_success()`, or a probe). Recovery in grace is silent; after
suspension the restored message plays once, then `ContentHost.restore()` —
content stays paused. A network-only success is never recovery.

Threading: every method runs on the asyncio event-loop thread; the controller
owns its timer/probe tasks and `close()` cancels them all.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from .announcements import AnnouncementKind

logger = logging.getLogger(__name__)

GRACE_SECONDS = 120.0
SILENCE_BEFORE_LOSS_SECONDS = 2.0
PROBE_INITIAL_DELAY_SECONDS = 5.0
PROBE_MAX_DELAY_SECONDS = 60.0
PROBE_TIMEOUT_SECONDS = 15.0
INTERNET_CHECK_INTERVAL_SECONDS = 15.0
INTERNET_CHECK_TIMEOUT_SECONDS = 5.0
GEMINI_API_HOST = "generativelanguage.googleapis.com"


class OutageState(StrEnum):
    AVAILABLE = "available"
    GRACE = "grace"
    SUSPENDED = "suspended"


class FailureKind(StrEnum):
    """The only qualifying failures; source-local errors have no member here."""

    INTERNET_UNREACHABLE = "internet_unreachable"
    LIVE_CONNECT_FAILED = "live_connect_failed"
    LIVE_CONNECTION_LOST = "live_connection_lost"


class SuspendableHost(Protocol):
    def suspend(self) -> None: ...

    def restore(self) -> None: ...


Clock = Callable[[], float]
Sleep = Callable[[float], Awaitable[None]]
Announce = Callable[[AnnouncementKind], Awaitable[None]]
Probe = Callable[[], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class ProbePolicy:
    initial_delay: float = PROBE_INITIAL_DELAY_SECONDS
    max_delay: float = PROBE_MAX_DELAY_SECONDS
    timeout: float = PROBE_TIMEOUT_SECONDS

    def delay(self, failures: int) -> float:
        """Wait before the next probe after `failures` consecutive failed probes."""
        return min(self.initial_delay * 2.0 ** min(failures, 32), self.max_delay)


DEFAULT_PROBE_POLICY = ProbePolicy()


@dataclass(slots=True)
class _AnnouncementRecord:
    played: int = 0
    failed: int = 0
    last: str | None = None


class OutageController:
    """Owns grace/suspension timing, outage announcements and recovery probes."""

    def __init__(
        self,
        *,
        host: SuspendableHost,
        announce: Announce,
        probe_live: Probe,
        output_silent_for: Callable[[], float],
        activation_lock: asyncio.Lock,
        clock: Clock,
        sleep: Sleep = asyncio.sleep,
        grace_seconds: float = GRACE_SECONDS,
        probe_policy: ProbePolicy = DEFAULT_PROBE_POLICY,
    ) -> None:
        """Wire the controller to the runtime.

        `probe_live` opens a real Live connection with no microphone, cues or
        prewarming and closes it at once; it raises on failure. It runs while
        holding `activation_lock`, the same lock an activation holds while it
        owns capture and Live. `output_silent_for()` returns seconds since actual
        output last emitted audible samples. `clock` is monotonic.
        """
        self._host = host
        self._announce_route = announce
        self._probe_live = probe_live
        self._output_silent_for = output_silent_for
        self._activation_lock = activation_lock
        self._clock = clock
        self._sleep = sleep
        self._grace_seconds = grace_seconds
        self._policy = probe_policy
        self._transition = asyncio.Lock()
        self._state = OutageState.AVAILABLE
        self._closed = False
        self._episode = 0
        self._cause: FailureKind | None = None
        self._grace_deadline: float | None = None
        self._failures_reported = 0
        self._noticed_activation: int | None = None
        self._probe_attempts = 0
        self._probe_failures = 0
        self._last_probe_failure: str | None = None
        self._timer: asyncio.Task[None] | None = None
        self._prober: asyncio.Task[None] | None = None
        self._announcements = {
            kind: _AnnouncementRecord()
            for kind in (
                AnnouncementKind.GRACE, AnnouncementKind.CONNECTION_LOST,
                AnnouncementKind.CONNECTION_RESTORED,
            )
        }
        self._last_episode: dict[str, object] | None = None

    @property
    def state(self) -> OutageState:
        return self._state

    def accepts_activation(self) -> bool:
        """False while suspended: wake detection must not open a conversation."""
        return not self._closed and self._state is not OutageState.SUSPENDED

    async def report_failure(self, kind: FailureKind, *, activation_id: int | None = None) -> None:
        """Record one qualifying failure.

        `activation_id` identifies a failed *user* activation: during grace it
        hears the early notice once (awaited here). Passive detection passes
        None and never interrupts content.
        """
        if not isinstance(kind, FailureKind):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise TypeError(f"not a qualifying outage failure: {kind!r}")
        if self._closed:
            return
        self._failures_reported += 1
        if self._state is OutageState.AVAILABLE:
            self._begin_episode(kind)
        if (
            activation_id is not None
            and self._state is OutageState.GRACE
            and activation_id != self._noticed_activation
        ):
            self._noticed_activation = activation_id
            await self._announce(AnnouncementKind.GRACE)

    async def report_success(self) -> None:
        """A requested Live connection opened: required connectivity works."""
        if self._closed or self._state is OutageState.AVAILABLE:
            return
        await self._recover(self._episode)

    async def close(self) -> None:
        """Shutdown: cancel the grace timer and prober (and any loss/restored message
        they are playing); later reports are ignored, so no announcement starts afterwards.
        """
        self._closed = True
        tasks = [task for task in (self._timer, self._prober) if task is not None]
        self._timer = self._prober = None
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def health_snapshot(self) -> dict[str, object]:
        """Sanitized state for admin/health: no messages, hosts or credentials."""
        deadline = self._grace_deadline
        return {
            "state": str(self._state),
            "cause": None if self._cause is None else str(self._cause),
            "episode": self._episode,
            "grace_deadline": deadline,
            "grace_remaining_s": None
            if deadline is None or self._state is not OutageState.GRACE
            else max(0.0, deadline - self._clock()),
            "failures_reported": self._failures_reported,
            "probe": {
                "attempts": self._probe_attempts,
                "failures": self._probe_failures,
                "last_failure": self._last_probe_failure,
            },
            "announcements": {
                str(kind): {"played": record.played, "failed": record.failed, "last": record.last}
                for kind, record in self._announcements.items()
            },
            "last_episode": None if self._last_episode is None else dict(self._last_episode),
        }

    # Episode ------------------------------------------------------------------

    def _begin_episode(self, kind: FailureKind) -> None:
        self._episode += 1
        self._state = OutageState.GRACE
        self._cause = kind
        self._grace_deadline = self._clock() + self._grace_seconds
        self._probe_attempts = self._probe_failures = 0
        self._last_probe_failure = None
        episode = self._episode
        self._timer = asyncio.create_task(self._grace_timer(episode), name="outage-grace")
        self._prober = asyncio.create_task(self._probe_loop(episode), name="outage-probe")

    async def _grace_timer(self, episode: int) -> None:
        assert self._grace_deadline is not None
        while (remaining := self._grace_deadline - self._clock()) > 0:
            await self._sleep(remaining)
        async with self._transition:
            if self._episode != episode or self._state is not OutageState.GRACE:
                return
            self._state = OutageState.SUSPENDED
            self._host.suspend()
            while (silent := self._output_silent_for()) < SILENCE_BEFORE_LOSS_SECONDS:
                await self._sleep(SILENCE_BEFORE_LOSS_SECONDS - silent)
            await self._announce(AnnouncementKind.CONNECTION_LOST)

    async def _probe_loop(self, episode: int) -> None:
        failures = 0
        while True:
            await self._sleep(self._policy.delay(failures))
            if await self._probe_once(episode):
                await self._recover(episode)
                return
            failures += 1

    async def _probe_once(self, episode: int) -> bool:
        async with self._activation_lock:
            if self._episode != episode or self._state is OutageState.AVAILABLE:
                return False
            self._probe_attempts += 1
            try:
                async with asyncio.timeout(self._policy.timeout):
                    await self._probe_live()
            except TimeoutError:
                failure = "timeout"
            except Exception as error:  # any probe failure is retried with backoff
                failure = type(error).__name__
            else:
                return True
            self._probe_failures += 1
            self._last_probe_failure = failure
            logger.info("outage probe %d failed: %s", self._probe_attempts, failure)
            return False

    async def _recover(self, episode: int) -> None:
        async with self._transition:
            if self._closed or self._episode != episode or self._state is OutageState.AVAILABLE:
                return
            suspended = self._state is OutageState.SUSPENDED
            self._cancel_episode_tasks()
            if suspended:
                await self._announce(AnnouncementKind.CONNECTION_RESTORED)
                if self._closed or self._episode != episode:
                    return
                self._host.restore()
            self._last_episode = {
                "cause": None if self._cause is None else str(self._cause),
                "outcome": "restored_after_suspension" if suspended else "recovered_in_grace",
                "probe_attempts": self._probe_attempts,
                "probe_failures": self._probe_failures,
            }
            self._state = OutageState.AVAILABLE
            self._cause = None
            self._grace_deadline = None
            self._noticed_activation = None

    def _cancel_episode_tasks(self) -> None:
        current = asyncio.current_task()
        for task in (self._timer, self._prober):
            if task is not None and task is not current:
                task.cancel()
        # Keep strong ownership through awaited recovery speech. close() must
        # still be able to cancel the prober when it is the current task.

    async def _announce(self, kind: AnnouncementKind) -> None:
        record = self._announcements[kind]
        if self._closed:
            return
        try:
            await self._announce_route(kind)
        except Exception as error:  # a failed announcement must not stop recovery/suspension
            record.failed += 1
            record.last = f"failed:{type(error).__name__}"
            logger.warning("outage announcement %s failed: %s", kind, type(error).__name__)
        else:
            record.played += 1
            record.last = "played"


ReachabilityCheck = Callable[[], Awaitable[bool]]


def tcp_reachable(
    host: str = GEMINI_API_HOST,
    port: int = 443,
    *,
    timeout: float = INTERNET_CHECK_TIMEOUT_SECONDS,
) -> ReachabilityCheck:
    """A check that opens (and closes) a TCP connection; DNS/connect failure is False."""

    async def check() -> bool:
        try:
            async with asyncio.timeout(timeout):
                _, writer = await asyncio.open_connection(host, port)
        except OSError, TimeoutError:
            return False
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()
        return True

    return check


class InternetMonitor:
    """Passive Internet watch: reports `internet_unreachable`, never recovery."""

    def __init__(
        self,
        check: ReachabilityCheck,
        report_failure: Callable[[FailureKind], Awaitable[None]],
        *,
        sleep: Sleep = asyncio.sleep,
        interval: float = INTERNET_CHECK_INTERVAL_SECONDS,
    ) -> None:
        self._check = check
        self._report_failure = report_failure
        self._sleep = sleep
        self._interval = interval

    async def check_once(self) -> bool:
        reachable = await self._check()
        if not reachable:
            await self._report_failure(FailureKind.INTERNET_UNREACHABLE)
        return reachable

    async def run(self) -> None:
        """Check forever at `interval`; cancel the task to stop."""
        while True:
            await self.check_once()
            await self._sleep(self._interval)
