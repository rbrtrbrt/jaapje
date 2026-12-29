import asyncio
import struct
import threading
import time

from jaapje.activation import LocalWakeListener
from jaapje.capture import CapturedAudio
from jaapje.domain import AudioChunk, PCMFormat


def frame(sequence, value=0):
    return CapturedAudio(
        AudioChunk(data=struct.pack('<640h', *([value] * 640)),
                   format=PCMFormat(sample_rate=16000, channels=1, sample_width=2),
                   sequence=sequence, captured_at_ns=time.monotonic_ns()),
        playback_active=False,
    )


def test_wake_retains_utterance_during_inference_and_connect_without_previous_speech():
    async def run():
        incoming = asyncio.Queue()
        processing = threading.Event()
        release = threading.Event()
        loop_thread = threading.get_ident()

        class Detector:
            def process(self, pcm):
                assert threading.get_ident() != loop_thread
                if pcm == frame(0, 10000).chunk.data:
                    processing.set()
                    release.wait(1)
                    return 0
                return -1

            def reset(self):
                pass

            def close(self):
                pass

        listener = LocalWakeListener(incoming.get, Detector(), threshold_dbfs=-26)
        listener.start()
        try:
            for n in range(10):
                await incoming.put(frame(n))
                await asyncio.sleep(0.002)
            await incoming.put(frame(10, 10000))
            while not processing.is_set():
                await asyncio.sleep(0.001)
            await incoming.put(frame(11, 12000))
            await asyncio.sleep(0.01)
            release.set()
            wake = await asyncio.wait_for(listener.wait_wake(), 1)
            listener.activate(wake)
            await incoming.put(frame(12, 14000))
            await asyncio.sleep(0.01)
            assert [(await listener.receive()).chunk.sequence for _ in range(3)] == [10, 11, 12]
        finally:
            release.set()
            await listener.close()
    asyncio.run(run())


def test_soft_command_needs_its_own_quiet_boundary_and_keeps_its_quiet_tail():
    async def run(background, wake_level, expected):
        incoming = asyncio.Queue()

        class Detector:
            def process(self, pcm): return 0 if pcm == frame(0, wake_level).chunk.data else -1
            def reset(self): pass
            def close(self): pass

        listener = LocalWakeListener(incoming.get, Detector(), threshold_dbfs=-26)
        listener.start()
        try:
            for n in range(10):
                await incoming.put(frame(n, background))
                await asyncio.sleep(.003)
            await incoming.put(frame(10, wake_level))
            wake = listener.activate(await asyncio.wait_for(listener.wait_wake(), 1))
            assert wake.start == expected
            if expected is None:
                assert not listener.recording_preroll()
                return
            # Quiet speech is still part of the command, not the end of it.
            for n in range(11, 23):
                incoming.put_nowait(frame(n, wake_level))
            incoming.put_nowait(frame(23, background))
            async with asyncio.timeout(1):
                while listener.retained_through < 23:
                    await asyncio.sleep(0)
            with pytest.raises(TimeoutError):
                await listener.wait_initial_quiet(timeout=0)
            for n in range(24, 33):
                incoming.put_nowait(frame(n, background))
            await listener.wait_initial_quiet(timeout=1)
            assert [x.chunk.sequence for x in listener.recording_preroll()] == list(range(10, 33))
        finally:
            await listener.close()

    import pytest

    asyncio.run(run(100, 650, 10))  # Soft speech after a quiet room.
    asyncio.run(run(700, 650, None))  # No soft boundary in continuous background.
    asyncio.run(run(700, 9000, 10))  # Normal speech still works over that background.


def test_native_detector_failure_ends_local_listening_instead_of_silent_dead_capture():
    import pytest

    async def run():
        incoming = asyncio.Queue()

        class Detector:
            def process(self, pcm):
                raise OSError("inference failed")
            def reset(self): pass
            def close(self): pass

        listener = LocalWakeListener(incoming.get, Detector(), threshold_dbfs=-26)
        listener.start()
        try:
            await incoming.put(frame(0))
            with pytest.raises(RuntimeError, match="wake detector failed"):
                await asyncio.wait_for(listener.wait_wake(), 1)
        finally:
            await listener.close()
    asyncio.run(run())


