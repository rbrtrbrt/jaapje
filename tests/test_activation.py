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
            await incoming.put(frame(0, 10000))
            wake = await asyncio.wait_for(listener.wait_wake(), 1)
            with pytest.raises(CommandUnavailableError, match="boundary"):
                listener.activate(wake)
        finally:
            await listener.close()
    asyncio.run(run())


def test_cue_energy_uncertainty_aborts_retention_instead_of_uploading_echo():
    from dataclasses import replace

    import pytest

    from jaapje.activation import CommandUnavailableError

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
            await incoming.put(replace(frame(11, 12000), cue_overlap=True))
            await asyncio.sleep(.01)
            with pytest.raises(CommandUnavailableError, match="cue"):
                await listener.receive()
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


def test_cached_detector_refuses_unknown_frontend_before_any_model_session(tmp_path):
    import pytest

    from jaapje.wake_word import CachedLiveKitWakeWordDetector

    frontend = tmp_path / 'unpinned.onnx'
    frontend.write_bytes(b'not the qualified pinned mel graph')
    detector = CachedLiveKitWakeWordDetector([tmp_path / 'classifier.onnx'], frontend)
    with pytest.raises(ValueError, match='qualified pinned mel'):
        detector.process(bytes(1280))
