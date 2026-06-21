"""Per-stage latency profiler for the LiveKit wake word inference path.

Step 0 of docs/spike-7-latency-plan.md. Instruments the three ONNX sessions
that WakeWordModel.predict() runs every stride:

  1. melspectrogram.onnx        (frozen front-end, over the full 2s window)
  2. embedding_model.onnx       (frozen front-end, once per 76-frame window)
  3. jaapje.onnx                (trained classifier, one run on (1, 16, 96))

Reuses the library's own front-end classes so the numbers reflect the real
inference path, then wraps each stage with perf_counter timers. Mirrors
livekit/wakeword/inference/model.py:95-144 exactly.

Run on the Pi 4 (this is the target hardware):

    uv run python scripts/profile_wakeword.py \\
        --model wakeword-training/jaapje.onnx \\
        --clip recordings/jaapje_user1_20260620_155642.wav \\
        --calls 200

It also measures a BATCHED-embedding variant (one session.run for all 16
windows instead of 16 separate calls) to quantify the Python-loop overhead
that option A2 / Open Question #3 could remove.
"""

from __future__ import annotations

import argparse
import os
import resource
import statistics
import sys
import time
import typing
import wave
from pathlib import Path

import numpy as np

if typing.TYPE_CHECKING:
    from livekit.wakeword.models.feature_extractor import (  # noqa: F401
        MelSpectrogramFrontend,
        SpeechEmbedding,
    )

# Mirror the library's inference constants (inference/model.py:16-18).
EMBEDDING_WINDOW = 76
EMBEDDING_STRIDE = 8
MIN_EMBEDDINGS = 16
WINDOW_SAMPLES = 32000  # 2 s @ 16 kHz


