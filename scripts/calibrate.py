#!/usr/bin/env python3
"""Per-install calibration: re-derive PlaybackSpeechGate's amplitude
threshold for this room and this person's voice, persist it, then confirm
it live.

``PlaybackSpeechGate``'s four parameters were carried over from the sibling
aec-jaapje project's own 20cm/100%-volume room/speaker setup (see AGENTS.md).
This tool re-derives the one parameter that's actually data-driven today —
the amplitude threshold — using THIS room and THIS person's voice, via the
existing ``aec_probe.py gate-profile``/``gate-compare`` measurement tools,
then writes the result to ``.env`` so it takes effect on every future
``python -m jaapje`` launch without remembering a CLI flag.

It does **not** recalibrate ``window_ms``/``min_active_ms``/``preroll_ms``
(the duration/hysteresis parameters) — nothing sweeps those today.

Four phases, run in order:

1. **Hardware preflight** (automatic) — fails closed if the XVF3800 isn't
   healthy, same philosophy as jaapje's own startup and
   ``xvf3800_watchdog.py``.
2. **Echo-residual profile** (automatic) — plays a known source, records the
   residual, no human needed.
3. **Speech profile** (needs you, ~20-30s) — you talk naturally wherever you
   actually normally talk to Jaapje in this room; that's the one thing a
   fixed generic distance instruction can't capture per-install.
4. **Live confirmation** (needs you, a few minutes) — launches
   ``python -m jaapje`` with the freshly-calibrated threshold, you have a
   real conversation and deliberately interrupt it a few times. This is the
   step that actually validates barge-in quality: a clean dBFS threshold
   sweep alone doesn't predict whether Gemini's VAD still fires on residual
   echo (see docs/spike-22-aec-plan.md and the spike-22-barge-in-status
   history) — only a live conversation does.

Every phase that touches the XVF3800 runs as its own subprocess, so the
device is always fully released (by OS process exit) before the next phase
opens it.
"""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

# scripts/ isn't on the installed package path, but the interpreter always
# prepends the running script's own directory to sys.path[0] — so this
# sibling import works when invoked as `python scripts/calibrate.py`
# without any manual sys.path manipulation.
from aec_probe import read_level_csv

from jaapje.aec import GateThresholdReport, sweep_gate_thresholds
from jaapje.audio import AudioHAL
from jaapje.calibration import InterruptEvent, parse_session_log, write_gate_threshold
from jaapje.config import ConfigurationError, HardwareConfig
from jaapje.test_audio import generate_tone
from jaapje.usb_watchdog import CaptureHealthError, find_alsa_capture_device, probe_capture_health
from jaapje.xvf import XVFPreflightError, preflight_hardware

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = REPO_ROOT / ".env"
CALIBRATION_DIR = REPO_ROOT / "calibration"
AEC_PROBE = REPO_ROOT / "scripts" / "aec_probe.py"

FRAME_MS = 40.0
"""Matches CAPTURE_FRAME_MS / GateConfig.frame_ms — the production gate's
actual frame size, not gate-profile's own 20ms default. RMS-dBFS doesn't
reconstruct linearly across frame sizes, so calibrating against a different
frame size than the live gate evaluates would be a silent mismatch."""

SPEECH_PROMPT = (
    "Stand or sit wherever you would actually normally talk to Jaapje in "
    "this room — not a fixed distance. Speak naturally for {seconds:.0f}s "
    "once recording starts."
)
"""Overrides gate-profile's own hardcoded "~2-2.5m from the device" prompt
(aec-jaapje's own room, not necessarily this one) with an install-specific
instruction."""

LIVE_SESSION_WAIT_SECONDS = 15.0
"""How long to wait for a clean SIGINT exit before giving up — the shutdown
race fixed this session made this fast (~2s observed), so 15s is generous,
not tight."""

READY_CHIME = [(523.25, 0.15), (659.25, 0.15), (783.99, 0.15)]  # C5-E5-G5
RECORDING_STARTED_CHIME = [(880.0, 0.12), (880.0, 0.12)]
RECORDING_DONE_CHIME = [(392.0, 0.4)]


def _chime(tones: list[tuple[float, float]]) -> None:
    """Play a short tone sequence through the XVF3800, then fully release it."""
    hal = AudioHAL()
    try:
        hal.set_output_device(hal.find_device("XVF3800"))
        for frequency, duration in tones:
            hal.play(generate_tone(frequency, duration, volume=0.3))
            time.sleep(0.05)
    finally:
        hal.shutdown()


