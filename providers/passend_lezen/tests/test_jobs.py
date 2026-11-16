"""Job single-response semantics, bounded completion events and trusted redelivery."""

import asyncio

import pytest

from providers.passend_lezen.module.contracts import Ledger, PLError
from providers.passend_lezen.module.jobs import JobManager, Redelivery
from providers.passend_lezen.module.ports import SystemClock


def manager(**kwargs):
    return JobManager(
        SystemClock(),
        failure=lambda job, exc: {"error": {"code": "source_error"}, "job_id": job.job_id},
        **kwargs,
    )


def accepted(job):
    return {"status": "accepted", "job_id": job.job_id}


async def test_fast_work_answers_inline_and_never_emits_a_completion_event():
    jobs = manager()

    async def work(job):
        return {"status": "ready", "value": 1}

    result = await jobs.run(
        tool="pl_browse",
        kind="discovery",
        operation_id="op_1",
        origin_call_id="call_1",
        ledger=Ledger(),
        work=work,
        inline_seconds=0.5,
        accepted=accepted,
    )
    assert result == {"status": "ready", "value": 1}
    assert jobs.events.empty()
    assert jobs.jobs == {}


async def test_slow_work_returns_accepted_then_exactly_one_correlated_completion_event():
    jobs = manager()
    gate = asyncio.Event()

    async def work(job):
        await gate.wait()
        return {"status": "ready"}

    result = await jobs.run(
        tool="pl_listen",
        kind="preparation",
        operation_id="op_2",
        origin_call_id="call_2",
        ledger=Ledger(),
        work=work,
        inline_seconds=0.01,
        accepted=accepted,
    )
    assert result["status"] == "accepted"
    gate.set()
    event = await asyncio.wait_for(jobs.events.get(), 1)
    assert event == {
        "kind": "pl_job_completed",
        "job_id": result["job_id"],
        "operation_id": "op_2",
        "origin_function_call_id": "call_2",
        "result": {"status": "ready"},
    }
    await asyncio.sleep(0.01)
    assert jobs.events.empty()


async def test_cancelled_job_reports_cancelled_with_its_committed_effects():
    jobs = manager()
    ledger = Ledger()

    async def work(job):
        job.ledger.add("borrow", ["pl_book_x"], "committed")
        await asyncio.sleep(10)
        return {}

    result = await jobs.run(
        tool="pl_listen",
        kind="preparation",
        operation_id="op_3",
        origin_call_id=None,
        ledger=ledger,
        work=work,
        inline_seconds=0.01,
        accepted=accepted,
    )
    assert jobs.cancel(result["job_id"]) == "cancelling"
    event = await asyncio.wait_for(jobs.events.get(), 1)
    assert event["result"]["reason"] == "cancelled"
    assert event["result"]["effects"][0]["state"] == "committed"
    assert jobs.get(result["job_id"]).state == "cancelled"


async def test_completion_events_are_bounded_and_drop_the_oldest():
    jobs = manager(max_events=2)
    gates = [asyncio.Event() for _ in range(3)]
    ids = []
    for index, gate in enumerate(gates):

        async def work(job, gate=gate):
            await gate.wait()
            return {"n": job.job_id}

        result = await jobs.run(
            tool="pl_inspect",
            kind="inspection",
            operation_id=f"op_{index}",
            origin_call_id=None,
            ledger=Ledger(),
            work=work,
            inline_seconds=0.0,
            accepted=accepted,
        )
        ids.append(result["job_id"])
    for gate in gates:
        gate.set()
        await asyncio.sleep(0.01)
    delivered = [jobs.events.get_nowait()["job_id"] for _ in range(jobs.events.qsize())]
    assert delivered == ids[1:]
    assert jobs.dropped_events == 1


async def test_active_job_limit_rejects_with_quota_exceeded():
    jobs = manager(max_active=1)

    async def work(job):
        await asyncio.sleep(10)
        return {}

    await jobs.run(
        tool="pl_listen",
        kind="preparation",
        operation_id="a",
        origin_call_id=None,
        ledger=Ledger(),
        work=work,
        inline_seconds=0.0,
        accepted=accepted,
    )
    with pytest.raises(PLError) as caught:
        await jobs.run(
            tool="pl_listen",
            kind="preparation",
            operation_id="b",
            origin_call_id=None,
            ledger=Ledger(),
            work=work,
            inline_seconds=0.0,
            accepted=accepted,
        )
    assert caught.value.code == "quota_exceeded"
    await jobs.close()


async def test_redelivery_returns_the_stored_response_and_rejects_conflicting_arguments():
    redelivery = Redelivery()
    assert await redelivery.lookup("inv_1", "pl_status", {"limit": 2}) is None
    redelivery.store("inv_1", {"status": "ready", "operation_id": "op_1"})
    assert await redelivery.lookup("inv_1", "pl_status", {"limit": 2}) == {
        "status": "ready",
        "operation_id": "op_1",
    }
    with pytest.raises(PLError) as caught:
        await redelivery.lookup("inv_1", "pl_status", {"limit": 3})
    assert caught.value.code == "invalid_arguments"


async def test_idempotency_capacity_never_evicts_an_inflight_invocation():
    redelivery = Redelivery(capacity=1)
    assert await redelivery.lookup("original", "pl_lending", {}) is None
    duplicate = asyncio.create_task(redelivery.lookup("original", "pl_lending", {}))
    await asyncio.sleep(0)
    with pytest.raises(PLError) as caught:
        await redelivery.lookup("new", "pl_status", {})
    assert caught.value.code == "quota_exceeded"
    redelivery.store("original", {"operation_id": "same-operation"})
    assert await asyncio.wait_for(duplicate, 1) == {"operation_id": "same-operation"}
