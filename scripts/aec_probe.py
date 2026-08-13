#!/usr/bin/env python3
"""Spike #22 Phase A — the ruler for every AEC change.

AEC failures are silent and all look alike: audio still works, echo just isn't
cancelled. Judging by ear cannot separate "reference missing" from "reference
misaligned" from "gain wrong", so this builds the measurement before any tuning
happens. See ``docs/spike-22-aec-plan.md`` §4.

Three probes:

``echo-floor``
    A1. Records the silent room, then records the ASR channel while audio plays.
    The gap between them is the echo margin. Deliberately bypasses the software
    gate in ``audio.py`` so it sees what the DSP really delivers.

``reference-tap``
    B3, the decisive test. Routes the signal the echo-canceller cores actually
    receive (mux category 12) onto the right capture channel and measures it.
    Silence there means the AEC is cancelling against nothing — a routing
    problem no amount of tuning will fix.

``compare-taps``
    B4. Walks the whole reference path (categories 4/5/10/12) with mic taps as
    a methodology control, to locate *where* a missing reference goes missing.

The probes ask whether sound was audible. That question is not optional
politeness: a muted speaker and a perfect AEC produce identical readings, and
the earlier spike session lost time to exactly that ambiguity (§6 C3).

§4's A2 (false-interrupt counter) and A3 (barge-in success rate) are NOT here —
both need the software gate relaxed to mean anything, which is Phase E.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import math
import os
import subprocess
import sys
import time
import wave
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

import pyaudio
from speexdsp import EchoCanceller

from jaapje.aec import (
    CANCELLING_MARGIN_DB,
    EchoVerdict,
    GateThresholdReport,
    OutputCheck,
    apply_software_aec,
    evaluate_gate_threshold,
    frame_levels_dbfs,
    measure_echo_floor,
    percentile,
    rms_dbfs,
)
from jaapje.audio import (
    XVF3800_HARDWARE_CHANNELS,
    apply_gain,
    mono_to_stereo,
    select_pcm_channel,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

SAMPLE_RATE = 16000
FRAMES_PER_BUFFER = 1024

RIGHT_CHANNEL = 1
"""The capture channel these probes read.

Normally it carries the ASR feed (``AUDIO_MGR_OP_R 7 3``), but every mux probe
below re-points it at an internal signal — so it is named for the channel, not
for what usually flows through it.
"""

DEFAULT_SOURCE = REPO_ROOT / "recordings" / "noise" / "noise_tv_01.wav"
"""§4 asks for "representative TTS"; no offline TTS exists in this repo, so this
stands in — broadband speech-band content, which is what the AEC has to face."""

REFERENCE_TAP_MUX = (12, 0)
"""Amplified far-end reference with system delay — what the SHF cores are handed."""

SILENT_TAP_DBFS = -90.0
"""Above this a capture channel is carrying something; below it, it is dead."""

CLIPPING_DBFS = -3.0
"""A reference this hot is clipped, and the AEC cannot converge on it (B3-c)."""

GATE_FRAME_MS = 20.0
"""Frame size for gate-profile/gate-compare — short enough to catch the onset
transient §0.6/§0.7 found false triggers cluster in, without so many frames
that the percentile tables become unreadable."""

ONSET_WINDOW_SECONDS = 1.0
"""§0.6: 70-100% of confirmed false triggers fired under 1s into a playback
burst. gate-profile reports this window separately because it's the
highest-risk region for any threshold, not just the whole-capture average."""

GATE_PROFILE_DIR = REPO_ROOT / "recordings" / "aec-gate"
"""Where gate-profile writes its CSVs, so an echo run and a speech run — done
in separate live sessions, per §12/§6 C3's live-with-Robert-in-the-room
methodology — can be compared later by gate-compare."""


# ── device access ────────────────────────────────────────────────────────────


def find_device(pa: pyaudio.PyAudio, fragment: str) -> int:
    """Index of the first device whose name contains ``fragment``."""
    for index in range(pa.get_device_count()):
        info = pa.get_device_info_by_index(index)
        if fragment.lower() in str(info["name"]).lower():
            return index
    raise SystemExit(f"No audio device matching {fragment!r}. Try --device-index.")


@contextlib.contextmanager
def duplex_stream(pa: pyaudio.PyAudio, device_index: int) -> Iterator[pyaudio.Stream]:
    """A blocking full-duplex stream on the XVF3800's 2-channel interface."""
    stream = pa.open(
        format=pyaudio.paInt16,
        channels=XVF3800_HARDWARE_CHANNELS,
        rate=SAMPLE_RATE,
        input=True,
        output=True,
        frames_per_buffer=FRAMES_PER_BUFFER,
        input_device_index=device_index,
        output_device_index=device_index,
    )
    try:
        yield stream
    finally:
        stream.stop_stream()
        stream.close()


