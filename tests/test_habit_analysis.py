import asyncio
import json
import shutil
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from jaapje.habit_analysis import HabitAnalysis, midnight, next_run
from jaapje.habit_extraction import LOCAL_ZONE
from jaapje.health import RuntimeHealth
from jaapje.memory import (
    AnalysisStatus,
    HabitPublication,
    HabitsUnreadable,
    MemoryStore,
    MemoryWorker,
)
from jaapje.transcript import TranscriptConfig

FIXTURE = Path(__file__).parent / "fixtures" / "habit_analysis"


class Clock:
    def __init__(self, moment=datetime(2026, 10, 20, 3, tzinfo=LOCAL_ZONE)):
        self.now = moment

    def __call__(self):
        return self.now


class Client:
    def __init__(
        self,
        response=None,
        *,
        wait=False,
        fail_close=False,
        suppress_cancel=False,
        hang_close=False,
    ):
        self.response = response or (FIXTURE / "response.json").read_text()
        self.wait = wait
        self.fail_close = fail_close
        self.suppress_cancel = suppress_cancel
        self.hang_close = hang_close
        self.close_entered = asyncio.Event()
        self.calls = 0
        self.async_closed = False
        self.sync_closed = False
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.aio = SimpleNamespace(models=self, aclose=self.aclose)

    async def generate_content(self, **kwargs):
        self.calls += 1
        self.entered.set()
        if self.wait:
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                if not self.suppress_cancel:
                    raise
        if isinstance(self.response, Exception):
            raise self.response
        return SimpleNamespace(text=self.response)

    async def aclose(self):
        self.async_closed = True
        if self.hang_close:
            self.close_entered.set()
            await asyncio.Event().wait()
        if self.fail_close:
            raise RuntimeError("PRIVATE close details")

    def close(self):
        self.sync_closed = True


def setup(tmp_path, *, client=None, clock=None, config=True, health=None):
    logs = tmp_path / "logs"
    shutil.copytree(FIXTURE / "logs", logs)
    mission = tmp_path / "mission.txt"
    mission.write_text("Zoek brede gewoontes; behoud eigennamen.")
    client = client or Client()
    clock = clock or Clock()
    worker = MemoryWorker(MemoryStore(tmp_path / "memory", tmp_path / "state"), clock=clock)
    persistence = TranscriptConfig.diagnostic(logs, tmp_path) if config else None
    runner = HabitAnalysis(
        worker, persistence, lambda: client, mission=mission, clock=clock, health=health
    )
    return worker, runner, client, clock


@pytest.mark.parametrize(
    ("moment", "expected", "hours"),
    [
        (datetime(2026, 3, 28, 3, tzinfo=LOCAL_ZONE), date(2026, 3, 29), 23),
        (datetime(2026, 10, 24, 3, tzinfo=LOCAL_ZONE), date(2026, 10, 25), 25),
        (datetime(2026, 10, 20, 0, tzinfo=LOCAL_ZONE), date(2026, 10, 20), 3),
    ],
)
def test_local_midnight_and_dst_wall_schedule(moment, expected, hours):
    following = next_run(moment)
    assert following.date() == expected
    assert following.hour == 3
    assert (following.astimezone(UTC) - moment.astimezone(UTC)).total_seconds() == hours * 3600
    assert midnight(moment.date()).date() == moment.date()
    assert midnight(moment.date()).hour == 0


def test_scheduled_fixture_visible_in_next_connection_and_replay_deduplicated(tmp_path):
    async def run():
        worker, runner, client, _ = setup(tmp_path)
        try:
            await worker.initialize()
            await worker.set_pinned("habits/boeken.md", True)
            before = await worker.instruction_provider("persoonlijkheid")()
            assert "Harry Mulisch" not in before
            await runner.initialize()
            slept = asyncio.Event()

            async def sleep(_delay):
                slept.set()
                await asyncio.Event().wait()

            runner._sleep = sleep
            timer = asyncio.create_task(runner.serve())
            await slept.wait()
            assert runner.snapshot()["outcome"] == "success"
            after = await worker.instruction_provider("persoonlijkheid")()
            assert "De ontdekking van de hemel van Harry Mulisch" in after
            assert "habit:id=" not in after
            assert client.calls == 1
            await runner.trigger()  # the schedule runs once per local date
            assert client.calls == 1
            assert runner.snapshot()["attempt_cutoff"] == "2026-10-20"
            assert client.async_closed and client.sync_closed
            await runner.close()
            assert timer.done()
        finally:
            await worker.close()

    asyncio.run(run())