def load_clip_window(path: Path, window_samples: int = WINDOW_SAMPLES) -> np.ndarray:
    """Read a WAV, return a centred 2 s int16 window (>= window_samples)."""
    with wave.open(str(path), "rb") as w:
        assert w.getnchannels() == 1, f"{path} is not mono"
        assert w.getframerate() == 16000, f"{path} is not 16 kHz"
        assert w.getsampwidth() == 2, f"{path} is not 16-bit"
        frames = w.readframes(w.getnframes())
    audio = np.frombuffer(frames, dtype=np.int16)
    if len(audio) < window_samples:
        pad = np.zeros(window_samples - len(audio), dtype=np.int16)
        audio = np.concatenate([audio, pad])
    # Centre the window on the loudest 2 s region (best alignment for a real
    # utterance — mirrors the detector ring buffer landing on the word).
    if len(audio) > window_samples:
        loud = audio[: (len(audio) // window_samples) * window_samples]
        if len(loud) >= window_samples:
            chunks = loud.reshape(-1, window_samples)
            rms = np.sqrt(np.mean(chunks.astype(np.float64) ** 2, axis=1))
            start = int(np.argmax(rms)) * window_samples
            audio = audio[start : start + window_samples]
        else:
            audio = audio[:window_samples]
    return audio.astype(np.int16)


def build_classifier_session(model_path: Path):
    import onnxruntime as ort

    sess = ort.InferenceSession(str(model_path), providers=["CPUExecutionProvider"])
    return sess, sess.get_inputs()[0].name


def predict_profiled(
    audio_int16: np.ndarray,
    mel_fe: MelSpectrogramFrontend,
    emb_fe: SpeechEmbedding,
    clf_sess,
    clf_input_name: str,
    batched: bool = False,
) -> tuple[float, float, int, float, float]:
    """Run one predict() with per-stage timers.

    Returns (t_mel, t_emb_total, n_emb_calls, t_classifier, t_total) in seconds.
    Mirrors WakeWordModel.predict() (inference/model.py:95-144).
    """
    t0 = time.perf_counter()

    audio = audio_int16.astype(np.float32) / 32768.0
    audio = audio.flatten()

    # Stage 1: mel spectrogram over the full chunk
    t_mel_start = time.perf_counter()
    all_mel = mel_fe(audio)
    if all_mel.ndim == 3:
        all_mel = all_mel[0]
    t_mel = time.perf_counter() - t_mel_start

    if all_mel.shape[0] < EMBEDDING_WINDOW:
        return t_mel, 0.0, 0, 0.0, time.perf_counter() - t0

    # Stage 2: embeddings (76-frame windows, stride 8)
    t_emb_start = time.perf_counter()
    windows = []
    for start in range(0, all_mel.shape[0] - EMBEDDING_WINDOW + 1, EMBEDDING_STRIDE):
        windows.append(all_mel[start : start + EMBEDDING_WINDOW])
    n_emb = len(windows)
    if n_emb < MIN_EMBEDDINGS:
        return t_mel, 0.0, n_emb, 0.0, time.perf_counter() - t0

    if batched:
        stack = np.stack(windows, axis=0).astype(np.float32)  # (n, 76, 32)
        emb = emb_fe(stack)  # single batched session.run
        embeddings = list(emb)
    else:
        embeddings = []
        for w in windows:
            emb = emb_fe(w[np.newaxis, :, :])  # one session.run per window
            embeddings.append(emb[0])
    t_emb_total = time.perf_counter() - t_emb_start

    emb_sequence = np.stack(embeddings[-MIN_EMBEDDINGS:], axis=0)
    emb_input = emb_sequence[np.newaxis, :, :].astype(np.float32)

    # Stage 3: classifier
    t_clf_start = time.perf_counter()
    outputs = clf_sess.run(None, {clf_input_name: emb_input})
    t_clf = time.perf_counter() - t_clf_start
    _score = float(outputs[0][0, 0])

    t_total = time.perf_counter() - t0
    return t_mel, t_emb_total, n_emb, t_clf, t_total


def median_ms(samples: list[float]) -> float:
    return statistics.median(samples) * 1000.0


def fmt_pct(part: float, whole: float) -> str:
    return f"{100.0 * part / whole:5.1f}%" if whole > 0 else "   n/a"


def run_profile(model: Path, clip: Path, calls: int, warmup: int) -> int:
    import onnxruntime as ort
    from livekit.wakeword.models.feature_extractor import (
        MelSpectrogramFrontend,
        SpeechEmbedding,
    )
    from livekit.wakeword.resources import (
        get_embedding_model_path,
        get_mel_model_path,
    )

    mel_fe = MelSpectrogramFrontend(onnx_path=get_mel_model_path())
    emb_fe = SpeechEmbedding(onnx_path=get_embedding_model_path())
    clf_sess, clf_input = build_classifier_session(model)

    audio = load_clip_window(clip)

    # Cold-start bracket: time the very first call (graph optimisation, weight
    # load). The spike reported ~0.6 s; this shows whether that was cold-only.
    t_cold0 = time.perf_counter()
    predict_profiled(audio, mel_fe, emb_fe, clf_sess, clf_input)
    t_cold = (time.perf_counter() - t_cold0) * 1000.0

    # Steady-state warmup so timed numbers exclude first-run costs.
    for _ in range(max(0, warmup - 1)):
        predict_profiled(audio, mel_fe, emb_fe, clf_sess, clf_input)

    mel_ms, emb_ms, ncalls, clf_ms, total_ms = [], [], [], [], []
    for _ in range(calls):
        tm, te, ne, tc, tt = predict_profiled(
            audio, mel_fe, emb_fe, clf_sess, clf_input, batched=False
        )
        mel_ms.append(tm)
        emb_ms.append(te)
        ncalls.append(ne)
        clf_ms.append(tc)
        total_ms.append(tt)

    # Batched-embedding variant (answers Open Question #3 / option A2).
    emb_batched_ms = []
    for _ in range(calls):
        _, te_b, _, _, _ = predict_profiled(
            audio, mel_fe, emb_fe, clf_sess, clf_input, batched=True
        )
        emb_batched_ms.append(te_b)

    rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss

    mel = median_ms(mel_ms)
    emb = median_ms(emb_ms)
    clf = median_ms(clf_ms)
    tot = median_ms(total_ms)
    emb_b = median_ms(emb_batched_ms)
    n_emb = int(statistics.median(ncalls))
    emb_per = emb / max(n_emb, 1)

    # Projected A2 (front-end caching): per 80 ms stride only ~1 new embedding
    # window is needed (8 new mel frames == EMBEDDING_STRIDE), so 15 of 16
    # embeddings are reused. Mel is recomputed only for the new chunk; this
    # projection conservatively keeps full mel (upper bound).
    a2_projected = mel + emb_per + clf

    # Environment
    print("=" * 64)
    print("Wake word inference profile (Step 0)")
    print("=" * 64)
    try:
        with open("/proc/device-tree/model", "rb") as f:
            hw = f.read().decode().rstrip("\x00")
    except OSError:
        hw = "(unknown)"
    print(f"Hardware        : {hw}")
    print(f"onnxruntime     : {ort.__version__}")
    print(f"providers       : {ort.get_available_providers()}")
    print(f"CPU cores       : {os.cpu_count()}")
    print(f"Model           : {model}")
    print(f"Clip            : {clip}")
    print(f"Window          : {WINDOW_SAMPLES} samples (2.000 s @ 16 kHz)")
    print(f"Calls (median)  : {calls} (+{warmup} warmup)")
    print(f"Peak RSS        : {rss_kb / 1024:.1f} MB")
    print(f"Cold 1st call   : {t_cold:.1f} ms (graph opt + weight load; discarded from medians)")
    print()
    print("Per-stage latency (median, milliseconds):")
    print("-" * 64)
    print(f"{'stage':<28} {'ms':>8} {'% total':>9}")
    print("-" * 64)
    print(f"{'1. mel spectrogram':<28} {mel:>8.1f} {fmt_pct(mel, tot):>9}")
    print(f"{'2. embedding loop (16x)':<28} {emb:>8.1f} {fmt_pct(emb, tot):>9}")
    print(f"{'   - per embedding call':<28} {emb_per:>8.1f}")
    print(f"{'   - embedding call count':<28} {n_emb:>8d}")
    print(f"{'3. classifier (jaapje.onnx)':<28} {clf:>8.1f} {fmt_pct(clf, tot):>9}")
    print("-" * 64)
    front = mel + emb
    print(f"{'front-end (1+2)':<28} {front:>8.1f} {fmt_pct(front, tot):>9}")
    print(f"{'TOTAL predict()':<28} {tot:>8.1f} {'100.0%':>9}")
    print("-" * 64)
    print()
    print("Batched-embedding probe (A2 / Open Q#3):")
    print(f"  embedding loop, batched into 1 session.run : {emb_b:.1f} ms")
    print(f"  embedding loop, current (16x loop)         : {emb:.1f} ms")
    print(f"  speedup from batching                      : {emb / max(emb_b, 0.001):.2f}x")
    print(f"  time saved per predict() if batched        : {emb - emb_b:.1f} ms")
    print()
    print("Projected A2 (front-end caching, 1 new embedding/stride):")
    print(f"  mel (full, conservative)   : {mel:.1f} ms")
    print(f"  embedding (1 of 16, reused): {emb_per:.1f} ms")
    print(f"  classifier                 : {clf:.1f} ms")
    print(
        f"  PROJECTED total            : {a2_projected:.1f} ms  "
        f"({tot / max(a2_projected, 0.001):.1f}x faster than current {tot:.1f} ms)"
    )
    a2_verdict = "REAL TIME at 80 ms stride" if a2_projected <= 80.0 else "still over 80 ms stride"
    print(f"  -> {a2_verdict}")
    print()
    stride_ms = 80.0
    print(f"Real-time check (stride = {stride_ms:.0f} ms = 1280 samples):")
    verdict = "OK" if tot <= stride_ms else "CANNOT keep up"
    print(f"  {tot:.1f} ms/predict vs {stride_ms:.0f} ms stride  ->  {verdict}")
    ratio = tot / stride_ms
    print(f"  need {ratio:.1f}x speedup to hit real time at 80 ms stride")
    print(f"  at 160 ms stride, need {tot / 160.0:.1f}x speedup")
    print("=" * 64)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--model",
        default="wakeword-training/jaapje.onnx",
        help="Path to the trained classifier ONNX (default: %(default)s)",
    )
    p.add_argument(
        "--clip",
        default="recordings/jaapje_user1_20260620_155642.wav",
        help="WAV clip to profile (default: %(default)s)",
    )
    p.add_argument("--calls", type=int, default=200, help="timed calls (default 200)")
    p.add_argument("--warmup", type=int, default=10, help="warmup calls (default 10)")
    args = p.parse_args(argv)

    model = Path(args.model)
    clip = Path(args.clip)
    if not model.exists():
        print(f"Model not found: {model}", file=sys.stderr)
        return 2
    if not clip.exists():
        print(f"Clip not found: {clip}", file=sys.stderr)
        return 2
    return run_profile(model, clip, args.calls, args.warmup)


if __name__ == "__main__":
    raise SystemExit(main())
