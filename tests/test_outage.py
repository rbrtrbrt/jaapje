"""OutageController on a fake monotonic clock: grace, suspension, announcements, probes."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable

import pytest

from jaapje.announcements import AnnouncementKind
from jaapje.outage import (
    FailureKind,
    InternetMonitor,
    OutageController,
    OutageState,
    ProbePolicy,
)


class FakeClock:
    """Monotonic time that only moves when the test advances it."""

    def __init__(self) -> None:
        self.now = 0.0
        self._sleepers: list[tuple[float, asyncio.Future[None]]] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        entry = (self.now + max(delay, 0.0), future)
        self._sleepers.append(entry)
        try:
            await future
        finally:
            if entry in self._sleepers:
                self._sleepers.remove(entry)

    async def advance(self, seconds: float) -> None:
        target = self.now + seconds
        await settle()
        while True:
            due = [when for when, future in self._sleepers if not future.done()]
            next_wake = min((when for when in due if when <= target), default=None)
            if next_wake is None:
                break
            self.now = max(self.now, next_wake)
            for when, future in list(self._sleepers):
                if when <= self.now and not future.done():
                    future.set_result(None)
            await settle()
        self.now = target
        await settle()

    async def advance_to(self, moment: float) -> None:
        await self.advance(moment - self.now)


async def settle() -> None:
    for _ in range(30):
        await asyncio.sleep(0)


class FakeOutput:
    """Actual output activity: audible until `busy_until`."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.busy_until = -1_000.0

    def silent_for(self) -> float:
        return max(0.0, self.clock.now - self.busy_until)


class Rig:
    def __init__(
        self,
        *,
        probe: Callable[[], Awaitable[None]] | None = None,
        policy: ProbePolicy | None = None,
        announcement_seconds: float = 3.0,
    ) -> None:
        self.clock = FakeClock()
        self.output = FakeOutput(self.clock)
        self.events: list[tuple[float, str]] = []
        self.probe_times: list[float] = []
        self.probe_ok = False
        self.announcement_seconds = announcement_seconds
        self.lock = asyncio.Lock()
        self.controller = OutageController(
            host=self,
            announce=self.announce,
            probe_live=probe or self.probe,
            output_silent_for=self.output.silent_for,
            activation_lock=self.lock,
            clock=self.clock,
            sleep=self.clock.sleep,
            probe_policy=policy or ProbePolicy(initial_delay=5.0, max_delay=60.0, timeout=1.0),
        )

    def suspend(self) -> None:
        self.events.append((self.clock.now, "suspend"))

    def restore(self) -> None:
        self.events.append((self.clock.now, "restore"))

    async def announce(self, kind: AnnouncementKind) -> None:
        self.events.append((self.clock.now, f"announce:{kind}"))
        self.output.busy_until = self.clock.now + self.announcement_seconds
        await self.clock.sleep(self.announcement_seconds)

    async def probe(self) -> None:
        self.probe_times.append(self.clock.now)
        if not self.probe_ok:
            raise ConnectionError("probe refused")

    def announcements(self) -> list[str]:
        return [name for _, name in self.events if name.startswith("announce:")]


def run(scenario: Callable[[], Awaitable[None]]) -> None:
    asyncio.run(scenario())


def test_cold_start_is_available_accepts_activations_and_has_no_stale_state():
    async def scenario() -> None:
        rig = Rig()

        assert rig.controller.state is OutageState.AVAILABLE
        assert rig.controller.accepts_activation()
        health = rig.controller.health_snapshot()
        assert health["cause"] is None and health["grace_deadline"] is None
        assert health["probe"] == {"attempts": 0, "failures": 0, "last_failure": None}
        assert health["last_episode"] is None
        await rig.controller.close()

    run(scenario)


def test_grace_lasts_exactly_120_seconds_from_first_failure_and_repeats_do_not_reset_it():
    async def scenario() -> None:
        rig = Rig()
        await rig.controller.report_failure(FailureKind.INTERNET_UNREACHABLE)
        assert rig.controller.state is OutageState.GRACE
        await rig.clock.advance_to(60.0)
        await rig.controller.report_failure(FailureKind.LIVE_CONNECT_FAILED)
        await rig.clock.advance_to(119.0)
        await rig.controller.report_failure(FailureKind.LIVE_CONNECTION_LOST)

        await rig.clock.advance_to(119.999)
        assert rig.controller.state is OutageState.GRACE
        assert rig.events == []
        await rig.clock.advance_to(120.0)

        assert rig.controller.state is OutageState.SUSPENDED
        assert rig.events[0] == (120.0, "suspend")
        assert rig.controller.health_snapshot()["cause"] == "internet_unreachable"
        await rig.controller.close()

    run(scenario)