def test_restart_late_catchup_runs_only_current_date(tmp_path):
    async def run():
        clock = Clock(datetime(2026, 10, 20, 23, tzinfo=LOCAL_ZONE))
        worker, runner, client, _ = setup(tmp_path, clock=clock)
        try:
            await worker.initialize()
            await worker.write_analysis_state(
                AnalysisStatus(attempt_date=date(2026, 9, 1), attempt_cutoff=date(2026, 9, 1))
            )
            await runner.initialize()
            done = asyncio.Event()

            async def sleep(_delay):
                done.set()
                await asyncio.Event().wait()

            runner._sleep = sleep
            task = asyncio.create_task(runner.serve())
            await done.wait()
            assert client.calls == 1
            assert runner.snapshot()["attempt_date"] == "2026-10-20"
            await runner.close()
            assert task.done()
            restarted = HabitAnalysis(
                worker, runner._persistence, lambda: client, mission=runner._mission, clock=clock
            )
            await restarted.initialize()
            await restarted.trigger()
            assert client.calls == 1
            await restarted.close()
        finally:
            await worker.close()

    asyncio.run(run())


def test_manual_timer_and_direct_triggers_share_single_admission(tmp_path):
    async def run():
        worker, runner, client, _ = setup(tmp_path, client=Client(wait=True))
        try:
            await worker.initialize()
            await runner.initialize()
            assert runner.request_run() == "started"
            assert runner.snapshot()["state"] == "running"
            assert runner.request_run() == "busy"
            direct = asyncio.create_task(runner.trigger())
            await client.entered.wait()
            timer = asyncio.create_task(runner.serve())
            assert runner.request_run() == "busy"
            client.release.set()
            await direct
            # Serialized: the scheduled run waited for the manual one, then ran
            # (a manual run never claims the scheduled date); the timer did not.
            assert runner._manual.done()
            assert client.calls == 2
            await runner.close()
            assert timer.done()
        finally:
            await worker.close()

    asyncio.run(run())


def test_failure_alert_survives_restart_skips_preserve_and_success_clears(tmp_path):
    async def run():
        health = RuntimeHealth()
        worker, runner, client, clock = setup(
            tmp_path, client=Client(response=RuntimeError("PRIVATE user data")), health=health
        )
        try:
            await worker.initialize()
            await runner.initialize()
            for _ in range(3):
                status = await runner.trigger()
                assert status.outcome == "failed"
                clock.now += timedelta(days=1)
            assert status.failure_streak == 3
            assert status.failure_reason == "extraction_provider_error"
            assert health.snapshot()["state"] == "degraded"
            assert "PRIVATE" not in json.dumps(health.snapshot())
            await runner.close()
            restart = HabitAnalysis(
                worker,
                runner._persistence,
                lambda: client,
                mission=runner._mission,
                clock=clock,
                health=health,
            )
            await restart.initialize()
            assert restart.snapshot()["alert"] is True
            # No eligible candidates is a healthy skip, not recovery.
            client.response = '{"candidates":[]}'
            status = await restart.trigger()
            assert status.outcome == "skipped_no_eligible_candidates"
            assert status.failure_streak == 3
            assert restart.snapshot()["alert"] is True
            clock.now += timedelta(days=1)
            logs = runner._persistence.directory
            source = next(logs.glob("*.jsonl"))
            original = source.read_text()
            source.write_text("")
            status = await restart.trigger()
            assert status.outcome == "skipped_insufficient_evidence"
            assert status.failure_streak == 3
            source.write_text(original)
            clock.now += timedelta(days=1)
            client.response = (FIXTURE / "response.json").read_text()
            status = await restart.trigger()
            assert status.outcome == "success"
            assert status.failure_streak == 0
            assert status.failure_reason is None
            assert restart.snapshot()["alert"] is False
            await restart.close()
        finally:
            await worker.close()

    asyncio.run(run())


