"""Wake word detection interface and implementations."""

import hashlib
import logging
from collections import deque
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Protocol, cast

import numpy as np

logger = logging.getLogger(__name__)
PINNED_MEL_SHA256 = "c69f8504ca2cc7872b28cae7b49cbe1dde19eb88381a41128ee69ced96d51fa3"
"""Qualified C=16 frontend; changing it requires explicit cached parity qualification."""


class _SessionInput(Protocol):
    name: str


class _InferenceSession(Protocol):
    def get_inputs(self) -> list[_SessionInput]: ...

    def run(
        self,
        output_names: list[str] | None,
        input_feed: Mapping[str, np.ndarray],
    ) -> list[np.ndarray]: ...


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
        self.last_score: float = 0.0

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
        scores = cast(dict[str, float], self.model.predict(audio))  # type: ignore[union-attr]
        best_idx = -1
        best_score = 0.0
        for idx, name in enumerate(self._model_names):
            score = scores.get(name, 0.0)
            if score > best_score and score >= self._threshold:
                best_score = score
                best_idx = idx
        self.last_score = max((scores.get(n, 0.0) for n in self._model_names), default=0.0)
        if best_idx >= 0:
            self._fire_callbacks()
        return best_idx

    def reset(self) -> None:
        self._buffer.fill(0)
        self._buffer_pos = 0
        self._samples_since_predict = 0
        self.last_score = 0.0

    def close(self) -> None:
        self._model = None


# Frozen front-end constants (mirror livekit/wakeword/inference/model.py:16-18).
# The mel hop is 160 samples (10 ms); an 80 ms stride (1280 samples) therefore
# advances the mel by exactly 8 frames == one embedding stride, so 15 of 16
# embeddings are reusable between consecutive predictions.
_EMBEDDING_WINDOW = 76
_EMBEDDING_STRIDE = 8
_MIN_EMBEDDINGS = 16

# A4: ONNX intra-op thread count for the three front-end/classifier sessions.
# Measured on the Pi 4 (Cortex-A72, 4 cores): 2 threads is the sweet spot for
# these small models when all three sessions share the cores. The default
# (0 -> all cores) causes ~3.5x higher latency with high jitter due to
# per-op parallelization overhead exceeding the compute savings.
# See docs/spike-7-latency-plan.md, option A4.
_ORT_THREADS = 2


