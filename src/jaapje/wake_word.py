"""Wake word detection interface and implementations."""

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import numpy as np

logger = logging.getLogger(__name__)


# 16kHz, 16-bit mono -- matches XVF3800 ASR channel and AudioHAL input
WAKE_WORD_SAMPLE_RATE = 16000
WAKE_WORD_SAMPLE_WIDTH = 2
WAKE_WORD_CHANNELS = 1


class WakeWordDetector:
    """Abstract base for wake word detection engines.

    Concrete implementations provide ``process()`` which takes a PCM audio
    frame and returns the index of the detected keyword, or -1 if none.

    Frame length is engine-specific and exposed via ``frame_length`` (in samples).
    """

    def __init__(self, sample_rate: int = WAKE_WORD_SAMPLE_RATE) -> None:
        self.sample_rate = sample_rate
        self._callbacks: list[Callable[[], None]] = []

    @property
    def frame_length(self) -> int:
        """Number of samples per inference step."""
        raise NotImplementedError

    def add_callback(self, callback: Callable[[], None]) -> None:
        """Register a callback invoked on each detection."""
        self._callbacks.append(callback)

    def process(self, pcm_frame: bytes) -> int:
        """Process one frame of PCM audio.

        Returns the keyword index of the detected wake word, or -1 if none.
        Concrete engines override this.
        """
        raise NotImplementedError

    def reset(self) -> None:
        """Reset detector state between utterances."""
        pass

    def close(self) -> None:
        """Release engine resources."""
        pass

    def _fire_callbacks(self) -> None:
        for cb in self._callbacks:
            try:
                cb()
            except Exception:
                logger.debug("Wake word callback error", exc_info=True)


class StubDetector(WakeWordDetector):
    """Predictable stub for harness testing.  Fires every N frames."""

    def __init__(
        self,
        detect_every_n_frames: int = 50,
        frame_len_samples: int = 512,
        sample_rate: int = WAKE_WORD_SAMPLE_RATE,
    ) -> None:
        super().__init__(sample_rate)
        self._detect_every = detect_every_n_frames
        self._frame_len = frame_len_samples
        self._frame_count = 0

    @property
    def frame_length(self) -> int:
        return self._frame_len

    def process(self, pcm_frame: bytes) -> int:
        self._frame_count += 1
        if self._frame_count % self._detect_every == 0:
            self._fire_callbacks()
            return 0
        return -1

    def reset(self) -> None:
        self._frame_count = 0


class LiveKitWakeWordDetector(WakeWordDetector):
    """LiveKit WakeWord 2 buffers partial steps and owns all streaming state."""

    def __init__(self, model_path: str | Path, threshold: float = 0.80) -> None:
        import onnxruntime
        from livekit.wakeword import WakeWordModel

        super().__init__()
        # SessionOptions is a native pybind export without type stubs.
        options = cast(Any, onnxruntime).SessionOptions()
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        self._threshold = threshold
        self._name = Path(model_path).stem
        # Load and warm up before the listener starts its bounded capture queue.
        self._model: WakeWordModel | None = WakeWordModel(models=[model_path], sess_options=options)
        self.last_score = 0.0

    @property
    def frame_length(self) -> int:
        return 1280

    def process(self, pcm_frame: bytes) -> int:
        if self._model is None:
            raise RuntimeError("wake detector is closed")
        samples = np.frombuffer(pcm_frame, dtype=np.int16)
        self.last_score = self._model.predict(samples)[self._name]
        if self.last_score < self._threshold:
            return -1
        self._fire_callbacks()
        return 0

    def reset(self) -> None:
        if self._model is not None:
            self._model.reset()
        self.last_score = 0.0

    def close(self) -> None:
        self._model = None