@pytest.mark.parametrize("suppress_cancel", [False, True])
def test_shutdown_during_extraction_cancels_manual_task_and_closes_both_handles(
    tmp_path, suppress_cancel
):
    async def run():
        worker, runner, client, _ = setup(
            tmp_path,
            client=Client(
                wait=True, fail_close=not suppress_cancel, suppress_cancel=suppress_cancel
            ),
        )
        try:
            await worker.initialize()
            await runner.initialize()
            assert runner.request_run() == "started"
            await client.entered.wait()
            await runner.close()
            assert client.async_closed and client.sync_closed
            assert runner.request_run() == "stopped"
            assert "Harry Mulisch" not in (await worker.read_raw("habits/boeken.md")).text
            saved = await worker.read_analysis_state()
            assert saved.outcome == "failed"
            assert saved.failure_streak == 1
        finally:
            await worker.close()

    asyncio.run(run())


def test_optout_disables_learning_not_existing_memory(tmp_path):
    async def run():
        worker, runner, client, _ = setup(tmp_path, config=False)
        try:
            await worker.initialize()
            await runner.initialize()
            assert runner.request_run() == "disabled"
            await runner.trigger()
            assert client.calls == 0
            assert await worker.session_context() is not None
            assert runner.snapshot()["state"] == "disabled"
        finally:
            await runner.close()
            await worker.close()

    asyncio.run(run())


def test_window_extends_uncovered_days_and_respects_retention_and_reset_floor(tmp_path):
    async def run():
        worker, runner, _, _ = setup(tmp_path)
        try:
            await worker.initialize()
            await worker.write_analysis_state(
                AnalysisStatus(covered_cutoff=date(2026, 1, 1), failure_streak=2)
            )
            runner._persistence = replace(runner._persistence, retention_days=40)
            await runner.initialize()
            status = await runner.trigger()
            assert status.window_start == date(2026, 9, 10)
            assert status.retention_gap
            # Reset floor is domain-wide; pre-reset logs cannot satisfy volume.
            from jaapje.memory import ResetDomain

            overview = await worker.admin_overview()
            domain = next(item for item in overview if item.name == "habits")
            result = await worker.admin_apply(ResetDomain("habits", domain.revision))
            assert result.status == "ok"
            runner._clock.now += timedelta(days=1)
            status = await runner.trigger()
            assert status.window_start >= date(2026, 10, 21)
            assert status.generation == 1
            assert status.outcome == "skipped_insufficient_evidence"
        finally:
            await runner.close()
            await worker.close()

    asyncio.run(run())


def test_corrupt_state_refused_and_interrupted_attempt_not_retried(tmp_path):
    async def run():
        worker, runner, client, _ = setup(tmp_path)
        try:
            await worker.initialize()
            await worker.write_analysis_state(
                AnalysisStatus(
                    attempt_date=date(2026, 10, 20),
                    scheduled_date=date(2026, 10, 20),
                    attempt_cutoff=date(2026, 10, 20),
                    outcome="running",
                    failure_streak=3,
                )
            )
            await runner.initialize()
            assert runner.snapshot()["failure_reason"] == "analysis_interrupted"
            await runner.trigger()  # the interrupted scheduled date is not retried
            assert client.calls == 0
            (tmp_path / "state" / "habit-analysis.md").write_text("corrupt PRIVATE")
            restarted = HabitAnalysis(worker, runner._persistence, lambda: client)
            await restarted.initialize()
            assert restarted.request_run() == "unavailable"
            assert "PRIVATE" not in json.dumps(restarted.snapshot())
            assert (tmp_path / "state" / "habit-analysis.md").read_text() == "corrupt PRIVATE"
            await restarted.close()
        finally:
            await runner.close()
            await worker.close()

    asyncio.run(run())


def test_partial_publication_counts_once_and_persists_topic_results(tmp_path, monkeypatch):
    async def run():
        worker, runner, _, _ = setup(tmp_path)
        try:
            await worker.initialize()
            await runner.initialize()

            async def publish(_plan, *, abandoned):
                return HabitPublication(
                    "partial",
                    published=("habits/boeken",),
                    failed=(("habits/radio", "unavailable"),),
                )

            monkeypatch.setattr(worker, "publish_habits", publish)
            status = await runner.trigger()
            assert status.failure_streak == 1
            assert (status.outcome, status.failure_reason) == ("partial", "partial_publication")
            assert status.published == ("habits/boeken",)
            assert status.failed == ("habits/radio",)
            saved = await worker.read_analysis_state()
            assert saved == status
            await runner.trigger()
            assert runner.snapshot()["failure_streak"] == 1
        finally:
            await runner.close()
            await worker.close()

    asyncio.run(run())