def capture(stream: pyaudio.Stream, seconds: float, channel: int) -> bytes:
    """Record one capture channel for ``seconds``, playing nothing."""
    silence = b"\x00" * (FRAMES_PER_BUFFER * 2 * XVF3800_HARDWARE_CHANNELS)
    chunks: list[bytes] = []
    deadline = time.time() + seconds
    while time.time() < deadline:
        stream.write(silence)
        raw = stream.read(FRAMES_PER_BUFFER, exception_on_overflow=False)
        chunks.append(select_pcm_channel(raw, channel, XVF3800_HARDWARE_CHANNELS))
    return b"".join(chunks)


def _play_and_capture_both(
    stream: pyaudio.Stream,
    source: bytes,
    seconds: float,
    channel: int,
    gain: float,
) -> tuple[bytes, bytes]:
    """Play ``source`` (looping) while recording one capture channel.

    Returns ``(captured, reference)`` — reference is the exact mono PCM
    written on each iteration, i.e. what a software AEC needs as its "far"
    signal. Alignment between the two is only approximate (one write+read
    cycle of full-duplex buffering latency, not sample-exact) — an adaptive
    canceller is expected to learn the true delay itself, same as it would
    against any real reference path.
    """
    chunk_bytes = FRAMES_PER_BUFFER * 2
    near_chunks: list[bytes] = []
    far_chunks: list[bytes] = []
    deadline = time.time() + seconds
    offset = 0
    while time.time() < deadline:
        if offset + chunk_bytes > len(source):
            offset = 0
        mono = apply_gain(source[offset : offset + chunk_bytes], gain)
        offset += chunk_bytes
        stream.write(mono_to_stereo(mono))
        raw = stream.read(FRAMES_PER_BUFFER, exception_on_overflow=False)
        near_chunks.append(select_pcm_channel(raw, channel, XVF3800_HARDWARE_CHANNELS))
        far_chunks.append(mono)
    return b"".join(near_chunks), b"".join(far_chunks)


def play_and_capture(
    stream: pyaudio.Stream,
    source: bytes,
    seconds: float,
    channel: int,
    gain: float,
) -> bytes:
    """Play ``source`` (looping) while recording one capture channel."""
    captured, _reference = _play_and_capture_both(stream, source, seconds, channel, gain)
    return captured


def load_source(path: Path) -> bytes:
    """Read 16 kHz mono 16-bit PCM out of a wav file."""
    with wave.open(str(path), "rb") as wav:
        if wav.getnchannels() != 1 or wav.getsampwidth() != 2:
            raise SystemExit(f"{path} must be 16-bit mono")
        if wav.getframerate() != SAMPLE_RATE:
            raise SystemExit(f"{path} must be {SAMPLE_RATE} Hz, got {wav.getframerate()}")
        return wav.readframes(wav.getnframes())


# ── xvf_host control plane ───────────────────────────────────────────────────


def xvf_host(binary: Path, *args: str) -> str:
    """Run an xvf_host command and return its output, minus the banner line."""
    result = subprocess.run(
        [str(binary), *args],
        capture_output=True,
        text=True,
        env={**os.environ, "LD_LIBRARY_PATH": str(binary.parent)},
        check=False,
    )
    if result.returncode != 0:
        raise SystemExit(f"xvf_host {' '.join(args)} failed:\n{result.stdout}{result.stderr}")
    lines = [ln for ln in result.stdout.splitlines() if "device_init" not in ln]
    return "\n".join(lines).strip()


def read_mux(binary: Path, command: str) -> tuple[int, int]:
    """Current (category, source) of an output mux, e.g. AUDIO_MGR_OP_R."""
    # e.g. "AUDIO_MGR_OP_R MUX_AEC_RESIDUALS[7] 3"
    fields = xvf_host(binary, command).split()
    category = int(fields[-2].split("[")[-1].rstrip("]"))
    return category, int(fields[-1])


