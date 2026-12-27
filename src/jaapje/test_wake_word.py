"""Wake word benchmark harness.

Three modes:
  record       — Collect reference wake-word utterances via the XVF3800 microphone.
  record-noise — Collect background noise samples (TV, radio, conversation, etc.).
  benchmark    — Run the full test matrix: mix utterances with noise at controlled
                 SNR levels, feed through a WakeWordDetector, and measure accuracy,
                 latency, and resource usage.

Usage:
  python -m jaapje.test_wake_word record --label jo_jaapje --speaker user1 --duration 2
  python -m jaapje.test_wake_word record-noise --category tv --duration 30
  python -m jaapje.test_wake_word benchmark --detector livekit --model wakeword-training/jo_jaapje.onnx
"""

import argparse
import json
import logging
import os
import sys
import time
import wave
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import numpy as np

from .audio import AudioHAL
from .wake_word import (
    WAKE_WORD_CHANNELS,
    WAKE_WORD_SAMPLE_RATE,
    WAKE_WORD_SAMPLE_WIDTH,
    LiveKitWakeWordDetector,
    StubDetector,
    WakeWordDetector,
)

logger = logging.getLogger(__name__)

DEFAULT_LABEL = "jo_jaapje"
DEFAULT_RECORD_DIR = Path("recordings") / DEFAULT_LABEL
DEFAULT_REFERENCE_DIR = Path("tests/fixtures/wake_word")
DEFAULT_NOISE_DIR = Path("recordings/noise")
DEFAULT_RESULTS_DIR = Path("benchmark_results")

SNR_LEVELS = [float("inf"), 20.0, 10.0, 5.0, 0.0]

# ── PCM utilities (numpy-backed) ────────────────────────────────────────────


def _pcm_to_array(pcm: bytes) -> np.ndarray:
    """Convert 16-bit mono PCM bytes to float64 numpy array (range ±1.0)."""
    arr = np.frombuffer(pcm, dtype=np.int16).astype(np.float64)
    return arr / 32768.0


def _array_to_pcm(arr: np.ndarray) -> bytes:
    """Convert float64 numpy array (range ±1.0) to 16-bit mono PCM bytes."""
    clipped = np.clip(arr, -1.0, 1.0)
    return (clipped * 32767.0).round().astype(np.int16).tobytes()


def rms_power(pcm: bytes) -> float:
    """Root mean square of 16-bit PCM data. Returns 0 for silence."""
    if not pcm:
        return 0.0
    arr = _pcm_to_array(pcm)
    return float(np.sqrt(np.mean(arr**2)))


def mix_at_snr(signal_pcm: bytes, noise_pcm: bytes, snr_db: float) -> bytes:
    """Mix signal and noise at a target SNR (dB).

    snr_db=inf means no noise (pure signal).
    Returns mixed 16-bit PCM of the same length as signal_pcm, clipped to
    [-1.0, 1.0].
    """
    if snr_db == float("inf"):
        return signal_pcm

    sig = _pcm_to_array(signal_pcm)
    noise_raw = _pcm_to_array(noise_pcm)

    # Match noise length to signal length
    if len(noise_raw) < len(sig):
        repeats = int(np.ceil(len(sig) / len(noise_raw)))
        noise_raw = np.tile(noise_raw, repeats)
    noise = noise_raw[: len(sig)]

    sig_rms = float(np.sqrt(np.mean(sig**2)))
    noise_rms = float(np.sqrt(np.mean(noise**2)))
    if sig_rms == 0:
        return signal_pcm
    if noise_rms == 0:
        return signal_pcm

    target_noise_rms = sig_rms / (10 ** (snr_db / 20.0))
    scale = target_noise_rms / noise_rms

    mixed = sig + noise * scale
    return _array_to_pcm(mixed)


def generate_silence(num_samples: int) -> bytes:
    """Generate silent 16-bit PCM of length `num_samples`."""
    return b"\x00" * (num_samples * WAKE_WORD_SAMPLE_WIDTH)


# ── WAV I/O ────────────────────────────────────────────────────────────────


def read_wav(path: Path) -> tuple[bytes, int, int, int]:
    """Read a 16-bit PCM WAV file.

    Returns (pcm_data, sample_rate, channels, sample_width).
    """
    with wave.open(str(path), "rb") as wf:
        # wave module always returns bytes; cast to int for type safety
        sr: int = wf.getframerate()
        ch: int = wf.getnchannels()
        sw: int = wf.getsampwidth()
        data = wf.readframes(wf.getnframes())
        return data, sr, ch, sw


