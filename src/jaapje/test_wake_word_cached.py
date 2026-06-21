"""Parity + acceptance tests for the cached wake word detector (option A2, revived).

Verifies that ``CachedLiveKitWakeWordDetector`` (on the pinned mel front-end)
produces scores that exactly match a full-compute reference, that it actually
reuses embeddings (the latency win), that ``reset()`` clears state, that it is
faster than the reference on the Pi 4, and that real-voice recall is >= 9/10 at
threshold 0.4 with 0 false positives.

Requires the pinned mel front-end (``scripts/patch_mel_pinned.py``):
    wakeword-training/melspectrogram.pinned.onnx

Run on the Pi 4 (target hardware):

    uv run python -m jaapje.test_wake_word_cached

Exits non-zero on any failure.
"""

from __future__ import annotations

import statistics
import sys
import time
import wave
from pathlib import Path

from .wake_word import (
    WAKE_WORD_SAMPLE_RATE,
    WAKE_WORD_SAMPLE_WIDTH,
    CachedLiveKitWakeWordDetector,
    LiveKitWakeWordDetector,
)

MODEL_PATH = Path("wakeword-training/jaapje.onnx")
PINNED_MEL_PATH = Path("wakeword-training/melspectrogram.pinned.onnx")
RECORDINGS_DIR = Path("recordings")
NOISE_DIR = Path("recordings/noise")
THRESHOLD = 0.4
PARITY_TOLERANCE = 0.0005  # pinned mel gives EXACT parity; allow tiny float slack.

TRACER_CLIP = RECORDINGS_DIR / "jaapje_user1_20260620_155642.wav"
SECOND_CLIP = RECORDINGS_DIR / "jaapje_user1_20260620_155646.wav"


def _load_pcm(path: Path) -> bytes:
    with wave.open(str(path), "rb") as w:
        assert w.getnchannels() == 1, f"{path} not mono"
        assert w.getframerate() == WAKE_WORD_SAMPLE_RATE, f"{path} not 16kHz"
        assert w.getsampwidth() == WAKE_WORD_SAMPLE_WIDTH, f"{path} not 16-bit"
        return w.readframes(w.getnframes())


def _feed_and_collect_scores(detector, pcm: bytes) -> list[float]:
    detector.reset()
    frame_bytes = detector.frame_length * WAKE_WORD_SAMPLE_WIDTH
    scores: list[float] = []
    for i in range(0, len(pcm), frame_bytes):
        chunk = pcm[i : i + frame_bytes]
        if len(chunk) < frame_bytes:
            chunk = chunk + b"\x00" * (frame_bytes - len(chunk))
        detector.process(chunk)
        scores.append(detector.last_score)
    return scores


def _peak(scores: list[float]) -> float:
    return max(scores) if scores else 0.0


def _make_live(threshold: float = THRESHOLD) -> LiveKitWakeWordDetector:
    return LiveKitWakeWordDetector(
        model_paths=[str(MODEL_PATH)], threshold=threshold, stride=1280, window=32000
    )


def _make_cached(threshold: float = THRESHOLD) -> CachedLiveKitWakeWordDetector:
    return CachedLiveKitWakeWordDetector(
        model_paths=[str(MODEL_PATH)],
        mel_pinned_path=str(PINNED_MEL_PATH),
        threshold=threshold,
        stride=1280,
        window=32000,
    )


def _check(condition: bool, msg: str) -> None:
    if condition:
        print("  [PASS] ok")
    else:
        print(f"  [FAIL] {msg}")
        raise AssertionError(msg)


def test_parity_tracer() -> None:
    """Tracer: cached(pinned) peak on a known-high clip is above threshold.

    Feeds the clip with a 200 ms silence prefix (harness-style alignment) so
    the wake word lands inside the 2 s detection window.  This is a smoke
    check that the pinned-mel + cache path produces a detection; exact parity
    vs full-compute is covered by test_cache_engages_and_exact_parity.
    """
    print("test_parity_tracer: cached(pinned) detects on a high-scoring clip")
    if not TRACER_CLIP.exists():
        print(f"  [SKIP] {TRACER_CLIP} not found")
        return
    pcm = b"\x00" * (3200 * WAKE_WORD_SAMPLE_WIDTH) + _load_pcm(TRACER_CLIP)
    cached = _make_cached()
    cached_peak = _peak(_feed_and_collect_scores(cached, pcm))
    print(f"    cached(pinned) peak = {cached_peak:.4f}")
    _check(
        cached_peak >= 0.4, f"expected a detection (>=0.4) on a high clip, got {cached_peak:.4f}"
    )