@pytest.mark.parametrize(("turns", "dates"), [(9, 3), (10, 2)])
def test_volume_threshold_counts_completed_turns_and_distinct_dates(
    tmp_path, monkeypatch, turns, dates
):
    from jaapje.habit_extraction import EvidenceLog, LogEntry, LogTurn

    log = EvidenceLog(
        tuple(
            LogTurn(
                str(i),
                date(2026, 10, 10 + i % dates),
                "09:00",
                "completed",
                (LogEntry(f"user{i}", "user", "Lees Trouw."),),
                False,
            )
            for i in range(turns)
        ),
        0,
        0,
        0,
    )
    monkeypatch.setattr("jaapje.habit_analysis.reconstruct_log", lambda _: log)

    async def run():
        worker, runner, client, _ = setup(tmp_path)
        try:
            await worker.initialize()
            await runner.initialize()
            status = await runner.trigger()
            assert status.outcome == "skipped_insufficient_evidence"
            assert client.calls == 0
        finally:
            await runner.close()
            await worker.close()

    asyncio.run(run())


def test_timer_waits_before_three_and_cutoff_frozen_across_midnight(tmp_path):
    async def run():
        clock = Clock(datetime(2026, 10, 20, 2, 59, tzinfo=LOCAL_ZONE))
        worker, runner, client, _ = setup(tmp_path, clock=clock, client=Client(wait=True))
        sleeping = asyncio.Event()
        sleeps = []

        async def sleep(delay):
            sleeps.append(delay)
            if len(sleeps) == 1:
                assert client.calls == 0
                clock.now += timedelta(seconds=60)
            else:
                sleeping.set()
                await asyncio.Event().wait()

        runner._sleep = sleep
        try:
            await worker.initialize()
            await runner.initialize()
            timer = asyncio.create_task(runner.serve())
            await client.entered.wait()
            clock.now = datetime(2026, 10, 21, 0, 1, tzinfo=LOCAL_ZONE)
            client.release.set()
            await sleeping.wait()
            assert runner.snapshot()["attempt_cutoff"] == "2026-10-20"
            assert runner.snapshot()["success_cutoff"] == "2026-10-20"
            assert client.calls == 1
            await runner.close()
            assert timer.done()
        finally:
            await worker.close()

    asyncio.run(run())


def test_native_publication_cancel_reports_uncertain_and_worker_settles(tmp_path, monkeypatch):
    import threading

    async def run():
        worker, runner, _, _ = setup(tmp_path)
        entered, release = threading.Event(), threading.Event()
        original = worker._store.publish_habits

        def slow_publish(plan):
            entered.set()
            release.wait(5)
            return original(plan)

        monkeypatch.setattr(worker._store, "publish_habits", slow_publish)
        try:
            await worker.initialize()
            await runner.initialize()
            task = asyncio.create_task(runner.trigger())
            while not entered.is_set():
                await asyncio.sleep(0.001)
            await runner.close()
            assert task.cancelled()
            assert runner.snapshot()["uncertain"] == ("habits/boeken", "state/habits.md")
            assert worker.snapshot()["unsettled_writes"] == 1
            release.set()
            while worker.snapshot()["unsettled_writes"]:
                await asyncio.sleep(0.001)
            assert "Harry Mulisch" in (await worker.read_raw("habits/boeken.md")).text
            saved = await worker.read_analysis_state()
            assert saved.outcome == "running"
            assert saved.uncertain == ("habits/boeken", "state/habits.md")
            restarted = HabitAnalysis(worker, runner._persistence, lambda: Client())
            await restarted.initialize()
            assert restarted.snapshot()["outcome"] == "failed"
            assert restarted.snapshot()["uncertain"] == ("habits/boeken", "state/habits.md")
            await restarted.close()
        finally:
            release.set()
            await worker.close()

    asyncio.run(run())


def test_failed_status_commit_does_not_clear_existing_alert(tmp_path, monkeypatch):
    async def run():
        worker, runner, _, _ = setup(tmp_path)
        try:
            await worker.initialize()
            await worker.write_analysis_state(
                AnalysisStatus(failure_streak=3, failure_reason="extraction_timeout")
            )
            await runner.initialize()
            original = worker.write_analysis_state

            async def write(status):
                if status.outcome == "success":
                    return "unavailable"
                return await original(status)

            monkeypatch.setattr(worker, "write_analysis_state", write)
            status = await runner.trigger()
            assert status.outcome == "failed"
            assert status.failure_streak == 4
            assert runner.snapshot()["alert"] is True
            saved = await worker.read_analysis_state()
            assert saved.failure_streak == 4
            assert saved.outcome == "running"
        finally:
            await runner.close()
            await worker.close()

    asyncio.run(run())