@contextlib.contextmanager
def borrowed_right_channel(binary: Path) -> Iterator[Callable[[int, int], None]]:
    """Re-point the right output channel at internal signals, then put it back.

    The app reads its ASR feed off this channel, so leaving it re-routed breaks
    speech recognition until the next power cycle. Yields a function that
    selects a (category, source) pair; the baseline is restored on the way out
    whether or not the body succeeded.
    """
    baseline = read_mux(binary, "AUDIO_MGR_OP_R")
    print(f"Baseline AUDIO_MGR_OP_R = {baseline[0]} {baseline[1]} (restored afterwards)")

    def select(category: int, source: int) -> None:
        xvf_host(binary, "AUDIO_MGR_OP_R", str(category), str(source))

    try:
        yield select
    finally:
        select(*baseline)
        print("Restored AUDIO_MGR_OP_R.")


# ── the operator's ear ───────────────────────────────────────────────────────


def ask_output_check(assume: str | None) -> OutputCheck:
    """Establish, independently of the mic, whether sound actually came out."""
    if assume == "audible":
        return OutputCheck.CONFIRMED_AUDIBLE
    if assume == "silent":
        return OutputCheck.NOT_AUDIBLE
    if assume == "skip" or not sys.stdin.isatty():
        return OutputCheck.UNKNOWN
    answer = input("\nDid you hear sound from the speaker? [y/n/?] ").strip().lower()
    if answer.startswith("y"):
        return OutputCheck.CONFIRMED_AUDIBLE
    if answer.startswith("n"):
        return OutputCheck.NOT_AUDIBLE
    return OutputCheck.UNKNOWN


VERDICT_NOTES = {
    EchoVerdict.CANCELLING: "AEC is working — C2 met (§2).",
    EchoVerdict.PARTIAL: "Partial cancellation. Tuning problem (§6), not routing. Rung 2.",
    EchoVerdict.NOT_CANCELLING: "Essentially no cancellation. Run reference-tap (B3) next.",
    EchoVerdict.NO_OUTPUT: "NO SOUND CAME OUT. This is a dead output path, not a good AEC. "
    "Check gain/AGC settings before reading anything else into this run (§6 C3).",
    EchoVerdict.INCONCLUSIVE: "Channel was quiet but nobody confirmed audible sound — "
    "a perfect AEC and a muted speaker look identical here. Re-run and answer the prompt.",
}


# ── probes ───────────────────────────────────────────────────────────────────


def cmd_echo_floor(args: argparse.Namespace) -> int:
    source = load_source(args.source)
    pa = pyaudio.PyAudio()
    try:
        device = (
            args.device_index if args.device_index is not None else find_device(pa, args.device)
        )
        print(f"Device [{device}] {pa.get_device_info_by_index(device)['name']}")

        with duplex_stream(pa, device) as stream:
            print(f"\nRecording {args.quiet_seconds:.0f}s of room silence — please stay quiet...")
            noise_pcm = capture(stream, args.quiet_seconds, RIGHT_CHANNEL)

            print(f"Playing {args.play_seconds:.0f}s of audio, recording the ASR channel...")
            echo_pcm = play_and_capture(stream, source, args.play_seconds, RIGHT_CHANNEL, args.gain)
    finally:
        pa.terminate()

    report = measure_echo_floor(
        noise_pcm=noise_pcm,
        echo_pcm=echo_pcm,
        output_check=ask_output_check(args.assume_output),
        sample_rate=SAMPLE_RATE,
    )

    print(f"\n  noise floor   {report.noise_floor_dbfs:7.2f} dBFS")
    print(f"  echo floor    {report.echo_floor_dbfs:7.2f} dBFS")
    print(f"  echo margin   {report.echo_margin_db:7.2f} dB")
    print("\n  per second:   " + " ".join(f"{v:.0f}" for v in report.per_second_dbfs))
    if report.looks_like_convergence:
        print("  (decaying — the filter is converging, not failing; see §4)")
    print(f"\n  VERDICT: {report.verdict.value.upper()}")
    print(f"  {VERDICT_NOTES[report.verdict]}")

    return 0 if report.verdict is EchoVerdict.CANCELLING else 1