def test_cache_engages_and_exact_parity() -> None:
    """Cache engages (16 calls priming -> 1 steady); cached scores match a
    full-compute reference on the SAME pinned mel exactly."""
    print("test_cache_engages_and_exact_parity: priming=16, steady=1, exact parity")
    if not TRACER_CLIP.exists():
        print(f"  [SKIP] {TRACER_CLIP} not found")
        return
    pcm = _load_pcm(TRACER_CLIP)
    cached = _make_cached()
    frame_bytes = cached.frame_length * WAKE_WORD_SAMPLE_WIDTH

    # First pass: collect cached scores and observe embedding-call counts.
    cached.reset()
    n_predicts = 0
    priming_calls: list[int] = []
    steady_calls: list[int] = []
    cached_scores: list[float] = []
    for i in range(0, len(pcm), frame_bytes):
        chunk = pcm[i : i + frame_bytes]
        if len(chunk) < frame_bytes:
            chunk = chunk + b"\x00" * (frame_bytes - len(chunk))
        cached.process(chunk)
        cached_scores.append(cached.last_score)
        if cached.embedding_calls > 0:
            n_predicts += 1
            if n_predicts == 1:
                priming_calls.append(cached.embedding_calls)
            else:
                steady_calls.append(cached.embedding_calls)

    print(
        f"    predicts={n_predicts}  priming={priming_calls}  steady(unique)={sorted(set(steady_calls))}"
    )
    _check(n_predicts >= 3, f"need >=3 predicts, got {n_predicts}")
    _check(
        priming_calls and priming_calls[0] >= 16,
        f"priming should compute all 16 embeddings, got {priming_calls}",
    )
    _check(
        steady_calls and all(c == 1 for c in steady_calls),
        f"steady-state should compute 1 embedding, got {sorted(set(steady_calls))}",
    )

    # Reference: a fresh cached detector, but force full recompute every stride
    # by resetting the cache before each predict. This is a full-compute path
    # on the SAME pinned mel, so parity must be exact.
    ref = _make_cached()
    ref.reset()
    ref_scores: list[float] = []
    for i in range(0, len(pcm), frame_bytes):
        chunk = pcm[i : i + frame_bytes]
        if len(chunk) < frame_bytes:
            chunk = chunk + b"\x00" * (frame_bytes - len(chunk))
        # Force re-prime by clearing the cache each stride (full compute).
        ref._embedding_cache = None  # noqa: SLF001
        ref.embedding_calls = 0
        ref.process(chunk)
        ref_scores.append(ref.last_score)

    _check(
        len(cached_scores) == len(ref_scores),
        f"length mismatch cached={len(cached_scores)} ref={len(ref_scores)}",
    )
    drift = max(abs(c - r) for c, r in zip(cached_scores, ref_scores, strict=False))
    print(f"    per-frame max drift (cached vs full-compute, same pinned mel) = {drift:.6f}")
    _check(drift <= PARITY_TOLERANCE, f"parity drift {drift:.6f} > {PARITY_TOLERANCE}")


def test_reset_clears_cache() -> None:
    """reset() drops the embedding cache: no leakage from a prior utterance."""
    print("test_reset_clears_cache: re-primes after reset, no cross-clip leakage")
    if not (TRACER_CLIP.exists() and SECOND_CLIP.exists()):
        print("  [SKIP] need two clips")
        return
    pcm_a = _load_pcm(TRACER_CLIP)
    pcm_b = _load_pcm(SECOND_CLIP)
    cached = _make_cached()

    # Feed clip A to prime the cache with A's embeddings.
    cached.reset()
    fb = cached.frame_length * WAKE_WORD_SAMPLE_WIDTH
    for i in range(0, len(pcm_a), fb):
        chunk = pcm_a[i : i + fb]
        if len(chunk) < fb:
            chunk = chunk + b"\x00" * (fb - len(chunk))
        cached.process(chunk)
    _check(cached.embedding_calls == 1, "clip A should leave cache in steady state (1 call)")

    # Reset and feed clip B.  First predict must re-prime (16 calls, not 1).
    cached.reset()
    first_after_reset: int | None = None
    cached_b_scores: list[float] = []
    ref = _make_cached()
    ref.reset()
    ref_b_scores: list[float] = []
    for i in range(0, len(pcm_b), fb):
        chunk = pcm_b[i : i + fb]
        if len(chunk) < fb:
            chunk = chunk + b"\x00" * (fb - len(chunk))
        cached.process(chunk)
        if cached.embedding_calls > 0 and first_after_reset is None:
            first_after_reset = cached.embedding_calls
        cached_b_scores.append(cached.last_score)
        ref._embedding_cache = None  # noqa: SLF001
        ref.embedding_calls = 0
        ref.process(chunk)
        ref_b_scores.append(ref.last_score)

    print(f"    first predict after reset used {first_after_reset} embedding calls")
    _check(first_after_reset == 16, f"reset must re-prime (16 calls), got {first_after_reset}")
    _check(
        len(cached_b_scores) == len(ref_b_scores),
        f"length mismatch cached={len(cached_b_scores)} ref={len(ref_b_scores)}",
    )
    drift = max(abs(c - r) for c, r in zip(cached_b_scores, ref_b_scores, strict=False))
    print(f"    clip B per-frame max drift after reset = {drift:.6f}")
    _check(
        drift <= PARITY_TOLERANCE,
        f"clip B parity after reset drift {drift:.6f} > {PARITY_TOLERANCE}",
    )