def test_ambiguous_wake_boundary_never_authorizes_earlier_audio():
    async def run():
        incoming = asyncio.Queue()
        class Detector:
            def process(self, pcm): return 0
            def reset(self): pass
            def close(self): pass
        listener = LocalWakeListener(incoming.get, Detector(), threshold_dbfs=-26)
        listener.start()
        try:
            await incoming.put(frame(0, 10000))
            wake = await asyncio.wait_for(listener.wait_wake(), 1)
            listener.activate(wake)
            assert listener.recording_preroll() == ()
            pending_prompt_audio = [frame(n, 9000) for n in range(1, 5)]
            reply = asyncio.create_task(listener.wait_for_reply(timeout=1))
            await asyncio.sleep(0)
            for item in pending_prompt_audio:
                incoming.put_nowait(item)
            for n in range(5, 8):
                incoming.put_nowait(frame(n, 650))
            await reply
            assert [item.chunk.sequence for item in listener.recording_preroll()] == [5, 6, 7]
            assert [(await listener.receive()).chunk.sequence for _ in range(3)] == [5, 6, 7]
        finally:
            await listener.close()
    asyncio.run(run())


def test_activation_ring_expiry_distinguishes_lost_onset_from_lost_detection():
    from dataclasses import replace

    import pytest

    from jaapje.activation import DETECTOR_FRAMES, CommandUnavailableError

    async def run(oldest):
        incoming = asyncio.Queue()
        processed = asyncio.Event()
        loop = asyncio.get_running_loop()

        class Detector:
            def process(self, pcm):
                loop.call_soon_threadsafe(processed.set)
                return 0 if struct.unpack_from("<h", pcm)[0] == 12000 else -1

            def reset(self): pass
            def close(self): pass

        async def infer(sequence, value):
            # Drain inference per frame so only the retention ring can overflow.
            incoming.put_nowait(frame(sequence, value))
            await asyncio.wait_for(processed.wait(), 1)
            processed.clear()

        listener = LocalWakeListener(incoming.get, Detector(), threshold_dbfs=-26)
        listener.start()
        try:
            for n in range(10):
                await infer(n, 0)
            await infer(10, 10000)
            await infer(11, 12000)
            wake = await asyncio.wait_for(listener.wait_wake(), 1)
            assert (wake.start, wake.detected) == (10, 11)
            end = oldest + DETECTOR_FRAMES
            for n in range(12, end):
                await infer(n, 10000)

            if oldest > wake.detected:
                with pytest.raises(CommandUnavailableError, match="expired"):
                    listener.activate(wake)
                with pytest.raises(CommandUnavailableError):
                    listener.recording_preroll()
                return

            effective = listener.activate(wake)
            if oldest == wake.start:
                assert effective == wake
                assert listener.recording_preroll()[0].chunk.sequence == wake.start
                return

            assert effective == replace(wake, start=None)
            assert listener.recording_preroll() == ()
            prompt = frame(end, 10000)
            reply = asyncio.create_task(listener.wait_for_reply(timeout=1))
            await asyncio.sleep(0)
            incoming.put_nowait(prompt)
            for n in range(end + 1, end + 4):
                incoming.put_nowait(frame(n, 650))
            await reply
            assert [(await listener.receive()).chunk.sequence for _ in range(3)] == [
                end + 1, end + 2, end + 3,
            ]
        finally:
            await listener.close()

    for oldest in (10, 11, 12):
        asyncio.run(run(oldest))


def test_ambiguous_detection_invalidated_by_capture_gap_cannot_start_clarification():
    import pytest

    from jaapje.activation import CommandUnavailableError

    async def run():
        incoming = asyncio.Queue()

        class Detector:
            def process(self, pcm): return 0
            def reset(self): pass
            def close(self): pass

        listener = LocalWakeListener(incoming.get, Detector(), threshold_dbfs=-26)
        listener.start()
        try:
            incoming.put_nowait(frame(0, 10000))
            wake = await asyncio.wait_for(listener.wait_wake(), 1)
            incoming.put_nowait(frame(2, 10000))
            await asyncio.wait_for(listener.wait_wake(), 1)
            with pytest.raises(CommandUnavailableError, match="interrupted"):
                listener.activate(wake)
        finally:
            await listener.close()

    asyncio.run(run())


