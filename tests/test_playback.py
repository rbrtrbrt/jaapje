import ast
import inspect
import threading

import pytest

from jaapje.domain import PCMFormat
from jaapje.playback import (
    ACOUSTIC_TAIL_SECONDS,
    InterruptiblePCMBuffer,
    PlaybackActivity,
)


class FakeClock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class TestCircularPlayback:
    def setup_method(self) -> None:
        self.format = PCMFormat(sample_rate=1_000, channels=1, sample_width=2)

    def buffer(
        self, *, capacity_bytes: int = 16, prebuffer_bytes: int = 0
    ) -> InterruptiblePCMBuffer:
        return InterruptiblePCMBuffer(
            format=self.format,
            capacity_bytes=capacity_bytes,
            prebuffer_bytes=prebuffer_bytes,
        )

    def test_exact_empty_render_is_idle_silence(self) -> None:
        playback = self.buffer()

        render = playback.render(8)

        assert render.data == bytes(8)
        assert render.emitted_model_bytes == 0
        assert not render.underrun_started
        assert render.queued_bytes == 0

    def test_exact_full_buffer_renders_in_order(self) -> None:
        playback = self.buffer(capacity_bytes=16)

        appended = playback.append(b"1111222233334444")
        render = playback.render(16)

        assert appended.accepted_bytes == 16
        assert appended.discarded_bytes == 0
        assert render.data == b"1111222233334444"
        assert render.emitted_model_bytes == 16
        assert render.queued_bytes == 0

    def test_completed_partial_render_pads_without_underrun(self) -> None:
        playback = self.buffer()
        playback.append(b"11112222")
        playback.finish_turn()

        render = playback.render(12)

        assert render.data == b"11112222" + bytes(4)
        assert render.emitted_model_bytes == 8
        assert not render.underrun_started

    def test_wraparound_and_multiple_wraps_preserve_order(self) -> None:
        playback = self.buffer(capacity_bytes=16)
        playback.append(b"111122223333")
        assert playback.render(8).data == b"11112222"

        playback.append(b"444455556666")
        assert playback.render(12).data == b"333344445555"
        playback.append(b"777788889999")

        assert playback.render(16).data == b"6666777788889999"

    def test_overflow_retains_newest_complete_frames_and_exact_discard_count(self) -> None:
        playback = self.buffer(capacity_bytes=12)
        playback.append(b"11112222")

        result = playback.append(b"3333444455556666")

        assert result.accepted_bytes == 12
        assert result.discarded_bytes == 12
        assert result.queued_bytes == 12
        assert playback.render(12).data == b"444455556666"
        assert playback.snapshot().discarded_bytes == 12

    def test_interrupt_atomically_discards_queue_and_resets_state(self) -> None:
        playback = self.buffer(prebuffer_bytes=8)
        playback.append(b"11112222")
        assert playback.render(4).data == b"1111"

        interrupted = playback.interrupt()

        assert interrupted.discarded_bytes == 4
        assert playback.render(4).data == bytes(4)
        snapshot = playback.snapshot()
        assert not snapshot.producer_turn_open
        assert snapshot.prebuffering
        assert not snapshot.physical_playback_started

    def test_queued_prebuffer_audio_is_truthful_silence(self) -> None:
        playback = self.buffer(capacity_bytes=2_000, prebuffer_bytes=1_600)
        playback.append(bytes([1, 0]) * 400)

        render = playback.render(200)

        assert render.data == bytes(200)
        assert not render.emitted_model_audio
        assert render.emitted_model_bytes == 0
        assert render.queued_bytes == 800
        assert playback.snapshot().prebuffering

    def test_crossing_800ms_threshold_emits_queued_audio_in_order(self) -> None:
        playback = self.buffer(capacity_bytes=2_000, prebuffer_bytes=1_600)
        first_half = bytes(range(200)) * 4
        second_half = bytes(reversed(range(200))) * 4
        playback.append(first_half)
        playback.append(second_half)

        render = playback.render(400)

        assert render.data == (first_half + second_half)[:400]
        assert render.emitted_model_audio
        assert not playback.snapshot().prebuffering
        assert playback.snapshot().physical_playback_started

    def test_completed_short_turn_releases_below_prebuffer(self) -> None:
        playback = self.buffer(capacity_bytes=16, prebuffer_bytes=12)
        playback.append(b"11112222")
        assert not playback.render(4).emitted_model_audio

        playback.finish_turn()

        render = playback.render(8)
        assert render.data == b"11112222"
        assert not render.underrun_started

    def test_unfinished_starvation_is_pending_until_nonempty_append(self) -> None:
        playback = self.buffer(capacity_bytes=24, prebuffer_bytes=12)
        playback.append(b"111122223333")
        assert playback.render(8).data == b"11112222"

        starved = playback.render(8)

        assert starved.data == b"3333" + bytes(4)
        assert starved.emitted_model_bytes == 4
        assert not starved.underrun_started
        assert playback.snapshot().starvation_pending
        assert not playback.snapshot().prebuffering
        assert not playback.render(8).underrun_started

        confirmed = playback.append(b"44445555")
        assert confirmed.underrun_confirmed
        assert not playback.snapshot().starvation_pending
        assert playback.snapshot().prebuffering
        assert not playback.render(8).emitted_model_audio
        continuation = playback.append(b"6666")
        assert not continuation.underrun_confirmed
        restarted = playback.render(12)
        assert restarted.data == b"444455556666"
        assert not restarted.underrun_started

    def test_completion_and_interruption_clear_pending_as_terminal_padding(self) -> None:
        for resolve in ("finish", "interrupt"):
            playback = self.buffer(capacity_bytes=16, prebuffer_bytes=8)
            playback.append(b"11112222")
            playback.render(6)
            candidate = playback.render(6)
            assert candidate.data == b"22" + bytes(4)
            assert playback.snapshot().starvation_pending

            if resolve == "finish":
                playback.finish_turn()
            else:
                playback.interrupt()

            snapshot = playback.snapshot()
            assert not snapshot.starvation_pending
            assert not snapshot.physical_playback_started
            assert snapshot.prebuffering

    def test_empty_append_does_not_confirm_pending_starvation(self) -> None:
        playback = self.buffer(capacity_bytes=16, prebuffer_bytes=8)
        playback.append(b"11112222")
        playback.render(6)
        playback.render(6)

        result = playback.append(b"")

        assert not result.underrun_confirmed
        assert playback.snapshot().starvation_pending

    def test_failure_confirms_and_clears_pending_starvation_once(self) -> None:
        playback = self.buffer(capacity_bytes=16, prebuffer_bytes=8)
        playback.append(b"11112222")
        playback.render(6)
        playback.render(6)

        first = playback.fail_turn()
        second = playback.fail_turn()

        assert first.underrun_confirmed
        assert not second.underrun_confirmed
        assert not playback.snapshot().starvation_pending

    def test_zero_samples_from_queue_count_as_emitted_model_audio(self) -> None:
        playback = self.buffer()
        playback.append(bytes(8))

        render = playback.render(8)

        assert render.data == bytes(8)
        assert render.emitted_model_audio
        assert render.emitted_model_bytes == 8

    def test_frame_alignment_is_enforced_at_every_pcm_boundary(self) -> None:
        with pytest.raises(ValueError):
            InterruptiblePCMBuffer(
                format=self.format,
                capacity_bytes=7,
                prebuffer_bytes=0,
            )
        playback = self.buffer()
        with pytest.raises(ValueError):
            playback.append(b"1")
        with pytest.raises(ValueError):
            playback.render(3)

    def test_synchronized_concurrent_append_render_and_interrupt_preserve_order(self) -> None:
        playback = self.buffer(capacity_bytes=24)
        first_ready = threading.Event()
        first_rendered = threading.Event()
        second_ready = threading.Event()
        interrupted = threading.Event()
        third_ready = threading.Event()
        results: list[bytes | int] = []

        def producer() -> None:
            playback.append(b"11112222")
            first_ready.set()
            first_rendered.wait()
            playback.append(b"33334444")
            second_ready.set()
            interrupted.wait()
            playback.append(b"55556666")
            third_ready.set()

        def consumer() -> None:
            first_ready.wait()
            results.append(playback.render(8).data)
            first_rendered.set()
            second_ready.wait()
            results.append(playback.interrupt().discarded_bytes)
            interrupted.set()
            third_ready.wait()
            results.append(playback.render(8).data)

        threads = [threading.Thread(target=producer), threading.Thread(target=consumer)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=2)

        assert not any(thread.is_alive() for thread in threads)
        assert results == [b"11112222", 8, b"55556666"]

    def test_synchronized_callback_candidate_and_append_confirm_once(self) -> None:
        playback = self.buffer(capacity_bytes=24, prebuffer_bytes=12)
        playback.append(b"111122223333")
        playback.render(8)
        candidate_rendered = threading.Event()
        continuation_appended = threading.Event()
        results: list[bool] = []

        def consumer() -> None:
            results.append(playback.render(8).underrun_started)
            candidate_rendered.set()
            continuation_appended.wait()
            results.append(playback.render(8).emitted_model_audio)

        def producer() -> None:
            candidate_rendered.wait()
            results.append(playback.append(b"44445555").underrun_confirmed)
            results.append(playback.append(b"6666").underrun_confirmed)
            continuation_appended.set()

        threads = [threading.Thread(target=consumer), threading.Thread(target=producer)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=2)

        assert not any(thread.is_alive() for thread in threads)
        assert results == [False, True, False, True]

    def test_ring_and_render_avoid_front_deletion_and_unbounded_callback_work(self) -> None:
        tree = ast.parse(inspect.getsource(InterruptiblePCMBuffer))
        assert not any(isinstance(node, ast.Delete) for node in ast.walk(tree))
        render_source = inspect.getsource(InterruptiblePCMBuffer.render)
        assert "pop(" not in render_source
        assert "for " not in render_source
        assert "while " not in render_source


class TestPlaybackActivity:
    def test_deadline_expires_exactly_250ms_after_last_emitted_frame(self) -> None:
        clock = FakeClock(10.0)
        activity = PlaybackActivity(clock=clock)
        playback = InterruptiblePCMBuffer(
            format=PCMFormat(sample_rate=1_000, channels=1, sample_width=2),
            capacity_bytes=16,
            prebuffer_bytes=0,
        )
        playback.append(bytes(8))

        activity.observe(playback.render(8))

        assert ACOUSTIC_TAIL_SECONDS == 0.250
        assert activity.is_active()
        clock.now = 10.2
        playback.append(bytes(4))
        activity.observe(playback.render(4))
        clock.now = 10.449999
        assert activity.is_active()
        clock.now = 10.450
        assert not activity.is_active()