def cmd_software_aec(args: argparse.Namespace) -> int:
    """Second-stage cleanup on top of hardware AEC.

    Spike #22's live C1 measurements (2026-08-05) found hardware AEC alone
    insufficient — Gemini's VAD still false-triggers on the residual, which
    is at the noise floor by RMS but still structurally speech-shaped. This
    tests whether running the exact known reference PCM (which we hold in
    Python before playback, unlike the XVF3800's internal reference routing)
    through a software canceller squashes that residual further.
    """
    source = load_source(args.source)
    pa = pyaudio.PyAudio()
    try:
        device = (
            args.device_index if args.device_index is not None else find_device(pa, args.device)
        )
        print(f"Device [{device}] {pa.get_device_info_by_index(device)['name']}")

        with duplex_stream(pa, device) as stream:
            print(f"\nRecording {args.quiet_seconds:.0f}s of room silence — please stay quiet...")
            noise_pcm = capture(stream, args.quiet_seconds, RIGHT_CHANNEL)

            print(f"Playing {args.play_seconds:.0f}s of audio, recording near + reference...")
            near_pcm, far_pcm = _play_and_capture_both(
                stream, source, args.play_seconds, RIGHT_CHANNEL, args.gain
            )
    finally:
        pa.terminate()

    output_check = ask_output_check(args.assume_output)
    baseline = measure_echo_floor(
        noise_pcm=noise_pcm, echo_pcm=near_pcm, output_check=output_check, sample_rate=SAMPLE_RATE
    )

    canceller = EchoCanceller.create(args.frame_size, args.filter_length, SAMPLE_RATE, 1, 1)
    cleaned_pcm = apply_software_aec(near_pcm, far_pcm, canceller, frame_bytes=args.frame_size * 2)
    cleaned = measure_echo_floor(
        noise_pcm=noise_pcm,
        echo_pcm=cleaned_pcm,
        output_check=output_check,
        sample_rate=SAMPLE_RATE,
    )

    print(f"\n  noise floor               {baseline.noise_floor_dbfs:7.2f} dBFS")
    print(
        f"  hardware-AEC-only floor   {baseline.echo_floor_dbfs:7.2f} dBFS  "
        f"margin {baseline.echo_margin_db:6.2f} dB  [{baseline.verdict.value}]"
    )
    print(
        f"  + software AEC floor      {cleaned.echo_floor_dbfs:7.2f} dBFS  "
        f"margin {cleaned.echo_margin_db:6.2f} dB  [{cleaned.verdict.value}]"
    )
    print(f"\n  improvement: {baseline.echo_margin_db - cleaned.echo_margin_db:+.2f} dB")
    print(f"  VERDICT (with software AEC): {cleaned.verdict.value.upper()}")
    print(f"  {VERDICT_NOTES[cleaned.verdict]}")

    return 0 if cleaned.verdict is EchoVerdict.CANCELLING else 1


def frame_bytes_for(frame_ms: float, sample_rate: int) -> int:
    return int(sample_rate * frame_ms / 1000.0) * 2  # 16-bit mono


def write_level_csv(path: Path, frame_seconds: float, levels: Sequence[float]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["elapsed_s", "dbfs"])
        for i, level in enumerate(levels):
            writer.writerow([f"{i * frame_seconds:.4f}", f"{level:.4f}"])


def read_level_csv(path: Path) -> list[tuple[float, float]]:
    """(elapsed_s, dbfs) rows written by ``write_level_csv``."""
    with path.open(newline="") as f:
        reader = csv.reader(f)
        next(reader, None)  # header
        return [(float(row[0]), float(row[1])) for row in reader]


def print_level_summary(label: str, levels: Sequence[float]) -> None:
    if not levels:
        print(f"  {label}: no frames")
        return
    pcts = {p: percentile(levels, p) for p in (10, 50, 90, 95, 99, 100)}
    print(
        f"  {label:<20} n={len(levels):<6} "
        f"p10 {pcts[10]:7.2f}  p50 {pcts[50]:7.2f}  p90 {pcts[90]:7.2f}  "
        f"p95 {pcts[95]:7.2f}  p99 {pcts[99]:7.2f}  max {pcts[100]:7.2f}  dBFS"
    )


