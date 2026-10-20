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
from jaapje.memory import AnalysisStatus, HabitPublication, MemoryStore, MemoryWorker
from jaapje.transcript import TranscriptConfig

FIXTURE = Path(__file__).parent / "fixtures" / "habit_analysis"


class Clock:
    def __init__(self, moment=datetime(2026, 10, 20, 3, tzinfo=LOCAL_ZONE)):
        self.now = moment

    def __call__(self):
        return self.now


class Client:
    def __init__(self, response=None, *, wait=False, fail_close=False, suppress_cancel=False):
        self.response = response or (FIXTURE / "response.json").read_text()
        self.wait = wait
        self.fail_close = fail_close
        self.suppress_cancel = suppress_cancel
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
            await runner.trigger()
            assert runner.request_run() == "already_attempted"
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
            assert client.calls == 1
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
                AnalysisStatus(success_cutoff=date(2026, 1, 1), failure_streak=2)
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
                    attempt_cutoff=date(2026, 10, 20),
                    outcome="running",
                    failure_streak=3,
                )
            )
            await runner.initialize()
            assert runner.snapshot()["failure_reason"] == "analysis_interrupted"
            assert runner.request_run() == "already_attempted"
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

            async def publish(_plan):
                return HabitPublication(
                    "partial",
                    published=("habits/boeken",),
                    failed=(("habits/radio", "unavailable"),),
                )

            monkeypatch.setattr(worker, "publish_habits", publish)
            status = await runner.trigger()
            assert status.failure_streak == 1
            assert status.outcome == "failed"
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
                "completed",
                (LogEntry(f"user{i}", "user", "Lees Trouw."),),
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
    from jaapje.memory import MemoryResult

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
                    return MemoryResult(status="unavailable", message="")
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
