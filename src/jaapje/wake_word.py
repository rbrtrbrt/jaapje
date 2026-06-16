"""Wake word detection interface and implementations."""

import logging
from collections.abc import Callable
from pathlib import Path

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
        """Number of samples per frame required by this engine."""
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
    """Wake word detection backed by LiveKit WakeWord (ONNX conv-attention).

    Uses a sliding window over ~2 seconds of 16 kHz audio.  Each call to
    ``process()`` appends the frame to an internal ring buffer and runs the
    ONNX model every ``stride`` samples on the most recent ``window`` samples.

    Parameters
    ----------
    model_paths:
        List of paths to ONNX classifier files (e.g. ``["jaapje.onnx"]``).
    threshold:
        Detection confidence threshold (0.0-1.0).  Default: 0.5.
    stride:
        Samples between consecutive predictions.  Default: 1280 (80 ms at 16 kHz).
    window:
        Total audio window passed to the model (samples).
        Default: 32000 (2 seconds at 16 kHz).
    """

    def __init__(
        self,
        model_paths: list[str | Path],
        threshold: float = 0.5,
        stride: int = 1280,
        window: int = 32000,
        sample_rate: int = WAKE_WORD_SAMPLE_RATE,
    ) -> None:
        super().__init__(sample_rate)
        self._threshold = threshold
        self._stride = stride
        self._window = window
        self._model_paths = [Path(p) for p in model_paths]
        self._model: object | None = None
        self._buffer = np.zeros(window, dtype=np.int16)
        self._buffer_pos = 0
        self._samples_since_predict = 0
        self._model_names: list[str] = []

    @property
    def frame_length(self) -> int:
        return self._stride

    @property
    def model(self) -> object:
        if self._model is None:
            self._load_model()
        return self._model

    def _load_model(self) -> None:
        """Import livekit-wakeword and load ONNX classifiers (lazy)."""
        try:
            from livekit.wakeword import WakeWordModel  # type: ignore[import-untyped]
        except ImportError as exc:
            raise ImportError(
                "livekit-wakeword is required for LiveKitWakeWordDetector. "
                "Install with: uv add livekit-wakeword"
            ) from exc

        self._model = WakeWordModel(models=[str(p) for p in self._model_paths])
        # WakeWordModel.predict() keys scores by the ONNX filename stem
        # (e.g. "hey_buddy_de_medium"), NOT the full path.  Match that here,
        # otherwise scores.get(name) never hits and detection silently fails.
        self._model_names = [p.stem for p in self._model_paths]

    def process(self, pcm_frame: bytes) -> int:
        """Accumulate PCM frame, run sliding-window prediction every stride.

        Returns the index of the highest-scoring keyword above threshold,
        or -1 if no detection.
        """
        chunk = np.frombuffer(pcm_frame, dtype=np.int16)
        n = len(chunk)

        # ring-buffer append
        if self._buffer_pos + n <= self._window:
            self._buffer[self._buffer_pos : self._buffer_pos + n] = chunk
        else:
            remaining = self._window - self._buffer_pos
            self._buffer[self._buffer_pos :] = chunk[:remaining]
            self._buffer[: n - remaining] = chunk[remaining:]
        self._buffer_pos = (self._buffer_pos + n) % self._window

        self._samples_since_predict += n
        if self._samples_since_predict < self._stride:
            return -1
        self._samples_since_predict = 0

        # rotate ring buffer so newest samples are at the end
        if self._buffer_pos == 0:
            audio = self._buffer
        else:
            audio = np.concatenate(
                [self._buffer[self._buffer_pos :], self._buffer[: self._buffer_pos]]
            )
        return self._predict(audio)

    def _predict(self, audio: np.ndarray) -> int:
        """Run the ONNX model, return highest-scoring keyword index."""
        scores: dict[str, float] = self.model.predict(audio)  # type: ignore[union-attr]
        best_idx = -1
        best_score = 0.0
        for idx, name in enumerate(self._model_names):
            score = scores.get(name, 0.0)
            if score > best_score and score >= self._threshold:
                best_score = score
                best_idx = idx
        if best_idx >= 0:
            self._fire_callbacks()
        return best_idx

    def reset(self) -> None:
        self._buffer.fill(0)
        self._buffer_pos = 0
        self._samples_since_predict = 0

    def close(self) -> None:
        self._model = None