def cmd_gate_profile(args: argparse.Namespace) -> int:
    """Frame-level residual-echo or real-speech capture — the data a
    noise-gate threshold needs, which ``echo-floor``'s one aggregate margin
    can't provide (see docs/spike-22-aec-plan.md §0.2/§0.6/§0.7: false
    triggers cluster in the first second of playback and ASR occasionally
    transcribes fragments of the residual, neither visible in an average).
    """
    frame_bytes = frame_bytes_for(args.frame_ms, SAMPLE_RATE)
    frame_seconds = args.frame_ms / 1000.0
    pa = pyaudio.PyAudio()
    try:
        device = (
            args.device_index if args.device_index is not None else find_device(pa, args.device)
        )
        print(f"Device [{device}] {pa.get_device_info_by_index(device)['name']}")

        with duplex_stream(pa, device) as stream:
            if args.mode == "echo":
                source = load_source(args.source)
                print(
                    f"Recording {args.quiet_seconds:.0f}s of silence first, to give a real onset..."
                )
                capture(stream, args.quiet_seconds, RIGHT_CHANNEL)
                print(f"Playing {args.seconds:.0f}s of audio, recording the ASR channel...")
                pcm = play_and_capture(stream, source, args.seconds, RIGHT_CHANNEL, args.gain)
            else:
                input(
                    f"\nSpeak naturally, at a normal volume, ~2-2.5m from the device, "
                    f"for {args.seconds:.0f}s once recording starts. Press Enter when ready..."
                )
                print("Recording...")
                pcm = capture(stream, args.seconds, RIGHT_CHANNEL)
    finally:
        pa.terminate()

    levels = frame_levels_dbfs(pcm, frame_bytes=frame_bytes)
    if not levels:
        print("\n  No frames captured — capture was shorter than one frame.")
        return 1

    print()
    print_level_summary("all frames", levels)
    if args.mode == "echo":
        onset_count = max(1, int(ONSET_WINDOW_SECONDS / frame_seconds))
        print_level_summary(f"onset (<{ONSET_WINDOW_SECONDS:.0f}s)", levels[:onset_count])
        print_level_summary("sustained", levels[onset_count:])

    out_path = args.out or (GATE_PROFILE_DIR / f"{args.mode}-{int(time.time())}.csv")
    write_level_csv(out_path, frame_seconds, levels)
    print(f"\n  Saved {len(levels)} frames ({args.frame_ms:.0f}ms each) to {out_path}")
    print("  Compare a matching echo/speech pair with: task aec-probe -- gate-compare")
    return 0


GATE_THRESHOLD_STEP_DB = 1.0


def cmd_gate_compare(args: argparse.Namespace) -> int:
    """Sweep candidate noise-gate thresholds against a saved echo-residual
    profile and a saved real-speech profile (both from ``gate-profile``),
    reporting the leak/pass trade-off at each rather than picking one —
    matching §6/§12's "the operator's ear" pattern: a table, not a verdict.
    """
    echo_rows = read_level_csv(args.echo)
    speech_rows = read_level_csv(args.speech)
    echo_levels = [dbfs for _, dbfs in echo_rows]
    speech_levels = [dbfs for _, dbfs in speech_rows]
    onset_levels = [dbfs for elapsed, dbfs in echo_rows if elapsed < ONSET_WINDOW_SECONDS]
    if not echo_levels or not speech_levels:
        print("Both --echo and --speech must contain at least one frame.")
        return 1

    print(f"echo   : {args.echo}")
    print_level_summary("all frames", echo_levels)
    print_level_summary(f"onset (<{ONSET_WINDOW_SECONDS:.0f}s)", onset_levels)
    print(f"speech : {args.speech}")
    print_level_summary("all frames", speech_levels)

    lo = math.floor(min(echo_levels))
    hi = math.ceil(max(speech_levels))
    print(f"\n  {'threshold':>10}  {'echo leak':>10}  {'onset leak':>11}  {'speech pass':>12}")
    best: GateThresholdReport | None = None
    threshold = float(lo)
    while threshold <= hi:
        report = evaluate_gate_threshold(
            echo_frames_dbfs=echo_levels, speech_frames_dbfs=speech_levels, threshold_dbfs=threshold
        )
        onset_leak_str = "n/a"
        if onset_levels:
            onset_report = evaluate_gate_threshold(
                echo_frames_dbfs=onset_levels,
                speech_frames_dbfs=speech_levels,
                threshold_dbfs=threshold,
            )
            onset_leak_str = f"{onset_report.echo_leak_rate:.1%}"
        print(
            f"  {threshold:9.1f}  {report.echo_leak_rate:9.1%}  "
            f"{onset_leak_str:>11}  {report.speech_pass_rate:11.1%}"
        )
        if report.speech_pass_rate >= args.min_speech_pass_rate and (
            best is None or report.echo_leak_rate < best.echo_leak_rate
        ):
            best = report
        threshold += GATE_THRESHOLD_STEP_DB

    print()
    if best is None:
        print(
            f"  No threshold keeps speech_pass_rate >= {args.min_speech_pass_rate:.0%} — "
            "no amplitude gate can work here without also cutting real speech."
        )
        return 1
    print(
        f"  Best candidate keeping speech_pass_rate >= {args.min_speech_pass_rate:.0%}: "
        f"{best.threshold_dbfs:.1f} dBFS "
        f"(echo leak {best.echo_leak_rate:.1%}, speech pass {best.speech_pass_rate:.1%})"
    )
    if best.echo_leak_rate > 0:
        print(
            "  Leak is nonzero: some echo-residual frames still cross this threshold and "
            "would reach Gemini un-gated — see docs/spike-22-aec-plan.md §0.11."
        )
    return 0 if best.echo_leak_rate == 0 else 1