def test_operator_stop_keeps_voice_failure_primary_after_analysis_cancel():
    from jaapje import __main__ as entry

    class Agent:
        def __init__(self):
            self.hal = SimpleNamespace(set_model_audio_observer=lambda _observer: None)
            self.health = RuntimeHealth()
            self.stopped = asyncio.Event()
            self.closed = False

        def request_shutdown(self):
            self.stopped.set()

        async def run_session(self):
            await self.stopped.wait()
            raise RuntimeError("voice close failed")

        async def shutdown(self):
            await asyncio.sleep(0)
            self.closed = True

    class Convergence:
        emitted_seconds = 0.0

        def observe(self, *_args):
            pass

        async def run(self):
            await asyncio.Event().wait()

    async def run():
        agent = Agent()
        analysis = asyncio.create_task(asyncio.Event().wait())
        session = asyncio.create_task(entry._run_monitored_session(agent, Convergence(), analysis))
        await asyncio.sleep(0)
        # SIGINT/SIGTERM cancels the analysis timer long before voice closes.
        analysis.cancel()
        await asyncio.gather(analysis, return_exceptions=True)
        await asyncio.sleep(0)
        agent.request_shutdown()
        with pytest.raises(RuntimeError, match="voice close failed"):
            await session
        assert analysis.cancelled()
        assert agent.closed

    asyncio.run(run())


def test_refused_admission_is_busy_does_not_consume_date_or_disable(tmp_path):
    async def run():
        health = RuntimeHealth()
        worker, runner, client, _ = setup(tmp_path, health=health)
        try:
            await worker.initialize()
            await runner.initialize()
            # An abandoned write still settling refuses every mutation briefly.
            worker._unsettled = 1
            status = await runner.trigger()
            assert status.outcome == "busy"
            assert status.attempt_date is None
            assert client.calls == 0
            assert runner.snapshot()["state"] == "idle"
            assert health.snapshot()["habit_analysis"]["state"] == "idle"
            assert (await worker.read_analysis_state()).attempt_date is None
            worker._unsettled = 0
            assert runner.request_run() == "started"
            await runner._manual
            assert runner.snapshot()["outcome"] == "success"
            assert runner.snapshot()["attempt_date"] == "2026-10-20"
            assert client.calls == 1
        finally:
            await runner.close()
            await worker.close()

    asyncio.run(run())


def test_window_rolls_after_success_and_skips_and_extends_only_across_failures(tmp_path):
    async def run():
        worker, runner, client, clock = setup(tmp_path)
        try:
            await worker.initialize()
            await runner.initialize()
            status = await runner.trigger()
            assert status.outcome == "success"
            assert status.covered_cutoff == date(2026, 10, 20)
            client.response = '{"candidates":[]}'
            for _ in range(3):
                clock.now += timedelta(days=1)
                status = await runner.trigger()
                assert status.outcome == "skipped_no_eligible_candidates"
                assert status.window_start == status.attempt_cutoff - timedelta(days=28)
                assert status.covered_cutoff == status.attempt_cutoff
            client.response = RuntimeError("PRIVATE")
            clock.now += timedelta(days=1)
            status = await runner.trigger()
            assert status.outcome == "failed"
            assert status.covered_cutoff == date(2026, 10, 23)
            # A late restart: every source day since the last healthy run.
            clock.now = datetime(2026, 12, 10, 3, tzinfo=LOCAL_ZONE)
            status = await runner.trigger()
            assert status.window_start == date(2026, 10, 23)
            assert status.outcome == "skipped_insufficient_evidence"
            clock.now += timedelta(days=1)
            status = await runner.trigger()
            assert status.window_start == date(2026, 11, 13)
        finally:
            await runner.close()
            await worker.close()

    asyncio.run(run())