def test_latency_win() -> None:
    """Cached(pinned) predict median < 80 ms (real time) and < half of the
    full-compute reference on the Pi 4."""
    print("test_latency_win: cached predict median < 80 ms and < half of full")
    if not TRACER_CLIP.exists():
        print(f"  [SKIP] {TRACER_CLIP} not found")
        return
    pcm = _load_pcm(TRACER_CLIP)

    def _timed_feed(detector) -> list[float]:
        detector.reset()
        frame_bytes = detector.frame_length * WAKE_WORD_SAMPLE_WIDTH
        # one warmup pass
        for i in range(0, len(pcm), frame_bytes):
            chunk = pcm[i : i + frame_bytes]
            if len(chunk) < frame_bytes:
                chunk = chunk + b"\x00" * (frame_bytes - len(chunk))
            detector.process(chunk)
        detector.reset()
        times: list[float] = []
        for i in range(0, len(pcm), frame_bytes):
            chunk = pcm[i : i + frame_bytes]
            if len(chunk) < frame_bytes:
                chunk = chunk + b"\x00" * (frame_bytes - len(chunk))
            t0 = time.perf_counter()
            detector.process(chunk)
            times.append((time.perf_counter() - t0) * 1000.0)
        return times

    # Full-compute reference: LiveKitWakeWordDetector on the BUNDLED mel
    # (the slow baseline).  Not a parity reference — just the latency baseline.
    full_times = _timed_feed(_make_live())
    cached_times = _timed_feed(_make_cached())
    full_med = statistics.median(full_times)
    cached_med = statistics.median(cached_times)
    print(f"    full(bundled mel) median  = {full_med:.1f} ms")
    print(
        f"    cached(pinned mel) median = {cached_med:.1f} ms  ({full_med / max(cached_med, 0.001):.1f}x faster)"
    )
    _check(cached_med < 80.0, f"cached median {cached_med:.1f} ms not < 80 ms (real-time target)")
    _check(
        cached_med < full_med / 2.0,
        f"cached median {cached_med:.1f} ms not < half of full {full_med:.1f} ms",
    )


def test_real_voice_acceptance() -> None:
    """Cached(pinned): recall >= 9/10 @0.4, 0 FP on TV noise."""
    print("test_real_voice_acceptance: recall >=9/10 @0.4, 0 FP")
    if not RECORDINGS_DIR.exists() or not NOISE_DIR.exists():
        print(f"  [SKIP] need {RECORDINGS_DIR} and {NOISE_DIR}")
        return

    clips = sorted(RECORDINGS_DIR.glob("jaapje_*.wav"))
    cached = _make_cached()

    detected = 0
    print(f"    {len(clips)} wake clips:")
    for c in clips:
        pcm = _load_pcm(c)
        pcm = b"\x00" * (3200 * WAKE_WORD_SAMPLE_WIDTH) + pcm  # 200 ms silence prefix
        scores = _feed_and_collect_scores(cached, pcm)
        pk = _peak(scores)
        d = pk >= THRESHOLD
        if d:
            detected += 1
        print(f"      {c.name[:44]:<44} peak {pk:.4f}  {'DETECT' if d else 'miss'}")

    # FP: feed 20 s of TV noise, count frames >= threshold.
    noise_path = NOISE_DIR / "noise_tv_01.wav"
    fp = 0
    noise_max = 0.0
    if noise_path.exists():
        noise = _load_pcm(noise_path)
        scores = _feed_and_collect_scores(cached, noise)
        fp = sum(1 for s in scores if s >= THRESHOLD)
        noise_max = _peak(scores)
        print(f"    TV noise: {len(scores)} frames, max {noise_max:.4f}, FP {fp}")

    recall = detected / len(clips) if clips else 0.0
    print(f"    RECALL @0.4: {detected}/{len(clips)} = {recall:.0%}, FP {fp}")
    _check(recall >= 9 / 10, f"recall {recall:.0%} < 90%")
    _check(fp == 0, f"false positives {fp} > 0")


def main() -> int:
    if not MODEL_PATH.exists():
        print(f"Model not found: {MODEL_PATH}", file=sys.stderr)
        return 2
    if not PINNED_MEL_PATH.exists():
        print(
            f"Pinned mel not found: {PINNED_MEL_PATH}\n"
            "Generate it with: uv run python scripts/patch_mel_pinned.py",
            file=sys.stderr,
        )
        return 2
    tests = [
        test_parity_tracer,
        test_cache_engages_and_exact_parity,
        test_reset_clears_cache,
        test_latency_win,
        test_real_voice_acceptance,
    ]
    failures = 0
    for t in tests:
        try:
            t()
        except AssertionError as exc:
            print(f"  -> {exc}")
            failures += 1
        except Exception as exc:  # noqa: BLE001
            print(f"  -> ERROR: {type(exc).__name__}: {exc}")
            failures += 1
    print(f"\n{'ALL PASS' if failures == 0 else f'{failures} FAILURE(S)'}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