def write_wav(path: Path, pcm: bytes, sample_rate: int = WAKE_WORD_SAMPLE_RATE) -> None:
    """Write 16-bit mono PCM to a WAV file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(WAKE_WORD_CHANNELS)
        wf.setsampwidth(WAKE_WORD_SAMPLE_WIDTH)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)


# ── Data structures ────────────────────────────────────────────────────────


@dataclass
class AudioClip:
    pcm: bytes
    sample_rate: int
    label: str
    speaker: str = "unknown"
    path: Path | None = None

    @property
    def duration_ms(self) -> float:
        num_samples = len(self.pcm) / WAKE_WORD_SAMPLE_WIDTH
        return (num_samples / self.sample_rate) * 1000.0

    @property
    def num_samples(self) -> int:
        return len(self.pcm) // WAKE_WORD_SAMPLE_WIDTH


@dataclass
class DetectionEvent:
    frame_idx: int
    keyword_idx: int
    time_from_start_ms: float


@dataclass
class TrialResult:
    clip_label: str
    speaker: str
    noise_category: str
    snr_db: float
    utterance_idx: int
    detections: list[DetectionEvent]
    expected_window_ms: tuple[float, float] | None  # (start, end) of utterance in mixed clip
    total_frames: int
    wall_time_ms: float
    cpu_user_ms: float
    cpu_system_ms: float

    @property
    def is_true_positive(self) -> bool:
        if self.expected_window_ms is None:
            return False
        start, end = self.expected_window_ms
        return any(start <= d.time_from_start_ms <= end for d in self.detections)

    @property
    def is_false_negative(self) -> bool:
        return self.expected_window_ms is not None and not self.is_true_positive

    @property
    def is_false_positive(self) -> bool:
        if not self.detections:
            return False
        if self.expected_window_ms is None:
            return True
        start, end = self.expected_window_ms
        return any(
            d.time_from_start_ms < start or d.time_from_start_ms > end for d in self.detections
        )

    @property
    def first_detection_latency_ms(self) -> float | None:
        if not self.detections or self.expected_window_ms is None:
            return None
        onset = self.expected_window_ms[0]
        for d in self.detections:
            if d.time_from_start_ms >= onset:
                return d.time_from_start_ms - onset
        return None


@dataclass
class BenchmarkRun:
    engine: str
    timestamp: str
    total_trials: int
    snr_levels: list[float]
    noise_categories: list[str]
    results: list[TrialResult]
    peak_ram_kb: int = 0


# ── Recording helpers ──────────────────────────────────────────────────────


def record_utterance(
    hal: AudioHAL, label: str, speaker: str, duration: float, output_dir: Path
) -> Path:
    """Record a single wake-word utterance from the microphone."""
    output_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"{label}_{speaker}_{timestamp}.wav"
    path = output_dir / filename

    print(f"\n🎤 Opname '{label}' (spreker: {speaker}, {duration}s)")
    phrase = "Jo Jaapje" if label == DEFAULT_LABEL else label
    print(f"   Spreek '{phrase}' uit na de piep...")
    sys.stdout.flush()
    time.sleep(1)

    pcm = hal.record(duration)
    write_wav(path, pcm)
    print(f"   Opgeslagen: {path} ({len(pcm)} bytes)")
    return path


def record_noise(hal: AudioHAL, category: str, duration: float, output_dir: Path) -> Path:
    """Record ambient noise for a given category."""
    output_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"noise_{category}_{timestamp}.wav"
    path = output_dir / filename

    print(f"\n🔊 Achtergrondgeluid opnemen: '{category}' ({duration}s)")
    print("   Zorg dat het geluid hoorbaar is en blijf stil...")
    sys.stdout.flush()
    time.sleep(2)

    pcm = hal.record(duration)
    write_wav(path, pcm)
    print(f"   Opgeslagen: {path} ({len(pcm)} bytes)")
    return path


# ── Benchmark engine ───────────────────────────────────────────────────────


def _load_clips(directory: Path) -> list[AudioClip]:
    """Load all .wav files from a directory as AudioClip objects."""
    clips: list[AudioClip] = []
    if not directory.is_dir():
        raise FileNotFoundError(f"Directory not found: {directory}")

    for wav_path in sorted(directory.glob("*.wav")):
        try:
            pcm, sr, ch, sw = read_wav(wav_path)
            if ch != WAKE_WORD_CHANNELS or sw != WAKE_WORD_SAMPLE_WIDTH:
                logger.warning(
                    "Skipping %s: expected %dch/%dbit, got %dch/%dbit",
                    wav_path.name,
                    WAKE_WORD_CHANNELS,
                    WAKE_WORD_SAMPLE_WIDTH * 8,
                    ch,
                    sw * 8,
                )
                continue
            # Recorded and synthetic clips use label_speaker_timestamp-or-index.wav.
            stem = wav_path.stem
            if stem.startswith(f"{DEFAULT_LABEL}_"):
                label = DEFAULT_LABEL
                rest = stem.removeprefix(f"{label}_")
            else:
                label, _, rest = stem.partition("_")
            speaker = rest.partition("_")[0] or "unknown"
            clips.append(
                AudioClip(pcm=pcm, sample_rate=sr, label=label, speaker=speaker, path=wav_path)
            )
        except Exception:
            logger.warning("Failed to read %s", wav_path.name, exc_info=True)

    logger.info("Loaded %d clips from %s", len(clips), directory)
    return clips


def _make_noise_pool(noise_dir: Path) -> dict[str, list[AudioClip]]:
    """Load noise clips grouped by category."""
    pool: dict[str, list[AudioClip]] = {}
    if not noise_dir.is_dir():
        logger.warning("Noise directory not found: %s — benchmark will use silence", noise_dir)
        return pool

    for wav_path in sorted(noise_dir.glob("*.wav")):
        try:
            pcm, sr, ch, sw = read_wav(wav_path)
            if ch != WAKE_WORD_CHANNELS or sw != WAKE_WORD_SAMPLE_WIDTH:
                continue
            stem = wav_path.stem
            parts = stem.split("_")
            # Format: noise_{category}_{timestamp}.wav
            category = parts[1] if len(parts) > 1 and parts[0] == "noise" else "unknown"
            clip = AudioClip(pcm=pcm, sample_rate=sr, label=category, path=wav_path)
            pool.setdefault(category, []).append(clip)
        except Exception:
            logger.warning("Failed to read noise %s", wav_path.name, exc_info=True)

    logger.info("Loaded noise pool: %s", {k: len(v) for k, v in pool.items()})
    return pool


def _run_trial(
    detector: WakeWordDetector,
    audio: bytes,
    utterance_window_ms: tuple[float, float] | None = None,
) -> tuple[list[DetectionEvent], int, float, float, float]:
    """Feed `audio` frame-by-frame through `detector`.

    Returns (detections, total_frames, wall_ms, cpu_user_ms, cpu_system_ms).
    """
    detector.reset()
    frame_bytes = detector.frame_length * WAKE_WORD_SAMPLE_WIDTH
    total_frames = (len(audio) + frame_bytes - 1) // frame_bytes

    detections: list[DetectionEvent] = []
    detection_queue: list[DetectionEvent] = []

    def _on_detect() -> None:
        pass  # populated by frame processing

    def _make_callback(f_idx: int) -> Callable[[], None]:
        def _cb() -> None:
            elapsed_ms = (f_idx * detector.frame_length) / detector.sample_rate * 1000.0
            detection_queue.append(
                DetectionEvent(frame_idx=f_idx, keyword_idx=0, time_from_start_ms=elapsed_ms)
            )

        return _cb

    cpu_start = os.times()
    wall_start = time.monotonic()

    for i in range(total_frames):
        start = i * frame_bytes
        end = start + frame_bytes
        chunk = audio[start:end]
        if len(chunk) < frame_bytes:
            chunk = chunk + b"\x00" * (frame_bytes - len(chunk))

        detector.add_callback(_make_callback(i))
        keyword = detector.process(chunk)
        if keyword >= 0:
            elapsed_ms = (i * detector.frame_length) / detector.sample_rate * 1000.0
            detections.append(
                DetectionEvent(frame_idx=i, keyword_idx=keyword, time_from_start_ms=elapsed_ms)
            )
        # Clear callbacks to avoid accumulation
        detector._callbacks.clear()

    wall_end = time.monotonic()
    cpu_end = os.times()

    wall_ms = (wall_end - wall_start) * 1000.0
    cpu_user_ms = (cpu_end.user - cpu_start.user) * 1000.0
    cpu_system_ms = (cpu_end.system - cpu_start.system) * 1000.0

    return detections, total_frames, wall_ms, cpu_user_ms, cpu_system_ms


def _get_peak_ram_kb() -> int:
    """Return peak RSS in KB (Linux /proc/self/status)."""
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1])
    except Exception:
        pass
    return 0


def _fp_trial(
    detector: WakeWordDetector,
    noise_pcm: bytes,
    duration_frames: int,
) -> TrialResult:
    """Run a false-positive trial: pure noise, no utterance."""
    frame_bytes = detector.frame_length * WAKE_WORD_SAMPLE_WIDTH
    audio = noise_pcm[: duration_frames * frame_bytes]
    detections, total_frames, wall_ms, cpu_u, cpu_s = _run_trial(detector, audio, None)
    return TrialResult(
        clip_label="__noise__",
        speaker="",
        noise_category="",
        snr_db=float("inf"),
        utterance_idx=-1,
        detections=detections,
        expected_window_ms=None,
        total_frames=total_frames,
        wall_time_ms=wall_ms,
        cpu_user_ms=cpu_u,
        cpu_system_ms=cpu_s,
    )


def _generate_utterance_window(clip: AudioClip, offset_ms: float = 200.0) -> tuple[float, float]:
    """Guess a detection window for a clip.

    Pads the clip duration with `offset_ms` of silence on both sides.
    Returns (start_ms, end_ms) within the full mixed signal.
    """
    return (offset_ms, offset_ms + clip.duration_ms)


def run_benchmark(
    detector: WakeWordDetector,
    reference_dir: Path,
    noise_dir: Path,
    snr_levels: list[float],
    noise_categories: list[str] | None = None,
    fp_duration_seconds: float = 10.0,
    reps: int = 1,
) -> BenchmarkRun:
    """Run the full benchmark matrix.

    For each (clip, noise_category, snr) combination:
      1. Mix clip with noise at the given SNR, with `offset_ms` of silence
         before the utterance for a realistic onset
      2. Feed through the detector frame-by-frame
      3. Record detections and compute TP/FP/FN
    """
    ref_clips = _load_clips(reference_dir)
    if not ref_clips:
        raise ValueError(f"No reference clips found in {reference_dir}")

    noise_pool = _make_noise_pool(noise_dir)
    categories = noise_categories or list(noise_pool.keys())
    if not categories:
        categories = ["silence"]

    results: list[TrialResult] = []
    silence_offset_samples = int(0.2 * WAKE_WORD_SAMPLE_RATE)  # 200ms silence before utterance

    for rep in range(reps):
        for clip in ref_clips:
            for category in categories:
                noise_clips = noise_pool.get(category, [])
                for snr in snr_levels:
                    # Build mixed audio: silence + utterance (+ trailing noise)
                    silence = generate_silence(silence_offset_samples)
                    utterance = clip.pcm

                    if snr == float("inf") or not noise_clips:
                        mixed = silence + utterance
                        actual_noise_label = "silence"
                    else:
                        noise_clip = noise_clips[rep % len(noise_clips)]
                        noisy_utterance = mix_at_snr(utterance, noise_clip.pcm, snr)
                        # Append trailing noise to fill out
                        trailing_noise = noise_clip.pcm[: len(noise_clip.pcm) // 3]
                        mixed = silence + noisy_utterance + trailing_noise
                        actual_noise_label = category

                    window = _generate_utterance_window(clip, offset_ms=200.0)
                    detections, total_frames, wall_ms, cpu_u, cpu_s = _run_trial(
                        detector, mixed, window
                    )

                    results.append(
                        TrialResult(
                            clip_label=clip.label,
                            speaker=clip.speaker,
                            noise_category=actual_noise_label,
                            snr_db=snr,
                            utterance_idx=ref_clips.index(clip),
                            detections=detections,
                            expected_window_ms=window,
                            total_frames=total_frames,
                            wall_time_ms=wall_ms,
                            cpu_user_ms=cpu_u,
                            cpu_system_ms=cpu_s,
                        )
                    )

        # False-positive trials: pure noise, no utterance
        for category in categories:
            noise_clips = noise_pool.get(category, [])
            if noise_clips:
                fp_audio = noise_clips[rep % len(noise_clips)].pcm
            else:
                fp_audio = generate_silence(int(fp_duration_seconds * WAKE_WORD_SAMPLE_RATE))
            fp_duration_frames = int(
                fp_duration_seconds * WAKE_WORD_SAMPLE_RATE / detector.frame_length
            )
            results.append(_fp_trial(detector, fp_audio, fp_duration_frames))

    peak_ram = _get_peak_ram_kb()

    return BenchmarkRun(
        engine=detector.__class__.__name__,
        timestamp=datetime.now().isoformat(),
        total_trials=len(results),
        snr_levels=[float(s) if s != float("inf") else "clean" for s in snr_levels],
        noise_categories=categories,
        results=results,
        peak_ram_kb=peak_ram,
    )


# ── Report generation ──────────────────────────────────────────────────────


def _snr_key(snr: float) -> str:
    if snr == float("inf"):
        return "clean"
    return f"{snr:.0f}dB"


def summarize(run: BenchmarkRun) -> str:
    """Produce a human-readable summary of the benchmark run."""
    lines: list[str] = []
    lines.append(f"Benchmark: {run.engine}")
    lines.append(f"Timestamp: {run.timestamp}")
    lines.append(f"Trials:    {run.total_trials}")
    lines.append(f"Peak RAM:  {run.peak_ram_kb} KB")
    lines.append("")

    # Per (noise, snr) summary
    # Group results
    groups: dict[tuple[str, str], list[TrialResult]] = {}
    for r in run.results:
        key = (r.noise_category or "silence", _snr_key(r.snr_db))
        groups.setdefault(key, []).append(r)

    lines.append(
        f"{'Noise':<16} {'SNR':>8} {'Trials':>7} {'TP':>5} {'FN':>5} {'FP':>5} {'TPR':>8} {'Latency(ms)':>14}"
    )
    lines.append("-" * 80)

    for (noise, snr), trials in sorted(groups.items()):
        tp = sum(1 for t in trials if t.is_true_positive)
        fn = sum(1 for t in trials if t.is_false_negative)
        fp = sum(1 for t in trials if t.is_false_positive)
        pos_trials = [t for t in trials if t.expected_window_ms is not None]
        total_pos = len(pos_trials)
        tpr = f"{tp / total_pos * 100:.1f}%" if total_pos > 0 else "N/A"
        latencies = [
            t.first_detection_latency_ms
            for t in pos_trials
            if t.first_detection_latency_ms is not None
        ]
        avg_lat = f"{sum(latencies) / len(latencies):.1f}" if latencies else "N/A"
        lines.append(
            f"{noise:<16} {snr:>8} {len(trials):>7} {tp:>5} {fn:>5} {fp:>5} {tpr:>8} {avg_lat:>14}"
        )

    return "\n".join(lines)


def save_results(run: BenchmarkRun, output_dir: Path) -> Path:
    """Save benchmark results as JSON."""
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / f"benchmark_{run.timestamp.replace(':', '-')}.json"

    serializable = {
        "engine": run.engine,
        "timestamp": run.timestamp,
        "total_trials": run.total_trials,
        "snr_levels": run.snr_levels,
        "noise_categories": run.noise_categories,
        "peak_ram_kb": run.peak_ram_kb,
        "results": [
            {
                "clip_label": r.clip_label,
                "speaker": r.speaker,
                "noise_category": r.noise_category,
                "snr_db": r.snr_db if r.snr_db != float("inf") else "clean",
                "utterance_idx": r.utterance_idx,
                "detections": [
                    {
                        "frame_idx": d.frame_idx,
                        "keyword_idx": d.keyword_idx,
                        "time_from_start_ms": d.time_from_start_ms,
                    }
                    for d in r.detections
                ],
                "expected_window_ms": r.expected_window_ms,
                "total_frames": r.total_frames,
                "wall_time_ms": r.wall_time_ms,
                "cpu_user_ms": r.cpu_user_ms,
                "cpu_system_ms": r.cpu_system_ms,
                "is_true_positive": r.is_true_positive,
                "is_false_negative": r.is_false_negative,
                "is_false_positive": r.is_false_positive,
                "first_detection_latency_ms": r.first_detection_latency_ms,
            }
            for r in run.results
        ],
    }

    with open(path, "w") as f:
        json.dump(serializable, f, indent=2)

    return path


# ── CLI ────────────────────────────────────────────────────────────────────


def _make_detector(name: str, model_path: Path | None = None) -> WakeWordDetector:
    if name == "stub":
        return StubDetector(detect_every_n_frames=50)
    if name == "livekit":
        if model_path is None:
            raise ValueError(
                "--model is required for detector 'livekit' "
                "(e.g. --model wakeword-training/jo_jaapje.onnx)"
            )
        return LiveKitWakeWordDetector(model_path=model_path)
    raise ValueError(f"Unknown detector: {name}. Available: stub, livekit")


def main() -> None:
    parser = argparse.ArgumentParser(description="Jaapje wake word benchmark harness")
    sub = parser.add_subparsers(dest="command", required=True)

    # record
    rec = sub.add_parser("record", help="Record wake-word utterances")
    rec.add_argument("--label", default=DEFAULT_LABEL, help="Wake word label (default: jo_jaapje)")
    rec.add_argument("--speaker", default="user1", help="Speaker identifier")
    rec.add_argument("--duration", type=float, default=2.0, help="Recording duration in seconds")
    rec.add_argument("--count", type=int, default=1, help="Number of recordings")
    rec.add_argument("--output-dir", type=Path, default=DEFAULT_RECORD_DIR)

    # record-noise
    rnoise = sub.add_parser("record-noise", help="Record background noise samples")
    rnoise.add_argument(
        "--category",
        default="tv",
        help="Noise category (tv, radio, conversation, kitchen, silence)",
    )
    rnoise.add_argument(
        "--duration", type=float, default=30.0, help="Recording duration in seconds"
    )
    rnoise.add_argument("--output-dir", type=Path, default=DEFAULT_NOISE_DIR)

    # benchmark
    bench = sub.add_parser("benchmark", help="Run wake word benchmark")
    bench.add_argument("--detector", default="stub", choices=("stub", "livekit"))
    bench.add_argument(
        "--reference-dir",
        type=Path,
        default=DEFAULT_REFERENCE_DIR,
        help="Positive Jo Jaapje WAVs (default: synthetic clips; use recordings/jo_jaapje for local recordings)",
    )
    bench.add_argument(
        "--noise-dir", type=Path, default=DEFAULT_NOISE_DIR, help="Directory with noise .wav files"
    )
    bench.add_argument(
        "--snr",
        type=float,
        nargs="+",
        default=[float("inf"), 20.0, 10.0, 5.0, 0.0],
        help="SNR levels in dB (use 'inf' for clean)",
    )
    bench.add_argument(
        "--noise-categories",
        nargs="+",
        help="Noise categories to test (default: all found in noise-dir)",
    )
    bench.add_argument("--reps", type=int, default=1, help="Repetitions per trial")
    bench.add_argument(
        "--fp-duration",
        type=float,
        default=10.0,
        help="Duration of false-positive trials in seconds",
    )
    bench.add_argument("--model", type=Path, help="ONNX model file (required for livekit)")
    bench.add_argument("--output-dir", type=Path, default=DEFAULT_RESULTS_DIR)

    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s: %(message)s"
    )

    if args.command == "record":
        hal = AudioHAL()
        for i in range(args.count):
            record_utterance(hal, args.label, args.speaker, args.duration, args.output_dir)
            if i < args.count - 1:
                time.sleep(1)
        hal.shutdown()
        print(f"\nOpnames opgeslagen in {args.output_dir.resolve()}")

    elif args.command == "record-noise":
        hal = AudioHAL()
        record_noise(hal, args.category, args.duration, args.output_dir)
        hal.shutdown()
        print(f"\nOpname opgeslagen in {args.output_dir.resolve()}")

    elif args.command == "benchmark":
        snr_levels: list[float] = [float("inf") if s == float("inf") else s for s in args.snr]
        detector = _make_detector(args.detector, model_path=args.model)

        print("\n=== Wake Word Benchmark ===\n")
        print(f"Detector:     {args.detector}")
        print(f"Frame length: {detector.frame_length} samples")
        print(f"Reference:    {args.reference_dir}")
        print(f"Noise:        {args.noise_dir}")
        print(f"SNR levels:   {snr_levels}")
        print(f"Repetitions:  {args.reps}")
        print()

        run = run_benchmark(
            detector=detector,
            reference_dir=args.reference_dir,
            noise_dir=args.noise_dir,
            snr_levels=snr_levels,
            noise_categories=args.noise_categories,
            fp_duration_seconds=args.fp_duration,
            reps=args.reps,
        )

        print(summarize(run))
        result_path = save_results(run, args.output_dir)
        print(f"\nDetailed results: {result_path.resolve()}")

        detector.close()


if __name__ == "__main__":
    main()