def test_alert_counts_completed_failures_not_the_running_attempt(tmp_path):
    async def run():
        health = RuntimeHealth()
        client = Client(response=RuntimeError("PRIVATE"), wait=True)
        worker, runner, _, _ = setup(tmp_path, client=client, health=health)
        try:
            await worker.initialize()
            await worker.write_analysis_state(
                AnalysisStatus(outcome="failed", failure_streak=2, failure_reason="timeout")
            )
            await runner.initialize()
            task = asyncio.create_task(runner.trigger())
            await client.entered.wait()
            assert runner.snapshot()["state"] == "running"
            assert runner.snapshot()["alert"] is False
            assert health.snapshot()["habit_analysis"]["alert"] is False
            saved = await worker.read_analysis_state()
            assert saved.failure_streak == 3
            assert saved.snapshot()["alert"] is False
            client.release.set()
            status = await task
            assert status.outcome == "failed"
            assert runner.snapshot()["alert"] is True
            # An interrupted third attempt is a completed failure after restart.
            await worker.write_analysis_state(replace(saved, attempt_date=date(2026, 10, 19)))
            restarted = HabitAnalysis(
                worker, runner._persistence, lambda: client, clock=runner._clock
            )
            await restarted.initialize()
            assert restarted.snapshot()["outcome"] == "failed"
            assert restarted.snapshot()["alert"] is True
            await restarted.close()
        finally:
            await runner.close()
            await worker.close()

    asyncio.run(run())


def test_failures_before_habit_read_keep_uncovered_window(tmp_path, monkeypatch):
    async def run():
        worker, runner, client, clock = setup(tmp_path)
        original = worker.read_habits

        async def unreadable():
            return HabitsUnreadable("split_topic")

        try:
            await worker.initialize()
            await runner.initialize()
            monkeypatch.setattr(worker, "read_habits", unreadable)
            status = await runner.trigger()
            assert status.failure_reason == "split_topic"
            assert status.window_start == date(2026, 9, 22)
            clock.now += timedelta(days=30)
            status = await runner.trigger()
            assert status.failure_reason == "split_topic"
            assert (await worker.read_analysis_state()).window_start == date(2026, 9, 22)
            monkeypatch.setattr(worker, "read_habits", original)
            clock.now += timedelta(days=1)
            status = await runner.trigger()
            # The October fixture days are still uncovered, not rolled away.
            assert status.window_start == date(2026, 9, 22)
            assert status.outcome == "success"
            assert client.calls == 1
        finally:
            await runner.close()
            await worker.close()

    asyncio.run(run())


def test_shutdown_during_async_close_still_closes_sync_handle(tmp_path):
    async def run():
        worker, runner, client, _ = setup(tmp_path, client=Client(hang_close=True))
        try:
            await worker.initialize()
            await runner.initialize()
            assert runner.request_run() == "started"
            await client.close_entered.wait()
            await runner.close()
            assert client.async_closed and client.sync_closed
        finally:
            await worker.close()

    asyncio.run(run())


def test_cancel_while_publication_queued_reports_nothing_uncertain(tmp_path, monkeypatch):
    import threading

    async def run():
        worker, runner, _, _ = setup(tmp_path)
        gate, holding = threading.Event(), threading.Event()
        reported, started = asyncio.Event(), []
        original = worker.publish_habits
        blockers = []

        def hold(_store):
            holding.set()
            gate.wait(5)

        async def publish(plan, *, abandoned):
            blockers.append(asyncio.create_task(worker._submit(hold, mutation=False, timeout=10)))
            while not holding.is_set():
                await asyncio.sleep(0.001)

            def report(value):
                started.append(value)
                abandoned(value)
                reported.set()

            return await original(plan, abandoned=report)

        monkeypatch.setattr(worker, "publish_habits", publish)
        try:
            await worker.initialize()
            await runner.initialize()
            task = asyncio.create_task(runner.trigger())
            # The worker thread holds the blocker; the publication waits behind it.
            while not holding.is_set() or worker.snapshot()["queue_depth"] == 0:
                await asyncio.sleep(0.001)
            runner.request_shutdown()
            await reported.wait()
            gate.set()
            await runner.close()
            assert task.cancelled()
            assert started == [False]
            assert runner.snapshot()["uncertain"] == ()
            assert worker.snapshot()["unsettled_writes"] == 0
            saved = await worker.read_analysis_state()
            assert saved.failure_reason == "analysis_cancelled"
            assert saved.uncertain == ()
            assert "Harry Mulisch" not in (await worker.read_raw("habits/boeken.md")).text
            await asyncio.gather(*blockers)
        finally:
            gate.set()
            await worker.close()

    asyncio.run(run())