def _run_subprocess(argv: list[str]) -> None:
    result = subprocess.run(argv, cwd=REPO_ROOT)
    if result.returncode != 0:
        print(f"FAIL: {' '.join(argv)} exited {result.returncode}", file=sys.stderr)
        raise SystemExit(1)


def preflight() -> str:
    """Fail closed if the XVF3800 isn't in a known-good state. Returns the
    resolved ALSA capture device name (e.g. ``hw:1,0``)."""
    xvf_host_path = Path(os.environ.get("XVF_HOST_PATH", str(HardwareConfig().xvf_host_path)))
    try:
        report = preflight_hardware(HardwareConfig(xvf_host_path=xvf_host_path))
    except XVFPreflightError as exc:
        print(f"FAIL: XVF3800 preflight: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(
        "XVF3800 preflight OK: firmware "
        + ".".join(str(part) for part in report.report.firmware)
    )

    alsa_device = find_alsa_capture_device()
    if alsa_device is None:
        print("FAIL: no ALSA capture device matching the XVF3800 was found", file=sys.stderr)
        raise SystemExit(1)
    try:
        health = probe_capture_health(alsa_device)
    except CaptureHealthError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    if not health.healthy:
        print(
            f"FAIL: XVF3800 capture unhealthy ({health.detail}) — fix this first "
            "(see scripts/xvf3800_watchdog.py --reset)",
            file=sys.stderr,
        )
        raise SystemExit(1)
    print(f"XVF3800 capture OK ({alsa_device})")
    return alsa_device


def capture_echo_profile(out_path: Path) -> None:
    print("\n--- Echo-residual profile (automatic) ---")
    _run_subprocess(
        [
            sys.executable,
            str(AEC_PROBE),
            "gate-profile",
            "--mode",
            "echo",
            "--frame-ms",
            str(FRAME_MS),
            "--out",
            str(out_path),
        ]
    )


def capture_speech_profile(out_path: Path, *, seconds: float) -> None:
    print("\n--- Speech profile (needs you) ---")
    _run_subprocess(
        [
            sys.executable,
            str(AEC_PROBE),
            "gate-profile",
            "--mode",
            "speech",
            "--frame-ms",
            str(FRAME_MS),
            "--seconds",
            str(seconds),
            "--speech-prompt",
            SPEECH_PROMPT,
            "--out",
            str(out_path),
        ]
    )


def compute_recommendation(
    echo_csv: Path, speech_csv: Path, *, min_speech_pass_rate: float
) -> GateThresholdReport | None:
    echo_levels = [dbfs for _, dbfs in read_level_csv(echo_csv)]
    speech_levels = [dbfs for _, dbfs in read_level_csv(speech_csv)]
    return sweep_gate_thresholds(
        echo_frames_dbfs=echo_levels,
        speech_frames_dbfs=speech_levels,
        min_speech_pass_rate=min_speech_pass_rate,
    )


def run_live_confirmation(log_path: Path) -> str:
    """Launch a live jaapje session, chime-and-confirm protocol throughout,
    and return its captured combined output for parsing."""
    print("\n--- Live confirmation (needs you, a few minutes) ---")
    _chime(READY_CHIME)
    input(
        "\nReady? You'll have a normal conversation with Jaapje, then "
        "deliberately interrupt it mid-sentence a few times on purpose. "
        "Press Enter to start..."
    )

    _chime(RECORDING_STARTED_CHIME)
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    with log_path.open("w") as log_file:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "jaapje",
                "--input-device",
                "XVF3800",
                "--output-device",
                "XVF3800",
            ],
            cwd=REPO_ROOT,
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        input("\nTalk to Jaapje now. Press Enter when you're done...")
        process.send_signal(signal.SIGINT)
        try:
            process.wait(timeout=LIVE_SESSION_WAIT_SECONDS)
        except subprocess.TimeoutExpired:
            print(
                f"jaapje didn't exit within {LIVE_SESSION_WAIT_SECONDS:.0f}s of Ctrl+C — "
                "killing it.",
                file=sys.stderr,
            )
            process.kill()
            process.wait()
    _chime(RECORDING_DONE_CHIME)
    return log_path.read_text(errors="replace")