def test_each_failed_user_activation_in_grace_hears_exactly_one_early_notice():
    async def scenario() -> None:
        rig = Rig()

        async def fail(activation_id: int, kind: FailureKind) -> None:
            task = asyncio.create_task(
                rig.controller.report_failure(kind, activation_id=activation_id)
            )
            await rig.clock.advance(rig.announcement_seconds)
            await task

        await fail(1, FailureKind.LIVE_CONNECT_FAILED)
        await fail(1, FailureKind.LIVE_CONNECTION_LOST)
        await fail(2, FailureKind.LIVE_CONNECT_FAILED)

        assert rig.announcements() == ["announce:grace", "announce:grace"]
        await rig.controller.close()

    run(scenario)


def test_passive_failure_detection_never_plays_the_early_notice():
    async def scenario() -> None:
        rig = Rig()
        await rig.controller.report_failure(FailureKind.INTERNET_UNREACHABLE)
        await rig.controller.report_failure(FailureKind.LIVE_CONNECTION_LOST)

        await rig.clock.advance_to(100.0)

        assert rig.announcements() == []
        await rig.controller.close()

    run(scenario)


def test_loss_message_waits_for_two_seconds_of_actual_output_silence_after_cutoff():
    async def scenario() -> None:
        rig = Rig()
        await rig.controller.report_failure(FailureKind.LIVE_CONNECT_FAILED)
        await rig.clock.advance_to(110.0)
        rig.output.busy_until = 123.0  # content tail still draining after suspend

        await rig.clock.advance_to(124.999)
        assert rig.announcements() == []
        await rig.clock.advance_to(125.0)

        assert rig.events == [(120.0, "suspend"), (125.0, "announce:connection_lost")]
        assert not rig.controller.accepts_activation()
        await rig.controller.close()

    run(scenario)


def test_suspension_then_probe_success_plays_exactly_one_loss_and_one_restored_message():
    async def scenario() -> None:
        rig = Rig(policy=ProbePolicy(initial_delay=5.0, max_delay=30.0, timeout=1.0))
        await rig.controller.report_failure(FailureKind.INTERNET_UNREACHABLE)
        await rig.clock.advance_to(130.0)
        rig.probe_ok = True

        await rig.clock.advance_to(400.0)

        assert [name for _, name in rig.events] == [
            "suspend",
            "announce:connection_lost",
            "announce:connection_restored",
            "restore",
        ]
        restored_at = rig.events[2][0]
        assert rig.events[3][0] == restored_at + rig.announcement_seconds  # restore after message
        assert rig.controller.state is OutageState.AVAILABLE
        assert rig.controller.accepts_activation()
        assert rig.controller.health_snapshot()["last_episode"] == {
            "cause": "internet_unreachable",
            "outcome": "restored_after_suspension",
            "probe_attempts": 7,
            "probe_failures": 6,
        }
        await rig.controller.close()

    run(scenario)


def test_activations_are_refused_until_the_restored_message_finished():
    async def scenario() -> None:
        rig = Rig()
        await rig.controller.report_failure(FailureKind.INTERNET_UNREACHABLE)
        await rig.clock.advance_to(126.0)
        rig.probe_ok = True
        await rig.clock.advance_to(135.0)  # probe at 135 succeeds; restored message plays

        assert rig.announcements()[-1] == "announce:connection_restored"
        assert not rig.controller.accepts_activation()
        await rig.clock.advance(rig.announcement_seconds)
        assert rig.controller.accepts_activation()
        await rig.controller.close()

    run(scenario)


def test_recovery_within_grace_is_silent_and_never_touches_content():
    async def scenario() -> None:
        rig = Rig()
        await rig.controller.report_failure(FailureKind.LIVE_CONNECT_FAILED)
        await rig.clock.advance_to(30.0)

        await rig.controller.report_success()
        await rig.clock.advance_to(500.0)

        assert rig.controller.state is OutageState.AVAILABLE
        assert rig.events == []
        assert rig.probe_times == [5.0, 15.0]
        assert rig.controller.health_snapshot()["last_episode"] == {
            "cause": "live_connect_failed",
            "outcome": "recovered_in_grace",
            "probe_attempts": 2,
            "probe_failures": 2,
        }
        await rig.controller.close()

    run(scenario)