def test_slow_log_read_is_timeout_not_unavailable_log(tmp_path, monkeypatch):
    def slow(*_args, **_kwargs):
        raise TimeoutError

    monkeypatch.setattr("jaapje.habit_analysis.read_transcripts", slow)

    async def run():
        worker, runner, _, _ = setup(tmp_path)
        try:
            await worker.initialize()
            await runner.initialize()
            status = await runner.trigger()
            assert status.outcome == "failed"
            assert status.failure_reason == "timeout"
        finally:
            await runner.close()
            await worker.close()

    asyncio.run(run())


def test_manual_same_day_reruns_run_serialized_with_frozen_cutoff_and_no_recount(tmp_path):
    async def run():
        clock = Clock(datetime(2026, 10, 20, 10, tzinfo=LOCAL_ZONE))
        worker, runner, client, _ = setup(tmp_path, clock=clock)
        try:
            await worker.initialize()
            await runner.initialize()
            first = await runner.trigger()
            assert first.outcome == "success"
            published = (await worker.read_raw("habits/boeken.md")).text
            assert "_(3x, laatst 2026-10-18)_" in published
            for hour in (11, 23):
                clock.now = datetime(2026, 10, 20, hour, tzinfo=LOCAL_ZONE)
                assert runner.request_run() == "started"
                assert runner.request_run() == "busy"
                status = await runner._manual
                assert status.attempt_cutoff == date(2026, 10, 20)
                assert status.scheduled_date == date(2026, 10, 20)
                assert status.attempt_at == clock.now
                assert status.outcome in {"success", "skipped_no_eligible_candidates"}
                assert status.failure_streak == 0
                # Same frozen source window: replayed events never add a date.
                assert (await worker.read_raw("habits/boeken.md")).text == published
            assert client.calls == 3
            # The schedule still ran once for this date; manual runs never block it.
            await runner.trigger()
            assert client.calls == 3
        finally:
            await runner.close()
            await worker.close()

    asyncio.run(run())


def test_manual_run_before_three_leaves_the_scheduled_date_unclaimed(tmp_path):
    async def run():
        clock = Clock(datetime(2026, 10, 20, 1, tzinfo=LOCAL_ZONE))
        worker, runner, client, _ = setup(tmp_path, clock=clock)
        try:
            await worker.initialize()
            await runner.initialize()
            assert runner.request_run() == "started"
            manual = await runner._manual
            assert manual.attempt_date == date(2026, 10, 20)
            assert manual.scheduled_date is None
            clock.now = datetime(2026, 10, 20, 3, tzinfo=LOCAL_ZONE)
            scheduled = await runner.trigger()
            assert scheduled.scheduled_date == date(2026, 10, 20)
            assert client.calls == 2
            await runner.trigger()
            assert client.calls == 2
            restarted = HabitAnalysis(
                worker, runner._persistence, lambda: client, mission=runner._mission, clock=clock
            )
            await restarted.initialize()
            await restarted.trigger()
            assert client.calls == 2
            await restarted.close()
        finally:
            await runner.close()
            await worker.close()

    asyncio.run(run())


def test_legacy_status_without_scheduled_date_treats_last_attempt_as_scheduled(tmp_path):
    async def run():
        worker, runner, client, _ = setup(tmp_path)
        try:
            await worker.initialize()
            await worker.write_analysis_state(
                AnalysisStatus(attempt_date=date(2026, 10, 20), outcome="failed")
            )
            path = tmp_path / "state" / "habit-analysis.md"
            text = path.read_text()
            path.write_text(text.replace('"scheduled_date": null, ', ""))
            assert "scheduled_date" not in path.read_text()
            await runner.initialize()
            assert runner.snapshot()["scheduled_date"] == "2026-10-20"
            await runner.trigger()
            assert client.calls == 0
        finally:
            await runner.close()
            await worker.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("publication", "outcome", "reason"),
    [
        (
            HabitPublication(
                "partial",
                published=("habits/boeken",),
                failed=(("habits/radio", "unavailable"),),
            ),
            "partial",
            "partial_publication",
        ),
        (
            HabitPublication("uncertain", uncertain=("habits/boeken",)),
            "uncertain",
            "publication_uncertain",
        ),
        (HabitPublication("invalidated", reason="record_changed"), "failed", "record_changed"),
    ],
)
def test_publication_outcome_classes_persist_and_count_as_failures(
    tmp_path, monkeypatch, publication, outcome, reason
):
    async def run():
        worker, runner, client, _ = setup(tmp_path)
        try:
            await worker.initialize()
            await runner.initialize()

            async def publish(_plan, *, abandoned):
                return publication

            monkeypatch.setattr(worker, "publish_habits", publish)
            status = await runner.trigger()
            assert (status.outcome, status.failure_reason) == (outcome, reason)
            assert status.failure_streak == 1
            assert status.success_at is None
            restarted = HabitAnalysis(worker, runner._persistence, lambda: client)
            await restarted.initialize()
            assert restarted.snapshot()["outcome"] == outcome
            await restarted.close()
        finally:
            await runner.close()
            await worker.close()

    asyncio.run(run())


