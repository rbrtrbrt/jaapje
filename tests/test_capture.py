import threading
import unittest

import pytest

from jaapje.capture import CaptureBridge, CaptureBridgeClosed
from jaapje.domain import PCMFormat


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_000_000

    def __call__(self) -> int:
        result = self.now
        self.now += 1
        return result


class FakeScheduler:
    def __init__(self) -> None:
        self.callbacks: list[object] = []
        self.total_calls = 0

    def __call__(self, callback: object) -> None:
        self.callbacks.append(callback)
        self.total_calls += 1

    def run_all(self) -> None:
        callbacks, self.callbacks = self.callbacks, []
        for callback in callbacks:
            callback()  # type: ignore[operator]


# unittest.IsolatedAsyncioTestCase for its async runner only — no pytest-asyncio
# plugin is installed; assertions below are still plain pytest-style.
class CaptureBridgeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.scheduler = FakeScheduler()
        self.clock = FakeClock()
        self.format = PCMFormat(sample_rate=16_000, channels=1, sample_width=2)
        self.bridge = CaptureBridge(
            schedule=self.scheduler,
            clock_ns=self.clock,
        )

    def publish(self, value: int, *, playback_active: bool = False) -> None:
        reservation = self.bridge.reserve()
        self.bridge.publish(
            data=value.to_bytes(2, "little"),
            format=self.format,
            reservation=reservation,
            playback_active=playback_active,
        )

    async def test_stalled_loop_10000_frames_stays_at_eight_and_one_wakeup(self) -> None:
        for value in range(10_000):
            self.publish(value)

        snapshot = self.bridge.snapshot()
        assert snapshot.capacity == 8
        assert snapshot.queued_chunks == 8
        assert snapshot.high_water_chunks == 8
        assert snapshot.published_chunks == 10_000
        assert snapshot.dropped_chunks == 9_992
        assert snapshot.wake_outstanding
        assert self.scheduler.total_calls == 1
        assert len(self.scheduler.callbacks) == 1

        self.scheduler.run_all()
        delivered = [await self.bridge.receive() for _ in range(8)]

        assert [int.from_bytes(item.chunk.data, "little") for item in delivered] == list(
            range(9_992, 10_000)
        )
        assert delivered[0].chunk.dropped_before == 9_992
        assert [item.chunk.dropped_before for item in delivered[1:]] == [0] * 7
        assert not self.bridge.snapshot().wake_outstanding

    async def test_publish_during_drain_and_drain_to_empty_have_no_lost_wakeup(self) -> None:
        self.publish(0)
        self.publish(1)
        self.scheduler.run_all()

        first = await self.bridge.receive()
        self.publish(2)

        assert first.chunk.sequence == 0
        assert self.scheduler.total_calls == 1
        assert (await self.bridge.receive()).chunk.sequence == 1
        assert (await self.bridge.receive()).chunk.sequence == 2
        assert not self.bridge.snapshot().wake_outstanding

        self.publish(3)
        assert self.scheduler.total_calls == 2
        self.scheduler.run_all()
        assert (await self.bridge.receive()).chunk.sequence == 3

    async def test_stale_scheduled_callback_covers_a_new_pending_epoch(self) -> None:
        self.publish(0)
        assert (await self.bridge.receive()).chunk.sequence == 0
        self.publish(1)

        assert self.scheduler.total_calls == 1
        assert len(self.scheduler.callbacks) == 1
        self.scheduler.run_all()
        assert (await self.bridge.receive()).chunk.sequence == 1

    async def test_close_while_pending_drains_then_closes_idempotently(self) -> None:
        self.publish(7, playback_active=True)
        self.bridge.close()
        self.bridge.close()
        self.scheduler.run_all()

        captured = await self.bridge.receive()
        assert captured.playback_active
        assert captured.chunk.data == b"\x07\x00"
        with pytest.raises(CaptureBridgeClosed):
            await self.bridge.receive()
        with pytest.raises(CaptureBridgeClosed):
            self.publish(8)

    async def test_reserved_conversion_gap_is_exact_on_next_delivery(self) -> None:
        failed = self.bridge.reserve()
        assert failed.sequence == 0
        self.publish(1)
        self.scheduler.run_all()

        delivered = await self.bridge.receive()

        assert delivered.chunk.sequence == 1
        assert delivered.chunk.dropped_before == 1
        assert failed.captured_at_ns == 1_000_000
        assert delivered.chunk.captured_at_ns == 1_000_001

    async def test_synchronized_producer_consumer_contention_preserves_every_frame(self) -> None:
        permit = threading.Event()
        published = threading.Event()
        failures: list[BaseException] = []

        def producer() -> None:
            try:
                for value in range(100):
                    permit.wait()
                    permit.clear()
                    self.publish(value)
                    published.set()
            except BaseException as exc:
                failures.append(exc)
                published.set()

        thread = threading.Thread(target=producer)
        thread.start()
        delivered: list[int] = []
        for _ in range(100):
            permit.set()
            assert published.wait(timeout=2)
            published.clear()
            self.scheduler.run_all()
            item = await self.bridge.receive()
            delivered.append(int.from_bytes(item.chunk.data, "little"))
        thread.join(timeout=2)

        assert not thread.is_alive()
        assert failures == []
        assert delivered == list(range(100))
        assert self.bridge.snapshot().dropped_chunks == 0