def test_probe_success_within_grace_recovers_without_announcements():
    async def scenario() -> None:
        rig = Rig()
        await rig.controller.report_failure(FailureKind.INTERNET_UNREACHABLE)
        rig.probe_ok = True

        await rig.clock.advance_to(300.0)

        assert rig.probe_times == [5.0]
        assert rig.controller.state is OutageState.AVAILABLE
        assert rig.events == []
        await rig.controller.close()

    run(scenario)


def test_flapping_failures_start_a_fresh_grace_only_after_a_proven_recovery():
    async def scenario() -> None:
        rig = Rig()
        await rig.controller.report_failure(FailureKind.LIVE_CONNECTION_LOST)
        await rig.clock.advance_to(10.0)
        await rig.controller.report_success()
        await rig.clock.advance_to(20.0)
        await rig.controller.report_failure(FailureKind.LIVE_CONNECT_FAILED)

        await rig.clock.advance_to(139.999)
        assert rig.controller.state is OutageState.GRACE
        await rig.clock.advance_to(140.0)

        assert rig.events[0] == (140.0, "suspend")
        assert rig.controller.health_snapshot()["episode"] == 2
        await rig.controller.close()

    run(scenario)


def test_failed_probes_back_off_exponentially_up_to_the_cap_without_resetting():
    async def scenario() -> None:
        rig = Rig()
        await rig.controller.report_failure(FailureKind.INTERNET_UNREACHABLE)

        await rig.clock.advance_to(400.0)

        assert rig.probe_times == [5.0, 15.0, 35.0, 75.0, 135.0, 195.0, 255.0, 315.0, 375.0]
        probe = rig.controller.health_snapshot()["probe"]
        assert probe == {"attempts": 9, "failures": 9, "last_failure": "ConnectionError"}
        await rig.controller.close()

    run(scenario)


def test_hanging_probe_is_timed_out_counted_as_failure_and_retried():
    async def scenario() -> None:
        hung = 0

        async def hanging_probe() -> None:
            nonlocal hung
            hung += 1
            await asyncio.Event().wait()

        rig = Rig(probe=hanging_probe, policy=ProbePolicy(5.0, 60.0, timeout=0.01))
        await rig.controller.report_failure(FailureKind.LIVE_CONNECT_FAILED)
        await rig.clock.advance_to(5.0)
        await asyncio.sleep(0.05)  # real time: the probe timeout uses the event loop
        await rig.clock.advance_to(15.0)
        await asyncio.sleep(0.05)
        await settle()

        assert hung == 2
        assert rig.controller.health_snapshot()["probe"] == {
            "attempts": 2,
            "failures": 2,
            "last_failure": "timeout",
        }
        assert rig.controller.state is OutageState.GRACE
        await rig.controller.close()

    run(scenario)


def test_probe_waits_while_an_activation_owns_capture_and_live():
    async def scenario() -> None:
        rig = Rig()
        await rig.controller.report_failure(FailureKind.LIVE_CONNECT_FAILED)
        await rig.lock.acquire()

        await rig.clock.advance_to(10.0)
        assert rig.probe_times == []
        rig.lock.release()
        await settle()

        assert rig.probe_times == [10.0]
        await rig.controller.close()

    run(scenario)


def test_network_only_success_is_not_recovery():
    async def scenario() -> None:
        rig = Rig()
        reachable = [False, True, True]

        async def check() -> bool:
            return reachable.pop(0)

        monitor = InternetMonitor(check, rig.controller.report_failure, sleep=rig.clock.sleep)
        assert await monitor.check_once() is False
        assert rig.controller.state is OutageState.GRACE
        assert await monitor.check_once() is True
        assert await monitor.check_once() is True

        await rig.clock.advance_to(120.0)

        assert rig.controller.state is OutageState.SUSPENDED
        await rig.controller.close()

    run(scenario)