def confirm_interrupts(interrupts: Sequence[InterruptEvent]) -> list[tuple[InterruptEvent, str]]:
    """Ask the user genuine/false/unconfirmed for each interrupt — a valid
    "don't know" is preserved as its own outcome, never forced into either
    bucket (see the project's confirm-ambiguous-measurements convention)."""
    results: list[tuple[InterruptEvent, str]] = []
    for i, event in enumerate(interrupts, start=1):
        seconds = f"{event.seconds_in_burst:.2f}s" if event.seconds_in_burst is not None else "?"
        nearby = event.nearby_transcript or "(no following utterance captured)"
        answer = input(
            f"\nInterrupt #{i} ({seconds} in burst) — next: \"{nearby}\"\n"
            "Was this you? [g]enuine / [f]alse / [?] don't know: "
        ).strip().lower()
        if answer.startswith("g"):
            outcome = "genuine"
        elif answer.startswith("f"):
            outcome = "false"
        else:
            outcome = "unconfirmed"
        results.append((event, outcome))
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else "")
    parser.add_argument(
        "--speech-seconds", type=float, default=20.0, help="speech-profile capture duration"
    )
    parser.add_argument(
        "--min-speech-pass-rate",
        type=float,
        default=0.95,
        help="see aec_probe.py gate-compare (default: 0.95)",
    )
    args = parser.parse_args()

    preflight()

    CALIBRATION_DIR.mkdir(exist_ok=True)
    run_id = datetime.now().strftime("%Y%m%dT%H%M%S")
    echo_csv = CALIBRATION_DIR / f"{run_id}-echo.csv"
    speech_csv = CALIBRATION_DIR / f"{run_id}-speech.csv"
    session_log_path = CALIBRATION_DIR / f"{run_id}-session.log"
    report_path = CALIBRATION_DIR / f"{run_id}-report.txt"

    capture_echo_profile(echo_csv)
    capture_speech_profile(speech_csv, seconds=args.speech_seconds)

    best = compute_recommendation(
        echo_csv, speech_csv, min_speech_pass_rate=args.min_speech_pass_rate
    )
    report_lines: list[str] = []
    if best is None:
        report_lines.append(
            f"No threshold keeps speech_pass_rate >= {args.min_speech_pass_rate:.0%} — "
            "no amplitude gate can work here without also cutting real speech. "
            "Not persisting anything; the current .env value (if any) is unchanged."
        )
        print("\n" + report_lines[-1])
        report_path.write_text("\n".join(report_lines) + "\n")
        return 1

    report_lines.append(
        f"Recommended threshold: {best.threshold_dbfs:.1f} dBFS "
        f"(echo leak {best.echo_leak_rate:.1%}, speech pass {best.speech_pass_rate:.1%})"
    )
    report_lines.append(
        "window_ms/min_active_ms/preroll_ms are NOT recalibrated by this tool — "
        "nothing sweeps those today; they keep their existing .env/default values."
    )
    report_lines.append(
        "Measured at whatever the system's current playback volume is — changing "
        "that volume later invalidates this calibration."
    )
    print("\n" + "\n".join(report_lines))

    try:
        write_gate_threshold(ENV_PATH, best.threshold_dbfs)
    except ConfigurationError as exc:
        print(f"FAIL: computed threshold rejected by GateConfig: {exc}", file=sys.stderr)
        report_lines.append(f"FAIL: computed threshold rejected by GateConfig: {exc}")
        report_path.write_text("\n".join(report_lines) + "\n")
        return 1
    print(f"Written to {ENV_PATH}.")

    combined_log = run_live_confirmation(session_log_path)
    session = parse_session_log(combined_log)

    print("\n--- Transcript ---")
    for line in session.transcript:
        print(line)
    report_lines.append("\n--- Transcript ---")
    report_lines.extend(session.transcript)

    if not session.interrupts:
        print("\nNo interrupts fired.")
        report_lines.append("\nNo interrupts fired.")
    else:
        print(f"\n--- {len(session.interrupts)} interrupt(s) ---")
        confirmed = confirm_interrupts(list(session.interrupts))
        false_count = sum(1 for _, outcome in confirmed if outcome == "false")
        genuine_count = sum(1 for _, outcome in confirmed if outcome == "genuine")
        unconfirmed_count = sum(1 for _, outcome in confirmed if outcome == "unconfirmed")
        summary = (
            f"{genuine_count} confirmed genuine, {false_count} confirmed false, "
            f"{unconfirmed_count} unconfirmed (of {len(confirmed)})"
        )
        print(f"\n{summary}")
        report_lines.append(f"\n--- Interrupts: {summary} ---")
        if false_count:
            print(
                "This threshold produced confirmed false interrupts — consider "
                "re-running calibration or widening the speech sample."
            )
            report_lines.append(
                "This threshold produced confirmed false interrupts — consider "
                "re-running calibration or widening the speech sample."
            )

    report_path.write_text("\n".join(report_lines) + "\n")
    print(f"\nFull report saved to {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