def cmd_reference_tap(args: argparse.Namespace) -> int:
    """B3 — is the echo canceller receiving a reference signal at all?"""
    source = load_source(args.source)
    pa = pyaudio.PyAudio()
    try:
        device = (
            args.device_index if args.device_index is not None else find_device(pa, args.device)
        )
        with borrowed_right_channel(args.xvf_host) as select_mux:
            select_mux(*REFERENCE_TAP_MUX)
            print("Routed the AEC's own reference (category 12) to the right capture channel.")
            with duplex_stream(pa, device) as stream:
                print(f"Playing {args.play_seconds:.0f}s while recording that channel...")
                tap_pcm = play_and_capture(
                    stream, source, args.play_seconds, RIGHT_CHANNEL, args.gain
                )
                quiet_pcm = capture(stream, 2.0, RIGHT_CHANNEL)
    finally:
        pa.terminate()

    tap_level = rms_dbfs(tap_pcm)
    quiet_level = rms_dbfs(quiet_pcm)
    margin = tap_level - quiet_level

    print(f"\n  reference level (playing)  {tap_level:7.2f} dBFS")
    print(f"  same channel (silent)      {quiet_level:7.2f} dBFS")
    print(f"  difference                 {margin:7.2f} dB")

    if ask_output_check(args.assume_output) is OutputCheck.NOT_AUDIBLE:
        print("\n  Nothing was audible — fix the output path before reading this result.")
        return 1
    if margin < CANCELLING_MARGIN_DB:
        print("\n  B3-b: SILENT. The AEC is cancelling against nothing.")
        print("  This is a routing/wiring problem — go to §5 B4 (the JST question).")
        return 1
    if tap_level > CLIPPING_DBFS:
        print("\n  B3-c: CLIPPED. Reference present but unusable; reduce playback gain.")
        return 1
    print("\n  B3-a: reference is arriving. Remaining echo is a tuning problem — §6 Phase C.")
    return 0


TAP_SURVEY = [
    ((3, 0), "amplified mic 0 + delay  (CONTROL — must carry signal)"),
    ((6, 3), "auto-select beam         (CONTROL — must carry signal)"),
    ((4, 0), "far end, raw             (reference as received)"),
    ((5, 0), "far end + system delay"),
    ((10, 0), "far end at native rate"),
    ((12, 0), "far end + gain + delay   (what the SHF cores get)"),
]
"""§5 B4 step 3 — walk the reference path, with mic taps as a methodology control.

If the controls are silent too, the tap technique is broken rather than the
reference path, and nothing else in the survey means anything.
"""