def test_internet_monitor_run_reports_unreachable_once_per_failed_check():
    async def scenario() -> None:
        clock = FakeClock()
        reported: list[FailureKind] = []
        results = iter([True, False, False])

        async def check() -> bool:
            return next(results, True)

        async def report(kind: FailureKind) -> None:
            reported.append(kind)

        monitor = InternetMonitor(check, report, sleep=clock.sleep, interval=15.0)
        task = asyncio.create_task(monitor.run())
        await clock.advance(30.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert reported == [FailureKind.INTERNET_UNREACHABLE] * 2

    run(scenario)


def test_non_qualifying_failure_is_rejected_by_type_and_changes_nothing():
    async def scenario() -> None:
        rig = Rig()

        with pytest.raises(TypeError):
            await rig.controller.report_failure("provider_login")  # type: ignore[arg-type]

        assert rig.controller.state is OutageState.AVAILABLE
        await rig.clock.advance_to(300.0)
        assert rig.events == [] and rig.probe_times == []

    run(scenario)


def test_close_during_grace_leaves_no_timer_probe_or_late_speech():
    async def scenario() -> None:
        rig = Rig()
        await rig.controller.report_failure(FailureKind.LIVE_CONNECT_FAILED)
        await rig.clock.advance_to(3.0)

        await rig.controller.close()
        await rig.controller.report_failure(FailureKind.LIVE_CONNECT_FAILED, activation_id=7)
        await rig.clock.advance_to(600.0)

        assert rig.events == [] and rig.probe_times == []
        assert not rig.controller.accepts_activation()

    run(scenario)


def test_close_during_loss_message_cancels_it_and_nothing_follows():
    async def scenario() -> None:
        rig = Rig()
        await rig.controller.report_failure(FailureKind.LIVE_CONNECT_FAILED)
        await rig.clock.advance_to(121.0)  # loss message playing
        rig.probe_ok = True

        await rig.controller.close()
        await rig.clock.advance_to(600.0)

        assert [name for _, name in rig.events] == ["suspend", "announce:connection_lost"]
        assert rig.probe_times == [5.0, 15.0, 35.0, 75.0]

    run(scenario)


def test_failed_announcement_is_recorded_and_suspension_still_happens():
    async def scenario() -> None:
        rig = Rig()

        async def broken(kind: AnnouncementKind) -> None:
            raise OSError("output gone")

        rig.controller._announce_route = broken  # pyright: ignore[reportPrivateUsage]
        await rig.controller.report_failure(FailureKind.LIVE_CONNECT_FAILED, activation_id=1)
        await rig.clock.advance_to(130.0)

        health = rig.controller.health_snapshot()
        assert rig.controller.state is OutageState.SUSPENDED
        assert health["announcements"] == {
            "grace": {"played": 0, "failed": 1, "last": "failed:OSError"},
            "connection_lost": {"played": 0, "failed": 1, "last": "failed:OSError"},
            "connection_restored": {"played": 0, "failed": 0, "last": None},
        }
        await rig.controller.close()

    run(scenario)


def test_health_snapshot_is_json_safe_and_never_contains_exception_messages():
    async def scenario() -> None:
        async def leaky_probe() -> None:
            raise RuntimeError("api_key=SECRET-123 https://signed.example/?token=abc")

        rig = Rig(probe=leaky_probe)
        await rig.controller.report_failure(FailureKind.INTERNET_UNREACHABLE)
        await rig.clock.advance_to(20.0)

        health = rig.controller.health_snapshot()
        text = json.dumps(health)
        assert "SECRET" not in text and "token" not in text
        assert health["state"] == "grace"
        assert health["grace_deadline"] == 120.0
        assert health["grace_remaining_s"] == 100.0
        assert health["probe"] == {"attempts": 2, "failures": 2, "last_failure": "RuntimeError"}
        await rig.controller.close()

    run(scenario)


def test_close_during_restored_message_cancels_prober_and_never_restores_host():
    async def scenario() -> None:
        rig = Rig()
        await rig.controller.report_failure(FailureKind.LIVE_CONNECT_FAILED)
        await rig.clock.advance_to(130.0)
        rig.probe_ok = True
        await rig.clock.advance_to(136.0)
        assert rig.announcements()[-1] == "announce:connection_restored"

        await rig.controller.close()
        await rig.clock.advance_to(600.0)

        assert "restore" not in [name for _, name in rig.events]
        assert not rig.controller.accepts_activation()
        assert not [task for task in asyncio.all_tasks() if task.get_name() == "outage-probe"]
    run(scenario)