def stale_topics(tmp_path):
    """Radio topic with an expired ~~~ line plus protected ~~~ lines, and the
    habit state their publication recorded."""
    old = "dates=2026-08-01; state=active -->"
    lines = [
        "# Radio",
        f"- ~~~ Luistert 's avonds naar Radio 1. <!-- habit:id=h1; key=radio.evening; {old}",
        f"- !!! ~~~ Luistert naar Radio 4. <!-- habit:id=h2; key=radio.classic; {old}",
        f"- xxx ~~~ Luistert naar Radio 538. <!-- habit:id=h3; key=radio.pop; {old}",
        "",
    ]
    (tmp_path / "memory" / "habits" / "radio.md").write_text("\n".join(lines))
    (tmp_path / "state" / "habits.md").write_text(
        "# Gewoonte-analyse\n\n- habit h1: radio.evening\n- habit h2: radio.classic\n"
        "- habit h3: radio.pop\n- habit h4: radio.deleted\n- id_high_water: 4\n"
    )
    return lines


def test_insufficient_evidence_still_publishes_due_expiry_and_vanished_habit_floors(tmp_path):
    async def run():
        health = RuntimeHealth()
        worker, runner, client, clock = setup(tmp_path, health=health)
        try:
            await worker.initialize()
            await worker.write_analysis_state(
                AnalysisStatus(failure_streak=2, failure_reason="timeout", outcome="failed")
            )
            lines = stale_topics(tmp_path)
            for log in runner._persistence.directory.glob("*.jsonl"):
                log.write_text("")
            await runner.initialize()
            status = await runner.trigger()
            assert status.outcome == "skipped_insufficient_evidence"
            assert client.calls == 0
            assert (status.failure_streak, status.failure_reason) == (2, "timeout")
            assert status.published == ("habits/radio", "state/habits.md")
            radio = (await worker.read_raw("habits/radio.md")).text
            assert "Radio 1." not in radio
            assert radio == "\n".join(lines[:1] + lines[2:])  # protected bytes kept
            state = (tmp_path / "state" / "habits.md").read_text()
            assert "- floor radio.evening: 2026-10-19" in state
            assert "- floor radio.deleted: 2026-10-19" in state
            assert "radio.classic: 2026-" not in state and "radio.pop: 2026-" not in state
            # The durable floor does not creep forward on later skips.
            clock.now += timedelta(days=1)
            again = await runner.trigger()
            assert again.outcome == "skipped_insufficient_evidence"
            assert again.published == ()
            assert (tmp_path / "state" / "habits.md").read_text() == state
        finally:
            await runner.close()
            await worker.close()

    asyncio.run(run())


def test_missing_status_after_publication_fails_closed_until_explicit_repair(tmp_path):
    async def run():
        worker, runner, client, clock = setup(tmp_path)
        try:
            await worker.initialize()
            await runner.initialize()
            assert (await runner.trigger()).outcome == "success"
            published = (await worker.read_raw("habits/boeken.md")).text
            await runner.close()
            (tmp_path / "state" / "habit-analysis.md").unlink()
            restarted = HabitAnalysis(
                worker, runner._persistence, lambda: client, mission=runner._mission, clock=clock
            )
            await restarted.initialize()
            assert restarted.snapshot()["state"] == "unavailable"
            assert restarted.request_run() == "unavailable"
            await restarted.trigger()
            assert client.calls == 1
            assert not (tmp_path / "state" / "habit-analysis.md").exists()
            assert await restarted.repair_state() == "ok"
            assert restarted.snapshot()["state"] == "idle"
            assert restarted.snapshot()["failure_reason"] == "analysis_state_repaired"
            assert restarted.snapshot()["success_at"] is None
            assert restarted.request_run() == "started"
            status = await restarted._manual
            # Replay floors survived in the habit state: nothing counts twice.
            assert status.failure_streak == 0
            assert (await worker.read_raw("habits/boeken.md")).text == published
            await restarted.close()
        finally:
            await worker.close()

    asyncio.run(run())