class CachedLiveKitWakeWordDetector(WakeWordDetector):
    """Latency-optimised LiveKit wake word detector (spike #7 follow-up, A2).

    Drop-in replacement for :class:`LiveKitWakeWordDetector` that caches the
    frozen front-end work between strides.  The library's ``WakeWordModel``
    recomputes the mel spectrogram and all 16 speech embeddings from scratch
    on every ``predict()``; on the Pi 4 that embedding loop is ~92% of the
    ~278 ms per-call cost (see ``docs/spike-7-latency-plan.md``, Step 0).

    Because an 80 ms stride advances the 2 s window by 8 mel frames, exactly
    one new embedding window appears per stride and the other 15 are reused.
    After the first prediction primes a rolling deque of 16 embeddings, each
    subsequent stride computes only the single new embedding and runs the
    classifier.  Measured on the Pi 4: ~278 ms -> ~22 ms (~12x), real time
    at the 80 ms stride, including the A4 ONNX session tuning
    (``intra_op_num_threads=2``) applied in :meth:`_load`.

    **Requires the pinned mel front-end** (``mel_pinned_path``): the bundled
    ``melspectrogram.onnx`` has a global ``ReduceMax`` normalization that
    breaks mel shift-invariance on speech, making embedding reuse invalid
    (recall 9/10 -> 8/10).  Pinning the max to a constant restores
    shift-invariance (verified exact on speech) and the existing classifier
    tolerates the level shift (recall 10/10, 0 FP).  Generate the pinned mel
    with ``scripts/patch_mel_pinned.py``.  Passing the bundled mel here will
    produce subtly wrong scores on speech — do not do it.
    """

    def __init__(
        self,
        model_paths: list[str | Path],
        mel_pinned_path: str | Path,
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
        self._mel_pinned_path = Path(mel_pinned_path)
        self._buffer = np.zeros(window, dtype=np.int16)
        self._buffer_pos = 0
        self._samples_since_predict = 0
        self.last_score: float = 0.0

        # Front-end + classifier (lazy-loaded).
        # Held as (session, input_name) tuples; built in _load with tuned
        # SessionOptions (A4: intra_op_num_threads=2 — measured ~3.5x faster
        # than the default all-cores setting on the Pi 4 for these small
        # models, because per-op parallelization overhead exceeds the compute
        # savings when three sessions share 4 cores).
        self._mel_session: tuple[_InferenceSession, str] | None = None
        self._embedding_session: tuple[_InferenceSession, str] | None = None
        self._classifiers: list[tuple[_InferenceSession, str]] = []

        # Rolling embedding cache: newest at the right.  None until primed.
        self._embedding_cache: deque[np.ndarray] | None = None
        # Diagnostics: how many embedding session.run calls the last predict made.
        # 16 while priming, 1 once the cache is engaged.
        self.embedding_calls: int = 0

    @property
    def frame_length(self) -> int:
        return self._stride

    def _load(self) -> None:
        """Import onnxruntime + build tuned sessions for the front-end and classifier."""
        import onnxruntime as ort  # type: ignore[import-untyped]
        from livekit.wakeword.resources import (  # type: ignore[import-untyped]
            get_embedding_model_path,
        )

        if not self._mel_pinned_path.exists():
            raise FileNotFoundError(
                f"Pinned mel model not found: {self._mel_pinned_path}\n"
                "Generate it with: uv run python scripts/patch_mel_pinned.py"
            )
        with self._mel_pinned_path.open("rb") as frontend:
            digest = hashlib.file_digest(frontend, "sha256").hexdigest()
        if digest != PINNED_MEL_SHA256:
            raise ValueError("cached detection requires the qualified pinned mel frontend")

        def _tuned_session(path: str | Path) -> tuple[_InferenceSession, str]:
            opts = cast(Any, ort.SessionOptions())
            opts.intra_op_num_threads = _ORT_THREADS
            opts.inter_op_num_threads = 1
            opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            sess = cast(
                _InferenceSession,
                ort.InferenceSession(
                    str(path), sess_options=opts, providers=["CPUExecutionProvider"]
                ),
            )
            return sess, sess.get_inputs()[0].name

        self._mel_session = _tuned_session(self._mel_pinned_path)
        self._embedding_session = _tuned_session(get_embedding_model_path())
        self._classifiers = []
        for p in self._model_paths:
            if not p.exists():
                raise FileNotFoundError(f"Wake word model not found: {p}")
            self._classifiers.append(_tuned_session(p))

    @property
    def _frontends_loaded(self) -> bool:
        return self._mel_session is not None

    def _ensure_loaded(self) -> None:
        if not self._frontends_loaded:
            self._load()

    def process(self, pcm_frame: bytes) -> int:
        """Accumulate PCM, run cached sliding-window prediction every stride."""
        self._ensure_loaded()
        chunk = np.frombuffer(pcm_frame, dtype=np.int16)
        n = len(chunk)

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

        if self._buffer_pos == 0:
            audio = self._buffer
        else:
            audio = np.concatenate(
                [self._buffer[self._buffer_pos :], self._buffer[: self._buffer_pos]]
            )
        return self._predict(audio)

    def _run_mel(self, audio_f: np.ndarray) -> np.ndarray:
        """Run the pinned mel session. Replicates MelSpectrogramFrontend.__call__."""
        assert self._mel_session is not None
        sess, input_name = self._mel_session
        inp = audio_f[np.newaxis].astype(np.float32)  # (1, samples)
        out = sess.run(None, {input_name: inp})[0]
        if out.ndim == 4:
            out = out[0, 0]  # (1,1,T,32) -> (T,32)
        elif out.ndim == 3:
            out = out[0]  # (1,T,32) -> (T,32)
        return cast(np.ndarray, out / 10.0 + 2.0)  # post-processing, matches the library

    def _run_embedding(self, window: np.ndarray) -> np.ndarray:
        """Run the embedding session on one (76,32) mel window -> (96,)."""
        assert self._embedding_session is not None
        sess, input_name = self._embedding_session
        inp = window[np.newaxis, ..., np.newaxis].astype(np.float32)  # (1,76,32,1)
        out = sess.run(None, {input_name: inp})[0]
        return cast(np.ndarray, out.squeeze(axis=(1, 2))[0])  # (1,1,1,96) -> (96,)

    def _predict(self, audio: np.ndarray) -> int:
        """Run the front-end + classifier, reusing cached embeddings when primed."""
        assert self._mel_session is not None
        assert self._embedding_session is not None

        audio_f = audio.astype(np.float32) / 32768.0
        audio_f = audio_f.flatten()

        mel = self._run_mel(audio_f)
        if mel.shape[0] < _EMBEDDING_WINDOW:
            self.last_score = 0.0
            return -1

        if self._embedding_cache is None:
            # Prime: compute all embeddings (identical to WakeWordModel.predict).
            embeddings, n_calls = self._compute_all_embeddings(mel)
            self.embedding_calls = n_calls
            if len(embeddings) < _MIN_EMBEDDINGS:
                self.last_score = 0.0
                return -1
            self._embedding_cache = deque(embeddings[-_MIN_EMBEDDINGS:], maxlen=_MIN_EMBEDDINGS)
        else:
            # Steady state: compute only the single newest embedding window.
            new_emb = self._compute_last_embedding(mel)
            self.embedding_calls = 1
            self._embedding_cache.append(new_emb)

        emb_sequence = np.stack(list(self._embedding_cache), axis=0)
        emb_input = emb_sequence[np.newaxis, :, :].astype(np.float32)

        best_idx = -1
        best_score = 0.0
        scores: list[float] = []
        for idx, (sess, input_name) in enumerate(self._classifiers):
            outputs = sess.run(None, {input_name: emb_input})
            score = float(outputs[0][0, 0])
            scores.append(score)
            if score > best_score and score >= self._threshold:
                best_score = score
                best_idx = idx
        self.last_score = max(scores, default=0.0)
        if best_idx >= 0:
            self._fire_callbacks()
        return best_idx

    def _compute_all_embeddings(self, mel: np.ndarray) -> tuple[list[np.ndarray], int]:
        """Compute every embedding window (the prime path). Mirrors the library.

        Returns (embeddings, number of session.run calls).
        """
        embeddings: list[np.ndarray] = []
        for start in range(0, mel.shape[0] - _EMBEDDING_WINDOW + 1, _EMBEDDING_STRIDE):
            window = mel[start : start + _EMBEDDING_WINDOW]
            embeddings.append(self._run_embedding(window))
        return embeddings, len(embeddings)

    def _compute_last_embedding(self, mel: np.ndarray) -> np.ndarray:
        """Compute only the highest-index embedding window (the steady-state path)."""
        last_start = ((mel.shape[0] - _EMBEDDING_WINDOW) // _EMBEDDING_STRIDE) * _EMBEDDING_STRIDE
        window = mel[last_start : last_start + _EMBEDDING_WINDOW]
        return self._run_embedding(window)

    def reset(self) -> None:
        self._buffer.fill(0)
        self._buffer_pos = 0
        self._samples_since_predict = 0
        self.last_score = 0.0
        self._embedding_cache = None
        self.embedding_calls = 0

    def close(self) -> None:
        self._mel_session = None
        self._embedding_session = None
        self._classifiers = []
        self._embedding_cache = None
        self.embedding_calls = 0