def cmd_compare_taps(args: argparse.Namespace) -> int:
    source = load_source(args.source)
    levels: dict[tuple[int, int], float] = {}
    pa = pyaudio.PyAudio()
    try:
        device = (
            args.device_index if args.device_index is not None else find_device(pa, args.device)
        )
        with borrowed_right_channel(args.xvf_host) as select_mux:
            print()
            for route, label in TAP_SURVEY:
                select_mux(*route)
                with duplex_stream(pa, device) as stream:
                    pcm = play_and_capture(
                        stream, source, args.play_seconds, RIGHT_CHANNEL, args.gain
                    )
                levels[route] = rms_dbfs(pcm)
                print(f"  cat {route[0]:>2} src {route[1]}  {levels[route]:7.2f} dBFS  {label}")
            print()
    finally:
        pa.terminate()

    controls = [levels[(3, 0)], levels[(6, 3)]]
    if max(controls) <= SILENT_TAP_DBFS:
        print("\n  Controls are silent — the tap technique itself is not working here.")
        print("  Nothing else in this survey can be trusted. Do not conclude B3-b from it.")
        return 1

    references = {key: lvl for key, lvl in levels.items() if key[0] in (4, 5, 10, 12)}
    live = {key: lvl for key, lvl in references.items() if lvl > SILENT_TAP_DBFS}
    if not live:
        print("\n  Controls carry signal but every reference tap is silent.")
        print("  Playback never reaches the reference path at all — §5 B4, the JST question.")
        return 1
    print(f"\n  Reference taps carrying signal: {sorted(live)}")
    if (12, 0) not in live:
        print("  Signal is present upstream but lost before the SHF cores —")
        print("  a gain/routing parameter, and recoverable. See §5 B4 step 3.")
    return 0


def main() -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--device", default="XVF3800", help="device name fragment")
    common.add_argument("--device-index", type=int, default=None)
    common.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    common.add_argument("--gain", type=float, default=1.0)
    common.add_argument("--play-seconds", type=float, default=30.0)
    common.add_argument(
        "--assume-output",
        choices=["audible", "silent", "skip"],
        default=None,
        help="answer the audibility question non-interactively",
    )
    common.add_argument(
        "--xvf-host",
        type=Path,
        default=Path(os.environ.get("XVF_HOST", "tools/xvf3800/xvf_host")),
    )

    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    echo = sub.add_parser(
        "echo-floor",
        parents=[common],
        help="A1 — measure residual echo on the ASR channel",
    )
    echo.add_argument("--quiet-seconds", type=float, default=5.0)
    echo.set_defaults(func=cmd_echo_floor)

    software = sub.add_parser(
        "software-aec",
        parents=[common],
        help="second-stage speexdsp cleanup on top of hardware AEC",
    )
    software.add_argument("--quiet-seconds", type=float, default=5.0)
    software.add_argument(
        "--frame-size", type=int, default=256, help="speexdsp frame size, samples"
    )
    software.add_argument(
        "--filter-length", type=int, default=2048, help="speexdsp echo tail length, samples"
    )
    software.set_defaults(func=cmd_software_aec)

    gate_profile = sub.add_parser(
        "gate-profile",
        parents=[common],
        help="§0.11 — frame-level dBFS capture for a noise-gate threshold study",
    )
    gate_profile.add_argument("--mode", choices=["echo", "speech"], required=True)
    gate_profile.add_argument("--seconds", type=float, default=20.0, help="capture duration")
    gate_profile.add_argument(
        "--quiet-seconds", type=float, default=3.0, help="echo mode: silence before playback starts"
    )
    gate_profile.add_argument("--frame-ms", type=float, default=GATE_FRAME_MS)
    gate_profile.add_argument(
        "--out",
        type=Path,
        default=None,
        help="CSV path (default: recordings/aec-gate/<mode>-<ts>.csv)",
    )
    gate_profile.set_defaults(func=cmd_gate_profile)

    gate_compare = sub.add_parser(
        "gate-compare",
        help="§0.11 — sweep candidate thresholds against two gate-profile CSVs",
    )
    gate_compare.add_argument("--echo", type=Path, required=True, help="echo-mode gate-profile CSV")
    gate_compare.add_argument(
        "--speech", type=Path, required=True, help="speech-mode gate-profile CSV"
    )
    gate_compare.add_argument(
        "--min-speech-pass-rate",
        type=float,
        default=0.95,
        help="floor on real speech let through when picking the reported best threshold",
    )
    gate_compare.set_defaults(func=cmd_gate_compare)

    tap = sub.add_parser(
        "reference-tap",
        parents=[common],
        help="B3 — is the AEC receiving a reference at all?",
    )
    tap.set_defaults(func=cmd_reference_tap)

    survey = sub.add_parser(
        "compare-taps",
        parents=[common],
        help="B4 — walk the reference path, with mic taps as a control",
    )
    survey.set_defaults(func=cmd_compare_taps)

    args = parser.parse_args()
    func: object = args.func
    assert callable(func)
    return int(func(args))


if __name__ == "__main__":
    raise SystemExit(main())