def test_cue_overlap_retains_speech_while_attenuating_the_two_notes():
    from dataclasses import replace

    import numpy as np

    from jaapje.cues import opening_cue

    async def run():
        incoming = asyncio.Queue()
        class Detector:
            def process(self, pcm): return 0 if pcm == frame(0, 10000).chunk.data else -1
            def reset(self): pass
            def close(self): pass
        listener = LocalWakeListener(incoming.get, Detector(), threshold_dbfs=-26)
        listener.start()
        try:
            for n in range(10):
                await incoming.put(frame(n))
                await asyncio.sleep(.002)
            await incoming.put(frame(10, 10000))
            listener.activate(await asyncio.wait_for(listener.wait_wake(), 1))
            cue = np.frombuffer(opening_cue(16000), dtype="<i2")
            # Delayed cue echo, once alone and once over speech-band energy.
            echo = np.pad(cue, (1100, 820)).astype(float)
            voice = 6000 * np.sin(2 * np.pi * 300 * np.arange(len(echo)) / 16000)
            voice[len(echo) // 2:] = 0
            mixed = (voice + echo).astype("<i2").reshape(-1, 640)
            for n, samples in enumerate(mixed, 11):
                item = frame(n)
                incoming.put_nowait(replace(item, chunk=replace(item.chunk, data=samples.tobytes()),
                                             cue_overlap=True, playback_active=True))
            incoming.put_nowait(frame(19, 3000))
            async with asyncio.timeout(1):
                retained = [await listener.receive() for _ in range(10)]
            assert [item.chunk.sequence for item in retained] == list(range(10, 20))
            assert retained[0].chunk.data == frame(10, 10000).chunk.data
            assert retained[-1].chunk.data == frame(19, 3000).chunk.data
            audio = np.frombuffer(b"".join(x.chunk.data for x in retained[1:-1]), dtype="<i2")
            assert np.corrcoef(voice[:2560], audio[:2560])[0, 1] > .95
            assert np.std(audio[2800:]) < np.std(echo[2800:]) * .15
        finally:
            await listener.close()
    asyncio.run(run())


def test_noise_only_positive_after_release_does_not_prompt_or_mask_the_next_wake():
    async def run():
        incoming = asyncio.Queue()

        class Detector:
            def process(self, pcm):
                return 0 if struct.unpack_from("<h", pcm)[0] in (120, 10000) else -1
            def reset(self): pass
            def close(self): pass

        listener = LocalWakeListener(incoming.get, Detector(), threshold_dbfs=-26)
        listener.start()
        try:
            for n in range(10):
                incoming.put_nowait(frame(n))
                await asyncio.sleep(.003)
            incoming.put_nowait(frame(10, 10000))
            listener.activate(await asyncio.wait_for(listener.wait_wake(), 1))
            listener.release()
            for n in range(11, 24):
                incoming.put_nowait(frame(n, 100))
                await asyncio.sleep(.003)
            # Detector positive at the room floor, followed immediately by
            # a real wake. Evaluate each against its own capture window.
            incoming.put_nowait(frame(24, 120))
            incoming.put_nowait(frame(25, 10000))
            wake = await asyncio.wait_for(listener.wait_wake(), 1)
            assert (wake.start, wake.detected) == (25, 25)
            listener.activate(wake)
            assert [x.chunk.sequence for x in listener.recording_preroll()] == [25]
        finally:
            await listener.close()

    asyncio.run(run())


def test_command_overflow_aborts_without_silently_truncating_or_replaying_next_activation():
    import pytest

    from jaapje.activation import COMMAND_FRAMES, CommandUnavailableError

    async def run():
        incoming = asyncio.Queue()
        class Detector:
            def process(self, pcm): return 0 if pcm == frame(0, 10000).chunk.data else -1
            def reset(self): pass
            def close(self): pass
        listener = LocalWakeListener(incoming.get, Detector(), threshold_dbfs=-26)
        listener.start()
        try:
            for n in range(10):
                await incoming.put(frame(n))
                await asyncio.sleep(.002)
            await incoming.put(frame(10, 10000))
            listener.activate(await asyncio.wait_for(listener.wait_wake(), 1))
            for n in range(11, 11 + COMMAND_FRAMES):
                await incoming.put(frame(n, 12000))
            await asyncio.sleep(.01)
            with pytest.raises(CommandUnavailableError, match="limit"):
                await listener.receive()
            listener.release()
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(listener.receive(), .01)
        finally:
            await listener.close()
    asyncio.run(run())


def test_queued_and_late_detector_positives_cannot_reactivate_released_input():
    async def run(*, ambiguous):
        incoming = asyncio.Queue()
        delivered = asyncio.Queue()
        processed = asyncio.Queue()
        blocked = threading.Event()
        finish_inference = threading.Event()
        loop = asyncio.get_running_loop()
        sequence = 0

        async def receive():
            captured = await incoming.get()
            delivered.put_nowait(captured.chunk.sequence)
            return captured

        class Detector:
            def process(self, pcm):
                value = struct.unpack_from('<h', pcm)[0]
                if value == 12000:
                    blocked.set()
                    if not finish_inference.wait(2):
                        raise TimeoutError("test did not release inference")
                loop.call_soon_threadsafe(processed.put_nowait, value)
                return 0 if value else -1

            def reset(self): pass
            def close(self): pass

        async def deliver(value=0):
            nonlocal sequence
            current = sequence
            sequence += 1
            incoming.put_nowait(frame(current, value))
            assert await asyncio.wait_for(delivered.get(), 1) == current
            return current

        async def infer(value=0):
            current = await deliver(value)
            assert await asyncio.wait_for(processed.get(), 1) == value
            return current

        listener = LocalWakeListener(receive, Detector(), threshold_dbfs=-26)
        listener.start()
        pending = None
        try:
            if not ambiguous:
                for _ in range(10):
                    await infer()
            await infer(10000)
            wake = await asyncio.wait_for(listener.wait_wake(), 1)

            # This second completion can refill the wake queue after its first
            # item was consumed but before activation acquires ownership.
            await infer(11000)
            await infer()  # Worker-to-loop barrier for the preceding positive.

            await deliver(12000)
            assert await asyncio.to_thread(blocked.wait, 1)
            await deliver(13000)  # Already queued under the old generation.
            listener.activate(wake)
            if ambiguous:
                assert listener.recording_preroll() == ()
            listener.release()

            pending = asyncio.create_task(listener.wait_wake())
            finish_inference.set()
            await deliver()
            for value in (12000, 13000, 0):
                assert await asyncio.wait_for(processed.get(), 1) == value
            assert not pending.done()
            assert listener.recording_preroll() == ()

            # A genuinely fresh, quiet-delimited wake must still be accepted.
            for _ in range(9):
                await infer()
            fresh_sequence = await infer(14000)
            fresh = await asyncio.wait_for(pending, 1)
            assert (fresh.start, fresh.detected) == (fresh_sequence, fresh_sequence)
            listener.activate(fresh)
            assert [item.chunk.sequence for item in listener.recording_preroll()] == [
                fresh_sequence,
            ]
        finally:
            finish_inference.set()
            if pending is not None and not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            await listener.close()

    asyncio.run(run(ambiguous=False))
    asyncio.run(run(ambiguous=True))


def test_announcement_cannot_wake_even_with_delayed_capture_or_partial_model_state():
    async def run():
        incoming = asyncio.Queue()
        primed = asyncio.Event()
        loop = asyncio.get_running_loop()

        class Detector:
            def reset(self):
                self.partial = False

            def process(self, pcm):
                if pcm == frame(0, 10000).chunk.data:
                    self.partial = True
                    loop.call_soon_threadsafe(primed.set)
                elif self.partial or pcm == frame(0, 12000).chunk.data:
                    return 0
                return -1

            def close(self):
                pass

        listener = LocalWakeListener(incoming.get, Detector(), threshold_dbfs=-26)
        listener.start()
        try:
            incoming.put_nowait(frame(0, 10000))
            await asyncio.wait_for(primed.wait(), 1)
            with listener.announcement():
                incoming.put_nowait(frame(1, 12000))
                await asyncio.sleep(0)
                delayed = frame(2, 12000)
            incoming.put_nowait(delayed)
            incoming.put_nowait(frame(3, 9000))
            incoming.put_nowait(frame(4, 12000))
            wake = await asyncio.wait_for(listener.wait_wake(), 1)
            assert wake.detected == 4
        finally:
            await listener.close()

    asyncio.run(run())
